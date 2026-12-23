"""Match Bambu Cloud print plans to observed filament feeds."""

import http.client
import json
import logging
import math
import sqlite3
import threading
from contextlib import closing
from urllib.parse import urlencode

from spool_print_usage import utc_timestamp


logger = logging.getLogger(__name__)
_CLOUD_SLOT_STRINGS = {str(i): i for i in (*range(-1, 16), 254, 255)}
_MAX_PLAN_GRAMS = 2147483647  # Match the inventory ledger's gram limit.


def _is_weight(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _slot_number(value):
    # Cloud versions send both numbers and decimal strings. Refuse booleans,
    # fractional values and unknown feed IDs rather than assigning them to tray 0.
    if type(value) is int:
        return value
    if isinstance(value, str):
        return _CLOUD_SLOT_STRINGS.get(value)
    return None


def _ams_estimate(task, mappings, details):
    mapped_slots = set()
    for value in mappings:
        slot = _slot_number(value)
        if slot == -1:  # An unused slicer filament entry on the X1C.
            continue
        if slot is None or not 0 <= slot < 16:
            return
        mapped_slots.add(slot)

    by_slot = {}
    missing_weights = False
    detail_slots = set()
    for row in details:
        # 'ams' is the flat physical tray number. amsId / slotId may both
        # be dummy zeroes, even for a different tray or the external spool.
        slot = _slot_number(row.get("ams"))
        if slot is None or not 0 <= slot < 16 or (mapped_slots and slot not in mapped_slots):
            return
        detail_slots.add(slot)
        weight = row.get("weight")
        if weight is None:
            missing_weights = True
        elif not _is_weight(weight):
            return
        elif weight > 0:
            by_slot[slot] = by_slot.get(slot, 0) + weight

    total = task.get("weight")
    # Both figures may have been independently rounded to 0.01 g by the
    # cloud. A larger over-allocation indicates inconsistent print data.
    if total is not None and (not _is_weight(total) or sum(by_slot.values()) > total + 0.005 * (len(details) + 1) + 1e-9):
        return
    if by_slot and not missing_weights:
        return {"ams_grams": by_slot}

    # Older task records can lack per-filament weights. The whole-job weight
    # is usable only when cloud data identifies one physical tray and MQTT
    # independently observed that same tray as the sole feed of this job.
    candidates = mapped_slots | detail_slots
    if len(candidates) == 1 and (not details or missing_weights) and _is_weight(total) and total > 0:
        return {"ams_grams": {candidates.pop(): total}, "single_slot_fallback": True}


def _valid_interrupted_plan(task, mapped, details):
    # A single job-wide progress reading cannot tell how much of each color
    # has already been printed. Count even mappings with zero planned grams.
    slots = (mapped - {-1}) | {_slot_number(row.get("ams")) for row in details}
    if len(slots) != 1 or slots & {None, -1}:
        return False
    task_id = task.get("id")
    identity = str(task_id).strip() if type(task_id) in (str, int) else ""
    if not identity.strip("0") or identity.startswith("-") or not task.get("deviceId"):
        return False
    if any(not isinstance(task.get(key), str) or not task[key].strip() for key in ("startTime", "endTime")):
        return False
    if task.get("repetitions") is not None and type(task["repetitions"]) is not int:
        return False

    # Use a whole-job fallback only when no per-filament weights were supplied.
    # When both sources exist, allow only independent 0.01 g rounding differences.
    total = task.get("weight")
    weights = [row["weight"] for row in details if row.get("weight") is not None]
    values = weights if total is None else [total, *weights]
    if any(type(value) not in (int, float) or not 0 <= value <= _MAX_PLAN_GRAMS for value in values):
        return False
    if not weights:
        return total is not None and total > 0
    if len(weights) != len(details) or total == 0:
        return False
    planned = sum(weights)
    rounding = 0.005 * (len(weights) + 1) + 1e-9
    return 0 < planned <= _MAX_PLAN_GRAMS and (total is None or abs(planned - total) <= rounding)


def _task_estimates(hits, serial, cancelled):
    for task in hits:
        if not isinstance(task, dict) or task.get("deviceId") != serial:
            continue
        if str(task.get("status")) != ("3" if cancelled else "2"):
            continue
        if task.get("skipObjects") or task.get("repetitions") not in (None, 1):
            continue
        mappings = task.get("amsMapping")
        details = task.get("amsDetailMapping")
        mappings = [] if mappings is None else mappings
        details = [] if details is None else details
        if not isinstance(mappings, list) or not isinstance(details, list):
            continue
        if any(not isinstance(row, dict) for row in details):
            continue
        use_ams = task.get("useAms")
        # An X1C can report useAms=true with BOTH mappings explicitly set to
        # the external feed. The inventory reconciler separately requires a
        # single observed external spool mounted throughout that job.
        mapped = {_slot_number(value) for value in mappings}
        if cancelled and not _valid_interrupted_plan(task, mapped, details):
            continue
        explicit_external = (255 in mapped and mapped <= {-1, 255} and details
                             and all(_slot_number(row.get("ams")) == 255 for row in details))
        if use_ams is False or (use_ams is True and explicit_external):
            external_ids = {-1, 254, 255}
            if not mapped <= external_ids:
                continue
            if any("ams" in row and _slot_number(row["ams"]) not in external_ids for row in details):
                continue
            grams = task.get("weight")
            estimate = {"grams": grams} if _is_weight(grams) and grams > 0 else None
        elif use_ams is True:
            estimate = _ams_estimate(task, mappings, details)
        else:
            continue
        if estimate:
            if cancelled:
                estimate["cancelled"] = True
            yield {"task_id": task.get("id"), "started_at": task.get("startTime"),
                   "finished_at": task.get("endTime"), "title": task.get("title"), **estimate}


def print_estimates(hits, serial):
    """Completed, unmodified tasks only."""
    return _task_estimates(hits, serial, cancelled=False)


def interrupted_estimates(hits, serial):
    """Full planned grams only. The ledger must verify cancellation and apply observed progress."""
    return _task_estimates(hits, serial, cancelled=True)


def external_estimates(hits, serial):
    return (estimate for estimate in print_estimates(hits, serial) if "grams" in estimate)


def history_plans(hits, serial):
    """Bound each possible reprint by the next cloud launch, even an ineligible one."""
    timeline = [(utc_timestamp(t.get("startTime")), t) for t in hits
                if isinstance(t, dict) and t.get("deviceId") == serial]
    ordered = sorted(timeline, key=lambda pair: pair[0] or "")
    usable = all(start for start, _ in ordered)
    for index, (start, hit) in enumerate(ordered):
        stopped = str(hit.get("status")) == "3"
        for plan in _task_estimates([hit], serial, stopped):
            # A multicolor, malformed, paused or skipped launch is a barrier,
            # never a reason to fall back to an older plate with the same name.
            following = ordered[index + 1][0] if index + 1 < len(ordered) else None
            unique = (not index or ordered[index - 1][0] != start) and following != start
            if (usable and unique and "ams_grams" in plan
                    and isinstance(plan.get("title"), str) and plan["title"].strip()
                    and (stopped or _valid_interrupted_plan(
                        hit, {_slot_number(v) for v in hit.get("amsMapping") or []},
                        hit.get("amsDetailMapping") or []))):
                plan["repeat_before"] = following
            yield plan


def read_tasks(host, serial, token):
    query = urlencode({"deviceId": serial, "limit": 100})
    with closing(http.client.HTTPSConnection(host, timeout=12)) as connection:
        connection.request("GET", "/v1/user-service/my/tasks?" + query, headers={
            "Authorization": "Bearer " + token, "User-Agent": "FilamentTracker/1.0",
            "Accept": "application/json",
        })
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Cloud HTTP {response.status}")
        payload = json.load(response)
        if not isinstance(payload, dict) or not isinstance(payload.get("hits"), list):
            raise ValueError("Cloud task list unavailable")
        return payload["hits"]


def start_sync(tracker, mqtt_server, serial, token):
    # A custom/local MQTT host does not imply permission to send its credentials
    # to a cloud endpoint. Only use the Bambu account's configured cloud region.
    host = {"us.mqtt.bambulab.com": "api.bambulab.com", "eu.mqtt.bambulab.com": "api.bambulab.com",
            "cn.mqtt.bambulab.com": "api.bambulab.cn", "cn.mqtt.bambulab.cn": "api.bambulab.cn"}.get(
                mqtt_server.lower().rstrip("."))
    if host is None:
        logger.info("Print usage estimates require a Bambu Cloud connection")
        return

    stop = threading.Event()

    def run():
        retries = 0
        while not stop.is_set():
            if tracker.usage_refresh.is_set():
                tracker.usage_refresh.clear()
                retries = 2  # The cloud can finish indexing after the MQTT stop.
            delay = 60
            try:
                if tracker.has_pending_prints():
                    delay = 300
                    hits = read_tasks(host, serial, token)
                    plans = sorted(history_plans(hits, serial), key=lambda task: str(task["finished_at"]))
                    applied = tracker.apply_print_estimates(plans)
                    logger.info("Print usage estimates applied: %d (eligible cloud plans: %d, interrupted: %d)",
                                applied, len(plans), sum(bool(p.get("cancelled")) for p in plans))
                    if retries:
                        delay = 30 if retries == 2 else 90
                        retries -= 1
            except (OSError, http.client.HTTPException, ValueError, sqlite3.Error) as exc:
                logger.warning("Print history sync will retry (%s)", exc)
                delay = 300
            # A new stop must not wait behind an older unresolved print.
            for _ in range(delay // 10):
                if stop.wait(10) or stop.is_set() or tracker.usage_refresh.is_set():
                    break

    threading.Thread(target=run, daemon=True, name="print-usage-history").start()
    return stop

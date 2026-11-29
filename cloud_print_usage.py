"""Match completed Bambu Cloud print estimates to observed filament feeds."""

import http.client
import json
import logging
import math
import sqlite3
import threading
from contextlib import closing
from urllib.parse import urlencode


logger = logging.getLogger(__name__)
_CLOUD_SLOT_STRINGS = {str(i): i for i in (*range(-1, 16), 254, 255)}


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


def print_estimates(hits, serial):
    for task in hits:
        if not isinstance(task, dict) or task.get("deviceId") != serial:
            continue
        if str(task.get("status")) != "2":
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
            yield {"task_id": task.get("id"), "started_at": task.get("startTime"),
                   "finished_at": task.get("endTime"), "title": task.get("title"), **estimate}


def external_estimates(hits, serial):
    return (estimate for estimate in print_estimates(hits, serial) if "grams" in estimate)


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
        while not stop.is_set():
            delay = 60
            try:
                if tracker.has_pending_prints():
                    delay = 300
                    hits = read_tasks(host, serial, token)
                    applied = tracker.apply_print_estimates(
                        sorted(print_estimates(hits, serial), key=lambda task: str(task["finished_at"])))
                    logger.info("Print usage estimates applied: %d", applied)
            except (OSError, http.client.HTTPException, ValueError, sqlite3.Error) as exc:
                logger.warning("Print history sync will retry (%s)", exc)
                delay = 300
            stop.wait(delay)

    threading.Thread(target=run, daemon=True, name="print-usage-history").start()
    return stop

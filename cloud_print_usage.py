"""Reconcile observed external feeds with completed Bambu Cloud print estimates."""

import http.client
import json
import logging
import math
import sqlite3
import threading
from contextlib import closing
from urllib.parse import urlencode


logger = logging.getLogger(__name__)


def external_estimates(hits, serial):
    for task in hits:
        if not isinstance(task, dict) or task.get("deviceId") != serial:
            continue
        if str(task.get("status")) != "2" or task.get("useAms") is not False:
            continue
        if task.get("skipObjects") or task.get("repetitions") not in (None, 1):
            continue
        # In an external-only X1C task an unassigned mapping is -1, while the
        # per-filament record uses ams=255 even when amsId and slotId are zero.
        mappings = task.get("amsMapping") or []
        details = task.get("amsDetailMapping") or []
        if not isinstance(mappings, list) or any(str(slot) not in ("-1", "254", "255") for slot in mappings):
            continue
        if not isinstance(details, list) or any(not isinstance(row, dict) or
                ("ams" in row and str(row["ams"]) not in ("-1", "254", "255")) for row in details):
            continue
        grams = task.get("weight")
        if type(grams) not in (int, float) or not math.isfinite(grams) or grams <= 0:
            continue
        yield {"task_id": task.get("id"), "started_at": task.get("startTime"),
               "finished_at": task.get("endTime"), "grams": grams, "title": task.get("title")}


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
        logger.info("External usage estimates require a Bambu Cloud connection")
        return

    stop = threading.Event()

    def run():
        while not stop.is_set():
            delay = 60
            try:
                if tracker.has_pending_external_prints():
                    delay = 300
                    hits = read_tasks(host, serial, token)
                    applied = tracker.apply_external_print_estimates(
                        sorted(external_estimates(hits, serial), key=lambda task: str(task["finished_at"])))
                    logger.info("External print estimates applied: %d", applied)
            except (OSError, http.client.HTTPException, ValueError, sqlite3.Error) as exc:
                logger.warning("External print history sync will retry (%s)", exc)
                delay = 300
            stop.wait(delay)

    threading.Thread(target=run, daemon=True, name="external-print-history").start()
    return stop

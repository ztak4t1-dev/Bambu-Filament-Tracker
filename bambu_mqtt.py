#!/usr/bin/env python3
"""
Bambu MQTT Client - Modular MQTT connection for Bambu Lab printers.

Provides a reusable MQTT client that connects to Bambu Cloud, tracks printer
state, and fires callbacks when data arrives. Used as a shared dependency by
both the Bambu Progress Notification server and the Filament Tracker.

Usage:
    from bambu_mqtt import BambuMQTTClient, PrinterState, PREPARATION_STAGES

    mqtt = BambuMQTTClient(server, port, user_id, token, serial)
    mqtt.on_print_update(my_handler)
    mqtt.on_ams_data(my_ams_handler)
    mqtt.run()  # blocks
"""

import json
import ssl
import threading
import time
import logging
import re
import math
from datetime import datetime, timezone
from typing import Optional, Callable, List

import paho.mqtt.client as mqtt
from filament_calibrations import CalibrationProfiles

logger = logging.getLogger(__name__)

# =============================================================================
# PREPARATION STAGE MAPPING - maps stg_cur numeric values to human-readable names
# Source: ha-bambulab Home Assistant integration (https://github.com/greghesp/ha-bambulab)
#         CURRENT_STAGE_IDS in custom_components/bambu_lab/pybambu/const.py
# =============================================================================
PREPARATION_STAGES = {
    -1: None,                           # idle
    0: None,                            # printing (not a prep stage)
    1: "Auto bed leveling",
    2: "Preheating heatbed",
    3: "Vibration compensation",
    4: "Changing filament",
    5: "M400 pause",
    6: "Filament runout pause",
    7: "Heating hotend",
    8: "Calibrating extrusion",
    9: "Scanning bed surface",
    10: "Inspecting first layer",
    11: "Identifying build plate",
    12: "Calibrating micro lidar",
    13: "Homing toolhead",
    14: "Cleaning nozzle tip",
    15: "Checking extruder temp",
    16: "Paused by user",
    17: "Front cover falling",
    18: "Calibrating micro lidar",
    19: "Calibrating extrusion flow",
    20: "Nozzle temp malfunction",
    21: "Heatbed temp malfunction",
    22: "Filament unloading",
    23: "Paused: skipped step",
    24: "Filament loading",
    25: "Calibrating motor noise",
    26: "Paused: AMS lost",
    27: "Paused: low fan speed",
    28: "Chamber temp control error",
    29: "Cooling chamber",
    30: "Paused by G-code",
    31: "Motor noise calibration",
    32: "Paused: nozzle filament covered",
    33: "Paused: cutter error",
    34: "Paused: first layer error",
    35: "Paused: nozzle clog",
    36: "Checking absolute accuracy",
    37: "Absolute accuracy calibration",
    38: "Checking absolute accuracy",
    39: "Calibrating nozzle offset",
    40: "Bed leveling (high temp)",
    41: "Checking quick release",
    42: "Checking door and cover",
    43: "Laser calibration",
    44: "Checking platform",
    45: "Checking camera position",
    46: "Calibrating camera",
    47: "Bed leveling phase 1",
    48: "Bed leveling phase 2",
    49: "Heating chamber",
    50: "Cooling heatbed",
    51: "Printing calibration lines",
    52: "Checking material",
    53: "Live view camera calibration",
    54: "Waiting for heatbed temp",
    55: "Checking material position",
    56: "Cutting module offset calibration",
    57: "Measuring surface",
    58: "Thermal preconditioning",
    59: "Homing blade holder",
    60: "Calibrating camera offset",
    61: "Calibrating blade holder",
    62: "Hotend pick and place test",
    63: "Waiting for chamber temp",
    64: "Preparing hotend",
    65: "Calibrating nozzle clump detection",
    66: "Purifying chamber air",
    77: "Preparing AMS",
    255: None,                          # idle
}

# Stage categories - groups stg_cur values by semantic meaning.
# Combined with layer_num to distinguish pre-print stages from mid-print interruptions.
STAGE_CATEGORIES = {
    # prepare - normal pre-print setup
    1: "prepare", 2: "prepare", 3: "prepare", 7: "prepare", 9: "prepare",
    11: "prepare", 13: "prepare", 14: "prepare", 15: "prepare", 29: "prepare",
    40: "prepare", 41: "prepare", 42: "prepare", 47: "prepare", 48: "prepare",
    49: "prepare", 50: "prepare", 51: "prepare", 52: "prepare", 54: "prepare",
    55: "prepare", 57: "prepare", 58: "prepare", 59: "prepare", 63: "prepare",
    64: "prepare", 66: "prepare", 77: "prepare",
    # calibrate - calibration/scanning steps
    8: "calibrate", 10: "calibrate", 12: "calibrate", 18: "calibrate",
    19: "calibrate", 25: "calibrate", 31: "calibrate", 36: "calibrate",
    37: "calibrate", 38: "calibrate", 39: "calibrate", 43: "calibrate",
    44: "calibrate", 45: "calibrate", 46: "calibrate", 53: "calibrate",
    56: "calibrate", 60: "calibrate", 61: "calibrate", 62: "calibrate",
    65: "calibrate",
    # paused - expected interruptions
    5: "paused", 16: "paused", 30: "paused",
    # filament - filament operations (context-dependent on layer_num)
    4: "filament", 22: "filament", 24: "filament",
    # issue - errors/malfunctions requiring attention
    6: "issue", 17: "issue", 20: "issue", 21: "issue", 23: "issue",
    26: "issue", 27: "issue", 28: "issue", 32: "issue", 33: "issue",
    34: "issue", 35: "issue",
}


def tray_identifiers(tray):
    """Hardware identifiers can be missing, all zero, or delivered independently."""
    fields = {}
    for key, column in (('tray_uuid', 'reported_tray_uuid'), ('tag_uid', 'tag_uid')):
        value = tray.get(key)
        if isinstance(value, str):
            value = value.strip().upper()
            if value.strip('0-') and re.fullmatch(r'[0-9A-F-]+', value):
                fields[column] = value
    return fields


def tray_profile(tray, has_rfid=False):
    """Decode fields actually supplied by the printer, including its unknown sentinels."""
    fields = {}
    for key, column in [('tray_type', 'material_type'), ('tray_sub_brands', 'sub_brand'),
                        ('tray_id_name', 'filament_name')]:
        if key in tray and isinstance(tray[key], str):
            fields[column] = tray[key].strip() or None
    if 'tray_info_idx' in tray:
        value = tray['tray_info_idx']
        if value is None:
            fields['filament_profile_id'] = None
        elif isinstance(value, str) and (not value.strip() or value.strip().isprintable()):
            fields['filament_profile_id'] = value.strip() or None
    if 'k' in tray:
        value = tray['k']
        if value is None or isinstance(value, str) and not value.strip():
            fields['pressure_advance_k'] = None
        elif not isinstance(value, bool):
            try:
                k = float(value)
                if math.isfinite(k) and k >= 0:
                    fields['pressure_advance_k'] = k
            except (TypeError, ValueError, OverflowError):
                pass
    if 'cali_idx' in tray:
        value = tray['cali_idx']
        if value is None or isinstance(value, str) and not value.strip():
            fields['calibration_index'] = None
        elif re.fullmatch(r'-?\d+', str(value).strip()):
            try:
                index = int(value)
                if -1 <= index <= 2147483647:
                    fields['calibration_index'] = index
            except ValueError:
                pass
    if 'tray_color' in tray:
        color = tray['tray_color']
        fields['color_hex'] = None
        if isinstance(color, str) and re.fullmatch(r'[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?', color):
            fields['color_hex'] = color.upper() if len(color) == 8 else color.upper() + 'FF'
    for key, column in [('tray_weight', 'spool_weight'), ('remain', 'remain_percent'), ('tray_diameter', 'diameter'),
                        ('nozzle_temp_min', 'nozzle_temp_min'), ('nozzle_temp_max', 'nozzle_temp_max'),
                        ('bed_temp', 'bed_temp'), ('drying_temp', 'drying_temp'), ('drying_time', 'drying_time')]:
        if key not in tray:
            continue
        try:
            value = float(str(tray[key])) if key == 'tray_diameter' else int(str(tray[key]))
        except (TypeError, ValueError, OverflowError):
            value = -1
        if key == 'remain':
            # Untagged virtual holders commonly send 0/0 throughout a print.
            valid = 0 <= value <= 100 and (value > 0 or has_rfid or fields.get('spool_weight'))
            if value == 0 and not has_rfid and 'tray_weight' not in tray:
                fields['zero_without_weight'] = True
        else:
            valid = math.isfinite(value) and 0 < value <= 2**31 - 1
        fields[column] = value if valid else None
    return fields


class PrinterState:
    """Tracks current printer state from MQTT messages."""
    def __init__(self):
        self.reset()

    def reset(self):
        """Clear session data while preserving references held by other consumers."""
        self.gcode_state: str = "UNKNOWN"
        self.stg_cur: int = -1          # current preparation stage
        self.progress: int = 0
        self.remaining_time_minutes: int = 0  # Bambu sends minutes
        self.job_name: str = ""
        self.layer_num: int = 0
        self.total_layers: int = 0
        self.nozzle_temp: int = 0
        self.nozzle_target_temp: int = 0
        self.bed_temp: int = 0
        self.bed_target_temp: int = 0
        self.chamber_temp: int = 0
        self.external_spool: Optional[dict] = None

    def update_external_spool(self, report: dict):
        """Merge X1C external-holder metadata, which can arrive without an AMS report."""
        if 'vt_tray' not in report and 'vir_slot' not in report:
            return

        tray = report.get('vt_tray')  # Legacy single external holder
        slots = report.get('vir_slot')
        if 'vt_tray' not in report and not isinstance(slots, list):
            return  # An invalid update is not evidence of an empty holder.
        if isinstance(slots, list) and slots:
            # Newer X1C firmware identifies its main holder as 255, even
            # though the currently selected external feed is ams.tray_now=254.
            main = next((s for s in slots if isinstance(s, dict) and str(s.get('id')) == '255'), None)
            if main is None and len(slots) == 1 and isinstance(slots[0], dict):
                main = slots[0]
            if main is not None:
                tray = main if set(main) <= {'id'} else {**(tray if isinstance(tray, dict) else {}), **main}
            elif 'vt_tray' not in report:
                return

        if tray is None or (isinstance(tray, dict) and set(tray) <= {'id'}):
            self.external_spool = None
            return {'material_type': None, 'color_hex': None}
        if not isinstance(tray, dict):
            return

        # Temperature, calibration or level updates can omit the type and color.
        # Empty virtual holders may still report an all-zero color.
        identifiers = tray_identifiers(tray)
        changes = tray_profile(tray, has_rfid=bool(identifiers))
        if (not identifiers and 'tray_type' in tray and not tray.get('tray_type')
                and changes.get('color_hex') in (None, '00000000')):
            self.external_spool = None
            return {'material_type': None, 'color_hex': None}
        if identifiers:
            changes.update(identifiers)
            changes['is_rfid'] = 1
        previous = self.external_spool or {'material_type': None, 'color_hex': None}
        merged = {key: changes.get(key, previous.get(key)) for key in ('material_type', 'color_hex')}
        self.external_spool = merged if any(merged.values()) else None
        return changes


class BambuMQTTClient:
    """Modular MQTT client for Bambu Lab printers.

    Connects to Bambu Cloud MQTT, parses printer state, and fires callbacks
    when print data or AMS data arrives. Consumers register callbacks to
    react to data without managing the MQTT connection themselves.
    """

    STALE_AFTER_SECONDS = 180
    RESPONSE_TIMEOUT_SECONDS = 30
    MANUAL_COOLDOWN_SECONDS = 10
    PRINT_METADATA_GRACE_SECONDS = 5
    SILENCE_RETRY_SECONDS = 300
    MAX_SILENCE_RETRY_SECONDS = 1800
    NETWORK_RETRY_SECONDS = 2
    MAX_NETWORK_RETRY_SECONDS = 120

    def __init__(self, mqtt_server: str, mqtt_port: int, user_id: str,
                 access_token: str, printer_serial: str):
        self.state = PrinterState()
        self.mqtt_client: Optional[mqtt.Client] = None
        self.printer_serial = printer_serial
        self._mqtt_server = mqtt_server
        self._mqtt_port = mqtt_port
        self._user_id = user_id
        self._access_token = access_token
        self.calibration_profiles = CalibrationProfiles(self._request_calibration)

        # The network loop owns all MQTT operations. HTTP threads only read this
        # snapshot and signal a request, including while the broker is offline.
        self._sync_lock = threading.Lock()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._running = False
        self._connected_at = None
        self._received_report = False
        self._feed_confirmed = False
        self._last_report = None
        self._last_report_at = None
        self._last_ams_at = None
        self._pending_until = 0
        self._manual_after = 0
        self._probe_after = 0
        self._print_identity = None
        self._print_probe_at = None
        self._reconnect_at = None
        self._reconnect_after = 0
        self._silence_retry = self.SILENCE_RETRY_SECONDS

        # Callback lists
        self._on_print_update_cbs: List[Callable] = []
        self._on_ams_data_cbs: List[Callable] = []
        self._on_external_spool_cbs: List[Callable] = []
        self._on_report_cbs: List[Callable] = []
        self._on_gap_cbs: List[Callable] = []
        self._on_connect_cbs: List[Callable] = []
        self._on_disconnect_cbs: List[Callable] = []

    # -- Callback registration --

    def on_print_update(self, callback: Callable):
        """Register callback: called with (print_data_dict) when print fields change."""
        self._on_print_update_cbs.append(callback)

    def on_ams_data(self, callback: Callable):
        """Register callback: called with (ams_payload_dict) when AMS data arrives."""
        self._on_ams_data_cbs.append(callback)

    def on_external_spool(self, callback: Callable):
        """Receive external-holder field changes and the reported feed selection."""
        self._on_external_spool_cbs.append(callback)

    def on_report(self, callback: Callable):
        """Receive each print report after its inventory and printer state updates."""
        self._on_report_cbs.append(callback)

    def on_report_gap(self, callback: Callable):
        """Clear volatile observations before processing the first report after silence."""
        self._on_gap_cbs.append(callback)

    def on_connect(self, callback: Callable):
        """Register callback: called with no args when MQTT connects successfully."""
        self._on_connect_cbs.append(callback)

    def on_disconnect(self, callback: Callable):
        """Register callback: called with (reason_code) on MQTT disconnect."""
        self._on_disconnect_cbs.append(callback)

    # -- Printer status and synchronization --

    def _silent(self, now):
        last = self._last_report if self._received_report else self._connected_at
        return last is not None and now - last >= self.STALE_AFTER_SECONDS

    def sync_status(self):
        """Report transport and telemetry separately. Only elapsed times use monotonic time."""
        with self._sync_lock:
            now = time.monotonic()
            connected = self._connected_at is not None
            if not connected:
                state = 'reconnecting' if self._running else 'disconnected'
            elif self._silent(now):
                state = 'stale'
            else:
                state = 'connected' if self._received_report else 'waiting'
            return {
                'supported': True, 'state': state, 'mqtt_connected': connected,
                'last_report_at': self._last_report_at, 'last_ams_at': self._last_ams_at,
                'age_seconds': int(now - self._last_report) if self._last_report is not None else None,
                'stale_after_seconds': self.STALE_AFTER_SECONDS,
                'feed_confirmed': state == 'connected' and self._feed_confirmed,
                'pending': now < self._pending_until,
                'retry_after': max(0, math.ceil(self._manual_after - now)),
            }

    def request_sync(self):
        """Queue one full-state request, or wake an offline connection's retry timer."""
        with self._sync_lock:
            now = time.monotonic()
            if now < self._manual_after:
                return 'cooldown'
            self._manual_after = now + self.MANUAL_COOLDOWN_SECONDS
            self._pending_until = now + self.RESPONSE_TIMEOUT_SECONDS
            self._wake.set()
            return 'requested' if self._connected_at is not None else 'reconnecting'

    def _schedule_print_probe(self, report, previous_state, now):
        """Give sparse print metadata a chance to arrive, then request it once."""
        state = self.state.gcode_state
        if state in ('IDLE', 'FINISH', 'FAILED', 'CANCELED', 'CANCELLED'):
            self._print_identity = self._print_probe_at = None
            return
        if state not in ('PREPARE', 'RUNNING', 'PAUSE'):
            return
        fields = {}
        for key in ('subtask_id', 'gcode_start_time', 'subtask_name'):
            value = report.get(key)
            if type(value) in (str, int) and str(value).strip() not in ('', '0', '-1'):
                fields[key] = str(value).strip()
        # Reprints often have the same title. Only a new attempt can arm a
        # probe, never the reply to a probe or a pause/resume transition.
        if (self._print_identity is None
                or (state == 'PREPARE' and previous_state in ('RUNNING', 'PAUSE'))
                or any(key in fields and key in self._print_identity and fields[key] != self._print_identity[key]
                       for key in ('subtask_id', 'gcode_start_time'))):
            self._print_identity = {}
            self._print_probe_at = max(now + self.PRINT_METADATA_GRACE_SECONDS, self._pending_until)
        self._print_identity.update(fields)
        if 'subtask_id' in self._print_identity and 'subtask_name' in self._print_identity:
            self._print_probe_at = None

    def _observe_telemetry(self, report, updated, previous_state):
        # Exclude command replies (including calibration tables) and empty envelopes.
        # Idle machines may send only a fan, temperature or Wi-Fi delta.
        command = report.get('command')
        if command not in (None, 'push_status'):
            return
        ams = report.get('ams') or {}
        if not (updated or ams or 'vt_tray' in report or 'vir_slot' in report or 'wifi_signal' in report
                or 'subtask_id' in report or 'gcode_start_time' in report):
            metadata = {'command', 'sequence_id', 'msg', 'result', 'reason', 'error', 'error_code'}
            if command != 'push_status' or not report.keys() - metadata:
                return
        units = ams.get('ams')
        inventory = isinstance(units, list) and any(
            isinstance(unit, dict) and isinstance(unit.get('tray'), list) for unit in units)
        with self._sync_lock:
            now = time.monotonic()
            self._schedule_print_probe(report, previous_state, now)
            if self._silent(now):
                self._feed_confirmed = False
            if 'tray_now' in ams:
                self._feed_confirmed = ams['tray_now'] is not None
            self._last_report = now
            self._last_report_at = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
            self._received_report = True
            if inventory:
                self._last_ams_at = self._last_report_at
                self._pending_until = 0
            self._probe_after = now + self.STALE_AFTER_SECONDS
            self._reconnect_at = None
            self._reconnect_after = 0
            self._silence_retry = self.SILENCE_RETRY_SECONDS

    def _watchdog(self):
        """Return True when the network owner should end a silent MQTT session."""
        with self._sync_lock:
            now = time.monotonic()
            if self._connected_at is None or self._stopping.is_set():
                return False
            if self._reconnect_at is not None and now >= self._reconnect_at:
                # A switched-off printer must not cause a login loop. Preserve this
                # backoff across successful broker connections until telemetry resumes.
                self._reconnect_at = None
                self._reconnect_after = now + self._silence_retry
                self._silence_retry = min(self._silence_retry * 2, self.MAX_SILENCE_RETRY_SECONDS)
                return True
            if now >= self._probe_after:
                self._probe_after = now + self.STALE_AFTER_SECONDS
                if now >= self._reconnect_after:
                    self._reconnect_at = now + self.RESPONSE_TIMEOUT_SECONDS
            elif not self._wake.is_set() and (self._print_probe_at is None or now < self._print_probe_at):
                return False
            # A manual refresh or a stale-session probe also requests the same data.
            self._print_probe_at = None
            self._wake.clear()
        self.request_push_all()
        return False

    # -- MQTT handlers --

    def _handle_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code == 0 or str(reason_code) == "Success":
            self.state.reset()
            with self._sync_lock:
                self._connected_at = time.monotonic()
                self._received_report = self._feed_confirmed = False
                self._probe_after = self._connected_at + self.STALE_AFTER_SECONDS
                self._reconnect_at = None
                self._print_probe_at = None  # The startup pushall covers the open print.
                self._wake.clear()  # The startup pushall also serves an offline request.
            self.calibration_profiles.reset()
            logger.info("=" * 50)
            logger.info("Connected to Bambu MQTT successfully!")
            logger.info("=" * 50)

            topic = f"device/{self.printer_serial}/report"
            client.subscribe(topic)
            logger.info(f"Subscribed to: {topic}")

            self.request_push_all()

            for cb in self._on_connect_cbs:
                try:
                    cb()
                except Exception as e:
                    logger.error(f"on_connect callback error: {e}")
        else:
            logger.error(f"Bambu MQTT connection failed with code: {reason_code}")

    def _handle_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        with self._sync_lock:
            self._connected_at = None
            self._pending_until = 0
        self.calibration_profiles.reset()
        if reason_code != 0:
            logger.warning(f"Disconnected from Bambu MQTT (rc={reason_code}). Will reconnect...")
        for cb in self._on_disconnect_cbs:
            try:
                cb(reason_code)
            except Exception as e:
                logger.error(f"on_disconnect callback error: {e}")

    def _handle_subscribe(self, client, userdata, mid, reason_codes, properties):
        logger.info(f"Subscription confirmed (QoS: {reason_codes[0]})")
        logger.info("")
        logger.info("=" * 50)
        logger.info("WAITING FOR PRINTER UPDATES...")
        logger.info("=" * 50)
        logger.info("If printer is printing, you should see updates below.")
        logger.info("Press Ctrl+C to exit.")
        logger.info("=" * 50)
        logger.info("")

    def _handle_message(self, client, userdata, msg):
        try:
            topic = f"device/{self.printer_serial}/report"
            if getattr(msg, 'topic', topic) != topic or getattr(msg, 'retain', False):
                return
            raw = msg.payload.decode()
            if len(raw) < 10:
                return

            payload = json.loads(raw)

            if isinstance(payload, dict) and isinstance(payload.get("print"), dict):
                print_data = payload["print"]
                # The first packet after a stall can be a temperature delta. Do
                # not combine it with a job or feed from before the outage.
                if self._received_report and self._silent(time.monotonic()):
                    self.state.reset()
                    with self._sync_lock:
                        self._received_report = self._feed_confirmed = False
                    for cb in self._on_gap_cbs:
                        try:
                            cb()
                        except Exception:
                            logger.exception("Report gap callback error")
                try:
                    self.calibration_profiles.observe(print_data)
                except Exception:
                    logger.exception("Could not refresh calibration profiles")
                external_changes = self.state.update_external_spool(print_data)
                previous_state = self.state.gcode_state
                updated = self._parse_print_data(print_data)

                # Fire AMS callbacks
                if "ams" in print_data:
                    for cb in self._on_ams_data_cbs:
                        try:
                            cb(print_data["ams"])
                        except Exception as e:
                            logger.error(f"AMS callback error: {e}")

                tray_now = (print_data.get('ams') or {}).get('tray_now')
                if external_changes is not None or str(tray_now) == '254':
                    for cb in self._on_external_spool_cbs:
                        try:
                            cb(external_changes, tray_now)
                        except Exception:
                            logger.exception("External spool callback error")

                # Fire print update callbacks
                if updated:
                    self.print_status()
                    for cb in self._on_print_update_cbs:
                        try:
                            cb(print_data)
                        except Exception as e:
                            logger.error(f"Print update callback error: {e}")

                for cb in self._on_report_cbs:
                    try:
                        cb(print_data)
                    except Exception:
                        logger.exception("Print report callback error")

                self._observe_telemetry(print_data, updated, previous_state)

        except json.JSONDecodeError:
            logger.error("Failed to parse MQTT message")
        except Exception as e:
            logger.error(f"Error processing message: {e}")

    # -- State parsing --

    def _parse_print_data(self, print_data: dict) -> bool:
        """Parse print fields from MQTT message into self.state. Returns True if any field updated."""
        updated = False

        if "gcode_state" in print_data:
            self.state.gcode_state = print_data["gcode_state"]
            updated = True

        if "mc_percent" in print_data:
            self.state.progress = print_data["mc_percent"]
            updated = True

        if "mc_remaining_time" in print_data:
            self.state.remaining_time_minutes = print_data["mc_remaining_time"]
            updated = True

        if "nozzle_temper" in print_data:
            self.state.nozzle_temp = print_data["nozzle_temper"]
            updated = True

        if "nozzle_target_temper" in print_data:
            self.state.nozzle_target_temp = print_data["nozzle_target_temper"]
            updated = True

        if "bed_temper" in print_data:
            self.state.bed_temp = print_data["bed_temper"]
            updated = True

        if "bed_target_temper" in print_data:
            self.state.bed_target_temp = print_data["bed_target_temper"]
            updated = True

        # Chamber temp: newer firmware (P2S, H2, X1E) uses CTC path
        ctc_temp = print_data.get("device", {}).get("ctc", {}).get("info", {}).get("temp", None)
        if ctc_temp is not None:
            self.state.chamber_temp = ctc_temp & 0xFFFF
            updated = True
        elif "chamber_temper" in print_data:
            self.state.chamber_temp = round(print_data["chamber_temper"])
            updated = True

        if "stg_cur" in print_data:
            self.state.stg_cur = print_data["stg_cur"]
            updated = True

        if "subtask_name" in print_data:
            self.state.job_name = print_data["subtask_name"]
            updated = True

        if "layer_num" in print_data:
            self.state.layer_num = print_data["layer_num"]
            updated = True

        if "total_layer_num" in print_data:
            self.state.total_layers = print_data["total_layer_num"]
            updated = True

        # Also check nested "3D" object for layer info
        if "3D" in print_data:
            if "layer_num" in print_data["3D"]:
                self.state.layer_num = print_data["3D"]["layer_num"]
                updated = True
            if "total_layer_num" in print_data["3D"]:
                self.state.total_layers = print_data["3D"]["total_layer_num"]
                updated = True

        return updated

    # -- Utility --

    def print_status(self):
        """Print formatted status update to console."""
        timestamp = datetime.now().strftime("%H:%M:%S")

        remaining = self.state.remaining_time_minutes
        hours = remaining // 60
        mins = remaining % 60
        time_str = f"{hours}h {mins}m" if hours > 0 else f"{mins}m"

        stg_name = PREPARATION_STAGES.get(self.state.stg_cur)
        stage_str = f" [{stg_name}]" if stg_name else ""

        print(f"[{timestamp}] {self.state.job_name or 'Unknown'} | "
              f"{self.state.gcode_state}{stage_str} | "
              f"{self.state.progress}% | "
              f"Layer {self.state.layer_num}/{self.state.total_layers} | "
              f"ETA: {time_str} | "
              f"Nozzle: {self.state.nozzle_temp} C | "
              f"Bed: {self.state.bed_temp} C | "
              f"Chamber: {self.state.chamber_temp} C")

    def _request_calibration(self, payload):
        if self.mqtt_client:
            self.mqtt_client.publish(f"device/{self.printer_serial}/request", json.dumps(payload))

    def request_push_all(self):
        """Request full state dump from printer."""
        if not self.mqtt_client:
            return False
        topic = f"device/{self.printer_serial}/request"
        payload = json.dumps({
            "pushing": {
                "sequence_id": "0",
                "command": "pushall"
            }
        })
        try:
            result = self.mqtt_client.publish(topic, payload)
            sent = result.rc == mqtt.MQTT_ERR_SUCCESS
            if not sent:
                logger.warning("Full state request failed (rc=%s)", result.rc)
        except (OSError, ValueError, RuntimeError):
            logger.exception("Could not request full printer state")
            sent = False
        with self._sync_lock:
            self._pending_until = time.monotonic() + self.RESPONSE_TIMEOUT_SECONDS if sent else 0
        if sent:
            logger.info("Requested full state from printer")
        return sent

    # -- Connection --

    def run(self):
        """Connect to Bambu MQTT and run the event loop (blocks)."""
        client_id = f"bambu_mqtt_{int(time.time())}"
        self.mqtt_client = mqtt.Client(
            client_id=client_id,
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2
        )

        username = f"u_{self._user_id}"
        self.mqtt_client.username_pw_set(username, self._access_token)
        logger.info(f"Username: {username}")
        logger.info(f"Client ID: {client_id}")

        self.mqtt_client.tls_set(cert_reqs=ssl.CERT_REQUIRED)

        self.mqtt_client.on_connect = self._handle_connect
        self.mqtt_client.on_disconnect = self._handle_disconnect
        self.mqtt_client.on_message = self._handle_message
        self.mqtt_client.on_subscribe = self._handle_subscribe

        # Keep connection attempts, network I/O and deliberate reconnects on
        # this thread. Each loop() services MQTT keepalive and returns within
        # one second when idle, even if the broker keeps answering pings.
        client = self.mqtt_client
        delay = self.NETWORK_RETRY_SECONDS
        with self._sync_lock:
            self._running = True
        try:
            while not self._stopping.is_set():
                self._wake.clear()
                try:
                    logger.info("Connecting to %s:%s...", self._mqtt_server, self._mqtt_port)
                    rc = client.connect(self._mqtt_server, self._mqtt_port, keepalive=60)
                    started = time.monotonic()
                    while rc == mqtt.MQTT_ERR_SUCCESS and not self._stopping.is_set():
                        rc = client.loop(timeout=1.0)
                        if rc != mqtt.MQTT_ERR_SUCCESS:
                            break
                        if self._connected_at is None:
                            if time.monotonic() - started >= self.RESPONSE_TIMEOUT_SECONDS:
                                logger.warning("Broker did not acknowledge connection")
                                break
                        elif time.monotonic() - self._connected_at >= self.RESPONSE_TIMEOUT_SECONDS:
                            delay = self.NETWORK_RETRY_SECONDS
                        if self._watchdog():
                            logger.warning("Printer still silent after full state request. Reconnecting.")
                            break
                except OSError as exc:
                    logger.warning("MQTT connection failed: %s", exc)
                finally:
                    # Some socket failures return an error without a disconnect callback.
                    with self._sync_lock:
                        self._connected_at = None
                    client.disconnect()
                if not self._stopping.is_set():
                    self._wake.wait(delay)
                    delay = min(delay * 2, self.MAX_NETWORK_RETRY_SECONDS)
        finally:
            with self._sync_lock:
                self._running = False
                self._pending_until = 0

    def disconnect(self):
        """Stop the network owner, including any pending retry."""
        self._stopping.set()
        self._wake.set()

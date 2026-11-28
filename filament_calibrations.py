"""Read X1C flow-dynamics profiles through the existing printer report connection."""

import itertools
import math
import secrets
import threading
import time


def _number(value):
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _diameter(value):
    number = _number(value)
    return str(number) if number is not None and number > 0 else None


def _index(value):
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) < 10:
        return int(value)
    return None


def _preset(value):
    return value.strip() if isinstance(value, str) else ""


class CalibrationProfiles:
    """Only explicitly identified material, nozzle and calibration index combinations resolve."""

    RETRY_SECONDS = 60
    CACHE_SECONDS = 300
    REQUEST_GAP_SECONDS = 2

    def __init__(self, request_callback):
        self._request = request_callback
        self._lock = threading.Lock()
        self._sequence = itertools.count(secrets.randbelow(1_000_000_000) + 1000)
        self.reset()

    def reset(self):
        """Forget the previous connection's observed nozzle, slots and calibration table."""
        with self._lock:
            self._nozzle = None
            self._slots = {}
            self._tables = {}
            self._attempts = {}
            self._pending = {}
            self._last_request = -math.inf

    def lookup(self, preset_id, index):
        with self._lock:
            table = self._tables.get(_preset(preset_id))
            if table and time.monotonic() - table[0] < self.CACHE_SECONDS:
                return table[1].get(_index(index), (None, None))
        return None, None

    def _observe_slot(self, slot, tray, full):
        if tray is None or tray == {}:
            self._slots.pop(slot, None)
            return
        if not isinstance(tray, dict):
            return
        previous, index = self._slots.get(slot, ("", None))
        preset = _preset(tray.get("tray_info_idx")) if full or "tray_info_idx" in tray else previous
        if full or (previous and preset != previous) or "cali_idx" in tray:
            index = _index(tray.get("cali_idx"))
        self._slots[slot] = preset, index

    def _observe_slots(self, report):
        full = str(report.get("msg")) == "0"
        ams = report.get("ams")
        units = ams.get("ams") if isinstance(ams, dict) else None
        if isinstance(units, list):
            for unit in units:
                if not isinstance(unit, dict) or not isinstance(unit.get("tray"), list):
                    continue
                unit_id = _index(unit.get("id"))
                for tray in unit["tray"]:
                    tray_id = _index(tray.get("id")) if isinstance(tray, dict) else None
                    if unit_id is not None and tray_id is not None:
                        self._observe_slot((unit_id, tray_id), tray, full)
        if "vt_tray" in report or "vir_slot" in report:
            tray = report.get("vt_tray")
            slots = report.get("vir_slot")
            if isinstance(slots, list):
                main = next((s for s in slots if isinstance(s, dict) and str(s.get("id")) == "255"), None)
                if main is None and len(slots) == 1 and isinstance(slots[0], dict):
                    main = slots[0]
                if main is not None:
                    tray = {**(tray if isinstance(tray, dict) else {}), **main}
            self._observe_slot("external", tray, full)

    def observe(self, report):
        """Consume the inner print object. The callback receives a complete JSON-ready GET."""
        if not isinstance(report, dict):
            return
        command = report.get("command")
        with self._lock:
            now = time.monotonic()
            if command == "extrusion_cali_get":
                self._accept_table(report, now)
                return
            if command not in (None, "push_status"):
                return
            if "nozzle_diameter" in report:
                nozzle = _diameter(report["nozzle_diameter"])
                if self._nozzle is not None and self._nozzle != nozzle:
                    self._slots.clear()
                    self._tables.clear()
                    self._attempts.clear()
                    self._pending.clear()
                self._nozzle = nozzle
            self._observe_slots(report)
            if not self._nozzle or now - self._last_request < self.REQUEST_GAP_SECONDS:
                return
            by_last_attempt = sorted(self._slots.values(), key=lambda slot: self._attempts.get(slot[0], -math.inf))
            for preset, index in by_last_attempt:
                if not preset or index is None:
                    continue
                if now - self._attempts.get(preset, -math.inf) < self.RETRY_SECONDS:
                    continue
                table = self._tables.get(preset)
                if table and index in table[1] and now - table[0] < self.CACHE_SECONDS:
                    continue
                self._last_request = self._attempts[preset] = now
                sequence = str(next(self._sequence))
                self._pending[preset] = sequence
                # Bambu Studio v02.07.01.62 DeviceManager.cpp, command_get_pa_calibration_tab.
                payload = {"print": {"command": "extrusion_cali_get", "sequence_id": sequence,
                                     "filament_id": preset, "nozzle_diameter": self._nozzle}}
                break
            else:
                return
        self._request(payload)

    def _accept_table(self, report, now):
        sequence = str(report.get("sequence_id", ""))
        preset = next((key for key, value in self._pending.items() if value == sequence), None)
        if not sequence and _diameter(report.get("nozzle_diameter")) == self._nozzle:
            # Without an echoed sequence, require the reply itself to identify the pending scope.
            scope = _preset(report.get("filament_id"))
            if scope in self._pending:
                preset = scope
        if not preset:
            return
        del self._pending[preset]
        if str(report.get("result", "")).lower() not in ("", "success", "ok"):
            self._tables.pop(preset, None)
            return
        rows = report.get("filaments")
        if not isinstance(rows, list):
            return

        # DevCalib.cpp, ExtrusionCalibGetTableParse: rows can inherit the response nozzle.
        # A requested nozzle is not evidence of a row's nozzle when both fields are absent.
        profiles = {}
        for row in rows:
            if not isinstance(row, dict) or _preset(row.get("filament_id")) != preset:
                continue
            if "extruder_id" in row and _index(row["extruder_id"]) != 0:
                continue
            if _diameter(row.get("nozzle_diameter", report.get("nozzle_diameter"))) != self._nozzle:
                continue
            index = _index(row.get("cali_idx"))
            if index is None:
                continue
            name, k = _preset(row.get("name")), _number(row.get("k_value"))
            result = (name, k) if name and k is not None and 0 <= k <= 10 else (None, None)
            profiles[index] = result if profiles.get(index, result) == result else (None, None)
        self._tables[preset] = now, profiles

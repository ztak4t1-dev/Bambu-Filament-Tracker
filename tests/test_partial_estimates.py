"""Interrupted print estimates from MQTT observations and cloud plans."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from cloud_print_usage import interrupted_estimates, print_estimates
from filament_tracker import FilamentTracker


class PartialEstimateTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        for key in ("DB_PATH", "TEST_DB_PATH"):
            self.enterContext(patch("filament_tracker." + key, str(Path(directory) / key)))
        self.clocks = [self.enterContext(patch(module + ".datetime", wraps=datetime))
                       for module in ("filament_tracker", "spool_print_usage")]
        self.origin = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.at(0)
        self.tracker = FilamentTracker()
        self.tracker.update_ams_data({"ams": [{"id": "0", "tray": [
            {"id": "0", "tray_type": "PLA", "tray_color": "000000FF"},
            {"id": "1", "tray_type": "PLA", "tray_color": "FFFFFFFF"},
            {"id": "2", "tray_type": "PETG", "tray_uuid": "ABC123", "tray_weight": 1000, "remain": 60},
        ]}]})
        self.tracker.update_external_spool({"color_hex": "FF0000FF", "material_type": "PETG"}, 254)
        inventory = self.tracker._app.test_client().get("/api/spools/active").get_json()
        self.routes = {254 if s["source"] == "external" else s["last_tray_slot"]: "/api/spools/" + s["tray_uuid"]
                       for s in inventory}

    def at(self, minute):
        for clock in self.clocks:
            clock.now.return_value = self.origin + timedelta(minutes=minute)

    def observe(self, minute, slot=None, **report):
        self.at(minute)
        if slot is not None:
            report["ams"] = {"tray_now": str(slot)}
            self.tracker.update_ams_data(report["ams"])
        self.tracker._print_usage.observe(report, self.tracker._confirmed_feed())

    def start(self, slot=1, task=42, minute=2, **fields):
        self.observe(minute, slot, gcode_state="RUNNING", subtask_id=str(task), subtask_name="Plate", **fields)

    def plan(self, slot=1, task=42, start=1, grams=120, cancelled=True):
        mapping = 255 if slot == 254 else slot
        hit = {"id": task, "title": "Plate", "deviceId": "printer", "status": 3 if cancelled else 2,
               "startTime": (self.origin + timedelta(minutes=start)).isoformat(),
               "endTime": (self.origin + timedelta(minutes=start + 8)).isoformat(),
               "weight": grams, "useAms": slot != 254, "amsMapping": [mapping],
               "amsDetailMapping": [{"ams": mapping, "weight": grams}]}
        parser = interrupted_estimates if cancelled else print_estimates
        plan, = parser([hit], "printer")
        return plan

    def detail(self, slot=1):
        return self.tracker._app.test_client().get(self.routes[slot]).get_json()

    def test_sparse_progress_before_failed_ams_print_debits_once_across_restart(self):
        self.start(mc_percent=5)
        self.observe(5, mc_percent=25)
        self.observe(7, 255)  # Feed unloaded before the terminal report.
        self.observe(9, gcode_state="FAILED", mc_percent=0)
        self.observe(10, gcode_state="IDLE")
        self.assertTrue(self.tracker.has_pending_prints())
        completed = self.plan(cancelled=False)
        self.assertEqual(0, self.tracker.apply_print_estimates([completed]))
        plan = self.plan()
        self.assertEqual(1, self.tracker.apply_print_estimates([plan, plan]))
        self.tracker = FilamentTracker()
        self.assertEqual(0, self.tracker.apply_print_estimates([completed, plan]))
        self.assertFalse(self.tracker.has_pending_prints())
        detail = self.detail()
        self.assertEqual((970, 30), (detail["remaining_grams"], detail["estimated_used_grams"]))
        entry, = detail["print_usage"]
        self.assertEqual(("FAILED", 25, "partial", 30, 1),
                         tuple(entry[k] for k in ("terminal_state", "progress", "usage_kind",
                                                  "estimated_grams", "estimate_debited")))
        self.assertEqual("Plate", detail["history"][-1]["job_name"])

    def test_external_pause_can_be_cancelled_with_fractional_consumption(self):
        self.start(254, mc_percent=10)
        self.observe(5, gcode_state="PAUSE")
        self.observe(6, mc_percent="25")
        plan = self.plan(254, grams=40.42)
        self.assertEqual(0, self.tracker.apply_print_estimates([plan]))
        self.observe(9, gcode_state="CANCELLED")
        self.assertTrue(self.tracker.has_pending_external_prints())
        self.assertEqual(1, self.tracker.apply_print_estimates([plan]))
        self.assertEqual(0, self.tracker.apply_print_estimates([plan, self.plan(254, cancelled=False)]))
        self.assertFalse(self.tracker.has_pending_external_prints())
        detail = self.detail(254)
        self.assertEqual((990, 10.105), (detail["remaining_grams"], detail["estimated_used_grams"]))
        self.assertEqual("partial", detail["print_usage"][0]["usage_kind"])

    def test_resume_to_completion_uses_full_plan(self):
        self.start(mc_percent=20)
        self.observe(3, gcode_state="PAUSE", mc_percent=25)
        self.assertFalse(self.tracker.has_pending_prints())
        self.observe(5, 1, gcode_state="RUNNING")
        self.observe(9, gcode_state="FINISH", mc_percent=100)
        self.assertEqual(0, self.tracker.apply_print_estimates([self.plan()]))
        self.assertEqual(1, self.tracker.apply_print_estimates([self.plan(cancelled=False)]))
        self.assertEqual(880, self.detail()["remaining_grams"])
        self.assertEqual("complete", self.detail()["print_usage"][0]["usage_kind"])

    def test_missing_zero_or_invalid_progress_cannot_debit_or_borrow_prior_job_progress(self):
        self.start(mc_percent=25)
        self.observe(9, gcode_state="CANCELED")
        for i, sample in enumerate([None, 0, True, -1, 101, 2.5, "bad", 100], start=1):
            with self.subTest(sample=sample):
                self.start(task=42 + i, minute=10 * i + 2, mc_percent=sample)
                self.observe(10 * i + 9, gcode_state="CANCELED", mc_percent=0)
                plan = self.plan(task=42 + i, start=10 * i + 1)
                self.assertEqual(0, self.tracker.apply_print_estimates([plan]))
        self.assertEqual(1, self.tracker.apply_print_estimates([self.plan()]))
        self.assertEqual(970, self.detail()["remaining_grams"])

    def test_multiple_observed_feeds_reject_even_a_single_slot_cloud_plan(self):
        self.start(mc_percent=15)
        self.observe(6, 0, mc_percent=25)
        self.observe(9, gcode_state="CANCELED")
        self.assertFalse(self.tracker.has_pending_prints())
        self.assertEqual(0, self.tracker.apply_print_estimates([self.plan(), self.plan(0)]))
        for slot in (0, 1):
            self.assertEqual(1000, self.detail(slot)["remaining_grams"])
            self.assertIsNone(self.detail(slot)["print_usage"][0]["estimated_grams"])

    def test_same_title_needs_matching_task_time_feed_and_terminal_event(self):
        self.start(mc_percent=25)
        self.observe(9, gcode_state="CANCELED")
        self.start(task=43, minute=12, mc_percent=25)
        self.observe(19, gcode_state="IDLE")
        mismatches = [self.plan(task=99), self.plan(start=11), self.plan(0), self.plan(254),
                      self.plan(task=43, start=11)]
        self.assertEqual(0, self.tracker.apply_print_estimates(mismatches))
        self.assertEqual(1000, self.detail()["remaining_grams"])
        self.assertEqual(1, self.tracker.apply_print_estimates([self.plan()]))
        self.assertEqual(970, self.detail()["remaining_grams"])

    def test_rfid_level_and_reweighed_roll_are_preserved_on_delayed_delivery(self):
        self.start(2, mc_percent=25)
        self.observe(9, gcode_state="FAILED")
        self.assertEqual(0, self.tracker.apply_print_estimates([self.plan(2)]))
        self.assertEqual(600, self.detail(2)["remaining_grams"])
        self.start(task=43, minute=12, mc_percent=25)
        self.observe(19, gcode_state="FAILED")
        self.at(20)
        self.tracker._app.test_client().patch(self.routes[1], json={"remaining_grams": 725})
        self.assertEqual(1, self.tracker.apply_print_estimates([self.plan(task=43, start=11)]))
        detail = self.detail()
        self.assertEqual(725, detail["remaining_grams"])
        entry, = detail["print_usage"]
        self.assertEqual((30, 0), (entry["estimated_grams"], entry["estimate_debited"]))

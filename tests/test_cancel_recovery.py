"""Recovery of canceled prints from sparse device reports and delayed cloud history."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from cloud_print_usage import interrupted_estimates
from filament_tracker import FilamentTracker


class CancelRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for key in ("DB_PATH", "TEST_DB_PATH"):
            self.enterContext(patch("filament_tracker." + key, str(folder / key)))
        self.clocks = [self.enterContext(patch(module + ".datetime", wraps=datetime))
                       for module in ("filament_tracker", "spool_print_usage")]
        self.origin = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.at(0)
        self.tracker = FilamentTracker()
        self.tracker.update_ams_data({"ams": [{"id": "0", "tray": [
            {"id": "1", "tray_type": "ABS", "tray_color": "FFFFFFFF"}]}]})
        roll, = self.tracker._app.test_client().get("/api/spools/active").get_json()
        self.url = "/api/spools/" + roll["tray_uuid"]

    def at(self, seconds):
        for clock in self.clocks:
            clock.now.return_value = self.origin + timedelta(seconds=seconds)

    def detail(self):
        return self.tracker._app.test_client().get(self.url).get_json()

    def cancel(self, start, percent, task=None):
        self.at(start)
        metadata = {} if task is None else {"subtask_id": str(task), "subtask_name": "Plate"}
        report = {"gcode_state": "RUNNING", "ams": {"tray_now": "1"}, **metadata}
        self.tracker.update_ams_data(report["ams"])
        observe = self.tracker._print_usage.observe
        observe(report, self.tracker._confirmed_feed())
        self.at(start + 598)
        observe({"mc_percent": percent}, 1)
        self.at(start + 600)
        observe({"gcode_state": "FAILED", "mc_percent": 0}, 1)
        observe({"gcode_state": "IDLE"}, 1)

    def plan(self, task, start, grams, slot=1, start_delta=-20, end_delta=4):
        hit = {"deviceId": "printer", "id": task, "status": 3, "title": "Plate",
               "startTime": (self.origin + timedelta(seconds=start + start_delta)).isoformat(),
               "endTime": (self.origin + timedelta(seconds=start + 600 + end_delta)).isoformat(),
               "weight": grams, "useAms": True, "amsMapping": [slot],
               "amsDetailMapping": [{"ams": slot, "weight": grams}]}
        plan, = interrupted_estimates([hit], "printer")
        return plan

    def test_separate_reprints_use_their_own_plans_despite_skew_and_missing_metadata(self):
        self.cancel(120, 14, task=11)
        self.cancel(1320, 19)
        self.cancel(2520, 30)
        plans = [self.plan(13, 2520, 120), self.plan(11, 120, 100, start_delta=2),
                 self.plan(12, 1320, 80, end_delta=-3)]
        self.assertEqual(3, self.tracker.apply_print_estimates(plans))
        self.assertEqual(0, self.tracker.apply_print_estimates(reversed(plans)))
        self.assertFalse(self.tracker.has_pending_prints())
        detail = self.detail()
        self.assertEqual((65.2, 935), (detail["estimated_used_grams"], detail["remaining_grams"]))
        self.assertEqual([(30, 36), (19, 15.2), (14, 14)],
                         [(r["progress"], r["estimated_grams"]) for r in detail["print_usage"]])
        corrected = detail["print_usage"][1]
        response = self.tracker._app.test_client().post(
            self.url + "/print-usage/" + str(corrected["job_id"]),
            json={"timestamp": corrected["timestamp"], "expected_grams": 15.2, "grams": 12.5})
        self.assertEqual(200, response.status_code)
        self.tracker = FilamentTracker()
        self.assertEqual(0, self.tracker.apply_print_estimates(plans))
        refreshed = self.detail()
        self.assertEqual(62.5, refreshed["estimated_used_grams"])
        self.assertEqual(["partial", "manual", "partial"],
                         [r["usage_kind"] for r in refreshed["print_usage"]])

    def test_unnamed_print_alone_requests_sync_but_ambiguous_plans_cannot_debit(self):
        self.cancel(120, 20)
        self.assertTrue(self.tracker.has_pending_prints())
        first, second = self.plan(11, 120, 100), self.plan(12, 120, 80)
        for pair in ([first, second], [second, first]):
            self.assertEqual(0, self.tracker.apply_print_estimates(pair))
        self.assertEqual(1000, self.detail()["remaining_grams"])
        self.assertTrue(self.tracker.has_pending_prints())

    def test_unnamed_print_needs_matching_feed_and_end_time(self):
        self.cancel(120, 20)
        for plan in (self.plan(11, 120, 80, slot=2), self.plan(11, 120, 80, end_delta=3600)):
            self.assertEqual(0, self.tracker.apply_print_estimates([plan]))
        self.assertEqual(1000, self.detail()["remaining_grams"])

    def test_explicit_task_mismatch_cannot_use_a_time_only_match(self):
        self.cancel(120, 20, task=11)
        self.assertEqual(0, self.tracker.apply_print_estimates([self.plan(12, 120, 80)]))
        self.assertEqual(1000, self.detail()["remaining_grams"])

    def test_late_failure_and_cloud_delay_wake_sync_once(self):
        self.at(120)
        self.tracker.update_ams_data({"tray_now": "1"})
        self.tracker._observe_print({"gcode_state": "RUNNING", "ams": {"tray_now": "1"}, "mc_percent": 14})
        self.at(718)
        self.tracker._observe_print({"gcode_state": "IDLE"})
        self.assertFalse(self.tracker.usage_refresh.is_set())
        self.at(720)
        self.tracker._observe_print({"gcode_state": "FAILED", "mc_percent": 0})
        self.assertTrue(self.tracker.usage_refresh.is_set())
        self.tracker.usage_refresh.clear()
        self.tracker._observe_print({"gcode_state": "FAILED"})
        self.assertFalse(self.tracker.usage_refresh.is_set())
        self.assertEqual("cloud", self.detail()["print_usage"][0]["usage_pending"])
        self.assertEqual(1, self.tracker.apply_print_estimates([self.plan(11, 120, 100)]))
        self.assertEqual(986, self.detail()["remaining_grams"])

    def test_cancelled_gap_can_be_confirmed_after_stop_and_counted_once(self):
        self.at(120)
        self.tracker.update_ams_data({"tray_now": "1"})
        report = {"gcode_state": "RUNNING", "ams": {"tray_now": "1"}, "mc_percent": 19}
        self.tracker._observe_print(report)
        self.at(200)
        self.tracker._reset_connection()
        self.at(210)
        self.tracker.update_ams_data({"tray_now": "1", "ams": [{"id": "0", "tray": [
            {"id": "1", "tray_type": "ABS", "tray_color": "FFFFFFFF"}]}]})
        self.tracker._observe_print(report)
        self.at(720)
        self.tracker._observe_print({"gcode_state": "FAILED"})
        plan = self.plan(11, 120, 100, end_delta=0)
        self.assertEqual(0, self.tracker.apply_print_estimates([plan]))
        row, = self.detail()["print_usage"]
        self.assertEqual("gap", row["usage_pending"])
        self.assertTrue(row["can_confirm_roll"])
        self.at(800)
        self.tracker.usage_refresh.clear()
        response = self.tracker._app.test_client().post(
            self.url + "/print-usage/" + str(row["job_id"]) + "/confirm-roll",
            json={"timestamp": row["timestamp"]})
        self.assertEqual(200, response.status_code)
        self.assertTrue(self.tracker.usage_refresh.is_set())
        self.assertEqual(1, self.tracker.apply_print_estimates([plan]))
        self.assertEqual(0, self.tracker.apply_print_estimates([plan]))
        self.assertEqual(981, self.detail()["remaining_grams"])

"""Recovery of canceled prints from sparse device reports and delayed cloud history."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import cloud_print_usage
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

    def cancel(self, start, percent, task=None, name=None):
        self.at(start)
        metadata = {} if task is None else {"subtask_id": str(task), "subtask_name": "Plate"}
        if name is not None:
            metadata["subtask_name"] = name
        report = {"gcode_state": "RUNNING", "ams": {"tray_now": "1"}, **metadata}
        self.tracker.update_ams_data(report["ams"])
        observe = self.tracker._observe_print
        observe(report)
        self.at(start + 598)
        observe({"mc_percent": percent})
        self.at(start + 600)
        observe({"gcode_state": "FAILED", "mc_percent": 0})
        observe({"gcode_state": "IDLE"})

    def hit(self, task, start, grams, slot=1, start_delta=-20, end_delta=4):
        return {"deviceId": "printer", "id": task, "status": 3, "title": "Plate",
                "startTime": (self.origin + timedelta(seconds=start + start_delta)).isoformat(),
                "endTime": (self.origin + timedelta(seconds=start + 600 + end_delta)).isoformat(),
                "weight": grams, "useAms": True, "amsMapping": [slot],
                "amsDetailMapping": [{"ams": slot, "weight": grams}]}

    def plan(self, *args, **kwargs):
        plan, = cloud_print_usage.interrupted_estimates([self.hit(*args, **kwargs)], "printer")
        return plan

    def sync_history(self, *hits):
        plans = list(cloud_print_usage.history_plans(hits, "printer"))
        return self.tracker.apply_print_estimates(plans)

    def previous_attempt(self):
        self.cancel(120, 10, task=11)
        previous = self.hit(11, 120, 80, end_delta=0)
        self.assertEqual(1, self.sync_history(previous))
        self.assertEqual(992, self.detail()["remaining_grams"])
        return previous

    def test_named_local_retries_wait_for_cloud_then_count_independently(self):
        previous = self.previous_attempt()
        self.cancel(900, 25, name="Plate")
        self.at(1560)
        self.assertEqual(0, self.sync_history(previous))
        self.assertEqual(992, self.detail()["remaining_grams"])
        self.at(1650)
        self.assertEqual(1, self.sync_history(previous))
        self.cancel(1680, 30, name="Plate")
        self.at(2430)
        self.assertEqual(1, self.sync_history(previous))
        self.assertEqual(0, self.sync_history(previous))
        detail = self.detail()
        self.assertEqual(948, detail["remaining_grams"])
        self.assertEqual([("repeat", 24), ("repeat", 20), ("partial", 8)],
                         [(r["usage_kind"], r["estimated_grams"]) for r in detail["print_usage"]])
        row = detail["print_usage"][1]
        response = self.tracker._app.test_client().post(
            self.url + "/print-usage/" + str(row["job_id"]),
            json={"timestamp": row["timestamp"], "expected_grams": 20, "grams": 17})
        self.assertEqual(200, response.status_code)
        self.tracker = FilamentTracker()
        self.assertEqual(0, self.sync_history(previous))
        self.assertEqual(951, self.detail()["remaining_grams"])
        self.assertEqual("manual", self.detail()["print_usage"][1]["usage_kind"])

    def test_consecutive_unnamed_retries_share_plan_and_debit_once_per_attempt(self):
        previous = self.previous_attempt()
        self.cancel(900, 19)
        self.at(1560)
        self.assertEqual(0, self.sync_history(previous))
        self.cancel(1680, 30)
        self.at(2430)
        self.assertEqual(2, self.sync_history(previous))
        self.assertEqual(0, self.sync_history(previous))
        detail = self.detail()
        self.assertEqual(953, detail["remaining_grams"])
        self.assertEqual([("repeat", 24), ("repeat", 15.2), ("partial", 8)],
                         [(r["usage_kind"], r["estimated_grams"]) for r in detail["print_usage"]])
        for row in detail["print_usage"]:
            self.assertIsNone(row.get("repeat_plan"))
        for row in detail["print_usage"][:2]:
            self.assertTrue(row["inferred_from_roll"])
            self.assertIsNone(row["job_name"])
        self.tracker = FilamentTracker()
        self.assertEqual(0, self.sync_history(previous))
        self.assertFalse(self.tracker.has_pending_prints())
        self.assertEqual(47.2, self.detail()["estimated_used_grams"])
        row = self.detail()["print_usage"][0]
        self.assertTrue(row["inferred_from_roll"])
        response = self.tracker._app.test_client().post(
            self.url + "/print-usage/" + str(row["job_id"]),
            json={"timestamp": row["timestamp"], "expected_grams": 24, "grams": 17})
        self.assertEqual(200, response.status_code)
        self.assertEqual(0, self.sync_history(previous))
        self.assertEqual(960, self.detail()["remaining_grams"])
        self.assertEqual("manual", self.detail()["print_usage"][0]["usage_kind"])

    def test_unnamed_retries_days_apart_use_same_roll_once_per_attempt(self):
        previous = self.previous_attempt()
        for start, percent, grams in [(86400, 25, 20), (30 * 86400, 30, 24)]:
            self.cancel(start, percent)
            self.at(start + 719)
            self.assertEqual(0, self.sync_history(previous))
            self.at(start + 720)
            self.assertEqual(1, self.sync_history(previous))
            self.assertEqual(0, self.sync_history(previous))
            row = self.detail()["print_usage"][0]
            self.assertTrue(row["inferred_from_roll"])
            self.assertEqual((80, grams), (row["plan_grams"], row["estimated_grams"]))
        self.assertEqual(948, self.detail()["remaining_grams"])

    def test_retry_must_still_start_at_least_30_seconds_after_previous_end(self):
        previous = self.previous_attempt()
        self.cancel(749, 25)  # The cloud recorded the previous stop at 720.
        self.at(1500)
        self.assertEqual(0, self.sync_history(previous))
        self.assertEqual(992, self.detail()["remaining_grams"])

    def test_intervening_local_print_prevents_falling_back_to_an_older_plan(self):
        previous = self.previous_attempt()
        self.cancel(900, 25, name="Different model")
        self.cancel(2 * 86400, 30)
        self.at(2 * 86400 + 750)
        self.assertEqual(0, self.sync_history(previous))
        self.assertEqual(992, self.detail()["remaining_grams"])
        for row in self.detail()["print_usage"][:2]:
            self.assertIsNone(row.get("repeat_plan"))
            self.assertIsNone(row["estimated_grams"])

    def test_unnamed_retry_preserves_manual_usage_entered_before_cloud_poll(self):
        previous = self.previous_attempt()
        self.cancel(900, 25)
        row = self.detail()["print_usage"][0]
        response = self.tracker._app.test_client().post(
            self.url + "/print-usage/" + str(row["job_id"]),
            json={"timestamp": row["timestamp"], "expected_grams": None, "grams": 17})
        self.assertEqual(200, response.status_code)
        self.at(1650)
        self.assertEqual(0, self.sync_history(previous))
        self.assertEqual(975, self.detail()["remaining_grams"])
        self.assertEqual("manual", self.detail()["print_usage"][0]["usage_kind"])

    def test_completed_plate_can_supply_a_plan_for_an_unnamed_cancelled_retry(self):
        self.at(120)
        self.tracker.update_ams_data({"tray_now": "1"})
        self.tracker._observe_print({"gcode_state": "RUNNING", "subtask_id": "11", "subtask_name": "Plate",
                                     "ams": {"tray_now": "1"}})
        self.at(720)
        self.tracker._observe_print({"gcode_state": "FINISH", "mc_percent": 100})
        previous = {**self.hit(11, 120, 80, end_delta=0), "status": 2}
        self.assertEqual(1, self.sync_history(previous))
        self.cancel(900, 25)
        self.at(1650)
        self.assertEqual(1, self.sync_history(previous))
        self.assertEqual(0, self.sync_history(previous))
        detail = self.detail()
        self.assertEqual(900, detail["remaining_grams"])
        self.assertEqual([("repeat", 20), ("complete", 80)],
                         [(r["usage_kind"], r["estimated_grams"]) for r in detail["print_usage"]])

    def test_completed_multicolor_plan_is_not_a_source_for_unnamed_retry(self):
        self.cancel(900, 25)
        self.at(1650)
        for extra in (0, 10):
            with self.subTest(second_slot_grams=extra):
                previous = {**self.hit(11, 120, 80), "status": 2, "amsMapping": [1, 2],
                            "amsDetailMapping": [{"ams": 1, "weight": 80 - extra}, {"ams": 2, "weight": extra}]}
                self.assertEqual(0, self.sync_history(previous))
                self.assertEqual(1000, self.detail()["remaining_grams"])
                self.assertIsNone(self.detail()["print_usage"][0].get("repeat_plan"))

    def test_unknown_occupant_at_previous_plate_end_needs_confirmation_once(self):
        # This cloud print ended before the first observed mount of the roll.
        previous = self.hit(11, -700, 80, end_delta=0)
        self.cancel(900, 25)
        self.at(1650)
        self.assertEqual(0, self.sync_history(previous))
        detail = self.detail()
        self.assertEqual(1000, detail["remaining_grams"])
        row = detail["print_usage"][0]
        plan = row["repeat_plan"]
        self.assertEqual({"grams", "title", "started_at", "used_grams"}, set(plan))
        self.assertEqual((80, "Plate", 20), (plan["grams"], plan["title"], plan["used_grams"]))
        endpoint = self.url + "/print-usage/" + str(row["job_id"]) + "/confirm-plan"
        payload = {"timestamp": row["timestamp"], "plan_started_at": plan["started_at"],
                   "plan_grams": plan["grams"]}
        post = self.tracker._app.test_client().post
        self.assertEqual(409, post(endpoint, json={**payload, "plan_grams": 90}).status_code)
        self.assertEqual(200, post(endpoint, json=payload).status_code)
        self.assertEqual(409, post(endpoint, json=payload).status_code)
        self.assertEqual(0, self.sync_history(previous))
        self.assertEqual(980, self.detail()["remaining_grams"])
        self.assertEqual("repeat", self.detail()["print_usage"][0]["usage_kind"])
        self.assertFalse(self.detail()["print_usage"][0]["inferred_from_roll"])

    def test_newer_unusable_cloud_attempt_prevents_reusing_an_older_plan(self):
        previous = self.previous_attempt()
        self.cancel(900, 25, name="Plate")
        self.at(1650)
        newer = self.hit(12, 900, 120)
        for change in ({"status": 4}, {"weight": 0}, {"skipObjects": [1]}):
            with self.subTest(change=change):
                self.assertEqual(0, self.sync_history({**newer, **change}, previous))
                self.assertEqual(992, self.detail()["remaining_grams"])
                self.assertIsNone(self.detail()["print_usage"][0].get("repeat_plan"))

    def test_file_identifies_an_untitled_reprint_after_reconnect_between_attempts(self):
        previous = self.previous_attempt()
        self.at(745)
        self.tracker._reset_connection()
        self.at(800)
        self.tracker.update_ams_data({"tray_now": "1", "ams": [{"id": "0", "tray": [
            {"id": "1", "tray_type": "ABS", "tray_color": "FFFFFFFF"}]}]})
        self.at(900)
        self.tracker._observe_print({"gcode_state": "RUNNING", "gcode_file": "/cache/Plate.gcode.3mf",
                                     "ams": {"tray_now": "1"}})
        self.at(1500)
        self.tracker._observe_print({"gcode_state": "FAILED", "mc_percent": 25})
        self.at(1650)
        self.assertEqual(1, self.sync_history(previous))
        self.assertEqual(0, self.sync_history(previous))
        row = self.detail()["print_usage"][0]
        self.assertEqual(("repeat", "Plate", 20), (row["usage_kind"], row["job_name"], row["estimated_grams"]))

    def test_unnamed_retry_with_generic_filename_survives_reconnect_between_attempts(self):
        previous = self.previous_attempt()
        self.at(750)
        self.tracker._reset_connection()
        self.at(810)
        self.tracker.update_ams_data({"tray_now": "1", "ams": [{"id": "0", "tray": [
            {"id": "1", "tray_type": "ABS", "tray_color": "FFFFFFFF"}]}]})
        self.at(900)
        self.tracker._observe_print({"gcode_state": "RUNNING", "gcode_file": "/Metadata/plate_1.gcode",
                                     "ams": {"tray_now": "1"}})
        self.at(1500)
        self.tracker._observe_print({"gcode_state": "FAILED", "mc_percent": 25})
        self.at(1650)
        self.assertEqual(1, self.sync_history(previous))
        self.assertEqual(0, self.sync_history(previous))
        row = self.detail()["print_usage"][0]
        self.assertEqual(("repeat", 20), (row["usage_kind"], row["estimated_grams"]))
        self.assertIsNone(row.get("repeat_plan"))
        self.assertEqual(972, self.detail()["remaining_grams"])

    def test_conflicting_filename_cannot_auto_debit_the_previous_plate(self):
        previous = self.previous_attempt()
        self.at(900)
        self.tracker._observe_print({"gcode_state": "RUNNING", "gcode_file": "/cache/Other.gcode.3mf",
                                     "ams": {"tray_now": "1"}})
        self.at(1500)
        self.tracker._observe_print({"gcode_state": "FAILED", "mc_percent": 25})
        self.at(1650)
        self.assertEqual(0, self.sync_history(previous))
        self.assertEqual(992, self.detail()["remaining_grams"])
        self.assertIsNone(self.detail()["print_usage"][0]["estimated_grams"])

    def test_different_name_or_explicit_task_id_prevents_plan_reuse(self):
        previous = self.previous_attempt()
        self.cancel(900, 25, name="Other plate")
        self.at(1650)
        self.assertEqual(0, self.sync_history(previous))
        self.cancel(1680, 30, task=12)
        self.at(2430)
        self.assertEqual(0, self.sync_history(previous))
        detail = self.detail()
        self.assertEqual(992, detail["remaining_grams"])
        for row in detail["print_usage"][:2]:
            self.assertIsNone(row.get("repeat_plan"))

    def test_current_cloud_plan_takes_precedence_for_unnamed_retry(self):
        previous = self.previous_attempt()
        self.cancel(900, 25)
        self.at(1650)
        current = self.hit(12, 900, 120)
        self.assertEqual(1, self.sync_history(current, previous))
        self.assertEqual(0, self.sync_history(previous, current))
        detail = self.detail()
        self.assertEqual(962, detail["remaining_grams"])
        row = detail["print_usage"][0]
        self.assertEqual(("partial", 30), (row["usage_kind"], row["estimated_grams"]))

    def test_unnamed_retry_on_different_slot_cannot_use_previous_plan(self):
        previous = self.hit(11, 120, 80, slot=2, end_delta=0)
        self.cancel(900, 25)
        self.at(1650)
        self.assertEqual(0, self.sync_history(previous))
        self.assertEqual(1000, self.detail()["remaining_grams"])
        self.assertIsNone(self.detail()["print_usage"][0].get("repeat_plan"))

    def test_roll_replacement_between_attempts_blocks_plan_reuse(self):
        previous = self.previous_attempt()
        for second, material in [(86400, "PLA"), (2 * 86400, "ABS")]:
            self.at(second)
            self.tracker.update_ams_data({"ams": [{"id": "0", "tray": [
                {"id": "1", "tray_type": material, "tray_color": "FFFFFFFF"}]}]})
        self.cancel(3 * 86400, 25)
        self.at(3 * 86400 + 750)
        self.assertEqual(0, self.sync_history(previous))
        original = self.detail()
        self.assertFalse(original["is_active"])
        self.assertEqual(992, original["remaining_grams"])
        self.assertEqual(1, len(original["print_usage"]))
        api = self.tracker._app.test_client()
        active, = api.get("/api/spools/active").get_json()
        self.assertNotEqual(original["tray_uuid"], active["tray_uuid"])
        self.assertEqual(1000, active["remaining_grams"])
        retry, = api.get("/api/spools/" + active["tray_uuid"]).get_json()["print_usage"]
        self.assertEqual(25, retry["progress"])
        self.assertIsNone(retry.get("repeat_plan"))
        self.assertIsNone(retry["estimated_grams"])

    def test_late_cloud_record_withdraws_unconfirmed_suggestion(self):
        previous = self.hit(11, -700, 80, end_delta=0)
        self.cancel(900, 25)
        self.at(1650)
        self.assertEqual(0, self.sync_history(previous))
        row = self.detail()["print_usage"][0]
        preview = row["repeat_plan"]
        self.assertEqual(1, self.sync_history(previous, self.hit(12, 900, 120)))
        stale = self.tracker._app.test_client().post(
            self.url + "/print-usage/" + str(row["job_id"]) + "/confirm-plan",
            json={"timestamp": row["timestamp"], "plan_started_at": preview["started_at"],
                  "plan_grams": preview["grams"]})
        self.assertEqual(409, stale.status_code)
        detail = self.detail()
        self.assertEqual(970, detail["remaining_grams"])
        self.assertEqual("partial", detail["print_usage"][0]["usage_kind"])
        self.assertIsNone(detail["print_usage"][0].get("repeat_plan"))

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

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from filament_tracker import FilamentTracker


class AmsConsumptionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for key in ("DB_PATH", "TEST_DB_PATH"):
            self.enterContext(patch("filament_tracker." + key, str(Path(directory.name) / key)))
        self.clocks = [self.enterContext(patch(module + ".datetime", wraps=datetime))
                       for module in ("filament_tracker", "spool_print_usage")]
        self.origin = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.at(0)
        self.start_tracker()
        self.inventory(0, tray_type="PLA", tray_color="333333FF")
        self.inventory(5, tray_type="PLA", tray_color="333333FF")
        self.inventory(6, tray_type="PLA", tray_color="111111FF", tray_uuid="112233", tray_weight=1000, remain=60)
        self.ids = {s["last_ams_unit"] * 4 + s["last_tray_slot"]: s["tray_uuid"]
                    for s in self.api.get("/api/spools/active").get_json()}
        self.assertEqual(len(set(self.ids.values())), 3)

    def start_tracker(self):
        self.tracker = FilamentTracker()
        self.api = self.tracker._app.test_client()

    def at(self, minute):
        for clock in self.clocks:
            clock.now.return_value = self.origin + timedelta(minutes=minute)

    def inventory(self, slot, **fields):
        unit, tray = divmod(slot, 4)
        self.tracker.update_ams_data({"ams": [{"id": str(unit), "tray": [{"id": str(tray), **fields}]}]})

    def patch(self, slot, **fields):
        return self.api.patch("/api/spools/" + self.ids[slot], json=fields)

    def detail(self, slot):
        return self.api.get("/api/spools/" + self.ids[slot]).get_json()

    def running(self, slot, task):
        self.tracker.update_ams_data({"tray_now": str(slot)})
        self.tracker._print_usage.observe(
            {"gcode_state": "RUNNING", "ams": {"tray_now": str(slot)}, "subtask_id": task, "subtask_name": "Plate"},
            self.tracker._confirmed_feed())

    def finish(self, task, amounts, start, end):
        self.at(end)
        self.tracker._print_usage.observe({"gcode_state": "FINISH"}, -1)
        return {"task_id": task, "title": "Plate", "ams_grams": amounts,
                "started_at": (self.origin + timedelta(minutes=start)).isoformat(),
                "finished_at": (self.origin + timedelta(minutes=end)).isoformat()}

    def test_manual_color_keeps_slot_identity_and_usage(self):
        self.patch(0, remaining_grams=80)
        before = self.detail(0)
        self.patch(0, manual_color_hex='ff8800', manual_manufacturer='My filament')
        self.patch(6, manual_color_hex='000000')
        self.start_tracker()
        self.inventory(0, tray_type="PLA", tray_color="333333FF")
        self.inventory(6, tray_type="PLA", tray_color="EEEEEEFF", tray_uuid="112233", tray_weight=1000, remain=60)
        current = self.detail(0)
        self.assertEqual(1, current['is_active'])
        self.assertEqual('FF8800', current['color_hex'])
        self.assertEqual('My filament', current['manual_manufacturer'])
        self.assertEqual('333333FF', self.detail(5)['color_hex'])
        self.assertEqual('000000', self.detail(6)['color_hex'])
        self.assertEqual('EEEEEEFF', self.patch(6, manual_color_hex=None).get_json()['color_hex'])
        for key in ('history', 'baseline_at', 'remaining_grams'):
            self.assertEqual(before[key], current[key])
        alerts = self.api.get('/api/alerts').get_json()
        self.assertEqual('FF8800', next(a['color'] for a in alerts if a['tray_uuid'] == self.ids[0]))

    def test_same_color_multicolor_print_replay_and_reweigh(self):
        self.patch(0, remaining_grams=100, spool_weight=None)
        self.patch(5, remain_percent=80, spool_weight=500)
        self.at(2)
        for slot in (5, 0, 6, 5):
            self.running(slot, "1001")
        job = self.finish("1001", {0: .98, 5: 3.55, 6: 11}, 1, 10)
        self.assertTrue(self.tracker.has_pending_prints())
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(2, sum(pool.map(self.tracker.apply_print_estimates, [[job], [job]])))
        self.start_tracker()
        self.assertEqual(0, self.tracker.apply_print_estimates([job]))
        self.assertFalse(self.tracker.has_pending_prints())
        for slot, grams, used in [(0, 99, .98), (5, 396, 3.55), (6, 600, None)]:
            detail = self.detail(slot)
            self.assertEqual(grams, detail["remaining_grams"])
            self.assertEqual(used, detail["print_usage"][0]["estimated_grams"])
        self.assertIsNone(self.detail(0)["remain_percent"])
        self.assertIsNone(self.detail(0)["history"][-1]["remain_percent"])
        self.assertEqual(99, self.detail(0)["history"][-1]["remaining_grams"])
        self.patch(0, custom_name="Spool A", spool_weight=750)
        self.assertEqual(99, self.detail(0)["remaining_grams"])
        self.patch(0, remaining_grams=40)
        self.assertEqual(40, self.detail(0)["remaining_grams"])
        self.assertEqual(0, self.detail(0)["estimated_used_grams"])
        self.assertEqual(.98, self.detail(0)["print_usage"][0]["estimated_grams"])
        self.assertEqual(400, self.patch(6, remaining_grams=200).status_code)

    def test_usage_without_known_level_and_delayed_print_survive_new_baseline(self):
        # A legacy untagged roll or an explicitly cleared baseline remains unknown.
        self.patch(0, remain_percent=None, spool_weight=None)
        self.start_tracker()
        self.inventory(0, tray_type="PLA", tray_color="333333FF")
        self.at(2)
        self.running(0, "1001")
        first = self.finish("1001", {0: 4}, 1, 5)
        self.assertEqual(1, self.tracker.apply_print_estimates([first]))
        self.assertIsNone(self.detail(0)["remaining_grams"])
        self.at(7)
        self.running(0, "1002")
        second = self.finish("1002", {0: 5}, 6, 10)
        self.at(12)
        self.patch(0, remaining_grams=80)
        self.assertEqual(1, self.tracker.apply_print_estimates([second]))
        detail = self.detail(0)
        self.assertEqual(80, detail["remaining_grams"])
        self.assertEqual([5, 4], [entry["estimated_grams"] for entry in detail["print_usage"]])
        self.assertEqual([0, 0], [entry["estimate_debited"] for entry in detail["print_usage"]])

    def test_ambiguous_swap_single_slot_fallback_and_transaction_rollback(self):
        self.patch(0, remaining_grams=100)
        self.patch(5, remaining_grams=100)
        self.at(2)
        self.running(0, "1001")
        self.running(5, "1001")
        self.at(3)
        self.inventory(5)
        self.inventory(5, tray_type="PLA", tray_color="333333FF")
        replacement = next(s for s in self.api.get("/api/spools/active").get_json()
                           if (s["last_ams_unit"], s["last_tray_slot"]) == (1, 1))
        self.assertNotEqual(self.ids[5], replacement["tray_uuid"])
        replacement_url = "/api/spools/" + replacement["tray_uuid"]
        job = self.finish("1001", {0: .98, 5: 3.55}, 1, 10)
        self.assertEqual(0, self.tracker.apply_print_estimates([{**job, "ams_grams": {0: 7}, "single_slot_fallback": True}]))
        with patch.object(self.tracker, "_record_level", side_effect=RuntimeError("interrupt")):
            with self.assertRaises(RuntimeError):
                self.tracker.apply_print_estimates([job])
        self.assertEqual(100, self.detail(0)["remaining_grams"])
        self.assertEqual(1, self.tracker.apply_print_estimates([job]))
        self.assertEqual(99, self.detail(0)["remaining_grams"])
        self.assertEqual(100, self.detail(5)["remaining_grams"])
        self.assertIsNone(self.detail(5)["print_usage"][0]["estimated_grams"])
        self.assertEqual(1000, self.api.get(replacement_url).get_json()["remaining_grams"])
        self.at(13)
        self.running(5, "1002")
        good = self.finish("1002", {5: 4.3}, 12, 15)
        self.assertEqual(1, self.tracker.apply_print_estimates([{**good, "single_slot_fallback": True}]))
        fresh = self.api.get(replacement_url).get_json()
        self.assertEqual((996, 4.3), (fresh["remaining_grams"], fresh["estimated_used_grams"]))
        self.assertEqual(100, self.detail(5)["remaining_grams"])
        self.assertEqual(1, len(self.detail(5)["print_usage"]))

    def test_disconnect_and_unobserved_slot_cannot_debit(self):
        self.patch(0, remaining_grams=40)
        self.at(2)
        self.running(0, "1001")
        self.at(3)
        self.tracker._reset_connection()
        job = self.finish("1001", {0: 3}, 1, 3)
        self.assertEqual(0, self.tracker.apply_print_estimates([job]))
        self.assertEqual(40, self.detail(0)["remaining_grams"])
        self.inventory(0, tray_type="PLA", tray_color="333333FF")
        self.at(5)
        self.running(0, "1002")
        second = self.finish("1002", {5: 1}, 4, 7)
        self.assertEqual(0, self.tracker.apply_print_estimates([second]))

    def test_known_native_reading_supersedes_estimates_once_and_partial_manual_level_is_safe(self):
        self.patch(0, remain_percent=None, spool_weight=None)
        self.inventory(0, tray_type="PLA", tray_color="333333FF", remain=25, tray_weight=1000)
        self.patch(5, remain_percent=30, spool_weight=None)
        self.at(2)
        self.running(0, "1001")
        self.running(5, "1001")
        task = self.finish("1001", {0: 2.55, 5: 5}, 1, 5)
        self.assertEqual(2, self.tracker.apply_print_estimates([task]))
        self.assertEqual(247, self.detail(0)["remaining_grams"])
        self.assertIsNone(self.detail(5)["remaining_grams"])
        self.inventory(0, remain=25, tray_weight=1000)
        self.assertEqual(247, self.detail(0)["remaining_grams"])
        self.at(7)
        self.running(0, "1002")
        self.at(8)
        self.inventory(0, remain=24, tray_weight=1000)
        second = self.finish("1002", {0: 3}, 6, 9)
        self.assertEqual(1, self.tracker.apply_print_estimates([second]))
        self.assertEqual(240, self.detail(0)["remaining_grams"])
        self.assertEqual(0, self.detail(0)["print_usage"][0]["estimate_debited"])
        self.patch(5, spool_weight=1000)
        self.assertEqual(300, self.detail(5)["remaining_grams"])

    def test_new_untagged_rolls_start_full_once_and_debit_the_selected_slot(self):
        for slot in (0, 5):
            roll = self.detail(slot)
            self.assertEqual((1000, 100, 1000), (roll["spool_weight"], roll["remain_percent"], roll["remaining_grams"]))
            self.assertIsNone(roll["reported_spool_weight"])
            self.assertIsNone(roll["reported_remain_percent"])
            self.assertIsNone(roll["manual_remaining_grams"])  # No scale measurement was taken.
            self.assertEqual([1000], [entry["remaining_grams"] for entry in roll["history"]])
        tagged = self.detail(6)
        self.assertEqual((None, None, 600),
                         (tagged["manual_spool_weight"], tagged["manual_remain_percent"], tagged["remaining_grams"]))
        self.at(2)
        self.running(0, "1001")
        job = self.finish("1001", {0: 7.4}, 1, 5)
        self.assertEqual(1, self.tracker.apply_print_estimates([job]))
        baseline = self.detail(0)["baseline_at"]
        self.start_tracker()
        self.at(6)
        self.inventory(0, tray_type="PLA", tray_color="333333FF")
        self.assertTrue(self.detail(0)["is_active"])
        self.assertEqual((baseline, 993), (self.detail(0)["baseline_at"], self.detail(0)["remaining_grams"]))
        self.inventory(0)
        self.inventory(0, tray_type="PLA", tray_color="333333FF", tray_uuid="00000000", tag_uid="0000")
        fresh = next(s for s in self.api.get("/api/spools/active").get_json()
                     if (s["last_ams_unit"], s["last_tray_slot"]) == (0, 0))
        self.assertNotEqual(self.ids[0], fresh["tray_uuid"])
        self.assertEqual((1000, 0), (fresh["remaining_grams"], fresh["estimated_used_grams"]))
        self.assertFalse(self.detail(0)["is_active"])
        self.assertEqual((baseline, 993), (self.detail(0)["baseline_at"], self.detail(0)["remaining_grams"]))
        self.assertEqual(1000, self.detail(5)["remaining_grams"])
        self.patch(5, spool_weight=750)
        self.assertEqual(750, self.detail(5)["remaining_grams"])
        self.inventory(5, tray_type="PETG", tray_color="BB1100FF")
        replacement = next(roll for roll in self.api.get("/api/spools/active").get_json()
                           if (roll["last_ams_unit"], roll["last_tray_slot"]) == (1, 1))
        self.assertNotEqual(self.ids[5], replacement["tray_uuid"])
        self.assertEqual(1000, replacement["remaining_grams"])

    def test_partial_reports_and_late_rfid_do_not_seed_tagged_spools(self):
        self.inventory(3, tray_info_idx="GFA00")
        self.inventory(3, tray_uuid="00000000")
        self.assertEqual(3, len(self.api.get("/api/spools").get_json()))
        self.inventory(3, tray_type="PLA", tray_color="AA4400FF")
        self.inventory(3, tray_uuid="FEDCBA", tray_type="PLA", tray_color="AA4400FF")
        tagged = self.api.get("/api/spools/FEDCBA").get_json()
        self.assertEqual((1, None, None, None), (tagged["is_rfid"], tagged["manual_spool_weight"],
                                                tagged["manual_remain_percent"], tagged["remaining_grams"]))
        self.inventory(3, remain=25, tray_weight=750)
        self.assertEqual(187, self.api.get("/api/spools/FEDCBA").get_json()["remaining_grams"])

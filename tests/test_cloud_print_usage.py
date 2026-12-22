import unittest
from unittest.mock import Mock, patch

from cloud_print_usage import external_estimates, interrupted_estimates, print_estimates, start_sync


class CloudTaskTest(unittest.TestCase):
    def setUp(self):
        # Shape of a finished external-only X1C print, including dummy AMS/slot IDs.
        self.task = {"deviceId": "printer", "id": 101, "title": "Clip", "status": 2,
                     "useAms": False, "repetitions": 1, "skipObjects": None,
                     "startTime": "2026-10-21T19:01:00Z", "endTime": "2026-10-21T19:22:00Z",
                     "weight": 0.98, "amsMapping": [-1, -1, -1],
                     "amsDetailMapping": [{"ams": 255, "amsId": 0, "slotId": 0, "weight": 0.98}]}

    def test_completed_external_task(self):
        rows = list(external_estimates([self.task], "printer"))
        self.assertEqual(rows, [{"task_id": 101, "title": "Clip", "grams": 0.98,
                                 "started_at": self.task["startTime"], "finished_at": self.task["endTime"]}])

    def test_rejects_unverified_or_partial_external_usage(self):
        for fields in ({"deviceId": "other"}, {"status": 3}, {"useAms": True}, {"useAms": None},
                       {"repetitions": 2}, {"skipObjects": [8]}, {"amsMapping": [0]},
                       {"amsDetailMapping": [{"ams": 1}]}, {"weight": float("nan")}, {"weight": -2}):
            with self.subTest(fields=fields):
                self.assertEqual(list(external_estimates([{**self.task, **fields}], "printer")), [])

    def ams_rows(self, mappings, details, **fields):
        task = {**self.task, "useAms": True, "weight": 10, "amsMapping": mappings,
                "amsDetailMapping": details, **fields}
        return list(print_estimates([task], "printer"))

    def test_per_physical_tray_grams_including_multiple_rows_for_one_tray(self):
        # Cloud's flat 'ams' wins over placeholder amsId/slotId. Mapping
        # indexes are slicer filaments, not physical slots or details indices.
        rows = self.ams_rows([5, -1, 0, 5], [
            {"ams": "0", "weight": 0.75},
            {"ams": 5, "amsId": 0, "slotId": 0, "weight": 8},
            {"ams": 5, "weight": 1.25},
        ])
        self.assertEqual(rows, [{"task_id": 101, "title": "Clip", "ams_grams": {0: 0.75, 5: 9.25},
                                 "started_at": self.task["startTime"], "finished_at": self.task["endTime"]}])

    def test_x1c_multicolor_cloud_weights_stay_with_the_reported_tray(self):
        for total, slot_4, slot_1 in [(49.43, 1.21, 48.22), (13.68, 7.09, 6.59)]:
            with self.subTest(total=total):
                row, = self.ams_rows([3, 0], [{"ams": 3, "weight": slot_4}, {"ams": 0, "weight": slot_1}],
                                     weight=total)
                self.assertEqual(row["ams_grams"], {3: slot_4, 0: slot_1})

    def test_x1c_ams_enabled_with_two_explicit_external_mappings(self):
        row, = self.ams_rows([255], [{"ams": 255, "weight": 58.3}], weight=58.3)
        self.assertEqual(row["grams"], 58.3)
        self.assertNotIn("ams_grams", row)
        for mappings, details in [([255], []), ([255], [{"ams": 0}]), ([255, 0], [{"ams": 255}]),
                                  ([-1], [{"ams": 255}]), ([255], [{"ams": 255}, {"ams": 1}])]:
            with self.subTest(mappings=mappings, details=details):
                self.assertEqual(self.ams_rows(mappings, details), [])

    def test_tray_weight_never_allocates_unattributed_job_weight(self):
        rows = self.ams_rows(None, [{"ams": 3, "weight": 1}, {"ams": 5, "weight": 0}])
        self.assertEqual(rows[0]["ams_grams"], {3: 1})
        self.assertNotIn("single_slot_fallback", rows[0])

    def test_total_weight_fallback_requires_single_physical_tray(self):
        for mappings, details in [([-1, "3", 3], []), (None, [{"ams": 3}])]:
            with self.subTest(mappings=mappings, details=details):
                result, = self.ams_rows(mappings, details)
                self.assertEqual(result["ams_grams"], {3: 10})
                self.assertIs(result["single_slot_fallback"], True)

    def test_rejects_ambiguous_slot_and_incomplete_or_invalid_usage(self):
        for mappings, details in [
            ([-1, 1, 2], []), ([], []), ([0, 255], []),
            ([0], [{"ams": 255, "amsId": 0, "slotId": 0, "weight": 10}]),
            ([0], [{"ams": 1, "weight": 10}]),
            ([0, 1], [{"ams": 0, "weight": 1}, {"ams": 1}]),
            ([0], [{"ams": 0, "weight": 0}]), ([0], [{"ams": 0, "weight": 11}]),
            ([0], [{"ams": 0, "weight": 12}, {"ams": 0}]),
            ([True], []), ([0], [{"ams": False, "weight": 3}]),
            ([0], [{"amsId": 0, "slotId": 0, "weight": 10}]),
            ([16], []), ([0], [{"ams": 0, "weight": float("inf")}]),
            ([0], [{"ams": 0, "weight": -1}]), ({}, []), ([], {}),
        ]:
            with self.subTest(mappings=mappings, details=details):
                self.assertEqual(self.ams_rows(mappings, details), [])

    def test_ams_estimate_needs_finished_unmodified_job_on_this_printer(self):
        for fields in [{"deviceId": "another"}, {"status": 3}, {"skipObjects": [2]},
                       {"repetitions": 3}, {"useAms": None}, {"useAms": False}]:
            with self.subTest(fields=fields):
                self.assertEqual(self.ams_rows([2], [{"ams": 2, "weight": 10}], **fields), [])

    def test_interrupted_ams_carries_full_planned_grams_only(self):
        task = {**self.task, "status": "3", "useAms": True, "progress": 25, "weight": 120,
                "amsMapping": [-1, "1", 1], "amsDetailMapping": [{"ams": 1, "weight": 119.25},
                                                               {"ams": "1", "weight": 0.75}]}
        self.assertEqual([], list(print_estimates([task], "printer")))
        plan, = interrupted_estimates([task], "printer")
        self.assertEqual({"cancelled": True, "task_id": 101, "title": "Clip", "ams_grams": {1: 120},
                          "started_at": task["startTime"], "finished_at": task["endTime"]}, plan)
        fallback, = interrupted_estimates([{**task, "amsDetailMapping": []}], "printer")
        self.assertEqual({**plan, "single_slot_fallback": True}, fallback)

    def test_interrupted_external_requires_unambiguous_external_mapping(self):
        task = {**self.task, "status": 3}
        for fields in [{}, {"useAms": True, "amsMapping": [255]}]:
            with self.subTest(fields=fields):
                plan, = interrupted_estimates([{**task, **fields}], "printer")
                self.assertEqual(0.98, plan["grams"])
                self.assertIs(plan["cancelled"], True)
        for fields in [{"amsDetailMapping": []}, {"amsMapping": [0]}, {"useAms": True},
                       {"useAms": None}, {"amsDetailMapping": [{"ams": 255, "weight": 0.5}]}]:
            with self.subTest(fields=fields):
                self.assertEqual([], list(interrupted_estimates([{**task, **fields}], "printer")))

    def test_interrupted_plan_rejects_invalid_identity_and_ambiguous_weights(self):
        task = {**self.task, "status": 3, "useAms": True, "weight": 100, "amsMapping": [1],
                "amsDetailMapping": [{"ams": 1, "weight": 100}]}
        for fields in [
            {"deviceId": "other"}, {"status": 2}, {"status": 4}, {"skipObjects": [5]},
            {"repetitions": 2}, {"repetitions": True}, {"startTime": None}, {"endTime": ""},
            {"id": None}, {"id": False}, {"id": 0}, {"id": " 0 "}, {"id": -1}, {"id": ""},
            {"amsMapping": [1, 3]}, {"amsMapping": [1, 255]}, {"amsMapping": [False]},
            {"amsMapping": [], "amsDetailMapping": [{"ams": 1, "weight": 100}, {"ams": 2, "weight": 0}]},
            {"amsDetailMapping": [{"ams": 1, "weight": 95}, {"ams": 1}]},
            {"amsDetailMapping": [{"ams": 1, "weight": float("inf")}]},
            {"weight": float("nan")}, {"weight": True}, {"weight": -2}, {"weight": 0},
            {"weight": 110}, {"weight": 99}, {"weight": 10 ** 400}, {"weight": None, "amsDetailMapping": []},
        ]:
            with self.subTest(fields=fields):
                self.assertEqual([], list(interrupted_estimates([{**task, **fields}], "printer")))

    def test_sync_orders_both_plan_types_in_one_batch(self):
        hits = [self.task, {**self.task, "status": 3, "id": 100, "endTime": "2026-10-21T19:09:00Z"}]
        tracker = Mock()
        tracker.has_pending_prints.return_value = True
        tracker.apply_print_estimates.return_value = 2
        with patch("cloud_print_usage.read_tasks", return_value=hits), patch("cloud_print_usage.threading.Thread") as thread:
            stop = start_sync(tracker, "us.mqtt.bambulab.com", "printer", "unused")
            with patch.object(stop, "wait", side_effect=lambda _: stop.set()):
                thread.call_args.kwargs["target"]()
        tracker.apply_print_estimates.assert_called_once()
        plans, = tracker.apply_print_estimates.call_args.args
        self.assertEqual([(100, True), (101, False)], [(p["task_id"], p.get("cancelled", False)) for p in plans])

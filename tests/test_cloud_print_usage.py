import unittest

from cloud_print_usage import external_estimates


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

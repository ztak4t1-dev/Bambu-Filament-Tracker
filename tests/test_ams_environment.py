import unittest

from filament_tracker import FilamentTracker


class AmsEnvironmentTest(unittest.TestCase):
    def setUp(self):
        # Environment-only MQTT updates do not need a printer or database.
        self.tracker = FilamentTracker.__new__(FilamentTracker)
        self.tracker._ams_info = {}

    def report(self, uid, **fields):
        self.tracker.update_ams_data({"ams": [{"id": str(uid), **fields}]})
        return self.tracker._ams_info[uid]

    def test_model_word_and_legacy_original(self):
        self.assertEqual(1, self.report(0, temp="-48.9", humidity="5", humidity_raw="6")["model_id"])
        self.assertEqual(1, self.report(0, info="20000001")["model_id"])
        self.assertEqual(3, self.report(1, info="20000003")["model_id"])
        self.assertEqual(4, self.report(128, info="00000104")["model_id"])
        self.assertEqual(3, self.report(1, humidity_raw="0")["model_id"])
        self.assertEqual(3, self.report(1, info="invalid")["model_id"])
        self.assertEqual(0, self.tracker._ams_info[1]["humidity"])

    def test_reported_level_is_independent_of_percent(self):
        for level in range(1, 6):
            self.assertEqual(level, self.report(0, humidity=str(level), humidity_raw="99")["humidity_index"])
        level_only = self.report(0, humidity_raw="20")
        self.assertEqual(5, level_only["humidity_index"])
        self.assertIsNone(self.report(0, humidity="0")["humidity_index"])
        self.assertIsNone(self.report(0, humidity="6", temp="NaN")["temp"])
        self.assertIsNone(self.report(0, humidity_raw="unknown")["humidity"])

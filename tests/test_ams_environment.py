import unittest
from unittest.mock import patch

from filament_tracker import FilamentTracker


class AmsEnvironmentTest(unittest.TestCase):
    def setUp(self):
        # Environment-only MQTT updates do not need a printer or database.
        self.tracker = FilamentTracker.__new__(FilamentTracker)
        self.tracker._ams_info = {}
        self.tracker._humidity_samples = {}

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

    def test_same_ams_estimate_requires_matching_grade_temperature_and_recency(self):
        def environment(uid, **data):
            return self.tracker._ams_environment(uid, self.report(uid, **data))

        with patch("filament_tracker.time.monotonic", return_value=10) as clock:
            paired = environment(0, humidity="3", humidity_raw="21", temp="38.2")
            self.assertEqual(21, paired["humidity"])
            self.assertNotIn("humidity_estimate", paired)
            self.assertEqual(21, environment(0, tray_now="1")["humidity"])
            self.assertNotIn("humidity_estimate", environment(1, humidity="3", temp="38.2"))
            self.assertNotIn("humidity_estimate", environment(0, humidity="4"))
            self.assertNotIn("humidity_estimate", environment(0, humidity="3", temp="40"))
            matched = environment(0, humidity="3", temp="38.7")
            self.assertIsNone(matched["humidity"])
            self.assertEqual(21, matched["humidity_estimate"])
            self.assertNotIn("humidity_estimate", environment(0, info="20000003", humidity="3"))
            clock.return_value = 1811
            self.assertNotIn("humidity_estimate", environment(0, info="20000001", humidity="3"))
            self.assertEqual(0, environment(0, humidity_raw="0")["humidity"])

    def test_missing_temperature_or_unpaired_reading_cannot_seed_a_percentage(self):
        self.report(0, humidity="3", temp="-48.9", humidity_raw="20")
        self.report(0, humidity_raw="25", temp="36")
        current = self.report(0, humidity="3", temp="36")
        self.assertIsNone(current["humidity"])
        self.assertNotIn("humidity_estimate", self.tracker._ams_environment(0, current))

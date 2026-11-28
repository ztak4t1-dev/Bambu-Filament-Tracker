import unittest
from unittest.mock import patch

from filament_calibrations import CalibrationProfiles


class CalibrationProfilesTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch("filament_calibrations.time.monotonic", return_value=10.0).start()
        self.addCleanup(patch.stopall)
        self.sent = []
        self.profiles = CalibrationProfiles(self.sent.append)
        self.row = {"filament_id": "GFG50", "cali_idx": 3, "name": "PETG Test", "k_value": "0.021"}

    def select(self):
        self.profiles.observe({"command": "push_status", "nozzle_diameter": "0.4",
                               "vt_tray": {"id": "255", "tray_info_idx": "GFG50", "cali_idx": 3}})

    def respond(self, rows, **fields):
        response = {"command": "extrusion_cali_get", "sequence_id": self.sent[-1]["print"]["sequence_id"],
                    "nozzle_diameter": "0.40", "filaments": rows, **fields}
        self.profiles.observe(response)

    def test_queries_only_with_explicit_nozzle_preset_and_index(self):
        self.profiles.observe({"vt_tray": {"tray_info_idx": "GFG50", "cali_idx": -1}})
        self.profiles.observe({"nozzle_diameter": None})
        self.profiles.observe({"nozzle_diameter": 0.6})
        self.assertEqual(self.sent, [])
        self.assertEqual(self.profiles.lookup("GFG50", -1), (None, None))
        self.profiles.observe({"vir_slot": [{"id": "255", "cali_idx": "0"}]})
        payload = self.sent[0]["print"]
        self.assertEqual({k: v for k, v in payload.items() if k != "sequence_id"},
                         {"command": "extrusion_cali_get", "filament_id": "GFG50", "nozzle_diameter": "0.6"})
        self.assertEqual(self.profiles.lookup("GFG50", 0), (None, None))
        self.profiles.observe({"vt_tray": {"tray_info_idx": "Custom roll"}})
        self.clock.return_value += 70
        self.profiles.observe({})
        self.assertEqual(len(self.sent), 1)

    def test_ambiguous_or_invalid_rows_do_not_resolve(self):
        self.select()
        self.respond([self.row, dict(self.row, name="Conflict"),
                      dict(self.row, cali_idx=5, k_value="nan"), dict(self.row, cali_idx=8, extruder_id=1)])
        for index in (3, 5, 8):
            self.assertEqual(self.profiles.lookup("GFG50", index), (None, None))

    def test_strict_table_matching_and_no_side_effect_on_lookup(self):
        self.select()
        self.respond([dict(self.row, filament_id="GFG98"), dict(self.row, nozzle_diameter="0.6"),
                      dict(self.row, cali_idx=12, k_value=0), self.row])
        self.assertEqual(self.profiles.lookup("GFG50", 3), ("PETG Test", 0.021))
        self.assertEqual(self.profiles.lookup("GFG50", 12), ("PETG Test", 0))
        self.assertEqual(self.profiles.lookup("GFG98", 3), (None, None))
        self.assertEqual(self.profiles.lookup("GFG50", 2), (None, None))
        self.assertEqual(len(self.sent), 1)
        self.clock.return_value += self.profiles.CACHE_SECONDS
        self.assertEqual(self.profiles.lookup("GFG50", 3), (None, None))

    def test_missing_actual_diameter_failure_and_foreign_responses(self):
        self.select()
        self.respond([self.row], sequence_id="foreign")
        self.assertEqual(self.profiles.lookup("GFG50", 3), (None, None))
        self.respond([self.row], nozzle_diameter=None)
        self.assertEqual(self.profiles.lookup("GFG50", 3), (None, None))
        self.clock.return_value += self.profiles.CACHE_SECONDS
        self.select()
        self.respond([self.row], result="fail")
        self.assertEqual(self.profiles.lookup("GFG50", 3), (None, None))

    def test_throttle_ams_slots_and_reset(self):
        self.profiles.observe({"nozzle_diameter": 0.6, "ams": {"ams": [{"id": 0, "tray": [
            {"id": "0", "tray_info_idx": "GFA00", "cali_idx": 2},
            {"id": "1", "tray_info_idx": "GFG50", "cali_idx": 3}]}]}})
        for _ in range(20):
            self.profiles.observe({"command": "push_status"})
        self.assertEqual([p["print"]["filament_id"] for p in self.sent], ["GFA00"])
        self.clock.return_value += self.profiles.REQUEST_GAP_SECONDS
        self.profiles.observe({})
        self.assertEqual([p["print"]["filament_id"] for p in self.sent], ["GFA00", "GFG50"])
        self.respond([dict(self.row, nozzle_diameter="0.6")])
        self.assertEqual(self.profiles.lookup("GFG50", 3), ("PETG Test", 0.021))
        self.profiles.observe({"nozzle_diameter": 0.2})
        self.assertEqual(self.profiles.lookup("GFG50", 3), (None, None))
        self.profiles.reset()
        self.profiles.observe({"vt_tray": {"tray_info_idx": "GFG50", "cali_idx": 3}})
        self.assertEqual(len(self.sent), 2)

    def test_scoped_response_without_sequence_and_sparse_reports(self):
        self.profiles.observe({"vt_tray": {"cali_idx": 3}})
        self.profiles.observe({"vt_tray": {"tray_info_idx": "GFG50"}})
        self.profiles.observe({"nozzle_diameter": 0.4})
        self.profiles.observe({"command": "extrusion_cali_get", "filament_id": "GFG50",
                               "nozzle_diameter": "0.4", "filaments": [self.row]})
        self.assertEqual(self.profiles.lookup("GFG50", 3), ("PETG Test", 0.021))

    def test_new_index_can_refresh_same_material_before_previous_cache_expires(self):
        self.select()
        self.respond([self.row])
        self.profiles.observe({"vt_tray": {"cali_idx": 7}})
        self.assertEqual(len(self.sent), 1)
        self.clock.return_value += self.profiles.RETRY_SECONDS
        self.profiles.observe({})
        self.assertEqual(len(self.sent), 2)
        self.respond([dict(self.row, cali_idx=7, name="New calibration")])
        self.assertEqual(self.profiles.lookup("GFG50", 7), ("New calibration", 0.021))

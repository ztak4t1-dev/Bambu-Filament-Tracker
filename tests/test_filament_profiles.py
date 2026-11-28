import unittest

from filament_profiles import lookup_profile, studio_default_k


class FilamentProfileTests(unittest.TestCase):
    def test_lookup_uses_profile_id_for_similar_materials(self):
        self.assertEqual(lookup_profile("GFG50"), ("Bambu PETG-CF", "Bambu Lab"))
        self.assertEqual(lookup_profile("GFG98"), ("Generic PETG-CF", None))
        self.assertEqual(lookup_profile("GFL55"), ("Fiberon PETG-rCF", "Polymaker"))
        self.assertEqual(lookup_profile("GFSNL08"), ("SUNLU PETG", "SUNLU"))

    def test_unknown_ids_have_no_attributed_name_vendor_or_k(self):
        for profile_id in (None, "", [], "PETG-CF", "GFG50_custom", "GFG12345"):
            with self.subTest(profile_id=profile_id):
                self.assertEqual(lookup_profile(profile_id), (None, None))
                self.assertIsNone(studio_default_k(profile_id))

    def test_studio_reference_values(self):
        for profile_id, expected in {
            "GFA00": 0.02, "GFL04": 0.02, "GFG02": 0.02,
            "GFG50": 0.04, "GFL55": 0.04, "GFS02": 0.04, "GFU98": 0.04,
            "GFU00": 0.02, "GFU01": 0.25, "GFU02": 0.04, "GFU03": 0.35, "GFU04": 0.65,
        }.items():
            with self.subTest(profile_id=profile_id):
                self.assertEqual(studio_default_k(profile_id), expected)

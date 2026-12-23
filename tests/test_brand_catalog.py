"""Check real brand names, packaged logos and installation integrity without network access."""

import re
import unittest

from filament_brands import FILAMENT_BRANDS
from tools.install_brand_logos import STATIC, selected_files, verify


class BrandCatalogTests(unittest.TestCase):
    def test_every_logo_has_a_selectable_brand_and_known_source(self):
        source = (STATIC / 'brand-catalog.js').read_text(encoding='utf-8')
        entries = re.findall(r"name: '([^']+)', file: '([^']+)'", source)
        self.assertGreater(len(entries), 300)
        self.assertEqual(len(entries), len(dict(entries)))
        self.assertEqual(len(FILAMENT_BRANDS), len({name.casefold() for name in FILAMENT_BRANDS}))
        self.assertNotIn('Other', FILAMENT_BRANDS)
        self.assertIn('SK本舗', FILAMENT_BRANDS)
        self.assertIn('NOVTAU', FILAMENT_BRANDS)
        self.assertEqual('marks/web/tinmorry-web.png', dict(entries)['TINMORRY'])
        self.assertEqual('marks/web/buddy3d-web.png', dict(entries)['Buddy3D'])
        installed = set(selected_files())
        for name, image in entries:
            self.assertIn(name, FILAMENT_BRANDS)
            if image.startswith('marks/'):
                self.assertTrue(image.startswith('marks/web/'))
                self.assertIn(image[6:], installed)
            else:
                self.assertIn(name, ('FusRock', 'iProspect', 'LDO'))
                self.assertTrue((STATIC / 'brands' / image).is_file())

    def test_installed_artwork_matches_pinned_selection(self):
        folder = STATIC / 'brands' / 'marks'
        if not (folder / 'web').exists():
            self.skipTest('Optional artwork has not been installed in this checkout')
        verify({name: (folder / name).read_bytes() for name in selected_files()})

    def test_invalid_or_incomplete_artwork_is_rejected(self):
        with self.assertRaises(ValueError):
            verify({'web/sample.png': b'<html>Not a logo</html>'})
        with self.assertRaises(ValueError):
            verify({})

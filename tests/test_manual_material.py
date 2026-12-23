"""A material label belongs to an inventory roll, independently of its printer profile."""

import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from filament_tracker import FilamentTracker


class ManualMaterialTest(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for key in ('DB_PATH', 'TEST_DB_PATH'):
            self.enterContext(patch('filament_tracker.' + key, str(folder / key)))
        self.headers = {'X-API-Key': 'local-test'}
        self.restart()

    def restart(self):
        self.tracker = FilamentTracker(api_key='local-test')
        self.api = self.tracker._app.test_client()

    def ams(self, material='ABS', **fields):
        tray = {'id': '1', 'tray_color': 'FFFFFFFF', 'tray_type': material, **fields}
        self.tracker.update_ams_data({'ams': [{'id': '0', 'tray': [tray]}]})
        roll, = self.api.get('/api/spools/active').get_json()
        return '/api/spools/' + roll['tray_uuid']

    def test_patch_preserves_ams_identity_level_and_history_across_reconnect(self):
        route = self.ams()
        self.api.patch(route, json={'remaining_grams': 80, 'manual_manufacturer': 'TINMORRY',
                                    'manual_color_hex': 'FFFFEE'}, headers=self.headers)
        original = self.api.get(route).get_json()
        changed = self.api.patch(route, json={'manual_material_type': '  ABS-GF  '}, headers=self.headers)
        self.assertEqual('ABS-GF', changed.get_json()['material_type'])
        self.restart()
        self.assertEqual(route, self.ams())
        detail = self.api.get(route).get_json()
        roll, = self.api.get('/api/spools').get_json()
        for current in (detail, roll):
            self.assertEqual('ABS-GF', current['material_type'])
            self.assertEqual('ABS-GF', current['manual_material_type'])
            self.assertEqual('ABS', current['reported_material_type'])
        for field in ('baseline_at', 'remaining_grams', 'history', 'color_hex', 'manual_manufacturer'):
            self.assertEqual(original[field], detail[field])
        alert, = self.api.get('/api/alerts').get_json()
        self.assertEqual('ABS-GF', alert['material'])
        # The next real material change still creates a new identity, even
        # if the new report happens to match the previous display override.
        other = self.ams('ABS-GF')
        self.assertNotEqual(route, other)
        self.assertIsNone(self.api.get(other).get_json()['manual_material_type'])

    def test_reset_uses_the_latest_report_from_the_tagged_roll(self):
        route = self.ams(tray_uuid='123456')
        for reset in (None, '   '):
            self.api.patch(route, json={'manual_material_type': 'My blend'}, headers=self.headers)
            self.assertEqual(route, self.ams('ASA', tray_uuid='123456'))
            self.assertEqual('My blend', self.api.get(route).get_json()['material_type'])
            restored = self.api.patch(route, json={'manual_material_type': reset}, headers=self.headers).get_json()
            self.assertIsNone(restored['manual_material_type'])
            self.assertEqual('ASA', restored['reported_material_type'])
            self.assertEqual('ASA', restored['material_type'])

    def test_external_matching_and_replacement_use_original_material(self):
        tray = {'material_type': 'PETG', 'color_hex': '112233FF'}
        self.tracker.update_external_spool(tray, 254)
        roll, = self.api.get('/api/spools').get_json()
        route = '/api/spools/' + roll['tray_uuid']
        self.api.patch(route, json={'manual_material_type': 'PETG-CF'}, headers=self.headers)
        self.restart()
        self.tracker.update_external_spool(tray, 254)
        observed = self.api.get('/api/status').get_json()['external_spool']
        self.assertTrue(observed['inventory_matches'])
        self.assertEqual(roll['tray_uuid'], observed['tray_uuid'])
        self.assertEqual('PETG', observed['material_type'])
        self.assertEqual('PETG-CF', self.api.get(route).get_json()['material_type'])
        fresh = self.api.post('/api/external-spool/replace', json={}, headers=self.headers).get_json()
        self.assertIsNone(fresh['manual_material_type'])
        self.assertEqual('PETG', fresh['material_type'])
        restored = self.api.post('/api/external-spool/replace', json={'tray_uuid': roll['tray_uuid']},
                                 headers=self.headers).get_json()
        self.assertEqual('PETG-CF', restored['material_type'])

    def test_invalid_changes_are_atomic_and_need_authorization(self):
        route = self.ams()
        original = self.api.get(route).get_json()
        self.assertEqual(403, self.api.patch(route, json={'manual_material_type': 'PLA'}).status_code)
        for value in (0, False, [], {}, 'x' * 81, 'PET\x00G', 'PLA\nSilk'):
            with self.subTest(value=value):
                payload = {'manual_material_type': value, 'notes': 'must not be saved'}
                self.assertEqual(400, self.api.patch(route, json=payload, headers=self.headers).status_code)
        self.assertEqual(original, self.api.get(route).get_json())

    def test_upgrade_keeps_existing_inventory(self):
        route = self.ams()
        original = self.api.get(route).get_json()
        with closing(self.tracker._get_conn()) as conn, conn:
            conn.execute('ALTER TABLE spools DROP COLUMN manual_material_type')
        self.restart()
        self.assertEqual(original, self.api.get(route).get_json())

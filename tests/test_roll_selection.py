"""Explicit roll selection is the only path from stored to loaded inventory."""

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from filament_tracker import FilamentTracker


WHITE = {'tray_type': 'ABS', 'tray_color': 'FFFFFFFF'}
EXTERNAL = {'material_type': 'ABS', 'color_hex': 'FFFFFFFF'}
AMS_ROUTE = '/api/ams-spool/replace'
EXT_ROUTE = '/api/external-spool/replace'


class RollSelectionTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('DB_PATH', 'TEST_DB_PATH'):
            self.enterContext(patch('filament_tracker.' + name, str(directory / name)))
        self.headers = {'X-API-Key': 'test'}
        self.restart()

    def restart(self):
        self.tracker = FilamentTracker(api_key='test')
        self.api = self.tracker._app.test_client()

    def slot(self, tray=None, slot=1, **fields):
        self.tracker.update_ams_data({'ams': [{'id': 0, 'tray': [{'id': slot, **(tray or {})}]}], **fields})

    def active(self):
        roll, = self.api.get('/api/spools/active').get_json()
        return roll['tray_uuid']

    def inventory(self):
        return {r['tray_uuid'] for r in self.api.get('/api/spools').get_json()}

    def detail(self, uid):
        return self.api.get('/api/spools/' + uid).get_json()

    def edit(self, uid, **values):
        r = self.api.patch('/api/spools/' + uid, json=values, headers=self.headers)
        self.assertEqual(200, r.status_code, r.get_json())

    def change(self, current, target=None, external=False, slot=1):
        data = {'expected_tray_uuid': current}
        if target:
            data['tray_uuid'] = target
        if not external:
            data.update(ams_unit=0, tray_slot=slot)
        return self.api.post(EXT_ROUTE if external else AMS_ROUTE, json=data, headers=self.headers)

    def test_restore_only_on_request_and_keep_choice_through_resync_and_restart(self):
        self.slot(WHITE)
        old = self.active()
        self.edit(old, remaining_grams=746, manual_manufacturer='TINMORRY', notes='Dry', manual_color_hex='FFFFAA')
        before = self.detail(old)
        self.slot()
        self.restart()
        self.slot(WHITE)
        fresh = self.active()
        self.assertNotEqual(old, fresh)
        self.assertEqual(1000, self.detail(fresh)['remaining_grams'])
        self.assertEqual(200, self.change(fresh, old).status_code)
        self.restart()
        self.slot(WHITE)
        self.assertEqual(old, self.active())
        self.assertEqual({old}, self.inventory())
        for key in ('history', 'manual_manufacturer', 'remaining_grams', 'notes', 'manual_color_hex'):
            self.assertEqual(before[key], self.detail(old)[key])
        self.slot()
        self.slot(WHITE)
        self.assertNotIn(self.active(), (old, fresh))

    def test_stale_unauthorized_and_double_mount_requests_cannot_replace_a_roll(self):
        self.slot(WHITE)
        old = self.active()
        self.edit(old, remaining_grams=0)
        data = dict(ams_unit=0, tray_slot=1, expected_tray_uuid=old)
        self.assertEqual(403, self.api.post(AMS_ROUTE, json=data).status_code)
        for body in ({}, dict(data, tray_slot=True), dict(data, ams_unit=-1), dict(data, tray_uuid=None)):
            self.assertEqual(400, self.api.post(AMS_ROUTE, json=body, headers=self.headers).status_code)
        self.assertEqual(404, self.change(old, 'unknown').status_code)
        self.assertEqual(200, self.change(old).status_code)
        new = self.active()
        self.assertEqual(409, self.change(old).status_code)
        self.assertEqual(409, self.change(None, new, external=True).status_code)
        self.slot(WHITE, slot=3)
        self.assertEqual(409, self.change(new, slot=3).status_code)
        self.edit(new, notes='Keep this roll')
        self.assertEqual(0, self.change(new, old).get_json()['remaining_grams'])
        self.assertIn(new, self.inventory())
        self.assertEqual('Keep this roll', self.detail(new)['notes'])
        self.assertEqual(409, self.change(new, old).status_code)

    def test_partial_and_repeated_tag_reads_do_not_undo_explicit_choice(self):
        tagged = dict(WHITE, tray_uuid='ABCDEF1234567890', tag_uid='1122334455667788',
                      tray_weight=750, remain=25)
        self.slot(tagged)
        old = self.active()
        self.edit(old, custom_name='My spool')
        self.slot()
        self.slot(tray_exist_bits='2')
        self.assertEqual(200, self.change(self.active(), old).status_code)
        for tray in (tagged, dict(WHITE, tray_uuid='000000', tag_uid='0000'), tagged):
            self.slot(tray, tray_exist_bits='2')
            self.assertEqual(old, self.active())
        self.assertEqual(187, self.detail(old)['remaining_grams'])
        self.tracker.update_ams_data({'tray_exist_bits': '0'})
        self.slot(tagged)  # stale settings, no new physical insertion
        self.assertFalse(self.detail(old)['is_active'])
        self.slot(tagged, tray_exist_bits='2')
        new = self.active()
        self.assertNotEqual(new, old)
        self.assertEqual(200, self.change(new).status_code)
        current = self.active()
        self.slot(tagged)
        self.assertEqual(current, self.active())
        self.assertIsNone(self.detail(current)['custom_name'])

    def test_external_reactivation_keeps_manual_choice_and_avoids_a_phantom_roll(self):
        def report(tag):
            self.tracker.update_external_spool(dict(EXTERNAL, is_rfid=1, tag_uid=tag), 254)
        report('11111111')
        original = self.active()
        self.edit(original, custom_name='My roll')
        self.tracker.update_external_spool(dict(material_type=None, color_hex=None), 254)
        report('22222222')
        other = self.active()
        self.assertNotEqual(original, other)
        self.assertEqual(200, self.change(other, original, external=True).status_code)
        self.restart()
        report('22222222')
        self.assertEqual(original, self.active())
        self.assertEqual({original}, self.inventory())

    def test_ams_external_round_trip_preserves_fractional_usage_and_weighed_grams(self):
        self.slot(WHITE)
        roll = self.active()
        self.edit(roll, remaining_grams=746, custom_name='My ABS')
        self.slot()
        self.tracker.update_external_spool(EXTERNAL, 254)
        self.assertEqual(200, self.change(self.active(), roll, external=True).status_code)
        self.tracker.update_external_spool(EXTERNAL, 254)
        self.assertEqual(746, self.detail(roll)['remaining_grams'])
        self.edit(roll, remaining_grams=740, remain_percent=None, spool_weight=None)
        self.tracker.update_ams_data({'tray_now': 254})
        start = datetime.now(timezone.utc).isoformat()
        self.tracker._observe_print({'gcode_state': 'RUNNING', 'ams': {'tray_now': '254'}, 'subtask_id': '123'})
        self.tracker._observe_print({'gcode_state': 'FINISH'})
        task = dict(task_id='123', started_at=start, finished_at=datetime.now(timezone.utc).isoformat(), grams=2.265)
        self.assertTrue(self.tracker.has_pending_external_prints())
        self.assertEqual(1, self.tracker.apply_print_estimates([task]))
        self.tracker.update_external_spool(dict(material_type=None, color_hex=None), 255)
        self.slot(WHITE, slot=2)
        self.assertEqual(200, self.change(self.active(), roll, slot=2).status_code)
        self.slot(WHITE, slot=2)
        self.assertEqual(roll, self.active())
        restored = self.detail(roll)
        self.assertEqual(('ams', 2, 738, 2.265, 'My ABS'),
                         tuple(restored[k] for k in ('source', 'last_tray_slot', 'remaining_grams',
                                                     'estimated_used_grams', 'custom_name')))
        self.assertEqual(2.265, restored['print_usage'][0]['estimated_grams'])
        self.assertEqual(0, self.tracker.apply_print_estimates([task]))

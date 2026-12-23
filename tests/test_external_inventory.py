import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bambu_mqtt import BambuMQTTClient
from filament_brands import FILAMENT_BRANDS
from filament_tracker import FilamentTracker


class ExternalInventoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / 'inventory.db'
        for name, path in [('DB_PATH', self.db), ('TEST_DB_PATH', self.db.with_name('test.db'))]:
            config = patch('filament_tracker.' + name, str(path))
            config.start()
            self.addCleanup(config.stop)
        self.start_tracker()

    def start_tracker(self):
        self.mqtt = BambuMQTTClient('offline', 0, '', '', '')
        self.tracker = FilamentTracker(bridge=self.mqtt, api_key='test-key')
        self.mqtt.on_ams_data(self.tracker.update_ams_data)
        self.api = self.tracker._app.test_client()
        self.headers = {'X-API-Key': 'test-key'}

    def report(self, **fields):
        packet = SimpleNamespace(payload=json.dumps({'print': fields}).encode())
        self.mqtt._handle_message(None, None, packet)

    def inventory(self):
        return self.api.get('/api/spools').get_json()

    def holder(self):
        return self.api.get('/api/status').get_json()['external_spool']

    def replace(self, **data):
        return self.api.post('/api/external-spool/replace', json=data, headers=self.headers)

    def test_sparse_reports_restart_and_ams_refresh(self):
        self.report(ams={'tray_now': '254'})
        first = self.holder()['tray_uuid']
        self.report(vt_tray={'tray_type': 'PETG', 'tray_color': 'FFFFFFFF'})
        self.report(ams={'tray_now': '0', 'ams': [{'id': '0', 'tray': [{'id': '0'}]}]})
        self.assertEqual(first, self.holder()['tray_uuid'])
        self.assertEqual(1, self.inventory()[0]['is_active'])
        self.start_tracker()
        self.report(vir_slot=[{'id': '255', 'tray_type': 'PLA'}])
        second = self.holder()
        self.assertNotEqual(first, second['tray_uuid'])
        self.assertIsNone(second['color_hex'])
        self.report(vir_slot=[{'id': '255', 'tray_color': '000000'}])
        self.assertEqual(dict(second, color_hex='000000FF'), self.holder())
        self.assertEqual(2, len(self.inventory()))
        self.report(vt_tray=None, ams={'tray_now': '255'})
        self.assertIsNone(self.holder())
        self.assertFalse(any(s['is_active'] for s in self.inventory()))

    def test_replace_reinstall_and_manual_history(self):
        self.report(vt_tray={'tray_type': 'PETG', 'tray_color': 'FFFFFFFF'})
        first = self.holder()['tray_uuid']
        route = '/api/spools/' + first
        self.assertEqual(403, self.api.post('/api/external-spool/replace', json={}).status_code)
        self.assertEqual(400, self.api.patch(route, json={'remain_percent': 101}, headers=self.headers).status_code)
        self.api.patch(route, json={'custom_name': 'Test roll', 'notes': 'dry', 'remain_percent': 60}, headers=self.headers)
        other = self.replace(expected_tray_uuid=first).get_json()['tray_uuid']
        self.assertEqual(409, self.replace(expected_tray_uuid=first).status_code)
        self.start_tracker()
        self.report(vt_tray={'tray_type': 'PLA'})
        self.report(vt_tray={'tray_color': '00FF00FF'})
        self.assertEqual(other, self.holder()['tray_uuid'])
        self.assertEqual(2, len(self.inventory()))
        self.assertEqual(200, self.replace(tray_uuid=first, expected_tray_uuid=other).status_code)
        self.report(vt_tray={'tray_type': 'PLA', 'tray_color': '00FF00FF'})
        live = self.holder()
        self.assertEqual(('PLA', '00FF00FF', None, first, False),
                         tuple(live[k] for k in ('material_type', 'color_hex', 'tray_uuid', 'inventory_tray_uuid', 'inventory_matches')))
        self.report(vt_tray={'tray_type': 'PETG', 'tray_color': 'FFFFFFFF'})
        self.assertTrue(self.holder()['inventory_matches'])
        detail = self.api.get(route).get_json()
        self.assertEqual(['mounted', 'unmounted', 'mounted'], [entry['event_type'] for entry in detail['events']])
        self.assertEqual(('Test roll', 'dry', 60), (detail['custom_name'], detail['notes'], detail['remain_percent']))
        self.assertEqual(600, detail['remaining_grams'])
        self.assertEqual([(100, 1000), (60, 600)],
                         [(h['remain_percent'], h['remaining_grams']) for h in detail['history']])
        self.assertEqual(2, len(self.inventory()))

    def test_new_external_roll_starts_full_and_stored_unknown_or_empty_roll_is_preserved(self):
        self.report(vt_tray={'tray_type': 'PLA', 'tag_uid': '0000000000000000', 'remain': 0, 'tray_weight': 0})
        initial = self.inventory()[0]
        self.assertEqual((1000, 100, 1000), (initial['spool_weight'], initial['remain_percent'], initial['remaining_grams']))
        first = initial['tray_uuid']
        self.api.patch('/api/spools/' + first, json={'remain_percent': 0}, headers=self.headers)
        second = self.replace(expected_tray_uuid=first).get_json()
        self.assertEqual(1000, second['remaining_grams'])
        self.assertNotEqual(first, second['tray_uuid'])
        # An existing roll with no weight should also survive a restart and remount.
        self.api.patch('/api/spools/' + second['tray_uuid'], json={'remain_percent': None, 'spool_weight': None}, headers=self.headers)
        self.start_tracker()
        self.assertEqual(0, self.replace(tray_uuid=first).get_json()['remaining_grams'])
        self.assertIsNone(self.replace(tray_uuid=second['tray_uuid']).get_json()['remaining_grams'])
        self.report(vt_tray={'tray_type': 'PLA'})
        self.assertIsNone(self.api.get('/api/spools/' + second['tray_uuid']).get_json()['remaining_grams'])

    def test_tagged_external_reports_supersede_only_the_automatic_default(self):
        tagged = {'tray_type': 'PETG', 'tag_uid': '0011223344556677', 'tray_weight': '750', 'remain': '20'}
        self.report(vt_tray=tagged)
        def active():
            return self.api.get('/api/spools/active').get_json()[0]
        original = active()
        self.assertEqual((1, 150, None), (original['is_rfid'], original['remaining_grams'], original['manual_remain_percent']))
        self.replace(expected_tray_uuid=original['tray_uuid'])
        self.assertEqual(1000, active()['remaining_grams'])
        self.report(vir_slot=[dict(tagged, id='255')])
        self.assertEqual((1, 150), (active()['is_rfid'], active()['remaining_grams']))
        another = self.replace().get_json()
        self.api.patch('/api/spools/' + another['tray_uuid'], json={'remain_percent': 100, 'spool_weight': 1000}, headers=self.headers)
        self.report(vt_tray=tagged)
        self.assertEqual((1, 1000), (active()['is_rfid'], active()['remaining_grams']))

    def test_previous_external_tag_does_not_follow_a_remounted_roll(self):
        untagged = {'tray_type': 'PLA', 'tray_color': '112233FF', 'tray_info_idx': 'GFA00'}
        self.report(vt_tray=untagged)
        original = self.holder()['tray_uuid']
        self.report(vt_tray={'tray_type': 'PETG', 'tray_color': 'FFFFFFFF', 'tray_info_idx': 'GFG50',
                             'tag_uid': '0011223344556677', 'tray_weight': '750', 'remain': '20'})
        self.replace(tray_uuid=original)
        self.report(vt_tray=untagged)
        roll = self.api.get('/api/spools/' + original).get_json()
        self.assertEqual((0, 1000, None), (roll['is_rfid'], roll['remaining_grams'], roll['reported_spool_weight']))

    def test_upgrade_old_database(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("""
                DROP INDEX mounted_external;
                ALTER TABLE spools DROP COLUMN external_pending;
                ALTER TABLE spools DROP COLUMN source;
                ALTER TABLE spools DROP COLUMN manual_manufacturer;
                ALTER TABLE spools DROP COLUMN manual_color_hex;
                DROP TABLE filament_brands;
                DROP TABLE spool_mount_events;
                INSERT INTO spools (tray_uuid, material_type, color_hex, spool_weight,
                                    first_seen, last_seen, custom_name, remain_percent)
                     VALUES ('original', 'ASA', '010101FF', 1000, 'a', 'b', 'Keep me', 10);
                INSERT INTO usage_history (tray_uuid, timestamp, remain_percent, remaining_grams)
                     VALUES ('original', 'b', 10, 100);
            """)
        self.start_tracker()
        self.start_tracker()
        before = self.api.get('/api/spools/original').get_json()
        self.assertEqual(('ams', 'Keep me', 100), (before['source'], before['custom_name'], before['remaining_grams']))
        self.assertIsNone(before['manual_manufacturer'])
        self.assertIsNone(before['manual_color_hex'])
        self.assertEqual('010101FF', before['color_hex'])
        with closing(sqlite3.connect(self.db)) as conn:
            brands = [row[0] for row in conn.execute("SELECT name FROM filament_brands")]
        self.assertCountEqual(FILAMENT_BRANDS, brands)
        self.assertIn('SK本舗', self.api.get('/').get_data(as_text=True))
        self.assertEqual(100, before['history'][0]['remaining_grams'])
        self.report(vt_tray={'tray_type': 'ASA', 'tray_color': '010101FF'})
        self.assertEqual(2, len(self.inventory()))

    def test_manual_manufacturer_stays_with_the_inventory_roll(self):
        self.report(vt_tray={'tray_type': 'PLA', 'tray_color': 'FFFFFFFF', 'tray_info_idx': 'GFL99'})
        roll = self.holder()['tray_uuid']
        route = '/api/spools/' + roll
        def edit(payload):
            return self.api.patch(route, json=payload, headers=self.headers)

        lookup = 'manual_manufacturer'
        self.assertEqual(403, self.api.patch(route, json={lookup: 'ELEGOO'}).status_code)
        self.assertEqual('ELEGOO', edit({lookup: '  ELEGOO '}).get_json()[lookup])
        for invalid in (17, [], 'x' * 81, 'A\x00B'):
            with self.subTest(invalid=invalid):
                self.assertEqual(400, edit({lookup: invalid, 'notes': 'ignored'}).status_code)
        self.assertIsNone(self.api.get(route).get_json()['notes'])
        edit({'custom_name': 'My spool'})
        self.report(vt_tray={'remain': '64'})
        self.start_tracker()
        self.assertEqual('ELEGOO', self.inventory()[0][lookup])
        self.assertEqual('ELEGOO', self.api.get('/api/spools/active').get_json()[0][lookup])
        self.assertIsNone(self.api.get(route).get_json()['filament_profile_vendor'])
        other = self.replace(expected_tray_uuid=roll).get_json()
        self.assertIsNone(other[lookup])
        self.assertEqual('ELEGOO', self.replace(tray_uuid=roll, expected_tray_uuid=other['tray_uuid']).get_json()[lookup])
        for blank in ('  ', None):
            edit({lookup: 'eSUN'})
            self.assertIsNone(edit({lookup: blank}).get_json()[lookup])

    def test_manual_color_survives_sync_and_follows_the_external_roll(self):
        tray = {'tray_type': 'PETG', 'tray_color': '112233FF'}
        self.report(vt_tray=tray)
        roll = self.holder()['tray_uuid']
        route = '/api/spools/' + roll
        original = self.api.get(route).get_json()
        self.assertEqual(403, self.api.patch(route, json={'manual_color_hex': '000000'}).status_code)
        for color in ('#FFF', 'GG0000', 'abc12345', '#', 0, [], True):
            response = self.api.patch(route, json={'manual_color_hex': color, 'notes': 'ignored'}, headers=self.headers)
            self.assertEqual(400, response.status_code)
        self.assertEqual(original, self.api.get(route).get_json())
        self.api.patch(route, json={'manual_color_hex': '#11aa22', 'manual_manufacturer': 'Other'}, headers=self.headers)
        self.start_tracker()
        self.report(vt_tray=tray)
        self.assertTrue(self.holder()['inventory_matches'])
        self.assertEqual('112233FF', self.holder()['color_hex'])
        edited = self.api.get(route).get_json()
        self.assertEqual('11AA22', edited['color_hex'])
        self.assertEqual('112233FF', edited['reported_color_hex'])
        self.assertEqual('Other', edited['manual_manufacturer'])
        self.assertEqual(original['history'], edited['history'])
        fresh = self.replace(expected_tray_uuid=roll).get_json()
        self.assertIsNone(fresh['manual_color_hex'])
        self.assertEqual('112233FF', fresh['color_hex'])
        self.assertEqual('11AA22', self.replace(tray_uuid=roll).get_json()['color_hex'])
        restored = self.api.patch(route, json={'manual_color_hex': None}, headers=self.headers).get_json()
        self.assertEqual('112233FF', restored['color_hex'])

    def test_external_weight_offset_and_usage_samples(self):
        self.report(gcode_state='RUNNING', subtask_name='tray fixture', ams={'tray_now': '254'},
                    vt_tray={'tray_type': 'ABS', 'remain': 0, 'tray_weight': '0',
                             'tray_diameter': '1.75', 'nozzle_temp_min': '240', 'bed_temp': '0'})
        route = '/api/spools/' + self.holder()['tray_uuid']
        get = lambda: self.api.get(route).get_json()
        edit = lambda data: self.api.patch(route, headers=self.headers, json=data)
        self.assertEqual((100, 1000, 1.75, 240, None),
                         tuple(get()[k] for k in ('remain_percent', 'remaining_grams', 'diameter', 'nozzle_temp_min', 'bed_temp')))
        self.report(vt_tray={'remain': 0})
        self.assertEqual([1000], [h['remaining_grams'] for h in get()['history']])
        edit({'remain_percent': 64})
        edit({'spool_weight': 500})
        edit({'weight_offset': -20})
        edit({'custom_name': 'no duplicate', 'weight_offset': -20, 'remain_percent': 64})
        self.assertEqual([(100, 1000), (64, 640), (64, 320), (60, 300)],
                         [(h['remain_percent'], h['remaining_grams']) for h in get()['history']])
        self.assertTrue(all(h['job_name'] == 'tray fixture' for h in get()['history']))
        self.report(vt_tray={'tray_weight': '600', 'remain': '55', 'nozzle_temp_min': '245'})
        self.start_tracker()
        level = get()
        self.assertEqual((4, 55, 64, 245), (len(level['history']), level['reported_remain_percent'],
                                            level['raw_remain_percent'], level['nozzle_temp_min']))
        edit({'spool_weight': None, 'remain_percent': None, 'weight_offset': 0})
        self.assertEqual((55, 330), (get()['remain_percent'], get()['remaining_grams']))
        self.report(vt_tray={'remain': 0})
        self.assertEqual((0, 0), (get()['remain_percent'], get()['remaining_grams']))
        alert = self.api.get('/api/alerts').get_json()[0]
        self.assertEqual(('external', None, None, 0), (alert['source'], alert['ams_unit'], alert['tray_slot'], alert['remaining_grams']))
        self.api.delete('/api/alerts/' + alert['tray_uuid'], headers=self.headers)
        self.assertEqual([], self.api.get('/api/alerts').get_json())

    def test_ams_non_rfid_reports_and_overrides(self):
        def send(tray):
            self.report(ams={'tray_now': '0', 'ams': [{'id': '0', 'tray': [dict(tray, id='0')]}]})
        send({'tray_type': 'PLA', 'tray_color': 'AB1234FF', 'remain': -1})
        route = '/api/spools/' + self.inventory()[0]['tray_uuid']
        self.assertEqual(1000, self.inventory()[0]['remaining_grams'])
        self.api.patch(route, headers=self.headers, json={'spool_weight': 1000, 'remain_percent': 10})
        send({'tray_weight': '500', 'remain': 50})
        level = self.inventory()[0]
        self.assertEqual((500, 50, 100), (level['reported_spool_weight'], level['reported_remain_percent'], level['remaining_grams']))
        self.assertEqual([1000, 100], [entry['remaining_grams'] for entry in self.api.get(route + '/history').get_json()])
        self.api.patch(route, headers=self.headers, json={'spool_weight': None, 'remain_percent': None})
        self.assertEqual(250, self.inventory()[0]['remaining_grams'])

    def test_physical_ams_slots_preserve_profiles_on_sparse_and_full_reports(self):
        def send(trays):
            self.report(ams={'ams': [{'id': '0', 'tray': trays}]})
        def slots():
            return {s['last_tray_slot']: s for s in self.inventory() if s['is_active']}
        initial = [{'id': str(slot), 'tray_uuid': '00000000', 'tray_type': 'PLA', 'tray_color': '000000FF',
                    'tray_info_idx': preset, 'cali_idx': -1}
                   for slot, preset in [(0, 'GFA00'), (2, 'GFA00'), (3, 'GFL04')]]
        send(initial + [{'id': '1'}])
        inventory = slots()
        self.assertEqual({0, 2, 3}, set(inventory))
        self.assertEqual(3, len({s['tray_uuid'] for s in inventory.values()}))
        self.assertEqual(('Bambu PLA Basic', -1, None, 0.02),
                         tuple(inventory[0][k] for k in ('filament_profile_name', 'calibration_index', 'pressure_advance_k', 'studio_default_k')))
        send([{'id': '2', 'tray_uuid': '00000000', 'k': '0.000', 'cali_idx': 0}])
        self.assertEqual((0, 0.0, None), tuple(slots()[2][k] for k in ('calibration_index', 'pressure_advance_k', 'studio_default_k')))
        self.assertIsNone(slots()[0]['pressure_advance_k'])
        self.assertEqual(4, self.api.get('/api/status').get_json()['ams_info']['0']['tray_count'])
        send([{'id': '2', 'k': 'nan', 'cali_idx': True, 'tray_info_idx': {}}])
        self.assertEqual('GFA00', slots()[2]['filament_profile_id'])
        self.assertEqual(0.0, slots()[2]['pressure_advance_k'])
        self.assertEqual(0, slots()[2]['calibration_index'])
        send([{'id': '2', 'tray_type': 'PETG', 'tray_color': '000000FF', 'tray_info_idx': 'GFG50'}])
        self.assertEqual(inventory[2]['tray_uuid'], slots()[2]['tray_uuid'])
        self.assertEqual(('GFG50', None, None), tuple(slots()[2][k] for k in ('filament_profile_id', 'pressure_advance_k', 'calibration_index')))
        self.start_tracker()
        self.assertEqual('GFG50', slots()[2]['filament_profile_id'])
        send([{'id': '2'}])
        self.assertNotIn(2, slots())
        send([{'id': '2', 'tray_type': 'PETG', 'tray_color': '000000FF', 'tray_info_idx': 'GFG50'}])
        self.assertNotEqual(inventory[2]['tray_uuid'], slots()[2]['tray_uuid'])
        self.assertEqual('GFG50', slots()[2]['filament_profile_id'])
        self.assertEqual({0, 2, 3}, set(slots()))
        self.assertEqual(4, len(self.inventory()))
        previous = next(s for s in self.inventory() if s['tray_uuid'] == inventory[2]['tray_uuid'])
        self.assertFalse(previous['is_active'])

    def test_external_authoritative_profile_and_default_reference(self):
        self.report(vt_tray={'id': '255', 'tray_type': 'PETG', 'tray_color': 'FFFFFFFF', 'tray_info_idx': 'GFG50',
                             'tray_id_name': 'Reported PETG', 'cali_idx': '-1'})
        first = self.holder()['tray_uuid']
        self.assertEqual(('Bambu PETG-CF', None, .04), tuple(self.holder()[k] for k in ('filament_profile_name','pressure_advance_k','studio_default_k')))
        self.report(vir_slot=[{'id': '255', 'k': 0.04}])
        self.assertEqual(.04, self.holder()['pressure_advance_k'])
        self.report(vir_slot=[{'id': '255', 'tray_info_idx': 'custom-id'}])
        self.assertEqual(first, self.holder()['tray_uuid'])
        self.assertEqual(('custom-id', None, None, None, None), tuple(self.holder()[k] for k in (
            'filament_profile_id', 'filament_profile_name', 'filament_name', 'pressure_advance_k', 'calibration_index')))
        self.report(vt_tray={'k': '0.044', 'cali_idx': 7})
        self.report(vt_tray={'k': '', 'cali_idx': None})
        self.assertIsNone(self.holder()['pressure_advance_k'])
        self.assertIsNone(self.holder()['calibration_index'])
        self.api.patch('/api/spools/' + first, headers=self.headers, json={'custom_name': 'my notes', 'remain_percent': 42})
        other = self.replace(expected_tray_uuid=first).get_json()['tray_uuid']
        self.report(vt_tray={'tray_type': 'PLA', 'tray_color': '000000FF', 'tray_info_idx': 'GFA00'})
        self.replace(tray_uuid=first, expected_tray_uuid=other)
        self.report(vt_tray={'k': 0.099, 'cali_idx': 4, 'tray_id_name': 'Other roll'})
        live = self.holder()
        self.assertEqual((False, 'GFA00', .099), tuple(live[k] for k in ('inventory_matches','filament_profile_id','pressure_advance_k')))
        archived = self.api.get('/api/spools/' + first).get_json()
        self.assertEqual(('custom-id', None, 'my notes', 42), tuple(archived[k] for k in (
            'filament_profile_id','pressure_advance_k','custom_name','remain_percent')))

    def test_named_calibration_applies_only_to_confirmed_holder(self):
        self.tracker._calibrations = Mock()
        self.tracker._calibrations.lookup.return_value = ('My 0.4 nozzle', .043)
        self.report(vt_tray={'tray_type': 'PETG', 'tray_color': 'FFFFFFFF', 'tray_info_idx': 'GFG50',
                             'k': .046, 'cali_idx': 0})
        first = self.holder()['tray_uuid']
        self.assertEqual(('My 0.4 nozzle', .043, .046), tuple(self.holder()[k] for k in (
            'calibration_profile_name', 'calibration_profile_k', 'pressure_advance_k')))
        self.tracker._calibrations.lookup.assert_called_with('GFG50', 0)
        self.replace(expected_tray_uuid=first)
        stored = self.api.get('/api/spools/' + first).get_json()
        self.assertEqual((None, None, .046), tuple(stored[k] for k in (
            'calibration_profile_name', 'calibration_profile_k', 'pressure_advance_k')))


if __name__ == '__main__':
    unittest.main()

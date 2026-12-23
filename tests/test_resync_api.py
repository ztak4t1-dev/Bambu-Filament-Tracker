import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bambu_mqtt import BambuMQTTClient
from filament_tracker import FilamentTracker


class ResyncApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for name in ('DB_PATH', 'TEST_DB_PATH'):
            self.enterContext(patch('filament_tracker.' + name, str(Path(directory.name) / name)))
        self.bridge = BambuMQTTClient('offline', 8883, '', '', 'test')
        self.tracker = FilamentTracker(bridge=self.bridge, api_key='test-key')
        self.bridge.on_ams_data(self.tracker.update_ams_data)
        self.client = Mock()
        self.client.publish.return_value.rc = 0
        self.client.is_connected.return_value = True
        self.bridge.mqtt_client = self.client
        self.api = self.tracker._app.test_client()
        self.headers = {'X-API-Key': 'test-key'}

    def connect(self):
        self.bridge._handle_connect(self.client, None, None, 0, None)

    def report(self, **data):
        packet = SimpleNamespace(payload=json.dumps({'print': data}).encode())
        self.bridge._handle_message(self.client, None, packet)

    def slots(self):
        return {'tray_now': '1', 'ams': [{'id': '0', 'tray': [
            {'id': '0', 'tray_type': 'PLA', 'tray_color': '000000FF'},
            {'id': '1', 'tray_type': 'ABS', 'tray_color': 'FFFFFFFF'},
            {'id': '2'}, {'id': '3'}]}]}

    def inventory(self):
        return {row['last_tray_slot']: row for row in self.api.get('/api/spools/active').get_json()}

    def status(self):
        return self.api.get('/api/status').get_json()

    def resync(self):
        return self.api.post('/api/resync', json={}, headers=self.headers)

    def test_ams_percent_and_estimate_do_not_cross_connections(self):
        self.connect()
        unit = {'id': '0', 'humidity': '3', 'temp': '38.2'}
        self.report(ams={'ams': [{**unit, 'humidity_raw': '21'}]})
        self.assertEqual(21, self.status()['ams_info']['0']['humidity'])
        self.report(ams={'ams': [unit]})
        self.assertEqual(21, self.status()['ams_info']['0']['humidity_estimate'])
        self.tracker._reset_connection()
        self.report(ams={'ams': [unit]})
        self.assertNotIn('humidity_estimate', self.status()['ams_info']['0'])

    def test_resync_requires_post_api_key_and_json(self):
        self.assertEqual(405, self.api.get('/api/resync').status_code)
        self.assertEqual(403, self.api.post('/api/resync', json={}).status_code)
        self.assertEqual(400, self.api.post('/api/resync', headers=self.headers).status_code)
        self.assertEqual(400, self.api.post('/api/resync', headers=self.headers, json=[]).status_code)
        self.client.publish.assert_not_called()

    def test_simulation_and_legacy_bridge_offer_no_live_action(self):
        for tracker, state in [(FilamentTracker(bridge=SimpleNamespace()), 'unavailable'),
                               (FilamentTracker(test_mode=True), 'test')]:
            api = tracker._app.test_client()
            sync = api.get('/api/status').get_json()['sync']
            self.assertFalse(sync['supported'])
            self.assertEqual(state, sync['state'])
            self.assertEqual(503, api.post('/api/resync', json={}).status_code)

    def test_deleted_roll_reappears_only_after_inventory_arrives(self):
        self.connect()
        self.report(ams=self.slots())
        old = self.inventory()
        self.api.delete('/api/spools/' + old[1]['tray_uuid'], headers=self.headers)
        self.assertNotIn(1, self.inventory())
        # The optional notification integration wraps the original bridge.
        self.tracker.bridge = SimpleNamespace(state=self.bridge.state)
        before = self.status()['sync']['last_ams_at']
        response = self.resync()
        self.assertEqual(202, response.status_code)
        result = response.get_json()
        self.assertEqual('requested', result['action'])
        self.assertTrue(result['ok'])
        self.assertTrue(result['requested_at'].endswith('Z'))
        self.report(ams={'tray_now': '1'}, mc_percent=35)
        self.assertEqual(before, self.status()['sync']['last_ams_at'])
        self.assertNotIn(1, self.inventory())
        self.report(ams=self.slots())
        self.assertEqual('ABS', self.inventory()[1]['material_type'])
        self.assertEqual(1000, self.inventory()[1]['remaining_grams'])
        self.assertEqual(old[0]['tray_uuid'], self.inventory()[0]['tray_uuid'])
        self.assertEqual(1, self.status()['tray_now'])
        self.assertFalse(self.status()['sync']['pending'])
        again = self.resync()
        self.assertEqual(429, again.status_code)
        self.assertGreater(int(again.headers['Retry-After']), 0)

    def test_reconnect_forgets_selection_without_dropping_inventory(self):
        self.connect()
        self.report(ams=self.slots())
        self.assertEqual(1, self.status()['tray_now'])
        self.connect()
        self.report(nozzle_temper=30)
        self.assertEqual(-1, self.tracker._confirmed_feed())
        self.assertEqual(-1, self.status()['tray_now'])
        self.assertEqual({0, 1}, set(self.inventory()))
        self.report(ams={'tray_now': '0'})
        self.assertEqual(0, self.status()['tray_now'])

    def test_first_sparse_report_after_stall_cannot_select_the_previous_roll(self):
        with patch('bambu_mqtt.time.monotonic', return_value=100) as clock:
            self.connect()
            self.report(gcode_state='RUNNING', subtask_name='Previous job', ams=self.slots())
            clock.return_value += 181
            self.assertEqual('stale', self.status()['sync']['state'])
            self.assertEqual(-1, self.status()['tray_now'])
            self.report(nozzle_temper=30)
            self.assertEqual('connected', self.status()['sync']['state'])
            self.assertEqual('UNKNOWN', self.status()['gcode_state'])
            self.assertEqual(-1, self.tracker._confirmed_feed())
            self.assertEqual(-1, self.status()['tray_now'])
            self.report(ams={'tray_now': '0'})
            self.assertEqual(0, self.status()['tray_now'])
            self.assertEqual({0, 1}, set(self.inventory()))

    def test_manual_sync_does_not_interrupt_or_double_debit_a_print(self):
        self.connect()
        self.report(ams=self.slots())
        start = datetime.now(timezone.utc).isoformat()
        running = {'gcode_state': 'RUNNING', 'subtask_id': '42', 'ams': self.slots()}
        self.report(**running)
        self.assertEqual(202, self.resync().status_code)
        self.report(**running)
        self.report(gcode_state='FINISH')
        with closing(self.tracker._get_conn()) as conn:
            self.assertEqual(1, conn.execute('SELECT COUNT(*) FROM ams_slot_mounts WHERE slot=1').fetchone()[0])
        task = {'task_id': '42', 'started_at': start, 'ams_grams': {1: 11},
                'finished_at': (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()}
        self.assertEqual(1, self.tracker.apply_print_estimates([task]))
        self.assertEqual(0, self.tracker.apply_print_estimates([task]))
        self.assertEqual(989, self.inventory()[1]['remaining_grams'])

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bambu_mqtt import BambuMQTTClient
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
        self.assertEqual({'material_type': 'PETG', 'color_hex': 'FFFFFFFF', 'tray_uuid': first}, self.holder())
        self.report(vt_tray={'tray_type': 'PETG', 'tray_color': 'FFFFFFFF'})
        detail = self.api.get(route).get_json()
        self.assertEqual(['mounted', 'unmounted', 'mounted'], [entry['event_type'] for entry in detail['events']])
        self.assertEqual(('Test roll', 'dry', 60), (detail['custom_name'], detail['notes'], detail['remain_percent']))
        self.assertIsNone(detail['remaining_grams'])
        self.assertEqual(60, detail['history'][0]['remain_percent'])
        self.assertIsNone(detail['history'][0]['remaining_grams'])
        self.assertEqual(2, len(self.inventory()))

    def test_upgrade_old_database(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("""
                DROP INDEX mounted_external;
                ALTER TABLE spools DROP COLUMN external_pending;
                ALTER TABLE spools DROP COLUMN source;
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
        self.assertEqual(100, before['history'][0]['remaining_grams'])
        self.report(vt_tray={'tray_type': 'ASA', 'tray_color': '010101FF'})
        self.assertEqual(2, len(self.inventory()))


if __name__ == '__main__':
    unittest.main()

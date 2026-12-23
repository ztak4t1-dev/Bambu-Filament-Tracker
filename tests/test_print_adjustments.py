from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from filament_tracker import FilamentTracker


class PrintAdjustmentsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for name in ('DB_PATH', 'TEST_DB_PATH'):
            self.enterContext(patch('filament_tracker.' + name, str(Path(temp.name) / name)))
        self.clocks = [self.enterContext(patch(module + '.datetime', wraps=datetime))
                       for module in ('filament_tracker', 'spool_print_usage')]
        self.at(0)
        self.tracker = FilamentTracker(api_key='test')
        self.api = self.tracker._app.test_client()
        self.headers = {'X-API-Key': 'test'}
        self.mount()
        self.uid = self.api.get('/api/spools').get_json()[0]['tray_uuid']
        self.url = '/api/spools/' + self.uid

    def at(self, minute):
        for clock in self.clocks:
            clock.now.return_value = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=minute)
        return self.clocks[0].now.return_value.isoformat()

    def mount(self, material='ABS'):
        self.tracker.update_ams_data({'tray_now': '1', 'ams': [{'id': '0', 'tray': [
            {'id': '1', 'tray_type': material, 'tray_color': 'FFFFFFFF'}]}]})

    def running(self, task):
        self.tracker._print_usage.observe({'gcode_state': 'RUNNING', 'subtask_name': 'Plate',
                                           'subtask_id': task, 'ams': {'tray_now': '1'}, 'mc_percent': 20}, 1)

    def detail(self):
        return self.api.get(self.url).get_json()

    def usage(self, n=0):
        return self.detail()['print_usage'][n]

    def endpoint(self, entry):
        return self.url + '/print-usage/' + str(entry['job_id'])

    def adjust(self, entry, grams):
        with self.tracker._app.test_client() as client:
            return client.post(self.endpoint(entry), headers=self.headers, json={
                'timestamp': entry['timestamp'], 'grams': grams, 'expected_grams': entry['estimated_grams']})

    def confirm(self, entry):
        return self.api.post(self.endpoint(entry) + '/confirm-roll', headers=self.headers,
                             json={'timestamp': entry['timestamp']})

    def stop(self):
        self.at(2)
        self.running('41')
        self.at(4)
        self.tracker._print_usage.observe({'gcode_state': 'FAILED', 'mc_percent': 0}, 1)
        return self.usage()

    def test_legacy_correction_and_confirmed_reprint_across_upgrade(self):
        # A closed job from the previous schema has no progress or terminal reason.
        self.stop()
        with closing(self.tracker._get_conn()) as conn, conn:
            conn.execute("UPDATE spool_print_jobs SET progress=NULL, terminal_state=NULL, ended_at=NULL")
        started = self.at(6)
        self.at(7)
        self.running('42')
        self.at(8)
        self.tracker._reset_connection()
        self.assertFalse(self.usage()['can_confirm_roll'])
        self.at(9)
        self.mount()
        self.running('42')
        active, stopped = self.detail()['print_usage']
        self.assertTrue(active['can_confirm_roll'])
        self.assertTrue(stopped['can_adjust'])
        self.assertEqual(409, self.adjust(active, 17).status_code)
        self.assertEqual(200, self.confirm(active).status_code)
        self.assertTrue(self.usage()['roll_confirmed'])
        self.assertEqual(409, self.confirm(active).status_code)
        baseline = self.detail()['baseline_at']
        self.assertEqual(200, self.adjust(stopped, 17).status_code)
        self.assertEqual(983, self.detail()['remaining_grams'])
        self.assertEqual(baseline, self.detail()['baseline_at'])
        self.assertEqual('manual', self.usage(1)['usage_kind'])
        self.assertFalse(self.usage()['can_adjust'])
        self.at(20)
        self.tracker._print_usage.observe({'gcode_state': 'FINISH'}, 1)
        success = {'started_at': started, 'finished_at': self.at(20), 'task_id': '42', 'ams_grams': {1: 85.2}}
        older = {**success, 'task_id': '41', 'started_at': self.at(1), 'finished_at': self.at(4)}
        self.at(21)
        self.assertEqual(1, self.tracker.apply_print_estimates([older, success]))
        self.assertEqual(0, self.tracker.apply_print_estimates([older, success]))
        self.assertEqual(898, self.detail()['remaining_grams'])
        self.assertEqual(102.2, self.detail()['estimated_used_grams'])
        self.assertEqual([85.2, 17], [r['estimated_grams'] for r in self.detail()['print_usage']])
        self.assertFalse(self.tracker.has_pending_prints())

    def test_same_roll_can_be_confirmed_while_paused_without_a_debit(self):
        self.at(1)
        self.running('42')
        self.at(2)
        self.tracker._reset_connection()
        self.at(3)
        self.mount()
        self.tracker._observe_print({'gcode_state': 'PAUSE', 'subtask_id': '42',
                                     'ams': {'tray_now': '1'}, 'mc_percent': 0})
        self.assertEqual(200, self.confirm(self.usage()).status_code)
        self.assertTrue(self.usage()['roll_confirmed'])
        self.assertTrue(self.usage()['open'])
        self.assertEqual(1000, self.detail()['remaining_grams'])

    def test_explicit_confirmation_required_again_after_second_gap_or_swap(self):
        self.at(1)
        self.running('42')
        for minute in (2, 4):
            self.at(minute)
            self.tracker._reset_connection()
            self.at(minute + 1)
            self.mount()
            self.running('42')
            self.assertFalse(self.usage()['roll_confirmed'])
            self.assertEqual(200, self.confirm(self.usage()).status_code)
        self.at(6)
        self.tracker._reset_connection()
        self.at(7)
        self.mount('PLA')
        self.at(8)
        self.mount()
        self.running('42')
        active, = self.api.get('/api/spools/active').get_json()
        self.assertNotEqual(self.uid, active['tray_uuid'])
        self.assertFalse(self.detail()['is_active'])
        replacement_job, = self.api.get('/api/spools/' + active['tray_uuid']).get_json()['print_usage']
        self.assertEqual(self.usage()['job_id'], replacement_job['job_id'])
        self.assertFalse(replacement_job['can_confirm_roll'])
        self.assertFalse(self.usage()['can_confirm_roll'])
        self.assertEqual(409, self.confirm(self.usage()).status_code)

    def test_manual_replacement_after_auto_estimate_and_reweigh(self):
        self.stop()
        task = {'task_id': '41', 'cancelled': True, 'ams_grams': {1: 85.2},
                'started_at': self.at(1), 'finished_at': self.at(4)}
        self.at(5)
        self.assertEqual(1, self.tracker.apply_print_estimates([task]))
        original = self.usage()
        self.assertEqual(17.04, original['estimated_grams'])
        self.assertEqual('partial', original['usage_kind'])
        self.assertEqual(200, self.adjust(original, 16.695).status_code)
        self.assertEqual(409, self.adjust(original, 20).status_code)
        self.assertEqual(16.695, self.detail()['estimated_used_grams'])
        self.assertEqual(200, self.adjust(self.usage(), 0).status_code)
        self.assertEqual(0, self.tracker.apply_print_estimates([task]))
        self.assertEqual(1000, self.detail()['remaining_grams'])
        self.api.patch(self.url, headers=self.headers, json={'remaining_grams': 600})
        self.assertFalse(self.usage()['can_adjust'])
        self.assertEqual(409, self.adjust(self.usage(), 20).status_code)
        self.assertEqual(600, self.detail()['remaining_grams'])

    def test_physical_remount_disables_manual_debit_of_previous_roll(self):
        entry = self.stop()
        self.at(5)
        self.mount('PLA')
        self.at(6)
        self.mount()
        active, = self.api.get('/api/spools/active').get_json()
        self.assertNotEqual(self.uid, active['tray_uuid'])
        # Only an explicit choice reopens the old inventory record. Its prior
        # job still predates the new mount, so the old edit must be rejected.
        self.at(7)
        response = self.api.post('/api/ams-spool/replace', headers=self.headers, json={
            'ams_unit': 0, 'tray_slot': 1, 'expected_tray_uuid': active['tray_uuid'], 'tray_uuid': self.uid})
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertTrue(self.detail()['is_active'])
        self.assertEqual(entry['job_id'], self.usage()['job_id'])
        self.assertFalse(self.usage()['can_adjust'])
        self.assertEqual(409, self.adjust(entry, 17).status_code)
        self.assertEqual(1000, self.detail()['remaining_grams'])

    def test_use_exact_balance_for_fractional_corrections(self):
        self.assertEqual(200, self.adjust(self.stop(), 999.45).status_code)
        self.at(6)
        self.running('42')
        self.at(8)
        self.tracker._print_usage.observe({'gcode_state': 'FAILED'}, 1)
        self.assertEqual(1, self.detail()['remaining_grams'])
        self.assertEqual(400, self.adjust(self.usage(), 0.551).status_code)
        self.assertEqual(200, self.adjust(self.usage(), 0.55).status_code)
        self.assertEqual(1000, self.detail()['estimated_used_grams'])

    def test_atomic_validation_and_retries(self):
        row = self.stop()
        self.assertEqual(403, self.api.post(self.endpoint(row), json={}).status_code)
        self.assertEqual(409, self.adjust(dict(row, timestamp='wrong'), 9).status_code)
        for grams in (-1, 1.1234, '5', True, None, 1001):
            self.assertEqual(400, self.adjust(row, grams).status_code)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual([200, 409], sorted(r.status_code for r in pool.map(
                lambda _: self.adjust(row, 17), range(2))))
        self.assertEqual(983, self.detail()['remaining_grams'])
        self.assertFalse(self.tracker.has_pending_prints())

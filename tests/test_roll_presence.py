"""A confirmed removal ends a roll's identity even if its replacement looks identical."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bambu_mqtt import BambuMQTTClient
from filament_tracker import FilamentTracker


WHITE = {'tray_type': 'ABS', 'tray_color': 'FFFFFFFF'}
TAG = '0011223344556677'


class RollPresenceTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('DB_PATH', 'TEST_DB_PATH'):
            self.enterContext(patch('filament_tracker.' + name, str(folder / name)))
        self.mqtt = BambuMQTTClient('offline', 8883, '', '', 'test')
        self.client = self.mqtt.mqtt_client = Mock()
        self.client.publish.return_value.rc = 0
        self.client.is_connected.return_value = True
        tracker = FilamentTracker(bridge=self.mqtt)
        self.mqtt.on_ams_data(tracker.update_ams_data)
        self.api = tracker._app.test_client()

    def report(self, **fields):
        packet = SimpleNamespace(payload=json.dumps({'print': fields}).encode())
        self.mqtt._handle_message(self.client, None, packet)

    def slot(self, **fields):
        self.report(ams={'ams': [{'id': '0', 'tray': [{'id': '1', **fields}]}]})

    def active(self):
        return self.api.get('/api/spools/active').get_json()

    def roll(self):
        rolls = self.active()
        self.assertEqual(1, len(rolls))
        return rolls[0]['tray_uuid']

    def test_ams_empty_then_same_material_uuid_or_tag_starts_a_fresh_roll(self):
        for identity in ({'tray_uuid': '00000000'}, {'tray_uuid': 'ABCDEF1234567890', 'tag_uid': TAG},
                         {'tag_uid': TAG}):
            with self.subTest(identity=identity):
                self.slot(**WHITE, **identity)
                before = self.roll()
                route = '/api/spools/' + before
                self.assertEqual(200, self.api.patch(route, json={'custom_name': 'Earlier roll'}).status_code)
                self.slot()
                self.assertEqual(0, len(self.active()))
                self.slot(**WHITE, **identity)
                after = self.roll()
                self.assertNotEqual(before, after)
                self.assertFalse(self.active()[0]['custom_name'])
                old = self.api.get(route).get_json()
                self.assertEqual((0, 'Earlier roll'), (old['is_active'], old['custom_name']))
                self.slot(**WHITE, **identity)
                self.assertEqual(after, self.roll())
                self.slot()

    def test_whole_unit_emptied_and_reloaded_does_not_inherit_manual_weight(self):
        self.slot(**WHITE)
        old = '/api/spools/' + self.roll()
        self.assertEqual(200, self.api.patch(old, json={'remaining_grams': 347}).status_code)
        self.report(ams={'ams': [{'id': '0', 'tray': []}]})
        self.assertEqual(0, len(self.active()))
        self.slot(**WHITE)
        self.assertEqual(1000, self.active()[0]['remaining_grams'])
        self.assertEqual(347, self.api.get(old).get_json()['remaining_grams'])

    def test_intervening_color_does_not_reactivate_a_stored_ams_roll(self):
        ids = []
        for color in ('FFFFFFFF', '000000FF', 'FFFFFFFF', '000000FF'):
            self.slot(tray_type='ABS', tray_color=color)
            ids.append(self.roll())
        self.assertEqual(4, len(set(ids)))

    def test_presence_bits_remove_only_the_missing_slot_even_with_stale_tray_data(self):
        trays = [{'id': str(i), **WHITE} for i in (0, 1)]
        unit = {'ams': [{'id': '0', 'tray': trays}]}
        self.report(ams={'tray_exist_bits': '3', **unit})
        original = {s['last_tray_slot']: s['tray_uuid'] for s in self.active()}
        self.assertEqual({0, 1}, set(original))
        seen = set(original.values())
        for other_fields in ({}, unit):
            self.report(ams={'tray_exist_bits': '1', **other_fields})
            self.assertEqual(original[0], self.roll())
            self.report(ams={'tray_exist_bits': '3', **unit})
            current = {s['last_tray_slot']: s['tray_uuid'] for s in self.active()}
            self.assertEqual(original[0], current[0])
            self.assertNotIn(current[1], seen)
            seen.add(current[1])

    def test_presence_bits_alone_create_a_fresh_roll_before_the_profile_arrives(self):
        self.slot(**WHITE)
        previous = self.roll()
        self.report(ams={'tray_exist_bits': '0'})
        self.assertFalse(self.active())
        self.report(ams={'tray_exist_bits': '2'})
        fresh = self.roll()
        self.assertNotEqual(previous, fresh)
        self.assertEqual(1000, self.active()[0]['remaining_grams'])
        self.report(ams={'tray_exist_bits': '2'})
        self.slot(**WHITE)
        self.assertEqual(fresh, self.roll())
        self.assertEqual('ABS', self.active()[0]['material_type'])
        self.assertEqual(2, len(self.api.get('/api/spools').get_json()))

    def test_sparse_reports_feed_selection_and_reconnect_preserve_current_rolls(self):
        self.slot(**WHITE)
        self.report(ams={'tray_now': '254'}, vt_tray=WHITE)
        original = {s['source']: s['tray_uuid'] for s in self.active()}
        self.assertEqual({'ams', 'external'}, set(original))
        self.slot(tray_uuid='00000000', remain=42)
        self.report(vir_slot='invalid')
        self.report(ams={'tray_now': '255', 'ams': [{'id': '0', 'temp': '32', 'humidity': '2'}]},
                    vir_slot=[{'id': '255', 'remain': 40}])
        self.mqtt._handle_disconnect(self.client, None, None, 0, None)
        self.mqtt._handle_connect(self.client, None, None, 0, None)
        self.report(nozzle_temper=25)
        self.report(ams={'tray_now': '1'}, vt_tray=WHITE)
        self.slot(**WHITE)
        self.assertEqual(original, {s['source']: s['tray_uuid'] for s in self.active()})
        self.assertEqual(2, len(self.api.get('/api/spools').get_json()))

    def test_external_empty_reports_take_priority_over_last_selected_feed(self):
        for empty in ({'vt_tray': None}, {'vt_tray': {}}, {'vir_slot': []},
                      {'vir_slot': [{'id': '255'}]},
                      {'vt_tray': {'tray_type': '', 'tray_color': '00000000'}}):
            with self.subTest(empty=empty):
                self.report(ams={'tray_now': '254'}, vt_tray=WHITE)
                previous = self.roll()
                self.report(**empty)
                self.assertEqual(0, len(self.active()))
                self.assertIsNone(self.api.get('/api/status').get_json()['external_spool'])
                self.report(vir_slot=[{'id': '255', **WHITE}])
                self.assertNotEqual(previous, self.roll())

    def test_external_tag_change_starts_new_roll_without_a_color_change(self):
        self.report(vt_tray={**WHITE, 'tag_uid': TAG})
        original = self.roll()
        replacement = {**WHITE, 'id': '255', 'tag_uid': 'FEDCBA9876543210'}
        self.report(vir_slot=[replacement])
        current = self.roll()
        self.assertNotEqual(original, current)
        self.report(vir_slot=[replacement])
        self.assertEqual(current, self.roll())

"""Exercise the MQTT loop and its watchdog without a printer, broker or sleeps."""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import paho.mqtt.client as mqtt

from bambu_mqtt import BambuMQTTClient


class MqttSyncTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch('bambu_mqtt.time.monotonic', return_value=0.0).start()
        self.addCleanup(patch.stopall)
        self.bridge = BambuMQTTClient('example.invalid', 8883, '', '', 'printer')
        self.bridge.print_status = Mock()
        self.client = Mock()
        self.client.publish.return_value.rc = mqtt.MQTT_ERR_SUCCESS
        self.bridge.mqtt_client = self.client

    def connect(self):
        self.bridge._handle_connect(self.client, None, None, 0, None)

    def report(self, fields, **attributes):
        message = SimpleNamespace(payload=json.dumps({'print': fields}).encode(), **attributes)
        self.bridge._handle_message(self.client, None, message)

    def tick(self, seconds):
        self.clock.return_value += seconds
        return self.bridge._watchdog()

    def test_broker_connection_and_command_replies_are_not_printer_telemetry(self):
        self.assertEqual('disconnected', self.bridge.sync_status()['state'])
        self.connect()
        self.assertTrue(self.bridge.sync_status()['mqtt_connected'])
        for fields in [None, {}, {'command': 'push_status', 'msg': 1, 'sequence_id': '22'},
                       {'command': 'extrusion_cali_get', 'result': 'success', 'filaments': []},
                       {'command': 'ams_filament_setting', 'result': 'success'}]:
            self.report(fields)
        self.report({'ams': {'tray_now': '1'}}, retain=True)
        self.report({'gcode_state': 'IDLE'}, topic='device/other/report')
        self.assertEqual('waiting', self.bridge.sync_status()['state'])
        self.assertIsNone(self.bridge.sync_status()['last_report_at'])
        for fields in [{'wifi_signal': '-55dBm'}, {'command': 'push_status', 'fan_gear': 0},
                       {'nozzle_temper': 25}, {'ams': {'ams': [{'id': '0', 'humidity': '4'}]}}]:
            self.assertFalse(self.tick(150))
            self.report(fields)
            self.assertEqual('connected', self.bridge.sync_status()['state'])
        self.assertIsNone(self.bridge.sync_status()['last_ams_at'])
        self.client.publish.assert_called_once()

    def test_manual_request_waits_for_inventory_without_interrupting_print(self):
        reset = Mock()
        self.bridge.on_connect(reset)
        self.connect()
        self.report({'gcode_state': 'RUNNING', 'ams': {'tray_now': '1'}})
        self.assertEqual('requested', self.bridge.request_sync())
        self.assertTrue(self.bridge.sync_status()['pending'])
        self.assertEqual('cooldown', self.bridge.request_sync())
        self.client.publish.assert_called_once()  # Only the startup request, no I/O on the caller.
        self.assertFalse(self.tick(0))
        self.assertEqual(2, self.client.publish.call_count)
        topic, raw = self.client.publish.call_args.args
        self.assertEqual('device/printer/request', topic)
        self.assertEqual('pushall', json.loads(raw)['pushing']['command'])
        self.report({'mc_percent': 5, 'ams': {'tray_now': '2'}})
        self.assertTrue(self.bridge.sync_status()['pending'])
        before = []
        self.bridge.on_ams_data(lambda _: before.append(self.bridge.sync_status()['last_ams_at']))
        self.report({'ams': {'ams': [{'id': '0', 'tray': [{'id': '1', 'tray_type': 'PLA'}]}]}})
        self.assertEqual([None], before)
        status = self.bridge.sync_status()
        self.assertFalse(status['pending'])
        self.assertTrue(status['last_ams_at'].endswith('Z'))
        self.assertTrue(status['feed_confirmed'])
        self.assertEqual('RUNNING', self.bridge.state.gcode_state)
        reset.assert_called_once()
        self.client.disconnect.assert_not_called()

    def test_failed_startup_publish_allows_manual_retry_and_pending_expires(self):
        self.client.publish.return_value.rc = mqtt.MQTT_ERR_NO_CONN
        with self.assertLogs('bambu_mqtt', level='WARNING'):
            self.connect()
        self.assertFalse(self.bridge.sync_status()['pending'])
        self.client.publish.return_value.rc = mqtt.MQTT_ERR_SUCCESS
        self.assertEqual('requested', self.bridge.request_sync())
        self.assertFalse(self.tick(0))
        self.assertFalse(self.tick(9.5))
        self.assertEqual(1, self.bridge.sync_status()['retry_after'])
        self.assertTrue(self.bridge.sync_status()['pending'])
        self.report({'nozzle_temper': 24})
        self.assertFalse(self.tick(20.5))
        self.assertFalse(self.bridge.sync_status()['pending'])
        self.assertEqual('requested', self.bridge.request_sync())

    def test_sparse_reprints_get_one_read_only_refresh_per_attempt(self):
        self.connect()
        self.report({'gcode_state': 'IDLE', 'ams': {'ams': [{'tray': []}]}})
        for count, fields in enumerate(({'subtask_name': 'Plate', 'subtask_id': '0'},
                                        {'subtask_id': '202'}, {'subtask_name': 'Plate'}), 2):
            self.report({'gcode_state': 'PREPARE', **fields})
            self.tick(2)
            self.report({'gcode_state': 'RUNNING'})
            self.tick(2)
            self.assertEqual(count - 1, self.client.publish.call_count)
            self.tick(1)
            self.assertEqual(count, self.client.publish.call_count)
            topic, payload = self.client.publish.call_args.args
            self.assertEqual('device/printer/request', topic)
            self.assertEqual({'pushing': {'command': 'pushall', 'sequence_id': '0'}}, json.loads(payload))
            self.assertEqual(0, self.bridge.sync_status()['retry_after'])
            # Missing metadata even in a full report must not cause a loop.
            self.report({'gcode_state': 'RUNNING', 'msg': 0, 'ams': {'ams': [{'tray': []}]}})
            self.report({'gcode_state': 'PAUSE'})
            self.report({'gcode_state': 'RUNNING', 'mc_percent': 12})
            self.tick(60)
            self.assertEqual(count, self.client.publish.call_count)
            self.report({'gcode_state': 'FAILED'})
        self.client.disconnect.assert_not_called()

    def test_deltas_cancel_probe_and_new_task_id_rearms_without_terminal_report(self):
        self.connect()
        self.report({'gcode_state': 'PREPARE', 'subtask_name': 'Plate'})
        self.report({'gcode_state': 'RUNNING'})
        self.report({'subtask_id': '115'})
        self.tick(35)
        self.client.publish.assert_called_once()
        self.report({'subtask_id': '116'})
        self.tick(5)
        self.assertEqual(2, self.client.publish.call_count)
        self.report({'gcode_state': 'FAILED'})
        self.report({'gcode_state': 'RUNNING'})
        self.report({'gcode_state': 'CANCELLED'})
        self.tick(35)
        self.assertEqual(2, self.client.publish.call_count)

    def test_manual_and_reconnect_requests_coalesce_with_scheduled_print_refresh(self):
        self.connect()
        self.report({'gcode_state': 'RUNNING', 'ams': {'tray_now': '1'}})
        self.assertEqual('requested', self.bridge.request_sync())
        self.tick(1)
        self.tick(31)
        self.assertEqual(2, self.client.publish.call_count)
        self.report({'gcode_state': 'FAILED'})
        self.report({'gcode_state': 'RUNNING'})
        self.bridge._handle_disconnect(self.client, None, None, 0, None)
        self.connect()
        self.report({'gcode_state': 'RUNNING'})
        self.tick(35)
        self.assertEqual(3, self.client.publish.call_count)
        self.tick(145)
        self.assertEqual(4, self.client.publish.call_count)  # Normal stale-session probe.
        self.assertTrue(self.tick(30))

    def test_recovery_during_grace_does_not_revive_a_stale_feed(self):
        self.connect()
        self.report({'ams': {'tray_now': '1'}})
        self.assertTrue(self.bridge.sync_status()['feed_confirmed'])
        self.assertFalse(self.tick(179))
        self.client.publish.assert_called_once()
        self.assertFalse(self.tick(1))
        self.assertEqual(2, self.client.publish.call_count)
        status = self.bridge.sync_status()
        self.assertEqual(('stale', 180, False), (status['state'], status['age_seconds'], status['feed_confirmed']))
        self.assertFalse(self.tick(29))
        self.report({'bed_temper': 21})
        self.assertFalse(self.tick(1))
        self.assertEqual('connected', self.bridge.sync_status()['state'])
        self.assertFalse(self.bridge.sync_status()['feed_confirmed'])
        self.report({'ams': {'tray_now': '0'}})
        self.assertTrue(self.bridge.sync_status()['feed_confirmed'])

    def test_reconnection_requires_new_printer_data(self):
        shared_state = self.bridge.state
        self.connect()
        self.report({'gcode_state': 'RUNNING', 'ams': {'tray_now': '1'}})
        self.bridge._handle_disconnect(self.client, None, None, 0, None)
        self.assertFalse(self.bridge.sync_status()['mqtt_connected'])
        self.connect()
        self.assertEqual('waiting', self.bridge.sync_status()['state'])
        self.report({'nozzle_temper': 30})
        self.assertFalse(self.bridge.sync_status()['feed_confirmed'])
        self.assertEqual(('UNKNOWN', 30), (shared_state.gcode_state, shared_state.nozzle_temp))

    def test_silent_printer_probes_continue_but_reconnect_backoff_survives_connack(self):
        self.connect()
        self.assertFalse(self.tick(180))
        self.assertFalse(self.tick(29))
        self.assertTrue(self.tick(1))
        self.connect()
        self.assertFalse(self.tick(180))
        self.assertFalse(self.tick(30))  # Within the first 300 s backoff.
        self.assertFalse(self.tick(150))
        self.assertTrue(self.tick(30))
        self.connect()
        self.assertFalse(self.tick(180))
        self.assertFalse(self.tick(180))
        self.assertFalse(self.tick(30))  # The second backoff is 600 s.
        self.report({'gcode_state': 'IDLE'})
        self.assertFalse(self.tick(180))
        self.assertTrue(self.tick(30))  # A genuine report ended the prior outage.

    def test_loop_recovers_network_and_silent_session_then_stops(self):
        waits = []
        self.client.connect.side_effect = [OSError('offline'), mqtt.MQTT_ERR_CONN_LOST, 0, 0]

        def wait(delay):
            waits.append(delay)
            self.assertEqual('reconnecting', self.bridge.sync_status()['state'])
            if len(waits) == 2:
                self.assertEqual('reconnecting', self.bridge.request_sync())
                self.assertTrue(self.bridge._wake.is_set())

        def network_loop(timeout):
            self.assertLess(timeout, 60)
            if self.client.loop.call_count == 1:
                self.connect()
            elif self.client.loop.call_count == 2:
                self.clock.return_value += 180
            elif self.client.loop.call_count == 3:
                self.clock.return_value += 30
            else:
                self.connect()
                self.bridge.disconnect()
            return mqtt.MQTT_ERR_SUCCESS

        self.client.loop.side_effect = network_loop
        with patch('bambu_mqtt.mqtt.Client', return_value=self.client), \
                patch.object(self.bridge._wake, 'wait', side_effect=wait), \
                self.assertLogs('bambu_mqtt', level='WARNING'):
            self.bridge.run()
        self.assertEqual([2, 4, 2], waits)
        self.assertEqual(4, self.client.connect.call_count)
        self.assertEqual(3, self.client.publish.call_count)
        self.assertEqual('disconnected', self.bridge.sync_status()['state'])
        self.client.reconnect.assert_not_called()

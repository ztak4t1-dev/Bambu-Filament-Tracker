import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from spool_print_usage import PrintUsageRecorder, for_spool, install


class PrintFeedHistoryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "tracker.sqlite"
        with closing(self.connect()) as conn, conn:
            conn.executescript("""
                CREATE TABLE spools(tray_uuid TEXT, source TEXT, is_active INTEGER,
                                    last_ams_unit INTEGER, last_tray_slot INTEGER);
                INSERT INTO spools VALUES ('outside', 'external', 1, NULL, NULL), ('inside', 'ams', 1, 0, 1);
            """)
            install(conn)
        self.recorder = PrintUsageRecorder(self.connect, threading.Lock())

    def connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def names(self, roll):
        with closing(self.connect()) as conn:
            return [row["job_name"] for row in for_spool(conn, roll)]

    def test_idle_multicolor_reconnect_and_reprint(self):
        def report(feed, **fields):
            self.recorder.observe(fields, feed)

        report(254, gcode_state="FINISH", ams={"tray_now": "254"}, subtask_name="Earlier print")
        self.assertEqual(self.names("outside"), [])
        report(254, gcode_state="RUNNING", subtask_name="Test print", subtask_id="201")
        report(1, ams={"tray_now": "1"})
        report(254, ams={"tray_now": "254"})
        self.recorder.reset_connection()
        report(1, gcode_state="RUNNING", subtask_id="201")
        report(254, ams={"tray_now": "254"})
        self.assertEqual(self.names("outside"), ["Test print"])
        self.assertEqual(self.names("inside"), ["Test print"])
        report(254, gcode_state="FINISH")
        report(254, gcode_state="RUNNING", subtask_name="Test print", subtask_id="201")
        self.assertEqual(self.names("outside"), ["Test print", "Test print"])

    def test_wait_for_feed_and_running_then_fill_sparse_job_name(self):
        self.recorder.observe({"gcode_state": "RUNNING"}, 254)
        self.assertEqual(self.names("outside"), [])
        self.recorder.observe({"ams": {"tray_now": 255}}, 255)
        self.assertEqual(self.names("outside"), [])
        self.recorder.observe({"ams": {"tray_now": 254}}, 254)
        self.recorder.observe({"subtask_name": "First", "subtask_id": "42"}, 254)
        self.recorder.observe({"subtask_id": "43", "subtask_name": "Second"}, 254)
        self.assertEqual(self.names("outside"), ["Second", "First"])
        self.recorder.observe({"gcode_state": "PAUSE", "ams": {"tray_now": 1}}, 1)
        self.assertEqual(self.names("inside"), [])

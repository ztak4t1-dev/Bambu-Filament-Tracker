import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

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

    def jobs(self):
        with closing(self.connect()) as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM spool_print_jobs ORDER BY id")]

    def start(self, **fields):
        self.recorder.observe({"gcode_state": "RUNNING", "subtask_id": "201", "subtask_name": "Part",
                               "ams": {"tray_now": "1"}, **fields}, 1)

    def test_upgrade_keeps_existing_jobs_without_guessing_their_outcome(self):
        with closing(sqlite3.connect(":memory:")) as conn, conn:
            conn.executescript("""
                CREATE TABLE spool_print_jobs(id INTEGER PRIMARY KEY, task TEXT, start_time TEXT,
                                              name TEXT, open INTEGER NOT NULL DEFAULT 1);
                INSERT INTO spool_print_jobs VALUES(13,'202','42','Part',0);
            """)
            install(conn)
            install(conn)
            row = conn.execute("""SELECT id,task,start_time,name,open,terminal_state,progress,ended_at
                                  FROM spool_print_jobs""").fetchone()
            self.assertEqual(row, (13, "202", "42", "Part", 0, None, None, None))

    def test_paused_and_sparse_progress_survives_cancellation_reset(self):
        self.start(mc_percent=10)
        self.recorder.observe({"mc_percent": 34}, 1)
        self.assertEqual(self.jobs()[0]["progress"], 34)
        self.recorder.observe({"gcode_state": "PAUSE", "ams": {"tray_now": 254}}, 254)
        self.recorder.observe({"mc_percent": "35"}, 254)
        self.assertEqual(self.jobs()[0]["open"], 1)
        self.assertEqual(self.names("outside"), [])
        self.recorder.observe({"mc_percent": 0}, 255)
        self.recorder.observe({"gcode_state": "FAILED", "mc_percent": 0}, 255)
        job, = self.jobs()
        self.assertEqual((job["open"], job["terminal_state"], job["progress"]), (0, "FAILED", 35))
        self.assertIsNone(datetime.fromisoformat(job["ended_at"]).tzinfo)
        self.recorder.observe({"gcode_state": "FAILED", "mc_percent": 40}, 255)
        self.recorder.observe({"gcode_state": "IDLE"}, 255)
        self.assertEqual(self.jobs(), [job])

    def test_reconnect_preserves_open_progress_and_newer_terminal_sample_wins(self):
        self.start(mc_percent=31)
        self.recorder.reset_connection()
        self.recorder.observe({"gcode_state": "RUNNING", "subtask_id": "201"}, -1)
        self.recorder.observe({"gcode_state": "CANCELED", "mc_percent": 0}, -1)
        self.start(mc_percent=15)
        self.recorder.reset_connection()
        self.recorder.observe({"gcode_state": "CANCELLED", "subtask_id": "201", "mc_percent": 21}, -1)
        self.assertEqual([(job["terminal_state"], job["progress"]) for job in self.jobs()],
                         [("CANCELED", 31), ("CANCELLED", 21)])

    def test_sparse_reconnect_then_new_task_does_not_transfer_progress(self):
        self.start(mc_percent=18)
        self.recorder.reset_connection()
        self.recorder.observe({"gcode_state": "RUNNING", "ams": {"tray_now": 1}, "mc_percent": 23}, 1)
        self.recorder.observe({"subtask_id": "202"}, 1)
        self.recorder.observe({"gcode_state": "CANCELED", "mc_percent": 0}, 1)
        self.assertEqual([(job["task"], job["progress"]) for job in self.jobs()],
                         [("201", 23), ("202", None)])

    def test_completed_percent_and_invalid_values_do_not_become_partial_estimates(self):
        self.start(mc_percent=99)
        self.recorder.observe({"gcode_state": "FAILED", "mc_percent": 100}, 1)
        self.start(mc_percent=99)
        self.recorder.observe({"mc_percent": "100"}, 1)
        self.recorder.observe({"gcode_state": "CANCELED"}, 1)
        self.start()
        for invalid in (True, 9.5, 0, -1, 101, "NaN", "0", "9.5", None):
            self.recorder.observe({"mc_percent": invalid}, 1)
        self.recorder.observe({"gcode_state": "FAILED"}, 1)
        self.assertEqual([job["progress"] for job in self.jobs()], [None, None, None])

    def test_new_job_does_not_inherit_previous_percentage(self):
        self.start(mc_percent=72, gcode_start_time="100")
        self.start(gcode_start_time="200")
        self.recorder.observe({"gcode_state": "FAILED"}, 1)
        self.start(mc_percent=60)
        self.recorder.observe({"subtask_id": "202", "subtask_name": "Part"}, 1)
        self.recorder.observe({"gcode_state": "CANCELED", "mc_percent": 0}, 1)
        self.start(mc_percent=42)
        self.recorder.reset_connection()
        self.recorder.observe({"gcode_state": "FAILED", "subtask_id": "203", "mc_percent": 33}, 1)
        self.assertEqual([(job["terminal_state"], job["progress"]) for job in self.jobs()],
                         [(None, 72), ("FAILED", None), (None, 60), ("CANCELED", None), (None, 42)])

    def test_normal_transitions_are_distinct_and_do_not_copy_progress(self):
        for state in ("FINISH", "IDLE", "PREPARE"):
            self.start(mc_percent=51)
            self.recorder.observe({"gcode_state": state}, 1)
            self.start()
            self.recorder.observe({"gcode_state": "FAILED", "mc_percent": 0}, 1)
        self.assertEqual([(job["terminal_state"], job["progress"]) for job in self.jobs()],
                         [("FINISH", 51), ("FAILED", None), ("IDLE", 51), ("FAILED", None),
                          ("PREPARE", 51), ("FAILED", None)])

    def test_progress_before_first_selection_and_unchanged_samples(self):
        self.recorder.observe({"gcode_state": "RUNNING", "subtask_id": "201", "mc_percent": 3}, -1)
        self.assertEqual(self.jobs(), [])
        self.recorder.observe({"ams": {"tray_now": 1}}, 1)
        self.assertEqual(self.jobs()[0]["progress"], 3)
        db = self.recorder.get_conn = Mock(wraps=self.connect)
        for delta in ({"mc_percent": 3}, {"nozzle_temper": 250}, {"ams": {"tray_now": 1}},
                      {"gcode_state": "RUNNING", "subtask_id": "201", "mc_percent": 3}):
            self.recorder.observe(delta, 1)
        db.assert_not_called()
        self.recorder.observe({"mc_percent": 4}, 1)
        db.assert_called_once()
        self.assertEqual(self.jobs()[0]["progress"], 4)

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

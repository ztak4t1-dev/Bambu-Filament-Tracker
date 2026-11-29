import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from filament_tracker import FilamentTracker


class ExternalConsumptionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for key, filename in (("DB_PATH", "tracker.sqlite"), ("TEST_DB_PATH", "preview.sqlite")):
            config = patch("filament_tracker." + key, str(Path(directory.name) / filename))
            config.start()
            self.addCleanup(config.stop)
        self.tracker = FilamentTracker()
        self.api = self.tracker._app.test_client()
        self.tracker.update_external_spool({"color_hex": "FFFFFFFF", "material_type": "PETG"}, 254)
        self.uid = self.api.get("/api/spools").get_json()[0]["tray_uuid"]
        self.route = "/api/spools/" + self.uid
        self.api.patch(self.route, json={"remain_percent": 10, "spool_weight": 1000})
        self.start = datetime.now(timezone.utc) - timedelta(hours=4)
        baseline = (self.start - timedelta(minutes=1)).replace(tzinfo=None).isoformat()
        with closing(self.tracker._get_conn()) as conn, conn:
            conn.execute("UPDATE spool_mount_events SET timestamp=?", (baseline,))
            conn.execute("UPDATE spools SET external_baseline_at=?", (baseline,))
            conn.execute("UPDATE usage_history SET timestamp=?", (baseline,))

    def add_job(self, task="123", start=None, name="Plate", open_job=False):
        start = start or self.start
        with closing(self.tracker._get_conn()) as conn, conn:
            job_id = conn.execute("INSERT INTO spool_print_jobs(task, name, open) VALUES (?,?,?)",
                                  (task, name, int(open_job))).lastrowid
            feed_time = (start + timedelta(minutes=1)).replace(tzinfo=None).isoformat()
            conn.execute("INSERT INTO spool_print_feeds VALUES(?,?,?)", (job_id, self.uid, feed_time))
        return {"task_id": task, "title": name, "started_at": start.isoformat(),
                "finished_at": (start + timedelta(hours=1)).isoformat(), "grams": 7.36}

    def detail(self):
        return self.api.get(self.route).get_json()

    def test_new_default_counts_down_without_a_manual_weighing(self):
        new = self.api.post('/api/external-spool/replace', json={'expected_tray_uuid': self.uid}).get_json()
        self.uid, self.route = new['tray_uuid'], '/api/spools/' + new['tray_uuid']
        job = dict(self.add_job(start=datetime.now(timezone.utc) + timedelta(minutes=2)), grams=.98)
        self.assertTrue(self.tracker.has_pending_external_prints())
        self.assertEqual(1, self.tracker.apply_external_print_estimates([job]))
        self.assertEqual(999, self.detail()['remaining_grams'])
        self.assertEqual(0, self.tracker.apply_external_print_estimates([job]))

    def test_fractional_estimates_are_durable_and_concurrent_requests_debit_once(self):
        job = self.add_job()
        self.assertTrue(self.tracker.has_pending_external_prints())
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(1, sum(pool.map(self.tracker.apply_external_print_estimates, [[job], [job]])))
        self.assertFalse(self.tracker.has_pending_external_prints())
        self.tracker = FilamentTracker()
        self.api = self.tracker._app.test_client()
        self.assertEqual(0, self.tracker.apply_external_print_estimates([job]))
        another = self.add_job("124", self.start + timedelta(hours=2))
        another["grams"] = .36
        self.assertEqual(1, self.tracker.apply_external_print_estimates([another]))
        detail = self.detail()
        self.assertEqual((92, 9, 10, 7.72), (detail["remaining_grams"], detail["remain_percent"],
                         detail["manual_remain_percent"], detail["external_estimated_grams"]))
        self.assertEqual([.36, 7.36], [item["estimated_grams"] for item in detail["print_usage"]])
        self.assertEqual("Plate", detail["history"][-1]["job_name"])
        self.assertEqual(92, detail["history"][-1]["remaining_grams"])
        # Re-weighing the roll, even to the same baseline percent, supersedes previous estimates.
        self.api.patch(self.route, json={"remain_percent": 10})
        self.assertEqual(100, self.detail()["remaining_grams"])
        self.assertEqual(0, self.tracker.apply_external_print_estimates([job, another]))

    def test_unmatched_cloud_tasks_and_crossed_baselines_are_not_debited(self):
        job = self.add_job()
        for change in ({"task_id": "124"}, {"started_at": job["finished_at"]},
                       {"started_at": self.start.replace(tzinfo=None).isoformat()},
                       {"finished_at": (self.start + timedelta(seconds=5)).isoformat()},
                       {"grams": True}, {"grams": float("inf")}, {"grams": -5}):
            with self.subTest(change=change):
                self.assertEqual(0, self.tracker.apply_external_print_estimates([{**job, **change}]))
        self.api.patch(self.route, json={"remain_percent": 20})
        self.assertEqual(0, self.tracker.apply_external_print_estimates([job]))
        self.assertEqual(200, self.detail()["remaining_grams"])

    def test_failed_transaction_can_retry_and_point_ninety_eight_grams_displays_one(self):
        job = {**self.add_job(), "grams": .98}
        with patch.object(self.tracker, "_record_level", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                self.tracker.apply_external_print_estimates([job])
        self.assertEqual(100, self.detail()["remaining_grams"])
        self.assertIsNone(self.detail()["print_usage"][0]["estimated_grams"])
        self.assertEqual(1, self.tracker.apply_external_print_estimates([job]))
        self.assertEqual(99, self.detail()["remaining_grams"])
        self.assertEqual(99, self.detail()["history"][-1]["remaining_grams"])

    def test_explicitly_closed_feed_job_and_uninterrupted_single_roll_are_required(self):
        job = self.add_job(open_job=True)
        self.assertEqual(0, self.tracker.apply_external_print_estimates([job]))
        with closing(self.tracker._get_conn()) as conn, conn:
            conn.execute("UPDATE spool_print_jobs SET open=0")
            job_id = conn.execute("SELECT id FROM spool_print_jobs").fetchone()[0]
            conn.execute("INSERT INTO spool_print_feeds VALUES(?,?,?)",
                         (job_id, "another-feed", self.start.replace(tzinfo=None).isoformat()))
        self.assertEqual(0, self.tracker.apply_external_print_estimates([job]))
        with closing(self.tracker._get_conn()) as conn, conn:
            conn.execute("DELETE FROM spool_print_feeds WHERE tray_uuid='another-feed'")
            stamp = (self.start + timedelta(minutes=20)).replace(tzinfo=None).isoformat()
            conn.execute("INSERT INTO spool_mount_events(tray_uuid,event_type,timestamp) VALUES(?,?,?)",
                         (self.uid, "unmounted", stamp))
        self.assertEqual(0, self.tracker.apply_external_print_estimates([job]))

    def test_missing_local_task_id_requires_unambiguous_name_and_interval(self):
        job = self.add_job(task=None)
        cloud = {**job, "task_id": "cloud-123"}
        self.assertEqual(0, self.tracker.apply_external_print_estimates([{**cloud, "title": "Other"}]))
        self.add_job(task=None)
        self.assertEqual(0, self.tracker.apply_external_print_estimates([cloud]))
        with closing(self.tracker._get_conn()) as conn, conn:
            conn.execute("UPDATE spool_print_jobs SET name='Other' WHERE id=(SELECT MAX(id) FROM spool_print_jobs)")
        self.assertEqual(1, self.tracker.apply_external_print_estimates([cloud]))

    def test_migrated_inventory_uses_last_preexisting_reading_for_backfill(self):
        self.add_job()
        with closing(self.tracker._get_conn()) as conn, conn:
            conn.execute("ALTER TABLE spools DROP COLUMN external_baseline_at")
            conn.execute("ALTER TABLE spools DROP COLUMN external_used_mg")
        self.tracker = FilamentTracker()
        self.api = self.tracker._app.test_client()
        detail = self.detail()
        self.assertEqual(detail["history"][0]["timestamp"], detail["external_baseline_at"])
        self.assertTrue(self.tracker.has_pending_external_prints())

"""Track which rolls the printer selected during each observed print job."""

from contextlib import closing
from datetime import datetime, timezone
import math


def install(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS spool_print_jobs (
            id INTEGER PRIMARY KEY,
            task TEXT,
            start_time TEXT,
            name TEXT,
            open INTEGER NOT NULL DEFAULT 1
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_open_print ON spool_print_jobs(open) WHERE open = 1;
        CREATE TABLE IF NOT EXISTS spool_print_feeds (
            job_id INTEGER NOT NULL REFERENCES spool_print_jobs(id),
            tray_uuid TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            PRIMARY KEY (job_id, tray_uuid)
        );
        CREATE INDEX IF NOT EXISTS spool_print_feed_history ON spool_print_feeds(tray_uuid, timestamp);
        CREATE INDEX IF NOT EXISTS spool_print_task ON spool_print_jobs(task);
        CREATE TABLE IF NOT EXISTS external_print_estimates (
            job_id INTEGER PRIMARY KEY REFERENCES spool_print_jobs(id),
            cloud_task TEXT NOT NULL UNIQUE,
            used_mg INTEGER NOT NULL CHECK(used_mg > 0),
            finished_at TEXT NOT NULL
        );
    """)


def for_spool(conn, tray_uuid):
    rows = conn.execute("""
        SELECT f.timestamp, j.name AS job_name, e.used_mg / 1000.0 AS estimated_grams,
               e.finished_at AS estimate_finished_at
        FROM spool_print_feeds f JOIN spool_print_jobs j ON j.id = f.job_id
        LEFT JOIN external_print_estimates e ON e.job_id = j.id
        WHERE f.tray_uuid = ? ORDER BY f.timestamp DESC
    """, (tray_uuid,))
    return [dict(row) for row in rows]


def delete_for_spool(conn, tray_uuid):
    conn.execute("""DELETE FROM external_print_estimates WHERE job_id IN (
                    SELECT job_id FROM spool_print_feeds WHERE tray_uuid = ?)""", (tray_uuid,))
    conn.execute("DELETE FROM spool_print_feeds WHERE tray_uuid = ?", (tray_uuid,))
    conn.execute("""DELETE FROM spool_print_jobs WHERE open = 0
                    AND NOT EXISTS (SELECT 1 FROM spool_print_feeds WHERE job_id = spool_print_jobs.id)""")


def _identifier(value):
    value = str(value).strip() if value is not None else ""
    return value if value and value not in ("0", "-1") else None


def has_pending_external(conn):
    return conn.execute("""
        SELECT 1 FROM spool_print_jobs j
        JOIN spool_print_feeds f ON f.job_id = j.id
        JOIN spools s ON s.tray_uuid = f.tray_uuid
        WHERE j.open = 0 AND (j.task IS NOT NULL OR j.name IS NOT NULL)
          AND s.source = 'external' AND s.manual_remain_percent IS NOT NULL
          AND COALESCE(s.manual_spool_weight, s.spool_weight, 0) > 0
          AND f.timestamp >= s.external_baseline_at
          AND NOT EXISTS (SELECT 1 FROM external_print_estimates e WHERE e.job_id = j.id)
          AND NOT EXISTS (SELECT 1 FROM spool_print_feeds x WHERE x.job_id = j.id AND x.tray_uuid != f.tray_uuid)
        LIMIT 1""").fetchone() is not None


def _utc_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        return None
    return timestamp.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="microseconds")


def apply_external_estimate(conn, task, record_level):
    """Debit exactly one locally observed roll for a verified, external-only completed cloud task."""
    started = _utc_timestamp(task.get("started_at"))
    finished = _utc_timestamp(task.get("finished_at"))
    task_id = _identifier(task.get("task_id"))
    grams = task.get("grams")
    if not task_id or not started or not finished or started >= finished:
        return False
    if type(grams) not in (int, float) or not 0 < grams <= 2147483647 or not math.isfinite(grams):
        return False
    used_mg = round(grams * 1000)
    if not used_mg:
        return False
    # The feed timestamp describes an actual RUNNING observation. Names alone can repeat on reprints.
    jobs = conn.execute("""
        SELECT DISTINCT j.id, j.name, j.open FROM spool_print_jobs j
        JOIN spool_print_feeds f ON f.job_id = j.id
        WHERE (j.task = ? OR (j.task IS NULL AND j.name = ?))
          AND f.timestamp BETWEEN ? AND ?""", (task_id, task.get("title"), started, finished)).fetchall()
    if len(jobs) != 1 or jobs[0]["open"]:
        return False
    job = jobs[0]
    rolls = conn.execute("""SELECT s.* FROM spool_print_feeds f LEFT JOIN spools s ON s.tray_uuid = f.tray_uuid
                            WHERE f.job_id = ?""", (job["id"],)).fetchall()
    if len(rolls) != 1:
        return False
    roll = rolls[0]
    if (roll["source"] != "external" or roll["manual_remain_percent"] is None
            or not (roll["manual_spool_weight"] or roll["spool_weight"])
            or not roll["external_baseline_at"] or roll["external_baseline_at"] > started):
        return False
    # A swap may have happened between MQTT samples. A whole-plate estimate cannot be apportioned.
    mount = conn.execute("""SELECT event_type FROM spool_mount_events WHERE tray_uuid = ? AND timestamp <= ?
                            ORDER BY timestamp DESC, id DESC LIMIT 1""", (roll["tray_uuid"], started)).fetchone()
    if not mount or mount["event_type"] != "mounted":
        return False
    if conn.execute("SELECT 1 FROM spool_mount_events WHERE timestamp > ? AND timestamp <= ? LIMIT 1",
                    (started, finished)).fetchone():
        return False
    added = conn.execute("""INSERT INTO external_print_estimates(job_id, cloud_task, used_mg, finished_at)
                            VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING""", (job["id"], task_id, used_mg, finished))
    if not added.rowcount:
        return False
    conn.execute("UPDATE spools SET external_used_mg = external_used_mg + ? WHERE tray_uuid = ?",
                 (used_mg, roll["tray_uuid"]))
    updated = conn.execute("SELECT * FROM spools WHERE tray_uuid = ?", (roll["tray_uuid"],)).fetchone()
    # History is a series of observed inventory levels; delayed cloud entries are applied at reconciliation time.
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    record_level(conn, roll, updated, now, job_name=job["name"])
    return True


class PrintUsageRecorder:
    def __init__(self, get_conn, lock):
        self.get_conn = get_conn
        self.lock = lock
        self.reset_connection()

    def reset_connection(self):
        self.state = None
        self.saw_feed = False
        self.job = {}

    def observe(self, report, tray_now):
        state = report.get("gcode_state")
        ams = report.get("ams")
        if isinstance(ams, dict) and "tray_now" in ams:
            self.saw_feed = True
        if state in ("FINISH", "FAILED", "IDLE", "CANCELED", "CANCELLED", "PREPARE"):
            if state != self.state:
                with self.lock, closing(self.get_conn()) as conn, conn:
                    conn.execute("UPDATE spool_print_jobs SET open = 0 WHERE open = 1")
                self.job.clear()
            self.state = state
            if state != "PREPARE":
                return

        details = {}
        for key, field in (("subtask_id", "task"), ("gcode_start_time", "start_time"),
                           ("subtask_name", "name")):
            value = _identifier(report.get(key))
            if value:
                details[field] = value
        if any(key in details and key in self.job and details[key] != self.job[key]
               for key in ("task", "start_time")):
            self.job.clear()
        self.job.update(details)
        if state:
            self.state = state
        if self.state != "RUNNING" or not self.saw_feed:
            return
        if not (state or details or isinstance(ams, dict) or "vir_slot" in report or "vt_tray" in report):
            return
        if tray_now != 254 and not 0 <= tray_now < 16:
            return
        with self.lock, closing(self.get_conn()) as conn, conn:
            if tray_now == 254:
                roll = conn.execute("SELECT tray_uuid FROM spools WHERE source = 'external' AND is_active = 1").fetchone()
            else:
                roll = conn.execute("""SELECT tray_uuid FROM spools WHERE source = 'ams' AND is_active = 1
                                       AND last_ams_unit = ? AND last_tray_slot = ?""", divmod(tray_now, 4)).fetchone()
            if roll is None:
                return
            current = conn.execute("SELECT * FROM spool_print_jobs WHERE open = 1").fetchone()
            if current and self._changed_job(current):
                conn.execute("UPDATE spool_print_jobs SET open = 0 WHERE id = ?", (current["id"],))
                current = None
            values = tuple(self.job.get(key) for key in ("task", "start_time", "name"))
            if current is None:
                job_id = conn.execute("INSERT INTO spool_print_jobs (task, start_time, name) VALUES (?, ?, ?)",
                                      values).lastrowid
            else:
                job_id = current["id"]
                if any(value and value != current[key] for key, value in self.job.items()):
                    conn.execute("""UPDATE spool_print_jobs SET task = COALESCE(?, task),
                                    start_time = COALESCE(?, start_time), name = COALESCE(?, name) WHERE id = ?""",
                                 (*values, job_id))
            # On a multicolor print, record each roll once even if the printer switches back.
            if not conn.execute("SELECT 1 FROM spool_print_feeds WHERE job_id = ? AND tray_uuid = ?",
                                (job_id, roll["tray_uuid"])).fetchone():
                now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                conn.execute("INSERT INTO spool_print_feeds (job_id, tray_uuid, timestamp) VALUES (?, ?, ?)",
                             (job_id, roll["tray_uuid"], now))

    def _changed_job(self, current):
        for key in ("task", "start_time"):
            if current[key] and self.job.get(key) and current[key] != self.job[key]:
                return True
        return bool(current["name"] and self.job.get("name") and current["name"] != self.job["name"]
                    and not any(current[key] and current[key] == self.job.get(key) for key in ("task", "start_time")))

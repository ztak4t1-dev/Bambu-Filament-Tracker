"""Track which rolls the printer selected during each observed print job."""

from contextlib import closing
from datetime import datetime, timezone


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
    """)


def for_spool(conn, tray_uuid):
    rows = conn.execute("""
        SELECT f.timestamp, j.name AS job_name
        FROM spool_print_feeds f JOIN spool_print_jobs j ON j.id = f.job_id
        WHERE f.tray_uuid = ? ORDER BY f.timestamp DESC
    """, (tray_uuid,))
    return [dict(row) for row in rows]


def delete_for_spool(conn, tray_uuid):
    conn.execute("DELETE FROM spool_print_feeds WHERE tray_uuid = ?", (tray_uuid,))
    conn.execute("""DELETE FROM spool_print_jobs WHERE open = 0
                    AND NOT EXISTS (SELECT 1 FROM spool_print_feeds WHERE job_id = spool_print_jobs.id)""")


def _identifier(value):
    value = str(value).strip() if value is not None else ""
    return value if value and value not in ("0", "-1") else None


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

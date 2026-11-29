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
        CREATE TABLE IF NOT EXISTS ams_slot_mounts (
            id INTEGER PRIMARY KEY,
            slot INTEGER NOT NULL,
            tray_uuid TEXT NOT NULL,
            mounted_at TEXT NOT NULL,
            removed_at TEXT,
            interrupted INTEGER NOT NULL DEFAULT 0
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_roll_per_slot ON ams_slot_mounts(slot) WHERE removed_at IS NULL;
        CREATE INDEX IF NOT EXISTS ams_roll_mounts ON ams_slot_mounts(tray_uuid, mounted_at);
        CREATE TABLE IF NOT EXISTS ams_print_slots (
            job_id INTEGER NOT NULL REFERENCES spool_print_jobs(id),
            slot INTEGER NOT NULL,
            tray_uuid TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            interrupted INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (job_id, slot, tray_uuid)
        );
        CREATE TABLE IF NOT EXISTS ams_print_estimates (
            job_id INTEGER NOT NULL REFERENCES spool_print_jobs(id),
            slot INTEGER NOT NULL,
            cloud_task TEXT NOT NULL,
            tray_uuid TEXT NOT NULL,
            used_mg INTEGER NOT NULL CHECK(used_mg > 0),
            debited INTEGER NOT NULL,
            finished_at TEXT NOT NULL,
            PRIMARY KEY (job_id, slot),
            UNIQUE (cloud_task, slot)
        );
    """)


def for_spool(conn, tray_uuid):
    rows = conn.execute("""
        SELECT f.timestamp, j.name AS job_name, COALESCE(a.used_mg, e.used_mg) / 1000.0 AS estimated_grams,
               COALESCE(a.finished_at, e.finished_at) AS estimate_finished_at,
               COALESCE(a.debited, CASE WHEN e.job_id IS NOT NULL THEN 1 END) AS estimate_debited
        FROM spool_print_feeds f JOIN spool_print_jobs j ON j.id = f.job_id
        LEFT JOIN external_print_estimates e ON e.job_id = j.id
        LEFT JOIN ams_print_estimates a ON a.job_id = j.id AND a.tray_uuid = f.tray_uuid
        WHERE f.tray_uuid = ? ORDER BY f.timestamp DESC
    """, (tray_uuid,))
    return [dict(row) for row in rows]


def delete_for_spool(conn, tray_uuid):
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    conn.execute("UPDATE ams_slot_mounts SET removed_at=? WHERE tray_uuid=? AND removed_at IS NULL", (now, tray_uuid))
    conn.execute("""DELETE FROM external_print_estimates WHERE job_id IN (
                    SELECT job_id FROM spool_print_feeds WHERE tray_uuid = ?)""", (tray_uuid,))
    conn.execute("DELETE FROM spool_print_feeds WHERE tray_uuid = ?", (tray_uuid,))
    # Preserve slot identities/ledger keys of deleted rolls for mixed-print attribution and deduplication.
    conn.execute("""DELETE FROM spool_print_jobs WHERE open = 0
                    AND NOT EXISTS (SELECT 1 FROM spool_print_feeds WHERE job_id = spool_print_jobs.id)
                    AND NOT EXISTS (SELECT 1 FROM ams_print_slots WHERE job_id = spool_print_jobs.id)""")


def observe_mount(conn, slot, tray_uuid, now):
    """Track only observed occupancy, so swaps between two tray_now samples are visible."""
    current = conn.execute("SELECT tray_uuid FROM ams_slot_mounts WHERE slot=? AND removed_at IS NULL",
                           (slot,)).fetchone()
    if current and current[0] == tray_uuid:
        return
    if current:
        conn.execute("UPDATE ams_slot_mounts SET removed_at=? WHERE slot=? AND removed_at IS NULL", (now, slot))
    if tray_uuid:
        conn.execute("INSERT INTO ams_slot_mounts(slot,tray_uuid,mounted_at) VALUES(?,?,?)", (slot, tray_uuid, now))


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


def has_pending_ams(conn):
    return conn.execute("""
        SELECT 1 FROM ams_print_slots f JOIN spool_print_jobs j ON j.id = f.job_id
        JOIN spools s ON s.tray_uuid = f.tray_uuid
        WHERE j.open = 0 AND (j.task IS NOT NULL OR j.name IS NOT NULL)
          AND s.source = 'ams' AND s.is_rfid = 0 AND f.interrupted = 0
          AND NOT EXISTS (SELECT 1 FROM ams_print_estimates e WHERE e.job_id=j.id AND e.slot=f.slot)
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


def _milligrams(grams):
    if type(grams) not in (int, float) or not 0 < grams <= 2147483647 or not math.isfinite(grams):
        return 0
    return round(grams * 1000)


def _matched_job(conn, task):
    started = _utc_timestamp(task.get("started_at"))
    finished = _utc_timestamp(task.get("finished_at"))
    task_id = _identifier(task.get("task_id"))
    if not task_id or not started or not finished or started >= finished:
        return None
    # The feed timestamp describes an actual RUNNING observation. Names alone can repeat on reprints.
    jobs = conn.execute("""
        SELECT DISTINCT j.id, j.name, j.open FROM spool_print_jobs j
        JOIN spool_print_feeds f ON f.job_id = j.id
        WHERE (j.task = ? OR (j.task IS NULL AND j.name = ?))
          AND f.timestamp BETWEEN ? AND ?""", (task_id, task.get("title"), started, finished)).fetchall()
    if len(jobs) != 1 or jobs[0]["open"]:
        return None
    return jobs[0], task_id, started, finished


def apply_external_estimate(conn, task, record_level):
    """Debit exactly one locally observed roll for a verified, external-only completed cloud task."""
    used_mg = _milligrams(task.get("grams"))
    match = _matched_job(conn, task) if used_mg else None
    if not match:
        return False
    job, task_id, started, finished = match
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


def apply_ams_estimates(conn, task, record_level):
    """Debit each mapped slot only with one observed physical occupant throughout the print."""
    amounts = task.get("ams_grams")
    match = _matched_job(conn, task) if isinstance(amounts, dict) and amounts else None
    if not match:
        return 0
    job, task_id, started, finished = match
    if conn.execute("""SELECT 1 FROM ams_print_estimates WHERE (job_id=? AND cloud_task!=?)
                       OR (cloud_task=? AND job_id!=?) LIMIT 1""", (job["id"], task_id, task_id, job["id"])).fetchone():
        return 0
    feeds = conn.execute("SELECT * FROM ams_print_slots WHERE job_id=?", (job["id"],)).fetchall()
    if any(feed["interrupted"] for feed in feeds):
        return 0
    if task.get("single_slot_fallback"):
        # A whole-job total must agree with the sole confirmed spool and slot, including external feeds.
        count = conn.execute("SELECT count(*) FROM spool_print_feeds WHERE job_id=?", (job["id"],)).fetchone()[0]
        if count != 1 or len(feeds) != 1 or len(amounts) != 1:
            return 0
    applied = 0
    for slot, grams in amounts.items():
        used = _milligrams(grams)
        if type(slot) is not int or not 0 <= slot < 16 or not used:
            continue
        observed = [f for f in feeds if f["slot"] == slot]
        if len(observed) != 1 or not started <= observed[0]["timestamp"] <= finished:
            continue
        uid = observed[0]["tray_uuid"]
        roll = conn.execute("SELECT * FROM spools WHERE tray_uuid=? AND source='ams' AND is_rfid=0", (uid,)).fetchone()
        if not roll:
            continue
        mount = conn.execute("""SELECT 1 FROM ams_slot_mounts WHERE slot=? AND tray_uuid=? AND mounted_at<=?
                                AND (removed_at IS NULL OR removed_at>?)""", (slot, uid, started, finished)).fetchone()
        if not mount:
            continue
        # A manually weighed/replaced roll supersedes older jobs. The job's weight still belongs in its history.
        known_percent = roll["manual_remain_percent"] is not None or (roll["remain_percent"] or 0) > 0
        known_level = roll["manual_remaining_grams"] is not None or (
            known_percent and (roll["manual_spool_weight"] or roll["spool_weight"] or 0) > 0)
        debit = bool(known_level and roll["ams_baseline_at"] and roll["ams_baseline_at"] <= started)
        if debit:
            # A later identical untagged replacement can reuse this inventory identity.
            remounted = conn.execute("""SELECT 1 FROM ams_slot_mounts a JOIN ams_slot_mounts b
                                        ON a.tray_uuid=b.tray_uuid AND a.removed_at<=b.mounted_at
                                        WHERE a.tray_uuid=? AND a.interrupted=0 AND a.removed_at>? LIMIT 1""",
                                     (uid, finished)).fetchone()
            debit = not remounted
        inserted = conn.execute("""INSERT INTO ams_print_estimates
                                   (job_id,slot,cloud_task,tray_uuid,used_mg,debited,finished_at)
                                   VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                                (job["id"], slot, task_id, uid, used, int(debit), finished))
        if not inserted.rowcount:
            continue
        if debit:
            conn.execute("UPDATE spools SET ams_used_mg=ams_used_mg+? WHERE tray_uuid=?", (used, uid))
            updated = conn.execute("SELECT * FROM spools WHERE tray_uuid=?", (uid,)).fetchone()
            record_level(conn, roll, updated, datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), job_name=job["name"])
        applied += 1
    return applied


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
            now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            if tray_now != 254:
                conn.execute("""INSERT INTO ams_print_slots(job_id,slot,tray_uuid,timestamp)
                                VALUES(?,?,?,?) ON CONFLICT DO NOTHING""", (job_id, tray_now, roll["tray_uuid"], now))
            if not conn.execute("SELECT 1 FROM spool_print_feeds WHERE job_id = ? AND tray_uuid = ?",
                                (job_id, roll["tray_uuid"])).fetchone():
                conn.execute("INSERT INTO spool_print_feeds (job_id, tray_uuid, timestamp) VALUES (?, ?, ?)",
                             (job_id, roll["tray_uuid"], now))

    def _changed_job(self, current):
        for key in ("task", "start_time"):
            if current[key] and self.job.get(key) and current[key] != self.job[key]:
                return True
        return bool(current["name"] and self.job.get("name") and current["name"] != self.job["name"]
                    and not any(current[key] and current[key] == self.job.get(key) for key in ("task", "start_time")))

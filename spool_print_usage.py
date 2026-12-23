"""Track which rolls the printer selected during each observed print job."""

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import logging
import math

logger = logging.getLogger(__name__)
STOPPED = ('FAILED', 'CANCELED', 'CANCELLED')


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
        CREATE TABLE IF NOT EXISTS print_usage_adjustments (
            job_id INTEGER NOT NULL REFERENCES spool_print_jobs(id),
            tray_uuid TEXT NOT NULL,
            used_mg INTEGER NOT NULL CHECK(used_mg >= 0),
            adjusted_at TEXT NOT NULL,
            PRIMARY KEY(job_id, tray_uuid)
        );
        CREATE TABLE IF NOT EXISTS print_repeat_plans (
            job_id INTEGER PRIMARY KEY REFERENCES spool_print_jobs(id),
            slot INTEGER NOT NULL,
            tray_uuid TEXT NOT NULL,
            title TEXT NOT NULL,
            started_at TEXT NOT NULL,
            planned_mg INTEGER NOT NULL CHECK(planned_mg > 0)
        );
    """)
    if 'confirmed_at' not in {row[1] for row in conn.execute('PRAGMA table_info(ams_print_slots)')}:
        conn.execute('ALTER TABLE ams_print_slots ADD COLUMN confirmed_at TEXT')
    # Existing jobs have no reliable terminal event or progress sample.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(spool_print_jobs)")}
    for name, kind in (("terminal_state", "TEXT"), ("progress", "INTEGER"), ("ended_at", "TEXT"),
                       ("file_title", "TEXT")):
        if name not in columns:
            conn.execute(f"ALTER TABLE spool_print_jobs ADD COLUMN {name} {kind}")


def for_spool(conn, tray_uuid, spool=None):
    rows = conn.execute("""
        SELECT f.timestamp, j.id AS job_id, j.open, j.terminal_state, j.progress, j.ended_at,
               j.name AS job_name, COALESCE(m.used_mg, a.used_mg, e.used_mg) / 1000.0 AS estimated_grams,
               COALESCE(a.finished_at, e.finished_at) AS estimate_finished_at,
               CASE WHEN m.job_id IS NOT NULL THEN 1 WHEN e.job_id IS NOT NULL THEN 1
                    ELSE a.debited END AS estimate_debited,
               m.adjusted_at, p.title AS plan_title, p.started_at AS plan_start, p.planned_mg,
               EXISTS(SELECT 1 FROM ams_print_slots x WHERE x.job_id=j.id AND x.interrupted=1) AS gap,
               EXISTS(SELECT 1 FROM spool_print_feeds x WHERE x.job_id=j.id AND x.tray_uuid!=f.tray_uuid) AS multiple,
               EXISTS(SELECT 1 FROM ams_print_slots x WHERE x.job_id=j.id
                                    AND x.tray_uuid=f.tray_uuid AND x.confirmed_at IS NOT NULL) AS roll_confirmed
        FROM spool_print_feeds f JOIN spool_print_jobs j ON j.id = f.job_id
        LEFT JOIN external_print_estimates e ON e.job_id = j.id
        LEFT JOIN ams_print_estimates a ON a.job_id = j.id AND a.tray_uuid = f.tray_uuid
        LEFT JOIN print_usage_adjustments m ON m.job_id=j.id AND m.tray_uuid=f.tray_uuid
        LEFT JOIN print_repeat_plans p ON p.job_id=j.id AND p.tray_uuid=f.tray_uuid
        WHERE f.tray_uuid = ? ORDER BY f.timestamp DESC
    """, (tray_uuid,))
    result = []
    last_remount = None
    if spool and spool['source'] == 'ams' and not spool['is_rfid']:
        last_remount = conn.execute("""
            SELECT MAX(a.removed_at) FROM ams_slot_mounts a
            WHERE a.tray_uuid=? AND a.interrupted=0 AND EXISTS (
                SELECT 1 FROM ams_slot_mounts b WHERE b.tray_uuid=a.tray_uuid AND b.mounted_at>=a.removed_at
            )""", (tray_uuid,)).fetchone()[0]
    for row in rows:
        entry = dict(row)
        stopped = row['terminal_state'] in STOPPED
        kind = None
        if row['adjusted_at']:
            kind = 'manual'
        elif row['estimated_grams'] is not None:
            kind = 'repeat' if row['planned_mg'] else 'partial' if stopped else 'complete'
        # Old versions recorded a feed without the terminal state. Permit
        # an explicit amount on those closed jobs, never infer their progress.
        entry['usage_kind'] = kind
        entry['can_adjust'] = bool(
            spool and not row['open'] and not spool['is_rfid']
            and (stopped or (row['terminal_state'] is None and kind in (None, 'manual')))
            and row['estimate_debited'] != 0 and spool['remaining_grams'] is not None
            and (not last_remount or row['timestamp'] >= last_remount)
            and spool['baseline_at'] and row['timestamp'] >= spool['baseline_at'])
        entry['usage_pending'] = None
        if stopped and not kind and entry['can_adjust']:
            entry['usage_pending'] = ('progress' if not row['progress'] else 'multiple' if row['multiple']
                                      else 'gap' if row['gap'] else 'cloud')
        entry['can_confirm_roll'] = bool(spool and (row['open'] or entry['usage_pending'] == 'gap')
                                         and continuity_candidate(conn, spool, row))
        if kind == 'repeat':
            entry['plan_grams'] = row['planned_mg'] / 1000
            # A confirmed or identified plate has a saved name. A roll-only
            # inference leaves the actual print identity unknown.
            entry['inferred_from_roll'] = not row['job_name']
        elif entry['usage_pending'] == 'cloud' and row['planned_mg']:
            entry['repeat_plan'] = dict(title=row['plan_title'], started_at=row['plan_start'],
                                        grams=row['planned_mg'] / 1000,
                                        used_grams=_usage_mg(row, row['planned_mg']) / 1000)
        for field in ('gap', 'multiple', 'planned_mg', 'plan_start', 'plan_title'):
            del entry[field]
        result.append(entry)
    return result


def continuity_candidate(conn, spool, entry):
    """Only an operator can attest to the same untagged roll across an MQTT gap."""
    if spool['source'] != 'ams' or spool['is_rfid'] or not spool['is_active']:
        return False
    slot = spool['last_ams_unit'] * 4 + spool['last_tray_slot']
    rows = conn.execute("SELECT * FROM ams_print_slots WHERE job_id=? AND slot=?",
                        (entry['job_id'], slot)).fetchall()
    if len(rows) != 1 or not rows[0]['interrupted'] or rows[0]['tray_uuid'] != spool['tray_uuid']:
        return False
    mounts = conn.execute("""SELECT * FROM ams_slot_mounts WHERE slot=?
                             AND (removed_at IS NULL OR removed_at>?) ORDER BY id""",
                          (slot, entry['timestamp'])).fetchall()
    return (len(mounts) >= 2 and mounts[0]['mounted_at'] <= entry['timestamp']
            and mounts[-1]['removed_at'] is None
            and all(m['tray_uuid'] == spool['tray_uuid'] for m in mounts)
            and all(m['interrupted'] for m in mounts[:-1]))


def adjust_usage(conn, spool, entry, used_mg, now, record_level):
    """Replace only this job's debit. Preserve later jobs and the weighing baseline."""
    uid = spool['tray_uuid']
    column = 'ams_used_mg' if spool['source'] == 'ams' else 'external_used_mg'
    before = conn.execute("SELECT * FROM spools WHERE tray_uuid=?", (uid,)).fetchone()
    delta = used_mg - _milligrams(entry['estimated_grams'])
    if before['manual_remaining_grams'] is not None:
        baseline_mg = before['manual_remaining_grams'] * 1000
    else:
        baseline_mg = (spool['raw_remain_percent'] * spool['spool_weight'] * 10
                       + (spool['weight_offset'] or 0) * 1000)
    if before[column] + delta < 0 or delta > max(0, baseline_mg - before[column]):
        return False
    conn.execute("""INSERT INTO print_usage_adjustments(job_id,tray_uuid,used_mg,adjusted_at)
                    VALUES(?,?,?,?) ON CONFLICT(job_id,tray_uuid) DO UPDATE
                    SET used_mg=excluded.used_mg, adjusted_at=excluded.adjusted_at""",
                 (entry['job_id'], uid, used_mg, now))
    conn.execute(f"UPDATE spools SET {column}={column}+? WHERE tray_uuid=?", (delta, uid))
    after = conn.execute("SELECT * FROM spools WHERE tray_uuid=?", (uid,)).fetchone()
    record_level(conn, before, after, now, job_name=entry['job_name'] or 'Manual print usage')
    return True


def delete_for_spool(conn, tray_uuid):
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    conn.execute("UPDATE ams_slot_mounts SET removed_at=? WHERE tray_uuid=? AND removed_at IS NULL", (now, tray_uuid))
    conn.execute("""DELETE FROM external_print_estimates WHERE job_id IN (
                    SELECT job_id FROM spool_print_feeds WHERE tray_uuid = ?)""", (tray_uuid,))
    conn.execute("DELETE FROM spool_print_feeds WHERE tray_uuid = ?", (tray_uuid,))
    conn.execute("DELETE FROM print_usage_adjustments WHERE tray_uuid = ?", (tray_uuid,))
    conn.execute("DELETE FROM print_repeat_plans WHERE tray_uuid = ?", (tray_uuid,))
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
        WHERE j.open = 0 AND (j.task IS NOT NULL OR j.name IS NOT NULL
                              OR (j.terminal_state IN ('FAILED','CANCELED','CANCELLED') AND j.ended_at IS NOT NULL))
          AND s.source = 'external' AND (s.manual_remaining_grams IS NOT NULL OR
              (s.manual_remain_percent IS NOT NULL AND COALESCE(s.manual_spool_weight, s.spool_weight, 0) > 0))
          AND NOT EXISTS (SELECT 1 FROM ams_print_slots a WHERE a.job_id=j.id)
          AND f.timestamp >= s.external_baseline_at
          AND NOT EXISTS (SELECT 1 FROM print_usage_adjustments m WHERE m.job_id=j.id AND m.tray_uuid=f.tray_uuid)
          AND (COALESCE(j.terminal_state,'') NOT IN ('FAILED','CANCELED','CANCELLED')
               OR (j.progress BETWEEN 1 AND 99 AND s.is_rfid=0))
          AND NOT EXISTS (SELECT 1 FROM external_print_estimates e WHERE e.job_id = j.id)
          AND NOT EXISTS (SELECT 1 FROM spool_print_feeds x WHERE x.job_id = j.id AND x.tray_uuid != f.tray_uuid)
        LIMIT 1""").fetchone() is not None


def has_pending_ams(conn):
    return conn.execute("""
        SELECT 1 FROM ams_print_slots f JOIN spool_print_jobs j ON j.id = f.job_id
        JOIN spools s ON s.tray_uuid = f.tray_uuid
        WHERE j.open = 0 AND (j.task IS NOT NULL OR j.name IS NOT NULL
                              OR (j.terminal_state IN ('FAILED','CANCELED','CANCELLED') AND j.ended_at IS NOT NULL))
          AND s.source = 'ams' AND s.is_rfid = 0 AND f.interrupted = 0
          AND NOT EXISTS (SELECT 1 FROM print_usage_adjustments m WHERE m.job_id=j.id AND m.tray_uuid=f.tray_uuid)
          AND (COALESCE(j.terminal_state,'') NOT IN ('FAILED','CANCELED','CANCELLED')
               OR (j.progress BETWEEN 1 AND 99
                   AND NOT EXISTS (SELECT 1 FROM spool_print_feeds x WHERE x.job_id=j.id AND x.tray_uuid!=f.tray_uuid)
                   AND NOT EXISTS (SELECT 1 FROM ams_print_slots x WHERE x.job_id=j.id AND x.slot!=f.slot)))
          AND NOT EXISTS (SELECT 1 FROM ams_print_estimates e WHERE e.job_id=j.id AND e.slot=f.slot)
        LIMIT 1""").fetchone() is not None


def utc_timestamp(value):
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


def _window(task):
    started = utc_timestamp(task.get("started_at"))
    finished = utc_timestamp(task.get("finished_at"))
    task_id = _identifier(task.get("task_id"))
    if not task_id or not started or not finished or started >= finished:
        return None
    return task_id, started, finished


def _completed_job(conn, task, window):
    task_id, started, finished = window
    # The feed timestamp describes an actual RUNNING observation. Names alone can repeat on reprints.
    jobs = conn.execute("""
        SELECT DISTINCT j.id, j.name, j.open, j.terminal_state, j.progress FROM spool_print_jobs j
        JOIN spool_print_feeds f ON f.job_id = j.id
        WHERE (j.task = ? OR (j.task IS NULL AND j.name = ?))
          AND f.timestamp BETWEEN ? AND ?""", (task_id, task.get("title"), started, finished)).fetchall()
    if len(jobs) != 1 or jobs[0]["open"] or jobs[0]['terminal_state'] in STOPPED:
        return None
    return jobs[0], task_id, started, finished


def _seconds(a, b):
    return (datetime.fromisoformat(a) - datetime.fromisoformat(b)).total_seconds()


def _title(value):
    return ' '.join(value.split()) if isinstance(value, str) else ''


def _file_title(path):
    """Keep just a printable filename. Slicer's generic plate paths identify no model."""
    if not isinstance(path, str):
        return None
    filename = path.replace('\\', '/').rsplit('/', 1)[-1].strip()
    for suffix in ('.gcode.3mf', '.3mf', '.gcode'):
        if filename.lower().endswith(suffix):
            stem = filename[:-len(suffix)].strip()
            if not stem or stem.lower().removeprefix('plate_').isdigit():
                return None
            return stem
    return None


def _stop_matches(job, task, window):
    """Compare independent printer and cloud observations of one attempted print."""
    task_id, started, finished = window
    if job['task'] and job['task'] != task_id:
        return False
    name, title = _title(job['name']), _title(task.get('title'))
    if not job['task'] and name and title and name != title:
        return False
    if job['source'] == 'ams':
        amounts = task.get('ams_grams')
        if not isinstance(amounts, dict) or set(amounts) != {job['slot']}:
            return False
    elif 'grams' not in task or 'ams_grams' in task:
        return False
    # A tray can already be selected on the first RUNNING packet. The
    # cloud may stamp the task several seconds later, even on a reprint.
    if job['first_feed'] > finished or started > job['ended_at']:
        return False
    start_lag = _seconds(job['first_feed'], started)
    end_lag = abs(_seconds(job['ended_at'], finished))
    if job['task'] and start_lag >= 0:
        return True
    if start_lag < -120 or end_lag > 120:
        return False
    # For a nameless delta stream require BOTH boundaries near the cloud
    # task. The first actual selection can trail the printer's preparation.
    return bool(job['task'] or (name and title) or (start_lag <= 900 and end_lag <= 60))


def match_prints(conn, tasks):
    """Resolve stopped attempts one-to-one across the entire cloud response."""
    plans, previous, conflicts = {}, {}, set()
    for task in tasks:
        window = _window(task)
        if not window:
            continue
        key = window[0]
        if 'repeat_before' in task:
            if key in previous and previous[key][0] != task:
                conflicts.add(key)
            previous[key] = task, window
        if not task.get('cancelled'):
            match = _completed_job(conn, task, window)
            if match:
                yield task, match
            continue
        if key in plans and plans[key][0] != task:
            conflicts.add(key)
        plans[key] = task, window

    candidates = defaultdict(list)
    owners = defaultdict(set)
    jobs = conn.execute("""
        SELECT j.*, f.timestamp AS first_feed, f.tray_uuid, s.source, a.slot, a.interrupted,
               EXISTS(SELECT 1 FROM print_usage_adjustments m WHERE m.job_id=j.id) AS manual,
               EXISTS(SELECT 1 FROM ams_print_estimates e WHERE e.job_id=j.id) OR
               EXISTS(SELECT 1 FROM external_print_estimates e WHERE e.job_id=j.id) AS estimated
        FROM spool_print_jobs j JOIN spool_print_feeds f ON j.id=f.job_id
        JOIN spools s ON s.tray_uuid=f.tray_uuid
        LEFT JOIN ams_print_slots a ON a.job_id=j.id AND a.tray_uuid=f.tray_uuid
        WHERE j.open=0 AND j.terminal_state IN ('FAILED','CANCELED','CANCELLED')
          AND j.progress BETWEEN 1 AND 99 AND j.ended_at IS NOT NULL AND s.is_rfid=0
          AND (SELECT COUNT(*) FROM spool_print_feeds x WHERE x.job_id=j.id)=1
          AND (SELECT COUNT(*) FROM ams_print_slots x WHERE x.job_id=j.id)<=1
        ORDER BY j.id DESC""").fetchall()
    for job in jobs:
        for key, (task, window) in plans.items():
            if _stop_matches(job, task, window):
                candidates[job['id']].append(key)
                owners[key].add(job['id'])

    for index, job in reversed(list(enumerate(jobs))):
        if job['manual'] or job['estimated']:
            continue
        conn.execute("DELETE FROM print_repeat_plans WHERE job_id=?", (job['id'],))
        keys = candidates[job['id']]
        if not keys and not job['interrupted'] and not job['task'] and job['source'] == 'ams':
            repeat = _repeat_plan(conn, job, previous, conflicts)
            if repeat:
                yield repeat
                continue
        if job['interrupted'] or len(keys) != 1 or keys[0] in conflicts or len(owners[keys[0]]) != 1:
            if index < 6:
                _log_pending(job, plans, len(keys))
            continue
        task, (key, start, end) = plans[keys[0]]
        # Check the full union for swaps, including any skew at either end.
        yield task, (job, key, min(start, job['first_feed']), max(end, job['ended_at']))


def _same_retry_series(conn, job, finished, title):
    """A printer-only launch can also supersede the last cloud plan."""
    intervening = conn.execute("""
        SELECT j.task, j.name, j.file_title, f.tray_uuid, a.slot
        FROM spool_print_jobs j JOIN spool_print_feeds f ON f.job_id=j.id
        LEFT JOIN ams_print_slots a ON a.job_id=j.id AND a.tray_uuid=f.tray_uuid
        WHERE j.id<? AND f.timestamp>?""", (job['id'], finished))
    for other in intervening:
        label = _title(other['name'] or other['file_title'])
        if (other['task'] or (label and label != title) or other['slot'] != job['slot']
                or other['tray_uuid'] != job['tray_uuid']):
            return False
    return True


def _repeat_plan(conn, job, plans, conflicts):
    """Local retries can be missing from the cloud entirely. Never reuse by name alone."""
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    if _seconds(now, job['ended_at']) < 120:
        return None  # Let delayed cloud records arrive first.
    choices = []
    for key, (task, (_, started, finished)) in plans.items():
        if key in conflicts or set(task.get('ams_grams', {})) != {job['slot']}:
            continue
        if task['repeat_before'] and task['repeat_before'] <= job['ended_at']:
            continue
        if _seconds(job['first_feed'], finished) < 30:
            continue
        choices.append((task, started, finished))
    if len(choices) != 1:
        logger.debug("Stopped print #%d: %d eligible preceding plates", job['id'], len(choices))
        return None
    task, started, finished = choices[0]
    # The source supplies only a plate weight. The roll to debit is the
    # one actually observed throughout the retry, never the source roll.
    if not _same_mount(conn, job['id'], job['slot'], job['tray_uuid'], job['first_feed'], job['ended_at']):
        logger.info("Stopped print #%d: no continuous mount during retry", job['id'])
        return None
    label = _title(job['name'] or job['file_title'])
    title = _title(task['title'])
    if (label and label != title) or not _same_retry_series(conn, job, finished, title):
        return None
    # A reconnect between attempts can split one mount into two. Require
    # positive evidence of the same roll during the source print for an
    # unnamed retry. A real removal or another occupant breaks the series.
    mounts = conn.execute("""SELECT tray_uuid, mounted_at, removed_at, interrupted
        FROM ams_slot_mounts WHERE slot=? AND mounted_at<=?
        AND (removed_at IS NULL OR removed_at>?)""",
        (job['slot'], job['first_feed'], started)).fetchall()
    if any(m['tray_uuid'] != job['tray_uuid'] or
           (m['removed_at'] and m['removed_at'] <= job['first_feed'] and not m['interrupted'])
           for m in mounts):
        logger.info("Stopped print #%d: slot changed before retry", job['id'])
        return None
    mg = _milligrams(task['ams_grams'][job['slot']])
    if not mg or not _usage_mg(job, mg):
        return None
    conn.execute("""INSERT INTO print_repeat_plans(job_id,slot,tray_uuid,title,started_at,planned_mg)
                    VALUES(?,?,?,?,?,?)""",
                 (job['id'], job['slot'], job['tray_uuid'], task['title'], started, mg))
    if not label and not any(m['mounted_at'] <= finished for m in mounts):
        logger.info("Stopped print #%d: previous roll unknown, awaiting confirmation", job['id'])
        return None
    # Only save a plate name when independently identified or confirmed.
    return _repeat_match(job, job['slot'], mg, task['title'] if label else None)


def _repeat_match(job, slot, planned_mg, title):
    # One local estimate per attempt. Never consume the original ledger key.
    task = dict(ams_grams={slot: planned_mg / 1000}, title=title, cancelled=True)
    return task, (job, 'local-repeat-' + str(job['id']), job['first_feed'], job['ended_at'])


def confirm_plan(conn, entry, record_level):
    row = conn.execute("""SELECT j.*, p.title, p.slot, p.planned_mg, f.timestamp AS first_feed
                          FROM print_repeat_plans p JOIN spool_print_jobs j ON j.id=p.job_id
                          JOIN spool_print_feeds f ON f.job_id=j.id AND f.tray_uuid=p.tray_uuid
                          WHERE j.id=? AND j.open=0""", (entry['job_id'],)).fetchone()
    if not row:
        return False
    task, match = _repeat_match(row, row['slot'], row['planned_mg'], row['title'])
    if not apply_ams_estimates(conn, task, match, record_level):
        return False
    conn.execute("UPDATE spool_print_jobs SET name=? WHERE id=?", (row['title'], row['id']))
    return True


def _log_pending(job, plans, count):
    """Keep device IDs, task IDs, filenames and credentials out of diagnostics."""
    nearest = min(plans.values(), key=lambda p: abs(_seconds(job['ended_at'], p[1][2])), default=None)
    detail = 'no interrupted plans'
    if nearest:
        task, (key, start, end) = nearest
        detail = ('feed-start=%ds stop-end=%ds same_id=%s same_title=%s plan_g=%s' % (
            _seconds(job['first_feed'], start), _seconds(job['ended_at'], end),
            job['task'] == key, _title(job['name']) == _title(task.get('title')),
            task.get('ams_grams', task.get('grams'))))
    logger.info("Stopped print #%s pending: slot=%s gap=%s id_present=%s name_present=%s matches=%d; %s",
                job['id'], job['slot'], bool(job['interrupted']), bool(job['task']), bool(job['name']), count, detail)


def _usage_mg(job, planned):
    if job['terminal_state'] in STOPPED:
        return (planned * job['progress'] + 50) // 100
    return planned


def _adjusted(conn, job_id, uid):
    return conn.execute("SELECT 1 FROM print_usage_adjustments WHERE job_id=? AND tray_uuid=?",
                        (job_id, uid)).fetchone() is not None


def apply_external_estimate(conn, task, match, record_level):
    """Debit exactly one locally observed roll for a verified, external-only task."""
    used_mg = _milligrams(task.get("grams"))
    if not used_mg:
        return False
    job, task_id, started, finished = match
    rolls = conn.execute("""SELECT s.* FROM spool_print_feeds f LEFT JOIN spools s ON s.tray_uuid = f.tray_uuid
                            WHERE f.job_id = ?""", (job["id"],)).fetchall()
    if len(rolls) != 1:
        return False
    roll = rolls[0]
    if task.get('cancelled') and roll['is_rfid']:
        return False
    used_mg = _usage_mg(job, used_mg)
    if not used_mg or _adjusted(conn, job['id'], roll['tray_uuid']):
        return False
    known_level = roll["manual_remaining_grams"] is not None or (
        roll["manual_remain_percent"] is not None and (roll["manual_spool_weight"] or roll["spool_weight"]))
    if (roll["source"] != "external" or not known_level
            or conn.execute("SELECT 1 FROM ams_print_slots WHERE job_id=?", (job['id'],)).fetchone()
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


def _same_mount(conn, job_id, slot, uid, started, finished):
    span = conn.execute("""SELECT * FROM ams_slot_mounts WHERE slot=? AND mounted_at<=?
                           AND (removed_at IS NULL OR removed_at>?) ORDER BY id""",
                        (slot, finished, started)).fetchall()
    if (not span or span[0]['mounted_at'] > started
            or (span[-1]['removed_at'] is not None and span[-1]['removed_at'] <= finished)
            or any(m['tray_uuid'] != uid for m in span)):
        return False
    if len(span) == 1:
        return True
    observed = conn.execute("""SELECT confirmed_at FROM ams_print_slots
                               WHERE job_id=? AND slot=? AND tray_uuid=?""", (job_id, slot, uid)).fetchone()
    return bool(observed and observed[0] and all(m['interrupted'] and m['removed_at'] <= observed[0]
                                                for m in span[:-1]))


def apply_ams_estimates(conn, task, match, record_level):
    """Debit each mapped slot only with one observed physical occupant throughout the print."""
    amounts = task.get("ams_grams")
    if not isinstance(amounts, dict) or not amounts:
        return 0
    job, task_id, started, finished = match
    if conn.execute("""SELECT 1 FROM ams_print_estimates WHERE (job_id=? AND cloud_task!=?)
                       OR (cloud_task=? AND job_id!=?) LIMIT 1""", (job["id"], task_id, task_id, job["id"])).fetchone():
        return 0
    feeds = conn.execute("SELECT * FROM ams_print_slots WHERE job_id=?", (job["id"],)).fetchall()
    if any(feed["interrupted"] for feed in feeds):
        return 0
    if task.get("single_slot_fallback") or task.get("cancelled"):
        # A whole-job total must agree with the sole confirmed spool and slot, including external feeds.
        count = conn.execute("SELECT count(*) FROM spool_print_feeds WHERE job_id=?", (job["id"],)).fetchone()[0]
        if count != 1 or len(feeds) != 1 or len(amounts) != 1:
            return 0
    applied = 0
    for slot, grams in amounts.items():
        used = _usage_mg(job, _milligrams(grams))
        if type(slot) is not int or not 0 <= slot < 16 or not used:
            continue
        observed = [f for f in feeds if f["slot"] == slot]
        if len(observed) != 1 or not started <= observed[0]["timestamp"] <= finished:
            continue
        uid = observed[0]["tray_uuid"]
        roll = conn.execute("SELECT * FROM spools WHERE tray_uuid=? AND source='ams' AND is_rfid=0", (uid,)).fetchone()
        if not roll or _adjusted(conn, job['id'], uid):
            continue
        if not _same_mount(conn, job['id'], slot, uid, started, finished):
            continue
        # A manually weighed/replaced roll supersedes older jobs. The job's weight still belongs in its history.
        known_percent = roll["manual_remain_percent"] is not None or (roll["remain_percent"] or 0) > 0
        known_level = roll["manual_remaining_grams"] is not None or (
            known_percent and (roll["manual_spool_weight"] or roll["spool_weight"] or 0) > 0)
        debit = bool(known_level and roll["ams_baseline_at"] and roll["ams_baseline_at"] <= started)
        if debit:
            # A physical remount, including a manual restoration, breaks continuity.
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
            record_level(conn, roll, updated, datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                         job_name=job["name"] or task.get('title') or f"Print #{job['id']}")
        applied += 1
    return applied


class PrintUsageRecorder:
    _NO_SAMPLE = object()

    def __init__(self, get_conn, lock):
        self.get_conn = get_conn
        self.lock = lock
        self.reset_connection()

    def reset_connection(self):
        self.state = None
        self.saw_feed = False
        self.recent_idle = None
        self._reset_job()

    def _reset_job(self):
        self.job = {}
        self.progress = self._NO_SAMPLE
        self.recorded_feed = None

    @classmethod
    def _sample(cls, value):
        # The printer may reset mc_percent to zero on cancellation. Never
        # substitute 99% for 100%, which gives no evidence of a partial job.
        if isinstance(value, str) and len(value) <= 3 and value.isascii() and value.isdecimal():
            value = int(value)
        if type(value) is not int or not 1 <= value <= 100:
            return cls._NO_SAMPLE
        return value if value < 100 else None

    @staticmethod
    def _close(conn, current, state, progress):
        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        conn.execute("""UPDATE spool_print_jobs SET open=0, terminal_state=?, progress=?, ended_at=?
                        WHERE id=?""", (state, progress, now, current["id"]))

    def observe(self, report, tray_now):
        state = report.get("gcode_state")
        ams = report.get("ams")
        if isinstance(ams, dict) and "tray_now" in ams:
            self.saw_feed = True
        sample = self._sample(report.get("mc_percent"))
        details = {}
        for key, field in (("subtask_id", "task"), ("gcode_start_time", "start_time"),
                           ("subtask_name", "name")):
            value = _identifier(report.get(key))
            if value:
                details[field] = value
        file_title = _file_title(report.get('gcode_file'))
        if file_title and (state or self.state) in ('RUNNING', 'PREPARE', 'PAUSE'):
            details['file_title'] = file_title

        if state in STOPPED or state in ("FINISH", "IDLE", "PREPARE"):
            if state != self.state:
                with self.lock, closing(self.get_conn()) as conn, conn:
                    current = conn.execute("SELECT * FROM spool_print_jobs WHERE open=1").fetchone()
                    if current:
                        # A reconnect may reveal the end of an entirely different job.
                        terminal = state
                        if state not in ("IDLE", "PREPARE") and self._changed_job(dict(current), details):
                            terminal = None
                        progress = current["progress"]
                        if terminal in STOPPED and sample is not self._NO_SAMPLE:
                            progress = sample
                        self._close(conn, current, terminal, progress)
                        self.recent_idle = current['id'] if terminal == 'IDLE' else None
                    elif state in STOPPED and self.state == 'IDLE' and self.recent_idle:
                        # Some devices send IDLE immediately before FAILED. Only
                        # upgrade the same transition, never a previous print.
                        last = conn.execute("SELECT * FROM spool_print_jobs WHERE id=? AND terminal_state='IDLE'",
                                            (self.recent_idle,)).fetchone()
                        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                        if (last and 0 <= _seconds(now, last['ended_at']) <= 30
                                and not self._changed_job(dict(last), details)):
                            self._close(conn, last, state, last['progress'] if sample is self._NO_SAMPLE else sample)
                        self.recent_idle = None
                self._reset_job()
            self.state = state
            if state != "PREPARE":
                return

        if self._changed_job(self.job, details):
            self._reset_job()
        metadata_changed = any(value != self.job.get(key) for key, value in details.items())
        self.job.update(details)
        if state:
            self.state = state
            self.recent_idle = None
        if self.state not in ("RUNNING", "PAUSE"):
            return
        progress_changed = sample is not self._NO_SAMPLE and sample != self.progress
        if progress_changed:
            self.progress = sample
        # A delta can contain only mc_percent. Persist it even while paused
        # or unloaded, but only associate a feed while actually running.
        inventory = (isinstance(ams, dict) and "ams" in ams) or "vir_slot" in report or "vt_tray" in report
        selected = self.saw_feed and (tray_now == 254 or 0 <= tray_now < 16)
        if not selected:
            self.recorded_feed = None
        observe_feed = self.state == "RUNNING" and selected and (tray_now != self.recorded_feed or inventory)
        if not (progress_changed or metadata_changed or observe_feed):
            return
        with self.lock, closing(self.get_conn()) as conn, conn:
            current = conn.execute("SELECT * FROM spool_print_jobs WHERE open=1").fetchone()
            if current and self._changed_job(dict(current), self.job):
                self._close(conn, current, None, current["progress"])
                current = None
            if current:
                # A sparse report after reconnect may omit task identifiers.
                # Restore them so a later job change clears the cached sample.
                for field in ("task", "start_time", "name", "file_title"):
                    if current[field]:
                        self.job.setdefault(field, current[field])
                if self.progress is self._NO_SAMPLE:
                    self.progress = current["progress"]
            values = tuple(self.job.get(key) for key in ("task", "start_time", "name", "file_title"))
            progress = self.progress if self.progress is not self._NO_SAMPLE else None
            if current and (progress != current["progress"] or any(value != current[k] for k, value in self.job.items())):
                conn.execute("""UPDATE spool_print_jobs SET task=?, start_time=?, name=?, file_title=?,
                                progress=? WHERE id=?""", (*values, progress, current["id"]))
            if not observe_feed:
                return
            if tray_now == 254:
                roll = conn.execute("SELECT tray_uuid FROM spools WHERE source = 'external' AND is_active = 1").fetchone()
            else:
                roll = conn.execute("""SELECT tray_uuid FROM spools WHERE source = 'ams' AND is_active = 1
                                       AND last_ams_unit = ? AND last_tray_slot = ?""", divmod(tray_now, 4)).fetchone()
            if roll is None:
                self.recorded_feed = None
                return
            if current is None:
                job_id = conn.execute("""INSERT INTO spool_print_jobs (task, start_time, name, file_title, progress)
                                         VALUES (?, ?, ?, ?, ?)""", (*values, progress)).lastrowid
            else:
                job_id = current["id"]
            # On a multicolor print, record each roll once even if the printer switches back.
            now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            if tray_now != 254:
                conn.execute("""INSERT INTO ams_print_slots(job_id,slot,tray_uuid,timestamp)
                                VALUES(?,?,?,?) ON CONFLICT DO NOTHING""", (job_id, tray_now, roll["tray_uuid"], now))
            if not conn.execute("SELECT 1 FROM spool_print_feeds WHERE job_id = ? AND tray_uuid = ?",
                                (job_id, roll["tray_uuid"])).fetchone():
                conn.execute("INSERT INTO spool_print_feeds (job_id, tray_uuid, timestamp) VALUES (?, ?, ?)",
                             (job_id, roll["tray_uuid"], now))
        self.recorded_feed = tray_now

    @staticmethod
    def _changed_job(current, details):
        for key in ("task", "start_time"):
            if current.get(key) and details.get(key) and current[key] != details[key]:
                return True
        return bool(current.get("name") and details.get("name") and current["name"] != details["name"]
                    and not any(current.get(key) and current[key] == details.get(key) for key in ("task", "start_time")))

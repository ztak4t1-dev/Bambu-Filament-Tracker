#!/usr/bin/env python3
"""
Filament Tracker - SQLite database, Flask web server, AMS data processing.

Tracks all filament spools that have ever been loaded into the AMS.
Provides a local-network web UI for monitoring filament inventory.

Can run standalone (connects directly to Bambu MQTT), or be loaded as a
module by Bambu Progress Notification's server to share a single MQTT connection.

Standalone usage:
    python3 filament_tracker.py              # live mode (connects to MQTT)
    python3 filament_tracker.py --test       # test mode (mock data, no MQTT)

As a module (loaded by Bambu Progress Notification):
    from filament_tracker import FilamentTracker
    tracker = FilamentTracker(bridge=mqtt_client, ...)
    mqtt_client.on_ams_data(tracker.update_ams_data)
    tracker.start()
"""

import json
import os
import re
import signal
import socket
import sqlite3
import sys
import time
import logging
import math
import hmac
import threading
import random
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List

from flask import Flask, render_template, jsonify, request
from bambu_mqtt import tray_identifiers, tray_profile
from filament_brands import FILAMENT_BRANDS
from filament_profiles import lookup_profile, studio_default_k
import spool_print_usage

logger = logging.getLogger(__name__)

_SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
_DATA_DIR = os.environ.get('FILAMENT_TRACKER_DATA_DIR', _SERVER_DIR)
DB_PATH = os.path.join(_DATA_DIR, 'filament_tracker.db')
TEST_DB_PATH = os.path.join(_DATA_DIR, 'filament_tracker_test.db')

# Prefix used for synthetic IDs (non-RFID spools)
SYNTHETIC_ID_PREFIX = "NORFID_"
DEFAULT_UNTAGGED_WEIGHT_G = 1000


class FilamentTracker:
    """Manages filament spool tracking with SQLite persistence and a Flask web UI."""

    def __init__(self, bridge=None, port=5000, host='0.0.0.0',
                 low_alert_grams=150, low_alert_fcm=True, test_mode=False,
                 api_key=''):
        self.bridge = bridge
        # Notifications can replace self.bridge later. Keep the original MQTT owner
        # so that a resync always targets the connection feeding this inventory.
        self._sync_client = bridge if not test_mode and all(
            callable(getattr(bridge, method, None)) for method in ('sync_status', 'request_sync')
        ) else None
        self._calibrations = getattr(bridge, 'calibration_profiles', None)
        self.port = port
        self.host = host
        self.low_alert_grams = low_alert_grams
        self.low_alert_fcm = low_alert_fcm
        self.test_mode = test_mode
        self.api_key = api_key
        self._active_alerts: List[Dict] = []
        self._dismissed_alerts = set()
        self._ams_info: Dict[int, Dict] = {}  # per-unit: temp, humidity, tray_count
        self._tray_mask = None
        # Last paired percentage and temperature by AMS unit, model and level.
        self._humidity_samples = {}
        self._tray_now: int = -1  # global tray index currently in use (-1 = none)
        self._external_reported = False
        self._live_external = {}
        self._db_lock = threading.Lock()
        self.db_path = TEST_DB_PATH if test_mode else DB_PATH

        if not test_mode:
            self._cleanup_test_db()

        self._init_db()
        with closing(self._get_conn()) as conn:
            self._external_inventory_matched = self._external_matches(self._mounted_external(conn))
        self._app = self._create_flask_app()
        self._print_usage = spool_print_usage.PrintUsageRecorder(self._get_conn, self._db_lock)
        self.usage_refresh = threading.Event()
        if bridge and hasattr(bridge, 'on_report'):
            bridge.on_report(self._observe_print)
            if hasattr(bridge, 'on_report_gap'):
                bridge.on_report_gap(self._reset_live_state)
            if hasattr(bridge, 'on_connect'):
                bridge.on_connect(self._reset_connection)
        if bridge and hasattr(bridge, 'on_external_spool'):
            bridge.on_external_spool(self.update_external_spool)

        if self.test_mode:
            self._generate_test_data()

    # =========================================================================
    # Database
    # =========================================================================

    def _init_db(self):
        with self._db_lock, closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS spools (
                    tray_uuid       TEXT PRIMARY KEY,
                    tag_uid         TEXT,
                    material_type   TEXT NOT NULL,
                    color_hex       TEXT NOT NULL,
                    color_names     TEXT,
                    spool_weight    INTEGER NOT NULL,
                    remain_percent  INTEGER DEFAULT 0,
                    filament_name   TEXT,
                    sub_brand       TEXT,
                    diameter        REAL DEFAULT 1.75,
                    nozzle_temp_min INTEGER,
                    nozzle_temp_max INTEGER,
                    bed_temp        INTEGER,
                    drying_temp     INTEGER,
                    drying_time     INTEGER,
                    first_seen      TEXT NOT NULL,
                    last_seen       TEXT NOT NULL,
                    last_ams_unit   INTEGER,
                    last_tray_slot  INTEGER,
                    is_active       INTEGER DEFAULT 1,
                    low_alert_sent  INTEGER DEFAULT 0,
                    notes           TEXT,
                    custom_name     TEXT,
                    is_rfid         INTEGER DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS usage_history (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    tray_uuid       TEXT NOT NULL,
                    timestamp       TEXT NOT NULL,
                    remain_percent  INTEGER NOT NULL,
                    remaining_grams INTEGER NOT NULL,
                    job_name        TEXT,
                    FOREIGN KEY (tray_uuid) REFERENCES spools(tray_uuid)
                );

                CREATE TABLE IF NOT EXISTS spool_mount_events (
                    id INTEGER PRIMARY KEY,
                    tray_uuid TEXT NOT NULL REFERENCES spools(tray_uuid),
                    event_type TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS spool_mount_history ON spool_mount_events(tray_uuid, id);

                CREATE TABLE IF NOT EXISTS filament_brands (
                    name TEXT PRIMARY KEY COLLATE NOCASE NOT NULL
                );
            """)
            conn.executemany("INSERT OR IGNORE INTO filament_brands(name) VALUES (?)",
                             ((name,) for name in FILAMENT_BRANDS))
            # Add columns if upgrading from older schema
            _MIGRATION_COLUMNS = {
                "is_rfid": "INTEGER DEFAULT 1",
                "reported_tray_uuid": "TEXT",
                "registration": "TEXT",
                "weight_offset": "INTEGER DEFAULT 0",
                "source": "TEXT NOT NULL DEFAULT 'ams'",
                "external_pending": "TEXT",
                "manual_spool_weight": "INTEGER",
                "manual_remain_percent": "INTEGER",
                "external_used_mg": "INTEGER NOT NULL DEFAULT 0",
                "external_baseline_at": "TEXT",
                "external_weight_default": "INTEGER NOT NULL DEFAULT 0",
                "manual_remaining_grams": "INTEGER",
                "ams_baseline_at": "TEXT",
                "ams_used_mg": "INTEGER NOT NULL DEFAULT 0",
                "manual_manufacturer": "TEXT",
                "manual_material_type": "TEXT",
                "manual_color_hex": "TEXT",
                "filament_profile_id": "TEXT",
                "pressure_advance_k": "REAL",
                "calibration_index": "INTEGER",
            }
            existing = {row[1] for row in conn.execute("PRAGMA table_info(spools)")}
            for col, col_type in _MIGRATION_COLUMNS.items():
                if col not in existing:
                    conn.execute(f"ALTER TABLE spools ADD COLUMN {col} {col_type}")
            if 'reported_tray_uuid' not in existing:
                # Older tagged AMS rows used the printer's UUID as the inventory key.
                conn.execute("""UPDATE spools SET reported_tray_uuid=UPPER(tray_uuid)
                                WHERE source='ams' AND is_rfid=1 AND tray_uuid NOT LIKE 'RFID_%'""")
            conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS mounted_external ON spools(source)
                            WHERE source = 'external' AND is_active = 1""")
            if 'manual_remain_percent' not in existing:
                # Earlier external rows stored manual estimates in the only percentage column.
                conn.execute("""UPDATE spools SET manual_remain_percent = remain_percent, remain_percent = NULL
                                WHERE source = 'external'""")
            history_columns = {row[1] for row in conn.execute("PRAGMA table_info(usage_history)")}
            if 'is_placeholder' not in history_columns:
                conn.execute("ALTER TABLE usage_history ADD COLUMN is_placeholder INTEGER NOT NULL DEFAULT 0")
                # The old AMS non-RFID path manufactured a 100% sample on insertion.
                # Keep its bytes for historical compatibility but exclude it from observations.
                conn.execute("""UPDATE usage_history SET is_placeholder = 1 WHERE remain_percent = 100
                                AND tray_uuid IN (SELECT tray_uuid FROM spools WHERE source='ams' AND is_rfid=0)""")
                conn.execute("UPDATE spools SET remain_percent = NULL WHERE source='ams' AND is_rfid=0 AND remain_percent=100")
            if 'external_baseline_at' not in existing:
                # The previous version only wrote observed or manually entered levels, never print estimates.
                # With no historical level, use this migration as the earliest safe reconciliation point.
                now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                conn.execute("""UPDATE spools SET external_baseline_at = COALESCE(
                                (SELECT MAX(timestamp) FROM usage_history h WHERE h.tray_uuid = spools.tray_uuid
                                 AND h.is_placeholder = 0), ?) WHERE source = 'external'
                                AND manual_remain_percent IS NOT NULL""", (now,))
            if 'ams_baseline_at' not in existing:
                # Older AMS records never recorded physical slot occupancy across a print.
                now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                conn.execute("""UPDATE spools SET ams_baseline_at=?
                                WHERE source='ams' AND is_rfid=0 AND (manual_remain_percent IS NOT NULL OR
                                (remain_percent>0 AND COALESCE(manual_spool_weight,spool_weight,0)>0))""", (now,))
            spool_print_usage.install(conn)

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _cleanup_test_db(self):
        """Delete the test database file on exit."""
        try:
            if os.path.exists(TEST_DB_PATH):
                os.remove(TEST_DB_PATH)
                logger.info("Filament Tracker: test database cleaned up")
        except Exception as e:
            logger.error(f"Failed to clean up test database: {e}")

    @staticmethod
    def _mounted_external(conn):
        return conn.execute("SELECT * FROM spools WHERE source = 'external' AND is_active = 1").fetchone()

    @staticmethod
    def _mounted_ams(conn, ams_id, tray_id):
        return conn.execute("""SELECT * FROM spools WHERE source='ams' AND is_active=1
                               AND last_ams_unit=? AND last_tray_slot=?""", (ams_id, tray_id)).fetchone()

    @staticmethod
    def _different_tag(current, report):
        return any(report.get(key) and current[key] and str(current[key]).strip('0')
                   and current[key].upper() != report[key] for key in ('reported_tray_uuid', 'tag_uid'))

    @staticmethod
    def _correct_registration(conn, current):
        """Hide only an untouched automatic registration corrected before first use.

        Keep the row, level reading and mount ledger for auditing. A roll with
        edits, a remount, multiple measurements or a print always stays visible.
        """
        if current is not None and current['registration'] == 'auto':
            conn.execute("""UPDATE spools SET registration='superseded' WHERE tray_uuid=?
                            AND NOT EXISTS (SELECT 1 FROM spool_print_feeds WHERE tray_uuid=spools.tray_uuid)
                            AND (SELECT COUNT(*) FROM usage_history WHERE tray_uuid=spools.tray_uuid)<=1""",
                         (current['tray_uuid'],))

    @staticmethod
    def _profile_delta(previous, fields):
        values = dict(fields)
        previous = dict(previous) if previous is not None else {}
        material_changed = ('material_type' in values and previous.get('material_type')
                            and values['material_type'] != previous['material_type'])
        preset_changed = ('filament_profile_id' in values and previous.get('filament_profile_id') is not None
                          and values['filament_profile_id'] != previous.get('filament_profile_id'))
        if material_changed or preset_changed:
            if material_changed:
                values.setdefault('filament_profile_id', None)
            for key in ('filament_name', 'sub_brand', 'pressure_advance_k', 'calibration_index'):
                values.setdefault(key, None)
            for key in ('nozzle_temp_min', 'nozzle_temp_max', 'bed_temp', 'drying_temp', 'drying_time'):
                values.setdefault(key, None)
        elif ('calibration_index' in values and previous.get('calibration_index') is not None
              and values['calibration_index'] != previous.get('calibration_index')):
            values.setdefault('pressure_advance_k', None)
        return values

    @staticmethod
    def _update_reported_fields(conn, tray_uuid, fields):
        if not fields:
            return
        previous = conn.execute("SELECT * FROM spools WHERE tray_uuid=?", (tray_uuid,)).fetchone()
        values = FilamentTracker._profile_delta(previous, fields)
        if values.pop('zero_without_weight', False):
            weight = conn.execute("SELECT spool_weight FROM spools WHERE tray_uuid = ?", (tray_uuid,)).fetchone()
            if weight and weight[0] > 0:
                values['remain_percent'] = 0
        if not values:
            return
        for key in ('material_type', 'color_hex'):
            if key in values:
                values[key] = values[key] or ''
        if 'spool_weight' in values:
            values['spool_weight'] = values['spool_weight'] or 0
        assignments = ', '.join(f'{key} = ?' for key in values)
        conn.execute(f'UPDATE spools SET {assignments} WHERE tray_uuid = ?', (*values.values(), tray_uuid))

    def _record_level(self, conn, before, after, now, job_name=None):
        """Record one effective level reading per change within the inventory transaction."""
        current = self._spool_to_dict(after)
        percent, grams = current['remain_percent'], current['remaining_grams']
        if percent is None and grams is None:
            return
        if before is not None:
            previous = self._spool_to_dict(before)
            if (percent, grams) == (previous['remain_percent'], previous['remaining_grams']):
                return
        state = getattr(self.bridge, 'state', None)
        job = job_name
        if not job and state and current['is_active'] and getattr(state, 'gcode_state', None) in ('RUNNING', 'PAUSE'):
            slot = None
            if current['source'] == 'external':
                slot = 254
            elif current['last_ams_unit'] is not None and current['last_tray_slot'] is not None:
                slot = current['last_ams_unit'] * 4 + current['last_tray_slot']
            if self._confirmed_feed() == slot:
                job = state.job_name or None
        # -1 represents unknown in older, NOT NULL history schemas.
        conn.execute("""INSERT INTO usage_history (tray_uuid, timestamp, remain_percent, remaining_grams, job_name)
                        VALUES (?, ?, ?, ?, ?)""",
                     (current['tray_uuid'], now, percent if percent is not None else -1,
                      grams if grams is not None else -1, job))

    @staticmethod
    def _unmount_external(conn, row, now):
        if row is not None:
            conn.execute("UPDATE spools SET is_active = 0, external_pending = NULL WHERE tray_uuid = ?",
                         (row["tray_uuid"],))
            conn.execute("INSERT INTO spool_mount_events (tray_uuid, event_type, timestamp) VALUES (?, 'unmounted', ?)",
                         (row["tray_uuid"], now))

    def _mount_external(self, conn, current, metadata, now, target=None, pending=None, automatic=True):
        """Move the holder to one inventory roll in the caller's transaction."""
        self._unmount_external(conn, current, now)
        pending_json = json.dumps(pending) if pending else None
        if target:
            tray_uuid = target['tray_uuid']
            conn.execute("""UPDATE spools SET is_active = 1, last_seen = ?, external_pending = ?, registration=NULL,
                            last_ams_unit=NULL, last_tray_slot=NULL
                            WHERE tray_uuid = ?""", (now, pending_json, tray_uuid))
            if current and current['is_rfid'] and not pending:
                # The operator matched this specific physical mount to a saved roll.
                conn.execute("""UPDATE spools SET reported_tray_uuid=?, tag_uid=?, is_rfid=1
                                WHERE tray_uuid=?""", (current['reported_tray_uuid'], current['tag_uid'], tray_uuid))
        else:
            tray_uuid = 'EXTERNAL_' + uuid.uuid4().hex
            default_weight = not metadata.get('is_rfid')
            # Legacy spools tables require values for type, color and nominal weight.
            # Empty strings and zero represent unreported fields for this source.
            conn.execute("""INSERT INTO spools
                (tray_uuid, source, material_type, color_hex, spool_weight, remain_percent, diameter,
                 first_seen, last_seen, is_active, is_rfid, external_pending, manual_spool_weight,
                 manual_remain_percent, external_baseline_at, external_weight_default)
                VALUES (?, 'external', ?, ?, 0, NULL, NULL, ?, ?, 1, ?, ?, ?, ?, ?, ?)""",
                (tray_uuid, metadata.get('material_type') or '', metadata.get('color_hex') or '',
                 now, now, int(not default_weight), pending_json, DEFAULT_UNTAGGED_WEIGHT_G if default_weight else None,
                 100 if default_weight else None, now if default_weight else None, int(default_weight)))
            if automatic:
                conn.execute("UPDATE spools SET registration='auto' WHERE tray_uuid=?", (tray_uuid,))
            self._update_reported_fields(conn, tray_uuid, metadata)
            self._record_level(conn, None, self._mounted_external(conn), now)
        conn.execute("INSERT INTO spool_mount_events (tray_uuid, event_type, timestamp) VALUES (?, 'mounted', ?)",
                     (tray_uuid, now))
        return tray_uuid

    def update_external_spool(self, changes, tray_now):
        """Persist X1C holder deltas. Selecting the AMS does not remove the external roll."""
        selected = str(tray_now) == '254' if tray_now is not None else self._tray_now == 254
        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        with self._db_lock, closing(self._get_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._mounted_external(conn)
            identity = ('material_type', 'color_hex')
            profile_id = 'filament_profile_id'
            # Keep the printer's report independent of the locally selected inventory roll.
            if changes is not None:
                self._external_reported = True
                live = self._live_external
                preset_change = changes.get(profile_id) and changes[profile_id] != live.get(profile_id)
                identity_change = any(changes.get(k) and live.get(k) and changes[k] != live[k] for k in identity)
                if identity_change and not preset_change:
                    live = {}
                self._live_external = {**live, **self._profile_delta(live, changes)}
            changes = dict(changes or {})
            cleared = all(key in changes and changes[key] is None for key in identity)
            if cleared:
                self._live_external = {}
                self._external_inventory_matched = False
                self._unmount_external(conn, current, now)
                return
            if current is None:
                if (any(changes.get(key) for key in identity) or changes.get('is_rfid')
                        or (selected and not self._external_reported)):
                    self._external_inventory_matched = True
                    self._mount_external(conn, None, self._live_external, now)
                return

            pending = json.loads(current['external_pending'] or '{}')
            # Rows from the previous schema already store their predecessor's material/color.
            # An archived roll stays separate from live settings until the printer matches it.
            verifying = [key for key in pending if pending[key] != (current[key] or None)]
            if verifying:
                if not all(self._live_external.get(k) == current[k] if current[k] else
                           self._live_external.get(k) and self._live_external[k] != pending[k] for k in verifying):
                    self._external_inventory_matched = False
                    return
                for key in verifying:
                    del pending[key]
                # Only the confirming report can attribute physical readings to this roll.
                # Older cached values may still describe the spool that just came off.
                for key in ('is_rfid', 'reported_tray_uuid', 'tag_uid', 'spool_weight', 'remain_percent', 'zero_without_weight'):
                    if key not in changes:
                        self._live_external.pop(key, None)
                changes = dict(self._live_external)
            self._external_inventory_matched = True

            # Explicitly registering a new roll accepts its next material and color updates.
            conflict = self._different_tag(current, changes)
            preset_change = changes.get(profile_id) and changes[profile_id] != current[profile_id]
            for key in identity:
                if key not in changes:
                    continue
                if key in pending:
                    del pending[key]
                elif changes[key] and current[key] and changes[key] != current[key]:
                    if key == 'color_hex' or not preset_change:
                        conflict = True
            if conflict:
                self._live_external = dict(changes)
                self._mount_external(conn, current, changes, now)
                return
            # A sparse first report can arrive before the tag. Retire only the automatic
            # starting weight; a weight explicitly saved by the user remains authoritative.
            if current['external_weight_default'] and changes.get('is_rfid'):
                conn.execute("""UPDATE spools SET manual_spool_weight=NULL, manual_remain_percent=NULL,
                                external_used_mg=0, external_baseline_at=NULL, external_weight_default=0
                                WHERE tray_uuid=?""", (current['tray_uuid'],))
            self._update_reported_fields(conn, current['tray_uuid'], changes)
            conn.execute("UPDATE spools SET last_seen = ?, external_pending = ? WHERE tray_uuid = ?",
                         (now, json.dumps(pending) if pending else None, current['tray_uuid']))
            if changes:
                self._record_level(conn, current, self._mounted_external(conn), now)

    def _external_matches(self, mounted):
        if mounted is None:
            return False
        pending = json.loads(mounted['external_pending'] or '{}')
        if any(pending[k] != (mounted[k] or None) for k in pending):
            return False
        return all(not self._live_external.get(k) or not mounted[k] or self._live_external[k] == mounted[k]
                   for k in ('material_type', 'color_hex', 'filament_profile_id'))

    @staticmethod
    def _move_balance(conn, target, destination):
        """Carry the exact baseline and fractional usage when a stored roll changes feed."""
        if target['source'] == destination:
            return
        if destination == 'ams':
            transfer = """ams_used_mg=external_used_mg, ams_baseline_at=external_baseline_at,
                          external_used_mg=0, external_baseline_at=NULL"""
        else:
            transfer = """external_used_mg=ams_used_mg, external_baseline_at=ams_baseline_at,
                          ams_used_mg=0, ams_baseline_at=NULL"""
        conn.execute(f"""UPDATE spools SET source=?, external_pending=NULL, external_weight_default=0,
                         {transfer} WHERE tray_uuid=?""", (destination, target['tray_uuid']))

    @staticmethod
    def _insert_ams_roll(conn, uid, unit, slot, tagged, now, automatic):
        initial = (None, None, None) if tagged else (DEFAULT_UNTAGGED_WEIGHT_G, 100, now)
        conn.execute("""INSERT INTO spools(tray_uuid, material_type, color_hex, spool_weight, remain_percent,
                                         diameter, first_seen, last_seen, last_ams_unit, last_tray_slot, is_rfid,
                                         manual_spool_weight, manual_remain_percent, ams_baseline_at, registration)
                        VALUES (?, '', '', 0, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                     (uid, now, now, unit, slot, int(tagged), *initial, 'auto' if automatic else None))

    def _change_ams_roll(self, conn, current, target, now):
        unit, slot = current['last_ams_unit'], current['last_tray_slot']
        conn.execute("UPDATE spools SET is_active=0 WHERE tray_uuid=?", (current['tray_uuid'],))
        # Keep the live printer configuration on the slot. Manual overrides,
        # baselines and usage belong only to the chosen inventory row.
        fields = {key: current[key] for key in (
            'material_type', 'color_hex', 'color_names', 'filament_name', 'sub_brand',
            'diameter', 'nozzle_temp_min', 'nozzle_temp_max', 'bed_temp', 'drying_temp',
            'drying_time', 'filament_profile_id', 'pressure_advance_k', 'calibration_index',
            'reported_tray_uuid', 'tag_uid', 'is_rfid')}
        if target:
            uid = target['tray_uuid']
            self._move_balance(conn, target, 'ams')
            if target['is_rfid'] and not current['is_rfid']:
                # A presence-only report can precede a successful tag read.
                for key in ('is_rfid', 'tag_uid', 'reported_tray_uuid'):
                    fields.pop(key)
            if not current['material_type'] and not current['color_hex']:
                fields = {k: v for k, v in fields.items() if k in ('is_rfid', 'tag_uid', 'reported_tray_uuid')}
            conn.execute("""UPDATE spools SET is_active=1, last_seen=?, last_ams_unit=?, last_tray_slot=?,
                            registration=NULL WHERE tray_uuid=?""", (now, unit, slot, uid))
        else:
            tagged = current['is_rfid']
            uid = ('RFID_' if tagged else SYNTHETIC_ID_PREFIX) + uuid.uuid4().hex
            self._insert_ams_roll(conn, uid, unit, slot, tagged, now, automatic=False)
            if tagged:
                fields.update(spool_weight=current['spool_weight'], remain_percent=current['remain_percent'])
        self._update_reported_fields(conn, uid, fields)
        if 0 <= unit < 4:
            spool_print_usage.observe_mount(conn, unit * 4 + slot, uid, now)
        mounted = self._mounted_ams(conn, unit, slot)
        self._record_level(conn, target, mounted, now)
        return mounted

    def _confirmed_feed(self):
        return -1 if self._tray_now == 254 and not self._external_inventory_matched else self._tray_now

    def _observe_print(self, report):
        previous = self._print_usage.state
        self._print_usage.observe(report, self._confirmed_feed())
        if previous != self._print_usage.state and self._print_usage.state in spool_print_usage.STOPPED:
            self.usage_refresh.set()

    def has_pending_external_prints(self):
        with self._db_lock, closing(self._get_conn()) as conn:
            return spool_print_usage.has_pending_external(conn)

    def has_pending_prints(self):
        with self._db_lock, closing(self._get_conn()) as conn:
            return spool_print_usage.has_pending_external(conn) or spool_print_usage.has_pending_ams(conn)

    def apply_external_print_estimates(self, tasks):
        return self.apply_print_estimates(task for task in tasks if 'ams_grams' not in task)

    def apply_print_estimates(self, tasks):
        """Reconcile completed and interrupted jobs in one atomic inventory update."""
        with self._db_lock, closing(self._get_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            applied = 0
            for task, match in spool_print_usage.match_prints(conn, tasks):
                if 'ams_grams' in task:
                    count = spool_print_usage.apply_ams_estimates(conn, task, match, self._record_level)
                else:
                    count = spool_print_usage.apply_external_estimate(conn, task, match, self._record_level)
                applied += count
                if task.get('cancelled'):
                    job = match[0]
                    logger.info("Stopped print #%d matched: progress=%d%% plan=%s g recorded=%d",
                                job['id'], job['progress'], task.get('ams_grams', task.get('grams')), count)
                    if count and not job['name'] and isinstance(task.get('title'), str):
                        conn.execute("UPDATE spool_print_jobs SET name=? WHERE id=?", (task['title'], job['id']))
        if applied:
            self._refresh_alerts()
        return applied

    def _reset_live_state(self):
        # Keep the saved mounts and history. A sparse first report can contain
        # only temperatures, without the job or the currently selected feed.
        self._print_usage.reset_connection()
        with self._db_lock:
            self._tray_now = -1
            self._tray_mask = None
            self._external_reported = False
            self._live_external = {}
            self._humidity_samples.clear()
            for unit in self._ams_info.values():
                unit.update(temp=None, humidity=None, humidity_index=None)

    def _reset_connection(self):
        self._reset_live_state()
        with self._db_lock, closing(self._get_conn()) as conn, conn:
            now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            conn.execute("UPDATE ams_slot_mounts SET removed_at=?, interrupted=1 WHERE removed_at IS NULL", (now,))
            conn.execute("""UPDATE ams_print_slots SET interrupted=1, confirmed_at=NULL
                            WHERE job_id IN (SELECT id FROM spool_print_jobs WHERE open=1)""")

    # =========================================================================
    # AMS Data Processing
    # =========================================================================

    @staticmethod
    def _humidity_value(value, minimum, maximum):
        try:
            measurement = int(str(value))
        except ValueError:
            return None
        return measurement if minimum <= measurement <= maximum else None

    def _ams_environment(self, uid, info):
        """Keep an estimated percentage separate from the printer's measured value."""
        result = info.copy()
        if result.get("humidity") is not None or result.get("temp") is None:
            return result
        key = (uid, result.get("model_id"), result.get("humidity_index"))
        sample = self._humidity_samples.get(key)
        if sample:
            timestamp, temperature, percent = sample
            if time.monotonic() - timestamp <= 1800 and abs(result["temp"] - temperature) <= 1:
                result["humidity_estimate"] = percent
        return result

    def update_ams_data(self, ams_payload: dict):
        """Parse AMS data from MQTT and upsert into the database."""
        try:
            # Selection updates also arrive without the inventory array.
            if 'tray_now' in ams_payload:
                try:
                    self._tray_now = int(ams_payload['tray_now'])
                except (TypeError, ValueError):
                    self._tray_now = -1
            ams_units = ams_payload.get("ams") or []
            # A physical presence mask can arrive by itself, before the cached
            # tray profile disappears. Only the four standard AMS banks use it.
            mask = ams_payload.get("tray_exist_bits")
            if isinstance(mask, str) and re.fullmatch(r'[0-9a-fA-F]{1,8}', mask):
                mask = int(mask, 16)
            if type(mask) is not int or mask < 0:
                mask = None
            now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            # Capture per-unit environment data (temp, humidity, tray count)
            for unit in ams_units:
                uid = int(unit.get("id", 0))
                # Bambu Studio reads the AMS model from the low nibble of the hex info word.
                # Legacy X-series reports omit it for the original AMS. HT unit IDs start at 128.
                info = self._ams_info.get(uid, {"model_id": 1 if uid < 4 else None, "temp": None,
                                                "humidity": None, "humidity_index": None, "tray_count": 0}).copy()
                if "info" in unit:
                    try:
                        word = unit["info"]
                        model_id = (word if type(word) is int else int(word, 16)) & 0xF
                        if model_id:  # 0 denotes a dummy entry.
                            info["model_id"] = model_id
                    except (TypeError, ValueError):
                        pass
                if "temp" in unit:
                    try:
                        temp = float(unit["temp"])
                        info["temp"] = temp if math.isfinite(temp) else None
                    except (TypeError, ValueError):
                        info["temp"] = None
                # Unrelated MQTT deltas preserve the last report. A fresh level
                # alone must never leave the previous percentage marked as measured.
                if "humidity_raw" in unit or "humidity" in unit:
                    info["humidity"] = self._humidity_value(unit.get("humidity_raw"), 0, 100)
                if "humidity" in unit:
                    level = info["humidity_index"] = self._humidity_value(unit["humidity"], 1, 5)
                    # Learn only from paired observations, never from an estimate
                    # or a missing sensor temperature (e.g. -48.9 °C).
                    temp = info["temp"]
                    if (level and info["humidity"] is not None and "temp" in unit
                            and temp is not None and 0 <= temp <= 100):
                        key = (uid, info["model_id"], level)
                        self._humidity_samples[key] = (time.monotonic(), temp, info["humidity"])
                if "tray" in unit:
                    slot_count = max((int(tray.get('id', 0)) + 1 for tray in unit['tray']), default=0)
                    info["tray_count"] = max(info["tray_count"], slot_count)
                self._ams_info[uid] = info

            if mask is None and not any('tray' in unit for unit in ams_units):
                return  # Environment-only report; inventory is unchanged.

            with self._db_lock, closing(self._get_conn()) as conn, conn:
                missing_profiles = set()
                if mask is not None:
                    self._tray_mask = mask
                    # Some printers only send the updated presence bits on insertion.
                    # Limit newly discovered rolls to slots on known AMS units.
                    missing_profiles = {(uid, tid) for uid, info in self._ams_info.items()
                                        if 0 <= uid < 4 for tid in range(min(info['tray_count'], 4))
                                        if mask & (1 << (uid * 4 + tid))}
                    active = conn.execute("""SELECT last_ams_unit, last_tray_slot FROM spools
                                             WHERE source='ams' AND is_active=1
                                             AND last_ams_unit BETWEEN 0 AND 3 AND last_tray_slot BETWEEN 0 AND 3""")
                    for uid, tid in active.fetchall():
                        missing_profiles.discard((uid, tid))
                        if not mask & (1 << (uid * 4 + tid)):
                            self._update_ams_tray(conn, uid, {'id': tid}, now)
                for unit in ams_units:
                    ams_id = int(unit.get('id', 0))
                    if unit.get('tray') == [] and (mask is None or ams_id >= 4):
                        conn.execute("UPDATE spools SET is_active=0 WHERE source='ams' AND last_ams_unit=?", (ams_id,))
                        if 0 <= ams_id < 4:
                            conn.execute("""UPDATE ams_slot_mounts SET removed_at=?
                                            WHERE slot BETWEEN ? AND ? AND removed_at IS NULL""",
                                         (now, ams_id * 4, ams_id * 4 + 3))
                    for tray in unit.get('tray', []):
                        tray_id = int(tray.get('id', 0))
                        standard = 0 <= ams_id < 4 and 0 <= tray_id < 4
                        # A late profile delta cannot refill a physically empty slot.
                        if standard and self._tray_mask is not None and not self._tray_mask & (1 << (ams_id * 4 + tray_id)):
                            continue
                        missing_profiles.discard((ams_id, tray_id))
                        self._update_ams_tray(conn, ams_id, tray, now, present=standard and mask is not None)
                for uid, tid in sorted(missing_profiles):
                    self._update_ams_tray(conn, uid, {'id': tid}, now, present=True)

            self._refresh_alerts()

        except Exception as e:
            logger.error(f"Error processing AMS data: {e}", exc_info=True)

    @staticmethod
    def _new_ams_id(conn, identifiers):
        # Preserve existing first-use RFID URLs. Even the same tag can be
        # on a different refill, so never use a known key for a new mount.
        reported = identifiers.get('reported_tray_uuid')
        if reported and not conn.execute("""SELECT 1 FROM spools WHERE tray_uuid=?
                                             UNION ALL SELECT 1 FROM ams_slot_mounts WHERE tray_uuid=? LIMIT 1""",
                                         (reported, reported)).fetchone():
            return reported
        return ('RFID_' if identifiers else SYNTHETIC_ID_PREFIX) + uuid.uuid4().hex

    def _update_ams_tray(self, conn, ams_id, tray, now, present=False):
        tray_id = int(tray.get('id', 0))
        current = self._mounted_ams(conn, ams_id, tray_id)
        identifiers = tray_identifiers(tray)
        profile = tray_profile(tray, bool(identifiers))
        material = profile.get('material_type')
        empty = not present and not identifiers and (
            set(tray) == {'id'} or ('tray_type' in tray and not material))
        if empty:
            if current:
                conn.execute("UPDATE spools SET is_active=0 WHERE tray_uuid=?", (current['tray_uuid'],))
            if 0 <= ams_id < 4 and 0 <= tray_id < 4:
                spool_print_usage.observe_mount(conn, ams_id * 4 + tray_id, None, now)
            return
        if not current and not (identifiers or material or present):
            return  # A sparse calibration or weight delta cannot populate an empty slot.

        # Only the occupant of this slot is eligible for an automatic update.
        # A different slot, removed roll, matching color or archived tag never qualifies.
        same = current is not None
        if current and identifiers:
            same = bool(current['is_rfid']) and not self._different_tag(current, identifiers)
            if (not current['is_rfid'] and (not current['material_type'] or not material
                    or material == current['material_type']) and (not current['color_hex']
                    or not profile.get('color_hex') or profile['color_hex'] == current['color_hex'])):
                # RFID can arrive after the initial untagged reading.
                self._correct_registration(conn, current)
        elif current and material:
            # An all-zero tag can be a temporary read failure. The same
            # occupied slot and unchanged profile still describe this mount.
            color = profile.get('color_hex')
            preset = profile.get('filament_profile_id')
            same = (not color or not current['color_hex'] or color[:6] == current['color_hex'][:6].upper()) and (
                not current['material_type'] or current['material_type'] == material
                or (preset and preset != current['filament_profile_id']))
            if current['is_rfid'] and 'tray_uuid' not in tray and 'tag_uid' not in tray:
                same = True
        if not same and current:
            conn.execute("UPDATE spools SET is_active=0 WHERE tray_uuid=?", (current['tray_uuid'],))
        before = current if same else None
        has_rfid = bool(identifiers or (same and current['is_rfid']))
        if same:
            tray_uuid = current['tray_uuid']
            conn.execute("UPDATE spools SET last_seen=? WHERE tray_uuid=?", (now, tray_uuid))
        else:
            tray_uuid = self._new_ams_id(conn, identifiers)
            self._insert_ams_roll(conn, tray_uuid, ams_id, tray_id, has_rfid, now, automatic=True)
        if 0 <= ams_id < 4 and 0 <= tray_id < 4:
            spool_print_usage.observe_mount(conn, ams_id * 4 + tray_id, tray_uuid, now)
        if has_rfid and not identifiers:
            profile = tray_profile(tray, True)
        profile.update(identifiers)
        if 'cols' in tray:
            profile['color_names'] = json.dumps(tray['cols']) if tray['cols'] else None
        self._update_reported_fields(conn, tray_uuid, profile)
        row = conn.execute("SELECT * FROM spools WHERE tray_uuid=?", (tray_uuid,)).fetchone()
        # A fresh, valid native level supersedes estimates when there is no user-entered baseline.
        # A repeated snapshot of the same level must not erase fractional usage between reports.
        if before is not None and not has_rfid and row['manual_remaining_grams'] is None:
            weight = row['manual_spool_weight'] or row['spool_weight']
            old_weight = before['manual_spool_weight'] or before['spool_weight']
            if (row['manual_remain_percent'] is not None and weight and weight != old_weight):
                conn.execute("UPDATE spools SET ams_baseline_at=? WHERE tray_uuid=?", (now, tray_uuid))
                row = conn.execute("SELECT * FROM spools WHERE tray_uuid=?", (tray_uuid,)).fetchone()
            elif (row['manual_remain_percent'] is None and weight and row['remain_percent'] is not None and
                    (weight != old_weight or row['remain_percent'] != before['remain_percent'])):
                conn.execute("UPDATE spools SET ams_baseline_at=?, ams_used_mg=0 WHERE tray_uuid=?", (now, tray_uuid))
                row = conn.execute("SELECT * FROM spools WHERE tray_uuid=?", (tray_uuid,)).fetchone()
        self._record_level(conn, before, row, now)
        level = self._spool_to_dict(row)
        if has_rfid and level['is_low'] and not row['low_alert_sent']:
            self._trigger_low_alert(conn, tray_uuid, level, ams_id, tray_id)
        elif not level['is_low'] and row['low_alert_sent']:
            conn.execute("UPDATE spools SET low_alert_sent=0 WHERE tray_uuid=?", (tray_uuid,))

    def _trigger_low_alert(self, conn, tray_uuid, level, ams_id, tray_id):
        """Send low filament alert via web UI and optionally FCM."""
        material = level['material_type'] or "Unknown"
        color = level['color_hex'] or "FFFFFFFF"
        remaining_grams = level['remaining_grams']
        spool_weight = level['spool_weight']

        conn.execute("UPDATE spools SET low_alert_sent = 1 WHERE tray_uuid = ?", (tray_uuid,))

        alert = {
            "tray_uuid": tray_uuid,
            "source": "ams",
            "material": material,
            "color": color,
            "remaining_grams": remaining_grams,
            "spool_weight": spool_weight,
            "tray_slot": tray_id,
            "ams_unit": ams_id,
            "timestamp": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        }
        self._active_alerts.append(alert)
        logger.warning(f"Low filament alert: {material} ({remaining_grams}g remaining) in AMS {ams_id} slot {tray_id}")

        # FCM notification (only if bridge provides send_fcm_notification)
        if self.low_alert_fcm and self.bridge and hasattr(self.bridge, 'send_fcm_notification'):
            try:
                data = {
                    "type": "filament_low",
                    "material": material,
                    "color": color,
                    "remaining_grams": str(remaining_grams),
                    "spool_weight": str(spool_weight),
                    "tray_slot": str(tray_id),
                    "ams_unit": str(ams_id),
                    "timestamp": str(int(time.time())),
                }
                self.bridge.send_fcm_notification(
                    title="Low Filament",
                    body=f"{material} ({remaining_grams}g remaining) - consider reordering",
                    data=data
                )
            except Exception as e:
                logger.error(f"Failed to send low filament FCM: {e}")

    def _refresh_alerts(self):
        """Rebuild the active alerts list from the database based on current threshold."""
        if self.low_alert_grams <= 0:
            self._active_alerts = []
            self._dismissed_alerts.clear()
            return
        with self._db_lock:
            conn = self._get_conn()
            try:
                rows = conn.execute("SELECT * FROM spools WHERE is_active = 1").fetchall()
                self._active_alerts = []
                low_ids = set()
                for r in rows:
                    level = self._spool_to_dict(r)
                    if level['is_low']:
                        low_ids.add(r['tray_uuid'])
                        if r['tray_uuid'] in self._dismissed_alerts:
                            continue
                        self._active_alerts.append({
                            "tray_uuid": r["tray_uuid"],
                            "source": r["source"],
                            "material": level["material_type"],
                            "color": level["color_hex"],
                            "remaining_grams": level['remaining_grams'],
                            "spool_weight": level['spool_weight'],
                            "tray_slot": r["last_tray_slot"],
                            "ams_unit": r["last_ams_unit"],
                            "is_rfid": r["is_rfid"],
                        })
                self._dismissed_alerts.intersection_update(low_ids)
            finally:
                conn.close()

    # =========================================================================
    # Test Mode - generate mock data for previewing the web UI
    # =========================================================================

    def _generate_test_data(self):
        """Populate the database with realistic mock spool data."""
        logger.info("Filament Tracker: generating test data...")
        test_spools = [
            {"uuid": "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4", "tag": "A1B2C3D4E5F6A1B2",
             "type": "PLA", "color": "FF0000FF", "weight": 1000, "remain": 74,
             "name": "PLA Basic", "ams": 0, "slot": 0, "nmin": "190", "nmax": "220", "bed": "60"},
            {"uuid": "B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4E5", "tag": "B2C3D4E5F6A1B2C3",
             "type": "PETG", "color": "0077FFFF", "weight": 1000, "remain": 84,
             "name": "PETG HF", "ams": 0, "slot": 1, "nmin": "230", "nmax": "260", "bed": "70"},
            {"uuid": "C3D4E5F6A1B2C3D4E5F6A1B2C3D4E5F6", "tag": "C3D4E5F6A1B2C3D4",
             "type": "ABS", "color": "222222FF", "weight": 1000, "remain": 14,
             "name": "ABS", "ams": 0, "slot": 2, "nmin": "240", "nmax": "270", "bed": "100"},
            {"uuid": "D4E5F6A1B2C3D4E5F6A1B2C3D4E5F6A1", "tag": "D4E5F6A1B2C3D4E5",
             "type": "PETG", "color": "3FBFEF55", "weight": 1000, "remain": 67,
             "name": "PETG Clear Blue", "ams": 0, "slot": 3, "nmin": "230", "nmax": "260", "bed": "70"},
            {"uuid": "E5F6A1B2C3D4E5F6A1B2C3D4E5F6A1B2", "tag": "E5F6A1B2C3D4E5F6",
             "type": "PLA", "color": "FFFFFFFF", "weight": 1000, "remain": 45,
             "name": "PLA Basic", "ams": 0, "slot": 0, "active": False, "nmin": "190", "nmax": "220", "bed": "60"},
            {"uuid": "F6A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3", "tag": "F6A1B2C3D4E5F6A1",
             "type": "PLA-CF", "color": "333333FF", "weight": 500, "remain": 62,
             "name": "PLA-CF", "ams": 0, "slot": 1, "active": False, "nmin": "220", "nmax": "250", "bed": "60"},
            {"uuid": "1A2B3C4D5E6F1A2B3C4D5E6F1A2B3C4D", "tag": "1A2B3C4D5E6F1A2B",
             "type": "PETG", "color": "FF8800FF", "weight": 1000, "remain": 8,
             "name": "PETG HF", "ams": 0, "slot": 2, "active": False, "nmin": "230", "nmax": "260", "bed": "70"},
            {"uuid": "NORFID_PLA_9B59B6", "tag": "",
             "type": "PLA", "color": "9B59B6FF", "weight": 1000, "remain": 55,
             "name": "PLA", "ams": 1, "slot": 0, "rfid": False, "nmin": "190", "nmax": "220", "bed": "60"},
            # AMS-HT (single slot unit)
            {"uuid": "A7B8C9D0E1F2A7B8C9D0E1F2A7B8C9D0", "tag": "A7B8C9D0E1F2A7B8",
             "type": "PLA-S", "color": "E74C3CFF", "weight": 750, "remain": 38,
             "name": "PLA Silk", "ams": 2, "slot": 0, "nmin": "200", "nmax": "230", "bed": "60"},
        ]

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with self._db_lock:
            conn = self._get_conn()
            try:
                conn.execute("DELETE FROM spools")
                conn.execute("DELETE FROM usage_history")

                for s in test_spools:
                    is_active = s.get("active", True)
                    first_seen = (now - timedelta(days=random.randint(1, 60))).isoformat()
                    last_seen = now.isoformat() if is_active else (now - timedelta(days=random.randint(1, 14))).isoformat()

                    conn.execute("""
                        INSERT INTO spools (
                            tray_uuid, tag_uid, material_type, color_hex, spool_weight,
                            remain_percent, filament_name, diameter,
                            nozzle_temp_min, nozzle_temp_max, bed_temp,
                            first_seen, last_seen, last_ams_unit, last_tray_slot,
                            is_active, low_alert_sent, is_rfid
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1.75, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        s["uuid"], s["tag"], s["type"], s["color"], s["weight"],
                        s["remain"], s["name"],
                        int(s.get("nmin", "0")), int(s.get("nmax", "0")), int(s.get("bed", "0")),
                        first_seen, last_seen, s["ams"], s["slot"],
                        1 if is_active else 0,
                        1 if (s["remain"] / 100 * s["weight"]) < self.low_alert_grams else 0,
                        1 if s.get("rfid", True) else 0
                    ))

                    base_remain = min(s["remain"] + random.randint(10, 40), 100)
                    for i in range(random.randint(3, 8)):
                        ts = (now - timedelta(hours=random.randint(1, 500))).isoformat()
                        pct = max(s["remain"], base_remain - i * random.randint(3, 10))
                        grams = int((pct / 100) * s["weight"])
                        conn.execute("""
                            INSERT INTO usage_history (tray_uuid, timestamp, remain_percent, remaining_grams, job_name)
                            VALUES (?, ?, ?, ?, ?)
                        """, (s["uuid"], ts, pct, grams, f"test_print_{random.randint(1,20)}.gcode"))

                conn.commit()
            finally:
                conn.close()

        self._refresh_alerts()

        # Mock AMS environment data for test mode
        self._ams_info = {
            0: {"model_id": 1, "temp": 24.5, "humidity": 23, "humidity_index": 4, "tray_count": 4},
            1: {"model_id": 3, "temp": 23.0, "humidity": 18, "humidity_index": 5, "tray_count": 4},
            2: {"model_id": 4, "temp": 25.0, "humidity": 15, "humidity_index": 5, "tray_count": 1},  # AMS-HT
        }
        self._tray_now = 2  # AMS 0, slot 2 (ABS spool) is currently printing

        logger.info(f"Filament Tracker: {len(test_spools)} test spools generated")

    # =========================================================================
    # Flask Web Server
    # =========================================================================

    def _create_flask_app(self) -> Flask:
        template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates')
        static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
        app = Flask(__name__, template_folder=template_dir, static_folder=static_dir)
        app.config['JSONIFY_PRETTYPRINT_REGULAR'] = False

        @app.after_request
        def set_security_headers(response):
            response.headers['Content-Security-Policy'] = (
                "default-src 'self'; "
                "script-src 'self' https://cdn.jsdelivr.net; "
                "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                "font-src https://fonts.gstatic.com; "
                "img-src 'self' data:; "
                "connect-src 'self'"
            )
            response.headers['X-Content-Type-Options'] = 'nosniff'
            response.headers['X-Frame-Options'] = 'SAMEORIGIN'
            if request.path.startswith('/api/'):
                response.headers['Cache-Control'] = 'no-store'
            return response

        tracker = self

        def require_api_key():
            """Check API key on write endpoints. Returns error response or None."""
            if not tracker.api_key:
                return None
            provided = request.headers.get('X-API-Key', '')
            if not hmac.compare_digest(provided, tracker.api_key):
                return jsonify({"error": "Invalid or missing API key"}), 403

        @app.route('/favicon.ico')
        def favicon():
            return app.send_static_file('favicon.ico')

        @app.route('/')
        def index():
            with closing(tracker._get_conn()) as conn:
                brands = [row['name'] for row in conn.execute("SELECT name FROM filament_brands ORDER BY name")]
            return render_template('index.html', test_mode=tracker.test_mode,
                                   api_key=tracker.api_key, brands=brands)

        @app.route('/api/spools')
        def api_spools():
            with tracker._db_lock:
                conn = tracker._get_conn()
                try:
                    rows = conn.execute("""SELECT * FROM spools WHERE registration IS NOT 'superseded'
                                           ORDER BY is_active DESC, last_seen DESC""").fetchall()
                    return jsonify([tracker._spool_to_dict(r) for r in rows])
                finally:
                    conn.close()

        @app.route('/api/spools/active')
        def api_spools_active():
            with tracker._db_lock:
                conn = tracker._get_conn()
                try:
                    rows = conn.execute("SELECT * FROM spools WHERE is_active = 1 ORDER BY last_ams_unit, last_tray_slot").fetchall()
                    return jsonify([tracker._spool_to_dict(r) for r in rows])
                finally:
                    conn.close()

        @app.post('/api/external-spool/replace', defaults={'source': 'external'})
        @app.post('/api/ams-spool/replace', defaults={'source': 'ams'})
        def api_replace_roll(source):
            auth_error = require_api_key()
            if auth_error:
                return auth_error
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"error": "Expected a JSON object"}), 400
            if 'tray_uuid' in data and (not isinstance(data['tray_uuid'], str) or not data['tray_uuid']):
                return jsonify({"error": "Invalid spool ID"}), 400
            ams = source == 'ams'
            unit, slot = data.get('ams_unit'), data.get('tray_slot')
            if ams and (type(unit) is not int or not 0 <= unit <= 255
                        or type(slot) is not int or not 0 <= slot < 4
                        or not isinstance(data.get('expected_tray_uuid'), str) or not data['expected_tray_uuid']):
                return jsonify(error="Select a loaded AMS slot and its current roll."), 400
            with tracker._db_lock, closing(tracker._get_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                current = tracker._mounted_ams(conn, unit, slot) if ams else tracker._mounted_external(conn)
                current_id = current['tray_uuid'] if current else None
                if 'expected_tray_uuid' in data and data['expected_tray_uuid'] != current_id:
                    return jsonify({"error": "The mounted spool changed. Refresh and try again."}), 409
                target = None
                if 'tray_uuid' in data:
                    target = conn.execute("SELECT * FROM spools WHERE registration IS NOT 'superseded' AND tray_uuid=?",
                                          (data['tray_uuid'],)).fetchone()
                    if target is None:
                        return jsonify({"error": "Stored spool not found."}), 404
                    if target['tray_uuid'] == current_id:
                        return jsonify(tracker._spool_to_dict(target))
                    if target['is_active']:
                        return jsonify(error="This roll is already loaded elsewhere. Refresh and try again."), 409
                    tracker._correct_registration(conn, current)
                if ams:
                    mounted = tracker._change_ams_roll(conn, current, target, now)
                else:
                    metadata = {key: (current[key] or None) if current else None
                                for key in ('material_type', 'color_hex')}
                    # A stored roll must not receive readings from a different printer preset.
                    pending = metadata if target is None else {
                        key: value for key, value in metadata.items() if value != (target[key] or None)
                    }
                    if target and current and target['filament_profile_id'] and current['filament_profile_id'] != target['filament_profile_id']:
                        pending['filament_profile_id'] = current['filament_profile_id']
                    if target:
                        tracker._move_balance(conn, target, 'external')
                    tracker._mount_external(conn, current, metadata, now, target=target, pending=pending, automatic=False)
                    mounted = tracker._mounted_external(conn)
                    tracker._external_inventory_matched = tracker._external_matches(mounted)
                tracker._print_usage.recorded_feed = None
                result = tracker._spool_to_dict(mounted)
            tracker._refresh_alerts()
            return jsonify(result)

        @app.route('/api/spools/<tray_uuid>')
        def api_spool_detail(tray_uuid):
            with tracker._db_lock:
                conn = tracker._get_conn()
                try:
                    row = conn.execute("SELECT * FROM spools WHERE tray_uuid = ?", (tray_uuid,)).fetchone()
                    if not row:
                        return jsonify({"error": "Spool not found"}), 404
                    spool = tracker._spool_to_dict(row)
                    history = conn.execute(
                        "SELECT * FROM usage_history WHERE tray_uuid = ? AND is_placeholder=0 ORDER BY timestamp, id",
                        (tray_uuid,)
                    ).fetchall()
                    spool["history"] = [tracker._history_to_dict(h) for h in history]
                    spool["print_usage"] = spool_print_usage.for_spool(conn, tray_uuid, spool)
                    spool["events"] = [dict(event) for event in conn.execute("""
                        SELECT event_type, timestamp FROM spool_mount_events WHERE tray_uuid = ? ORDER BY id DESC
                    """, (tray_uuid,))]
                    return jsonify(spool)
                finally:
                    conn.close()

        @app.post('/api/spools/<tray_uuid>/print-usage/<int:job_id>', defaults={'action': 'adjust'})
        @app.post('/api/spools/<tray_uuid>/print-usage/<int:job_id>/confirm-roll', defaults={'action': 'roll'})
        @app.post('/api/spools/<tray_uuid>/print-usage/<int:job_id>/confirm-plan', defaults={'action': 'plan'})
        def api_print_usage(tray_uuid, job_id, action):
            auth_error = require_api_key()
            if auth_error:
                return auth_error
            data = request.get_json(silent=True)
            if not isinstance(data, dict) or not isinstance(data.get('timestamp'), str):
                return jsonify(error="The original print timestamp is required."), 400
            if action == 'adjust':
                grams = data.get('grams')
                if (type(grams) not in (float, int) or not 0 <= grams <= 100000
                        or round(grams, 3) != grams or 'expected_grams' not in data):
                    return jsonify(error="Enter grams from 0 to 100000 with up to three decimal places."), 400
            with tracker._db_lock, closing(tracker._get_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM spools WHERE tray_uuid=?", (tray_uuid,)).fetchone()
                if not row:
                    return jsonify(error="Spool not found."), 404
                spool = tracker._spool_to_dict(row)
                entry = next((e for e in spool_print_usage.for_spool(conn, tray_uuid, spool)
                              if e['job_id'] == job_id and e['timestamp'] == data['timestamp']), None)
                if not entry:
                    return jsonify(error="This print was not found on this roll. Reopen its history."), 409
                now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                if action == 'plan':
                    plan = entry.get('repeat_plan')
                    if (not plan or not entry['can_adjust'] or plan['started_at'] != data.get('plan_started_at')
                            or type(data.get('plan_grams')) not in (int, float) or plan['grams'] != data['plan_grams']
                            or not spool_print_usage.confirm_plan(conn, entry, tracker._record_level)):
                        return jsonify(error="The plan or roll changed. Reopen this print's history."), 409
                elif action == 'roll':
                    if not entry['can_confirm_roll']:
                        return jsonify(error="This print no longer needs confirmation or the roll changed."), 409
                    slot = row['last_ams_unit'] * 4 + row['last_tray_slot']
                    if entry['open'] and (tracker._confirmed_feed() != slot
                            or tracker._print_usage.state not in ('RUNNING', 'PAUSE')
                            or (tracker._sync_client and not tracker._sync_client.sync_status()['feed_confirmed'])):
                        return jsonify(error="Wait for the printer to report this slot in use."), 409
                    conn.execute("""UPDATE ams_print_slots SET interrupted=0, confirmed_at=?
                                    WHERE job_id=? AND slot=? AND tray_uuid=?""", (now, job_id, slot, tray_uuid))
                    if not entry['open']:
                        tracker.usage_refresh.set()
                else:
                    if not entry['can_adjust'] or data['expected_grams'] != entry['estimated_grams']:
                        return jsonify(error="The estimate or roll changed. Reopen its history and verify the usage."), 409
                    if not spool_print_usage.adjust_usage(conn, spool, entry, round(grams * 1000), now,
                                                          tracker._record_level):
                        return jsonify(error="Usage exceeds the available filament on this roll."), 400
            tracker._refresh_alerts()
            return jsonify(ok=True)

        @app.route('/api/spools/<tray_uuid>/history')
        def api_spool_history(tray_uuid):
            with tracker._db_lock:
                conn = tracker._get_conn()
                try:
                    rows = conn.execute(
                        "SELECT * FROM usage_history WHERE tray_uuid = ? AND is_placeholder=0 ORDER BY timestamp, id",
                        (tray_uuid,)
                    ).fetchall()
                    return jsonify([tracker._history_to_dict(r) for r in rows])
                finally:
                    conn.close()

        @app.route('/api/spools/<tray_uuid>', methods=['PATCH'])
        def api_spool_update(tray_uuid):
            auth_error = require_api_key()
            if auth_error:
                return auth_error
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"error": "Expected a JSON object"}), 400
            updates = {key: data[key] for key in ('custom_name', 'notes', 'weight_offset') if key in data}
            for key, label in (('manual_manufacturer', 'Manufacturer'), ('manual_material_type', 'Material type')):
                if key not in data:
                    continue
                name = data[key]
                if isinstance(name, str):
                    name = name.strip() or None
                if name is not None and (not isinstance(name, str) or len(name) > 80 or not name.isprintable()):
                    return jsonify({"error": f"{label} must be printable text of at most 80 characters"}), 400
                updates[key] = name
            if 'manual_color_hex' in data:
                color = data['manual_color_hex']
                if isinstance(color, str):
                    color = color.strip() or None
                if color is not None:
                    if not isinstance(color, str) or not re.fullmatch(r'#?[0-9a-fA-F]{6}', color):
                        return jsonify({"error": "Enter a color in #RRGGBB format"}), 400
                    color = color.lstrip('#').upper()
                updates['manual_color_hex'] = color
            for key, minimum, maximum in [('spool_weight', 1, 2147483647), ('remain_percent', 0, 100),
                                           ('remaining_grams', 0, 2147483647),
                                           ('weight_offset', -2147483647, 2147483647)]:
                if key not in data:
                    continue
                value = data[key]
                if value is not None or key == 'weight_offset':
                    if type(value) is not int or not minimum <= value <= maximum:
                        return jsonify({"error": f"{key} must be an integer between {minimum} and {maximum}"}), 400
                updates[key if key == 'weight_offset' else 'manual_' + key] = value
            if any(updates[key] is not None and not isinstance(updates[key], str)
                   for key in ('custom_name', 'notes') if key in updates):
                return jsonify({"error": "Name and notes must be text"}), 400
            if not updates:
                return jsonify({"error": "No valid fields to update"}), 400
            with tracker._db_lock, closing(tracker._get_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                previous = conn.execute("SELECT * FROM spools WHERE tray_uuid = ?", (tray_uuid,)).fetchone()
                if previous is None:
                    return jsonify({"error": "Not found"}), 404
                now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                updates['registration'] = None
                untagged_ams = previous['source'] == 'ams' and not previous['is_rfid']
                if 'manual_remaining_grams' in updates and previous['is_rfid']:
                    return jsonify({"error": "Gram baseline requires an untagged spool"}), 400
                if untagged_ams and updates.keys() & {'manual_remaining_grams', 'manual_remain_percent',
                                                     'manual_spool_weight', 'weight_offset'}:
                    if 'manual_remain_percent' in updates:
                        updates.setdefault('manual_remaining_grams', None)
                    if 'manual_remaining_grams' in updates:
                        updates['ams_used_mg'] = 0
                        updates['ams_baseline_at'] = now
                    elif previous['manual_remaining_grams'] is None:
                        updates['ams_baseline_at'] = now
                if previous['source'] == 'external' and updates.keys() & {'manual_remaining_grams', 'manual_remain_percent', 'manual_spool_weight', 'weight_offset'}:
                    if updates.keys() & {'manual_remaining_grams', 'manual_remain_percent', 'manual_spool_weight'}:
                        updates['external_weight_default'] = 0
                    updates['external_baseline_at'] = now
                    if 'manual_remain_percent' in updates:
                        updates.setdefault('manual_remaining_grams', None)
                    if 'manual_remaining_grams' in updates:
                        updates['external_used_mg'] = 0
                set_clause = ', '.join(f"{key} = ?" for key in updates)
                conn.execute(f"UPDATE spools SET {set_clause} WHERE tray_uuid = ?", (*updates.values(), tray_uuid))
                row = conn.execute("SELECT * FROM spools WHERE tray_uuid = ?", (tray_uuid,)).fetchone()
                tracker._record_level(conn, previous, row, now)
                return jsonify(tracker._spool_to_dict(row))

        @app.route('/api/spools/<tray_uuid>', methods=['DELETE'])
        def api_spool_delete(tray_uuid):
            auth_error = require_api_key()
            if auth_error:
                return auth_error
            with tracker._db_lock:
                conn = tracker._get_conn()
                try:
                    row = conn.execute("SELECT tray_uuid FROM spools WHERE tray_uuid = ?", (tray_uuid,)).fetchone()
                    if not row:
                        return jsonify({"error": "Spool not found"}), 404
                    conn.execute("DELETE FROM usage_history WHERE tray_uuid = ?", (tray_uuid,))
                    conn.execute("DELETE FROM spool_mount_events WHERE tray_uuid = ?", (tray_uuid,))
                    spool_print_usage.delete_for_spool(conn, tray_uuid)
                    conn.execute("DELETE FROM spools WHERE tray_uuid = ?", (tray_uuid,))
                    conn.commit()
                    return jsonify({"ok": True})
                finally:
                    conn.close()

        def sync_status():
            if tracker._sync_client is not None:
                return tracker._sync_client.sync_status()
            return {
                "state": "test" if tracker.test_mode else "unavailable",
                "supported": False, "pending": False, "retry_after": 0,
                "last_report_at": None, "last_ams_at": None, "age_seconds": None,
            }

        @app.route('/api/resync', methods=['POST'])
        def api_resync():
            auth_error = require_api_key()
            if auth_error:
                return auth_error
            if not isinstance(request.get_json(silent=True), dict):
                return jsonify(ok=False, error="Expected a JSON object"), 400
            if tracker._sync_client is None:
                return jsonify(ok=False, error="Printer resync is unavailable.", sync=sync_status()), 503
            # Capture the server time before queuing. The printer may reply before
            # this HTTP request completes. Only a newer inventory proves receipt.
            requested_at = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
            action = tracker._sync_client.request_sync()
            sync = sync_status()
            if action == 'cooldown':
                return (jsonify(ok=False, error="Please wait before requesting another update.", sync=sync),
                        429, {'Retry-After': str(max(1, sync['retry_after']))})
            if action not in ('requested', 'reconnecting'):
                return jsonify(ok=False, error="Could not request a printer update.", sync=sync), 503
            return jsonify(ok=True, action=action, requested_at=requested_at, sync=sync), 202

        @app.route('/api/status')
        def api_status():
            status = {
                "connected": False,
                "job_name": "",
                "gcode_state": "UNKNOWN",
                "progress": 0,
                "nozzle_temp": 0,
                "bed_temp": 0,
                "test_mode": tracker.test_mode,
                "sync": sync_status(),
                "ams_info": {},
                "external_spool": None,
            }
            if tracker.test_mode:
                status.update({
                    "connected": True,
                    "job_name": "benchy_v2.gcode",
                    "gcode_state": "RUNNING",
                    "progress": 47,
                    "nozzle_temp": 215,
                    "bed_temp": 60,
                })
            elif tracker.bridge and hasattr(tracker.bridge, 'state'):
                s = tracker.bridge.state
                client = getattr(tracker.bridge, 'mqtt_client', None)
                is_connected = getattr(client, 'is_connected', None)
                status.update({
                    "external_spool": getattr(s, 'external_spool', None),
                    "connected": is_connected() if callable(is_connected) else client is not None,
                    "job_name": s.job_name,
                    "gcode_state": s.gcode_state,
                    "progress": s.progress,
                    "nozzle_temp": s.nozzle_temp,
                    "bed_temp": s.bed_temp,
                })
            status["ams_info"] = {str(k): tracker._ams_environment(k, v) for k, v in tracker._ams_info.items()}
            status["tray_now"] = tracker._tray_now
            if status["sync"]["supported"]:
                # 'connected' retains its original broker-level meaning for older
                # clients. A cached feed must not light up as currently selected.
                status["connected"] = status["sync"]["mqtt_connected"]
                if status["sync"]["state"] != 'connected' or not status["sync"]["feed_confirmed"]:
                    status["tray_now"] = -1
            with tracker._db_lock, closing(tracker._get_conn()) as conn:
                mounted = tracker._mounted_external(conn)
                fields = ('material_type', 'color_hex', 'filament_name', 'sub_brand', 'filament_profile_id',
                          'pressure_advance_k', 'calibration_index', 'diameter', 'nozzle_temp_min', 'nozzle_temp_max',
                          'bed_temp', 'drying_temp', 'drying_time')
                if mounted or self._live_external:
                    source = self._live_external if self._external_reported else (dict(mounted) if mounted else {})
                    matches = self._external_matches(mounted)
                    held_id = mounted['tray_uuid'] if mounted else None
                    observed = {key: source.get(key) for key in fields}
                    observed.update(tray_uuid=held_id if matches else None, inventory_tray_uuid=held_id,
                                    inventory_matches=matches, reported=self._external_reported)
                    tracker._add_profile_labels(observed, self._external_reported)
                    status['external_spool'] = observed
            return jsonify(status)

        @app.route('/api/alerts')
        def api_alerts():
            tracker._refresh_alerts()
            return jsonify(tracker._active_alerts)

        @app.route('/api/alerts/<tray_uuid>', methods=['DELETE'])
        def api_alert_dismiss(tray_uuid):
            auth_error = require_api_key()
            if auth_error:
                return auth_error
            with tracker._db_lock:
                tracker._dismissed_alerts.add(tray_uuid)
                tracker._active_alerts = [a for a in tracker._active_alerts if a.get("tray_uuid") != tray_uuid]
            return jsonify({"ok": True})

        @app.route('/api/settings/alert_threshold', methods=['GET'])
        def api_get_threshold():
            return jsonify({"alert_threshold_grams": tracker.low_alert_grams})

        @app.route('/api/settings/alert_threshold', methods=['POST'])
        def api_set_threshold():
            auth_error = require_api_key()
            if auth_error:
                return auth_error
            data = request.get_json()
            if not data or "alert_threshold_grams" not in data:
                return jsonify({"error": "Missing alert_threshold_grams"}), 400
            try:
                val = int(data["alert_threshold_grams"])
            except (ValueError, TypeError):
                return jsonify({"error": "Must be an integer"}), 400
            tracker.low_alert_grams = max(0, val)
            tracker._refresh_alerts()
            return jsonify({"alert_threshold_grams": tracker.low_alert_grams})

        return app

    @staticmethod
    def _history_to_dict(row) -> dict:
        sample = dict(row)
        if sample['remain_percent'] == -1:
            sample['remain_percent'] = None
        if sample['remaining_grams'] == -1:
            sample['remaining_grams'] = None
        return sample

    def _add_profile_labels(self, profile, mounted):
        profile_id = profile['filament_profile_id']
        profile['filament_profile_name'], profile['filament_profile_vendor'] = lookup_profile(profile_id)
        profile['studio_default_k'] = studio_default_k(profile_id) if profile['calibration_index'] == -1 and profile['filament_profile_name'] else None
        calibration = (None, None)
        if mounted and self._calibrations is not None and profile_id and profile['calibration_index'] is not None and profile['calibration_index'] >= 0:
            calibration = self._calibrations.lookup(profile_id, profile['calibration_index'])
        profile['calibration_profile_name'], profile['calibration_profile_k'] = calibration

    def _spool_to_dict(self, row) -> dict:
        d = dict(row)
        d.pop('external_pending', None)
        d.pop('registration', None)
        d.pop('reported_tray_uuid', None)
        d.pop('external_weight_default', None)
        mounted = d['is_active'] and (d['source'] == 'ams' or self._external_matches(row))
        self._add_profile_labels(d, mounted)
        # Apply display overrides only after matching on the printer's original material and color.
        for key in ('material_type', 'color_hex'):
            d['reported_' + key] = d[key] or None
            d[key] = d['manual_' + key] or d['reported_' + key]
        d['reported_spool_weight'] = d['spool_weight'] or None
        d['reported_remain_percent'] = d['remain_percent']
        weight = d['manual_spool_weight'] if d['manual_spool_weight'] is not None else d['reported_spool_weight']
        raw_percent = d['manual_remain_percent'] if d['manual_remain_percent'] is not None else d['reported_remain_percent']
        offset = d['weight_offset'] or 0
        external_used = d.pop('external_used_mg')
        ams_used = d.pop('ams_used_mg')
        d['external_estimated_grams'] = external_used / 1000
        estimated = d['source'] == 'external' or not d['is_rfid']
        used_mg = external_used if d['source'] == 'external' else ams_used
        d['estimated_used_grams'] = used_mg / 1000
        d['baseline_at'] = d['external_baseline_at'] if d['source'] == 'external' else d['ams_baseline_at']
        grams = None
        percent = raw_percent
        if d['manual_remaining_grams'] is not None:
            available_mg = max(0, d['manual_remaining_grams'] * 1000 - used_mg)
            grams = (available_mg + 500) // 1000
            percent = min(100, round(available_mg / (10 * weight))) if weight else None
        elif weight and raw_percent is not None:
            grams = max(0, raw_percent * weight // 100 + offset)
            if used_mg and estimated and (d['source'] == 'ams' or d['manual_remain_percent'] is not None):
                available_mg = max(0, raw_percent * weight * 10 + offset * 1000 - used_mg)
                grams = (available_mg + 500) // 1000
                percent = min(100, round(available_mg / (10 * weight)))
            elif offset:
                percent = min(100, round(grams * 100 / weight))
        d.update(spool_weight=weight, raw_remain_percent=raw_percent, remain_percent=percent, remaining_grams=grams,
                 is_low=grams is not None and self.low_alert_grams > 0 and grams < self.low_alert_grams)
        return d

    def start(self):
        """Start the Flask server in a daemon thread."""
        thread = threading.Thread(
            target=self._run_flask,
            name="filament-tracker-web",
            daemon=True
        )
        thread.start()

    def _get_local_ip(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "localhost"

    def _run_flask(self):
        try:
            ip = self._get_local_ip()
            logger.info(f"Filament tracker web server started on http://{ip}:{self.port}")
            self._app.run(host=self.host, port=self.port, debug=False, use_reloader=False)
        except Exception as e:
            logger.error(f"Filament tracker web server failed: {e}")


# =============================================================================
# STANDALONE ENTRY POINT
# =============================================================================

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Filament Tracker")
    parser.add_argument('--test', action='store_true', help='Run in test mode with mock data (no MQTT)')
    parser.add_argument('--port', type=int, default=None, help='Web server port (default: 5000)')
    parser.add_argument('--host', type=str, default=None, help='Web server host (default: 0.0.0.0)')
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(os.path.join(_DATA_DIR, 'filament_tracker.log'))
        ]
    )

    if args.test:
        # ----- Test mode: no MQTT, mock data -----
        api_key = os.environ.get('FILAMENT_TRACKER_API_KEY', '')
        tracker = FilamentTracker(
            bridge=None,
            port=args.port or 5000,
            host=args.host or '0.0.0.0',
            test_mode=True,
            api_key=api_key,
        )

        ip = tracker._get_local_ip()
        print("=" * 50)
        print("  Filament Tracker - TEST MODE")
        print(f"  http://{ip}:{args.port or 5000}")
        print("  Press Ctrl+C to stop")
        print("=" * 50)

        def cleanup_and_exit(sig=None, frame=None):
            tracker._cleanup_test_db()
            raise SystemExit(0)

        signal.signal(signal.SIGINT, cleanup_and_exit)
        signal.signal(signal.SIGTERM, cleanup_and_exit)

        try:
            tracker._app.run(host=args.host or '0.0.0.0', port=args.port or 5000, debug=False, use_reloader=False)
        finally:
            tracker._cleanup_test_db()

    else:
        # ----- Live mode: connect to Bambu MQTT -----
        from bambu_mqtt import BambuMQTTClient

        # Look for config.py in /app/config/ directory first (Docker volume mount),
        # then fall back to the current working directory (manual installs).
        _config_dirs = [
            os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config'),  # ./config/
            '/app/config',  # Docker absolute path
        ]
        for _cd in _config_dirs:
            if os.path.isfile(os.path.join(_cd, 'config.py')):
                sys.path.insert(0, _cd)
                break

        try:
            import config as _cfg
        except ImportError:
            print("ERROR: config.py not found!")
            print("Copy config.example.py to config.py and fill in your values:")
            print("  cp config.example.py config.py")
            print("  (Docker users: mount a config directory to /app/config/)")
            sys.exit(1)

        # MQTT settings (required)
        mqtt_server = getattr(_cfg, 'BAMBU_MQTT_SERVER', 'us.mqtt.bambulab.com')
        mqtt_port = getattr(_cfg, 'BAMBU_MQTT_PORT', 8883)
        user_id = getattr(_cfg, 'BAMBU_USER_ID', '')
        access_token = getattr(_cfg, 'BAMBU_ACCESS_TOKEN', '')
        printer_serial = getattr(_cfg, 'BAMBU_PRINTER_SERIAL', '')

        if not user_id or not access_token or not printer_serial:
            print("ERROR: Missing required config: BAMBU_USER_ID, BAMBU_ACCESS_TOKEN, BAMBU_PRINTER_SERIAL")
            sys.exit(1)

        # Tracker settings
        port = args.port or getattr(_cfg, 'FILAMENT_TRACKER_PORT', 5000)
        host = args.host or getattr(_cfg, 'FILAMENT_TRACKER_HOST', '0.0.0.0')
        low_alert_grams = getattr(_cfg, 'FILAMENT_LOW_ALERT_GRAMS', 150)
        low_alert_fcm = getattr(_cfg, 'FILAMENT_LOW_ALERT_FCM', False)
        api_key = os.environ.get('FILAMENT_TRACKER_API_KEY', '') or getattr(_cfg, 'FILAMENT_TRACKER_API_KEY', '')
        enable_notifications = getattr(_cfg, 'ENABLE_NOTIFICATIONS', False)

        # Create shared MQTT client
        mqtt_client = BambuMQTTClient(mqtt_server, mqtt_port, user_id, access_token, printer_serial)

        # Create filament tracker (uses mqtt_client as bridge for .state and .mqtt_client)
        tracker = FilamentTracker(
            bridge=mqtt_client,
            port=port,
            host=host,
            low_alert_grams=low_alert_grams,
            low_alert_fcm=low_alert_fcm,
            api_key=api_key,
        )

        # Register AMS callback
        mqtt_client.on_ams_data(tracker.update_ams_data)

        # Optional: load notification service from sibling Bambu-Progress-Notification folder
        if enable_notifications:
            _nowbar_path = os.path.normpath(os.path.join(_SERVER_DIR, '..', 'Bambu-Progress-Notification', 'server'))
            if os.path.isdir(_nowbar_path):
                sys.path.insert(0, _nowbar_path)
                try:
                    from bambu_fcm_bridge import BambuFCMBridge
                    notification_bridge = BambuFCMBridge(mqtt_client)
                    # Switch tracker's bridge to the full notification bridge
                    # (provides .send_fcm_notification for low-filament alerts)
                    tracker.bridge = notification_bridge
                    logger.info(f"Notification service loaded from {_nowbar_path}")
                except ImportError as e:
                    logger.error(f"Failed to import notification service: {e}")
                    logger.error("Make sure firebase-admin is installed: pip install firebase-admin")
            else:
                logger.warning(f"ENABLE_NOTIFICATIONS is True but Bambu-Progress-Notification not found: {_nowbar_path}")

        # Start Flask in daemon thread
        tracker.start()
        from cloud_print_usage import start_sync
        usage_sync = start_sync(tracker, mqtt_server, printer_serial, access_token)

        # Run MQTT (blocks)
        logger.info("=" * 50)
        logger.info("Filament Tracker Starting")
        logger.info(f"Printer: {printer_serial}")
        logger.info("=" * 50)

        try:
            mqtt_client.run()
        except KeyboardInterrupt:
            logger.info("Shutting down...")
            mqtt_client.disconnect()
        except Exception as e:
            logger.error(f"Fatal error: {e}")
            raise
        finally:
            if usage_sync is not None:
                usage_sync.set()


if __name__ == '__main__':
    main()

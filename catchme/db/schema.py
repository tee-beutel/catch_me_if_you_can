"""Normalized greenfield SQLite schema and initial settings seeding."""
from __future__ import annotations

import json
import sqlite3
import time

from catchme.config import DEFAULT_SETTINGS_MAP
from catchme.db.connection import db_session
from catchme.security import generate_slug

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS teams (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    pin TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL DEFAULT '',
    next_role TEXT NOT NULL DEFAULT '',
    deactivated INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS active_stops (
    stop_name TEXT PRIMARY KEY,
    activated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS bonus_stops (
    stop_name TEXT PRIMARY KEY,
    activated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS stop_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stop_name TEXT NOT NULL,
    recorded_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS action_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'public',
    description TEXT NOT NULL,
    submitted_at REAL NOT NULL,
    actual_at REAL NOT NULL,
    is_late INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    is_undone INTEGER NOT NULL DEFAULT 0,
    undone_at REAL,
    FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_action_logs_team ON action_logs(team_id, actual_at);
CREATE INDEX IF NOT EXISTS idx_action_logs_vis ON action_logs(visibility, is_undone, id);

CREATE TABLE IF NOT EXISTS score_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    points REAL NOT NULL,
    parent_action_id INTEGER,
    reference_id TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL,
    submitted_at REAL NOT NULL,
    actual_at REAL NOT NULL,
    is_late INTEGER NOT NULL DEFAULT 0,
    is_undone INTEGER NOT NULL DEFAULT 0,
    undone_at REAL,
    FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE,
    FOREIGN KEY (parent_action_id) REFERENCES action_logs(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_score_events_team ON score_events(team_id, is_undone, actual_at);
CREATE INDEX IF NOT EXISTS idx_score_events_parent ON score_events(parent_action_id);

CREATE TABLE IF NOT EXISTS token_adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT NOT NULL,
    amount INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    is_undone INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_token_adj_team ON token_adjustments(team_id, is_undone);

CREATE TABLE IF NOT EXISTS pending_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_type TEXT NOT NULL,
    team_id TEXT NOT NULL,
    target_team_id TEXT,
    stop_name TEXT,
    submitted_at REAL NOT NULL,
    gps_check_until REAL,
    detected_actual_timestamp REAL,
    detected_distance REAL,
    gps_verified INTEGER NOT NULL DEFAULT 0,
    gps_note TEXT NOT NULL DEFAULT '',
    powerup_purchase_id INTEGER,
    notified_admin INTEGER NOT NULL DEFAULT 0,
    confirmed_by_target INTEGER NOT NULL DEFAULT 0,
    confirmed_by_requester INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending',
    resolved_at REAL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_requests(status, request_type);

CREATE TABLE IF NOT EXISTS team_locations (
    team_id TEXT PRIMARY KEY,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    timestamp REAL NOT NULL,
    speed REAL NOT NULL DEFAULT 0.0,
    course REAL NOT NULL DEFAULT 0.0,
    altitude REAL NOT NULL DEFAULT 0.0,
    accuracy REAL NOT NULL DEFAULT 0.0,
    battery_level REAL,
    charge INTEGER,
    motion INTEGER,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS location_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    timestamp REAL NOT NULL,
    speed REAL NOT NULL DEFAULT 0.0,
    course REAL NOT NULL DEFAULT 0.0,
    altitude REAL NOT NULL DEFAULT 0.0,
    accuracy REAL NOT NULL DEFAULT 0.0,
    battery_level REAL,
    charge INTEGER,
    motion INTEGER
);
CREATE INDEX IF NOT EXISTS idx_loc_history_team_ts ON location_history(team_id, timestamp);

CREATE TABLE IF NOT EXISTS stop_lifecycle (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stop_name TEXT NOT NULL,
    is_bonus INTEGER NOT NULL DEFAULT 0,
    activated_at REAL NOT NULL,
    deactivated_at REAL,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_stop_lifecycle_ts ON stop_lifecycle(activated_at, deactivated_at);

CREATE TABLE IF NOT EXISTS role_lifecycle (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT NOT NULL,
    role TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL,
    FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_role_lifecycle_team ON role_lifecycle(team_id, started_at);

CREATE TABLE IF NOT EXISTS gps_outages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL,
    FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_gps_outages_team ON gps_outages(team_id, ended_at);

CREATE TABLE IF NOT EXISTS geofence_violations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT NOT NULL,
    violation_type TEXT NOT NULL,
    zone_name TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    ended_at REAL,
    FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_geofence_violations_team ON geofence_violations(team_id, ended_at);

CREATE TABLE IF NOT EXISTS powerup_purchases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    buyer_team_id TEXT NOT NULL,
    powerup_type TEXT NOT NULL,
    cost INTEGER NOT NULL,
    target_team_id TEXT,
    target_stop TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    active_from REAL NOT NULL,
    expires_at REAL,
    status TEXT NOT NULL DEFAULT 'active',
    completed_at REAL,
    acknowledged_at REAL,
    FOREIGN KEY (buyer_team_id) REFERENCES teams(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_powerups_buyer ON powerup_purchases(buyer_team_id, powerup_type, status);
CREATE INDEX IF NOT EXISTS idx_powerups_status ON powerup_purchases(status, expires_at);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    endpoint TEXT NOT NULL UNIQUE,
    team_id TEXT,
    is_admin INTEGER NOT NULL DEFAULT 0,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    preferences_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_push_team ON push_subscriptions(team_id, is_admin);
"""


def init_db(db_path: str | None = None) -> None:
    """Create tables if needed and seed default settings rows."""
    now = time.time()
    with db_session(write=True, db_path=db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        for key, factory in DEFAULT_SETTINGS_MAP.items():
            row = conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
            defaults = factory()
            if key == "runtime_flags" and not defaults.get("admin_slug"):
                defaults["admin_slug"] = generate_slug(10)
            if row is None:
                conn.execute(
                    "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                    (key, json.dumps(defaults), now),
                )
            elif key == "runtime_flags":
                existing = json.loads(row["value_json"])
                if not existing.get("admin_slug"):
                    existing["admin_slug"] = generate_slug(10)
                    conn.execute(
                        "UPDATE settings SET value_json = ?, updated_at = ? WHERE key = ?",
                        (json.dumps(existing), now, key),
                    )

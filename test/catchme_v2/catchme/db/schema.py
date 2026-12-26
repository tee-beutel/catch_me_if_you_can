"""Normalisiertes SQLite-Datenbankschema für Catch Me v2."""
from __future__ import annotations

import json
import random
from datetime import datetime, timezone

from catchme.config import ADMIN_SLUG, get_default_config
from catchme.db.connection import get_db
from catchme.security import generate_team_slug

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS teams (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    pin TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'keine',
    next_role TEXT NOT NULL DEFAULT 'keine',
    slug TEXT NOT NULL UNIQUE,
    deactivated INTEGER NOT NULL DEFAULT 0,
    manual_tokens INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS active_stops (
    stop_name TEXT PRIMARY KEY,
    activated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bonus_stops (
    stop_name TEXT PRIMARY KEY,
    activated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stop_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stop_name TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

-- Sauberes Punkte-Ledger: Trennt Haltestellen, Bonushaltestellen, Fänger-Missionen,
-- Fänge, Kopfgelder, Admin-Fänge und echte manuelle Admin-Korrekturen sauber voneinander.
CREATE TABLE IF NOT EXISTS score_events (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    category TEXT NOT NULL,
    points REAL NOT NULL,
    reference_id TEXT,
    stop_name TEXT,
    other_team_id TEXT,
    description TEXT,
    submitted_at TEXT NOT NULL,
    actual_timestamp TEXT,
    is_late INTEGER NOT NULL DEFAULT 0,
    undone_at TEXT,
    FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_score_events_team ON score_events(team_id, undone_at);
CREATE INDEX IF NOT EXISTS idx_score_events_ref ON score_events(reference_id);

CREATE TABLE IF NOT EXISTS pending_requests (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    team_id TEXT,
    stop_name TEXT,
    reporter_id TEXT,
    hunter_id TEXT,
    prey_id TEXT,
    created_at TEXT NOT NULL,
    is_late INTEGER NOT NULL DEFAULT 0,
    gps_check_until TEXT,
    notified_admin INTEGER NOT NULL DEFAULT 0,
    detected_actual_timestamp TEXT,
    detected_distance REAL,
    is_catcher_mission INTEGER NOT NULL DEFAULT 0,
    powerup_purchase_id TEXT
);

CREATE TABLE IF NOT EXISTS action_logs (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    team_id TEXT,
    stop_name TEXT,
    hunter_id TEXT,
    prey_id TEXT,
    points_delta REAL,
    timestamp TEXT NOT NULL,
    actual_timestamp TEXT,
    description TEXT NOT NULL,
    is_late INTEGER NOT NULL DEFAULT 0,
    admin_only INTEGER NOT NULL DEFAULT 0,
    auto_approved INTEGER NOT NULL DEFAULT 0,
    reference_id TEXT,
    metadata_json TEXT,
    undone_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_action_logs_ts ON action_logs(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_action_logs_ref ON action_logs(reference_id);

CREATE TABLE IF NOT EXISTS team_locations (
    team_id TEXT PRIMARY KEY,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    updated_at TEXT NOT NULL,
    battery_level REAL,
    charge INTEGER,
    motion INTEGER,
    altitude REAL,
    speed REAL,
    course REAL,
    accuracy REAL
);

CREATE TABLE IF NOT EXISTS location_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    timestamp TEXT NOT NULL,
    battery_level REAL,
    charge INTEGER,
    motion INTEGER,
    altitude REAL,
    speed REAL,
    course REAL,
    accuracy REAL
);
CREATE INDEX IF NOT EXISTS idx_location_history_team_ts ON location_history(team_id, timestamp);

CREATE TABLE IF NOT EXISTS replay_stop_lifecycle (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stop_name TEXT NOT NULL,
    active_from TEXT NOT NULL,
    active_until TEXT
);

CREATE TABLE IF NOT EXISTS replay_role_lifecycle (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT NOT NULL,
    role TEXT NOT NULL,
    active_from TEXT NOT NULL,
    active_until TEXT
);
CREATE INDEX IF NOT EXISTS idx_role_lifecycle_team ON replay_role_lifecycle(team_id, role);

CREATE TABLE IF NOT EXISTS gps_outages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT NOT NULL,
    offline_from TEXT NOT NULL,
    offline_until TEXT
);

CREATE TABLE IF NOT EXISTS geofence_violations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT NOT NULL,
    violation_from TEXT NOT NULL,
    violation_until TEXT
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id TEXT,
    is_admin INTEGER NOT NULL DEFAULT 0,
    endpoint TEXT UNIQUE NOT NULL,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    preferences_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS powerup_purchases (
    id TEXT PRIMARY KEY,
    buyer_team_id TEXT NOT NULL,
    powerup_type TEXT NOT NULL,
    cost INTEGER NOT NULL,
    target_team_id TEXT,
    target_stop TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    active_from TEXT NOT NULL,
    expires_at TEXT,
    status TEXT NOT NULL,
    completed_at TEXT,
    acknowledged_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_powerups_buyer ON powerup_purchases(buyer_team_id, powerup_type, status);
CREATE INDEX IF NOT EXISTS idx_powerups_status ON powerup_purchases(status, expires_at);
"""


def init_db() -> None:
    """Initialisiert das Schema und legt beim allerersten Start Standard-Konfiguration & 4 Teams an."""
    from catchme.services.stops_service import (
        apply_auto_calculate_stops,
        get_available_datasets,
        load_active_stops_data,
        select_random_stops,
    )

    with get_db(write=True) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.executescript(SCHEMA_SQL)

        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('admin_slug', ?)",
            (ADMIN_SLUG,),
        )

        existing_cfg = conn.execute("SELECT value FROM settings WHERE key = 'config'").fetchone()
        if existing_cfg is None:
            datasets = get_available_datasets()
            default_dataset = "Braunschweig.json" if "Braunschweig.json" in datasets else (datasets[0] if datasets else "Braunschweig.json")
            load_active_stops_data(default_dataset)

            cfg = get_default_config()
            now_iso = datetime.now(timezone.utc).isoformat()

            used_pins: set[str] = set()
            for idx in range(1, int(cfg.get("num_teams", 4)) + 1):
                t_id = f"Team {idx}"
                while True:
                    pin = f"{random.randint(1000, 9999)}"
                    if pin not in used_pins:
                        used_pins.add(pin)
                        break
                slug = generate_team_slug(t_id, pin)
                conn.execute(
                    """
                    INSERT INTO teams (id, display_name, pin, role, next_role, slug, deactivated, manual_tokens, sort_order)
                    VALUES (?, ?, ?, 'keine', 'keine', ?, 0, 0, ?)
                    """,
                    (t_id, t_id, pin, slug, idx),
                )
                conn.execute(
                    "INSERT INTO replay_role_lifecycle (team_id, role, active_from) VALUES (?, 'keine', ?)",
                    (t_id, now_iso),
                )

            apply_auto_calculate_stops(cfg, int(cfg.get("num_teams", 4)))
            initial_stops = select_random_stops(cfg["target_stops"])
            for s in initial_stops:
                conn.execute("INSERT OR IGNORE INTO active_stops (stop_name, activated_at) VALUES (?, ?)", (s, now_iso))
                conn.execute("INSERT INTO stop_history (stop_name, recorded_at) VALUES (?, ?)", (s, now_iso))
                conn.execute("INSERT INTO replay_stop_lifecycle (stop_name, active_from) VALUES (?, ?)", (s, now_iso))

            num_bonus = max(0, int(cfg.get("num_bonus_stops", 1)))
            if num_bonus > 0 and initial_stops:
                for b in random.sample(initial_stops, min(num_bonus, len(initial_stops))):
                    conn.execute("INSERT OR IGNORE INTO bonus_stops (stop_name, activated_at) VALUES (?, ?)", (b, now_iso))

            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('config', ?)", (json.dumps(cfg, ensure_ascii=False),))
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('active_stops_dataset', ?)", (default_dataset,))
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('roles_assigned', '0')")
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('roles_swapped', '0')")
        else:
            row = conn.execute("SELECT value FROM settings WHERE key = 'active_stops_dataset'").fetchone()
            load_active_stops_data(row["value"] if row else None)

import os
import sys
import subprocess
import json
import random
import uuid
import time
import math
import re
import shutil
import csv
import socket
import atexit
import zipfile
import urllib.request
import sqlite3
import threading
import copy
from collections import deque
from datetime import datetime, timedelta, timezone
from flask import Flask, render_template, request, jsonify, redirect, send_file, Response
from werkzeug.middleware.proxy_fix import ProxyFix
import requests
from requests.auth import HTTPBasicAuth
from dotenv import load_dotenv
import psutil
import platform
from pywebpush import webpush, WebPushException
from py_vapid import Vapid
from py_vapid.utils import b64urlencode
from cryptography.hazmat.primitives import serialization

# Lädt die Variablen aus der .env-Datei (falls lokal vorhanden)
load_dotenv()

try:
    from zoneinfo import ZoneInfo
except ImportError:
    import pytz
    def ZoneInfo(tz_str):
        return pytz.timezone(tz_str)

app = Flask(__name__)

# --- FLASK TRAFFIC TRACKER ---
flask_traffic_rx = 0  # Empfangene Bytes
flask_traffic_tx = 0  # Gesendete Bytes
traffic_lock = threading.Lock()

@app.before_request
def count_incoming_traffic():
    global flask_traffic_rx
    req_size = (request.content_length or 0) + 300
    with traffic_lock:
        flask_traffic_rx += req_size

    if LOG_SETTINGS.get("requests", False):
        write_debug_log("requests", {
            "method": request.method,
            "path": request.path,
            "remote_addr": request.remote_addr
        })

@app.after_request
def count_outgoing_traffic(response):
    global flask_traffic_tx
    try:
        resp_size = len(response.get_data()) + 200
        with traffic_lock:
            flask_traffic_tx += resp_size
    except Exception:
        pass
    return response

# --- PFADE & KONSTANTEN ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STOPS_DIR = os.path.join(BASE_DIR, 'stops_data')
GTFS_STOPS_FILE = os.path.join(STOPS_DIR, 'stops.txt')
DATA_FILE = os.path.join(STOPS_DIR, 'Catch_Haltestellen.json')
DB_FILE = os.path.join(BASE_DIR, 'game.db')

# Migration beim Start
if not os.path.exists(STOPS_DIR):
    os.makedirs(STOPS_DIR, exist_ok=True)
    old_data_file = os.path.join(BASE_DIR, 'Catch_Haltestellen.json')
    if os.path.exists(old_data_file):
        shutil.copy2(old_data_file, os.path.join(STOPS_DIR, 'Catch_Haltestellen.json'))
else:
    dst_data_file = os.path.join(STOPS_DIR, 'Catch_Haltestellen.json')
    old_data_file = os.path.join(BASE_DIR, 'Catch_Haltestellen.json')
    if not os.path.exists(dst_data_file) and os.path.exists(old_data_file):
        shutil.copy2(old_data_file, dst_data_file)

# Alle Traccar-Dateien liegen strikt isoliert im Projektordner unter ./traccar_runtime
TRACCAR_RUNTIME_DIR = os.path.join(BASE_DIR, 'traccar_runtime')
TRACCAR_DATA_DIR = os.path.join(TRACCAR_RUNTIME_DIR, 'data')
TRACCAR_LOGS_DIR = os.path.join(TRACCAR_RUNTIME_DIR, 'logs')
TRACCAR_JAR_PATH = os.path.join(TRACCAR_RUNTIME_DIR, 'tracker-server.jar')
TRACCAR_XML_PATH = os.path.join(BASE_DIR, 'traccar.xml')
TRACCAR_VERSION = "5.12"

# --- ADMIN PASSWORT / PIN --- #
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "1234-5").strip()
# Damit die Adminseiten exakt über /adminconsole-{adminpin} erreichbar sind:
ADMIN_SLUG = ADMIN_PASSWORD

# --- STANDARD-KONFIGURATION ---
DEFAULT_PUSH_PREFERENCES = {
    "powerup_alarms": True,
    "catch_events": True,
    "stop_events": True,
    "bonus_stops": True,
    "phase_role_changes": True,
    "gps_geofence_warnings": True
}

DEFAULT_POWERUP_CATALOG = {
    "reveal_stops": {
        "enabled": True,
        "name": "Haltestellen-Radar",
        "description": "Zeigt einmalig alle aktuell aktiven Haltestellen (inkl. Bonus-Haltestellen) als Snapshot für 3 Minuten auf eurer Karte.",
        "cost": 14,
        "duration_min": 3,
        "cooldown_min": 10,
        "cooldown_scope": "self",
        "limit": 3,
        "endgame_lock_min": 5,
        "mode": "snapshot",
        "visibility": "silent"
    },
    "catcher_stop": {
        "enabled": True,
        "name": "Eigene Haltestelle (Fänger-Mission)",
        "description": "Wählt eine Haltestelle mind. 3 km entfernt und erreicht sie innerhalb von 25 Min. für feste Basispunkte (ohne Multiplikator/Bonus).",
        "cost": 18,
        "duration_min": 25,
        "cooldown_min": 30,
        "cooldown_scope": "self",
        "limit": 2,
        "endgame_lock_min": 10,
        "min_distance_km": 3,
        "max_gps_age_sec": 90,
        "points_mode": "base_only",
        "max_concurrent": 1
    },
    "force_exit": {
        "enabled": True,
        "name": "Zwangsausstieg",
        "description": "Zwingt ein Läufer-Team sofort zum Ausstieg an der nächsten Haltestelle (mit Hinweis auf 30-Min.-Takt-Ausnahme).",
        "cost": 40,
        "duration_min": 0,
        "cooldown_min": 30,
        "cooldown_scope": "target",
        "limit": 1,
        "endgame_lock_min": 5,
        "low_speed_warn_kmh": 0,
        "show_30min_rule_hint": True
    },
    "nextbike_flat_tire": {
        "enabled": True,
        "name": "Plattfuß (Nextbike-Zwangsrückgabe)",
        "description": "Zwingt ein radelndes Läufer-Team, ihr Nextbike an einer zufälligen Station im Umkreis abzustellen.",
        "cost": 30,
        "duration_min": 10,
        "cooldown_min": 30,
        "cooldown_scope": "target",
        "limit": 1,
        "endgame_lock_min": 10,
        "target_direction": "catcher_to_runner",
        "min_radius_m": 250,
        "max_radius_m": 1500,
        "fallback_radius_m": 3000,
        "ban_after_return_min": 5,
        "catcher_feedback": "hit_with_station"
    },
    "telemetry_scan": {
        "enabled": True,
        "name": "Telemetrie-Scan",
        "description": "Zeigt 3 Min. lang die letzte 6-Min.-Route, Geschwindigkeit (km/h) und Kurs eines Läufer-Teams still auf eurer Karte.",
        "cost": 6,
        "duration_min": 3,
        "cooldown_min": 6,
        "cooldown_scope": "self",
        "limit": 4,
        "endgame_lock_min": 5,
        "route_history_min": 6,
        "show_route": True,
        "show_speed": True,
        "show_course": True
    },
    "catcher_alliance": {
        "enabled": True,
        "name": "Fänger-Allianz (Team-Radar)",
        "description": "Zeigt euch 10 Min. lang die Live-Standorte aller anderen Fänger-Teams auf der Karte.",
        "cost": 7,
        "duration_min": 10,
        "cooldown_min": 15,
        "cooldown_scope": "self",
        "limit": 2,
        "endgame_lock_min": 5,
        "notify_other_catchers": False
    },
    "bonus_sabotage": {
        "enabled": True,
        "name": "Bonus-Sabotage",
        "description": "Würfelt alle Bonus-Haltestellen der Läufer sofort neu aus und informiert die Läufer.",
        "cost": 25,
        "duration_min": 0,
        "cooldown_min": 20,
        "cooldown_scope": "global",
        "limit": 1,
        "endgame_lock_min": 5,
        "notify_runners": True
    },
    "stop_veto": {
        "enabled": True,
        "name": "Haltestellen-Veto",
        "description": "Tauscht heimlich die dem gewählten Läufer-Team nächstgelegene aktive Haltestelle neutral aus.",
        "cost": 18,
        "duration_min": 0,
        "cooldown_min": 25,
        "cooldown_scope": "target",
        "limit": 1,
        "endgame_lock_min": 5,
        "keep_stop_secret": True
    },
    "stop_construction": {
        "enabled": True,
        "name": "Haltestellen-Baustelle",
        "description": "Blockiert eine per Haltestellen-Radar sichtbare aktive Haltestelle für 25 Minuten für alle Läufer.",
        "cost": 15,
        "duration_min": 25,
        "cooldown_min": 10,
        "cooldown_scope": "stop",
        "limit": 2,
        "endgame_lock_min": 5,
        "selection_mode": "free_with_radar"
    },
    "bounty": {
        "enabled": True,
        "name": "Kopfgeld (Risiko-Wette)",
        "description": "Warnt das Zielteam sofort; zählt erst nach 5 Min. Verzögerung für 15 Min. Fang im Fenster bringt +3 Extrapunkte!",
        "cost": 12,
        "duration_min": 15,
        "cooldown_min": 0,
        "cooldown_scope": "none",
        "limit": 2,
        "endgame_lock_min": 10,
        "extra_points": 3,
        "visibility": "warn_runner",
        "delay_start_min": 5,
        "max_concurrent": 1
    },
    "catch_admin": {
        "enabled": True,
        "name": "Catch the Admin",
        "description": "Zeigt den Live-Standort des Admins (1 Min. pro eingesetztem Token). Fang im Zeitfenster bringt +3 Extrapunkte! Hinweis: Der Admin darf nicht explizit ausweichen, darf sich aber wie zuvor geplant weiterbewegen.",
        "cost": 20,
        "min_cost": 5,
        "max_cost": 60,
        "duration_min": 20,
        "cooldown_min": 0,
        "cooldown_scope": "self",
        "limit": 1,
        "limit_scope": "per_game",
        "endgame_lock_min": 5,
        "extra_points": 3
    }
}

DEFAULT_POWERUP_SHOP_CONFIG = {
    "enabled": True,
    "token_interval_sec": 60,
    "start_offset_min": 0,
    "starting_tokens": 0,
    "halftime_behavior": "freeze",
    "limit_scope": "per_phase",
    "endgame_lock_min": 5,
    "catalog": DEFAULT_POWERUP_CATALOG
}

DEFAULT_CONFIG = {
    "target_stops": 12,
    "max_history": 30,
    "num_bonus_stops": 1,
    "num_teams": 4,
    "team_names": [],
    "points_stop_reached": 2,
    "points_was_caught": -3,
    "points_caught_team": 5,
    "start_time": "",
    "end_time": "",
    "timezone": "Europe/Berlin",
    "enable_mid_game_swap": True,
    "shuffle_stops_on_swap": True,
    "auto_approve_stops": False,
    "stop_radius_meters": 75,
    "auto_calculate_stops": True,
    "enable_geofences": False,
    "nextbike_cities": [],
    "share_admin_location": False,
    "admin_traccar_slug": "",
    "powerup_shop": copy.deepcopy(DEFAULT_POWERUP_SHOP_CONFIG),
    "vapid_email": (os.getenv("VAPID_SUBJECT", "").replace("mailto:", "").strip()
                    if (os.getenv("VAPID_SUBJECT", "").strip() and not os.getenv("VAPID_SUBJECT", "").strip().lower().endswith(".local"))
                    else "tim.beutling@vcd-bs.de"),
    "telegram_enabled": bool(os.getenv("TELEGRAM_ENABLED", "false").lower() in ("true", "1", "yes")),
    "telegram_bot_token": os.getenv("TELEGRAM_TOKEN", ""),
    "telegram_chat_ids": os.getenv("TELEGRAM_CHAT_ID", "")
}

stops_data = {}
ALL_STOPS = []
ALTERNATIVE_PAIRS = {}
current_active_dataset = None
GEOFENCE_OUTER = []
GEOFENCE_EXCLUSION = []


def load_active_stops_data(filename=None):
    global stops_data, ALL_STOPS, ALTERNATIVE_PAIRS, current_active_dataset, GEOFENCE_OUTER, GEOFENCE_EXCLUSION
    if not filename:
        try:
            with sqlite3.connect(DB_FILE, timeout=10) as conn:
                c = conn.cursor()
                c.execute("SELECT value FROM settings WHERE key = 'active_stops_dataset'")
                row = c.fetchone()
                if row and row[0]:
                    filename = row[0]
        except Exception:
            pass
    if not filename:
        filename = "Catch_Haltestellen.json"

    safe_filename = os.path.basename(filename)
    filepath = os.path.join(STOPS_DIR, safe_filename)
    if not os.path.exists(filepath):
        base_fallback = os.path.join(BASE_DIR, safe_filename)
        if os.path.exists(base_fallback):
            filepath = base_fallback
        elif os.path.exists(STOPS_DIR):
            available = [f for f in sorted(os.listdir(STOPS_DIR)) if f.endswith('.json')]
            if available:
                filepath = os.path.join(STOPS_DIR, available[0])
                safe_filename = available[0]

    loaded = {}
    if os.path.exists(filepath):
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
        except Exception as e:
            app.logger.error(f"Fehler beim Laden von {filepath}: {e}")
            loaded = {}

    stops_data.clear()
    ALL_STOPS.clear()
    ALTERNATIVE_PAIRS.clear()

    # Geofence-Daten auslesen (Keys mit _ am Anfang)
    GEOFENCE_OUTER = loaded.get("_geofence_outer", []) or []
    GEOFENCE_EXCLUSION = loaded.get("_geofence_exclusion", []) or []

    # In ALL_STOPS dürfen weiterhin nur die Haupt-Haltestellen landen (Keys mit _ strikt ignorieren)
    for main_name, stop_info in loaded.items():
        if main_name.startswith("_"):
            continue
        if not isinstance(stop_info, dict):
            continue
        ALL_STOPS.append(main_name)
        stops_data[main_name] = {
            "lat": stop_info.get("lat"),
            "lon": stop_info.get("lon"),
            "factor": stop_info.get("factor", 1) if stop_info.get("factor") is not None else 1
        }
        alt = stop_info.get("alternative")
        if alt and isinstance(alt, dict) and alt.get("name"):
            alt_name = alt["name"].strip()
            if alt_name:
                stops_data[alt_name] = {
                    "lat": alt.get("lat"),
                    "lon": alt.get("lon"),
                    "factor": alt.get("factor", 1) if alt.get("factor") is not None else 1
                }
                ALTERNATIVE_PAIRS[main_name] = alt_name
                ALTERNATIVE_PAIRS[alt_name] = main_name

    current_active_dataset = safe_filename
    return stops_data

# --- TRACCAR KONFIGURATION & SYNC ---
TRACCAR_BASE_URL = os.getenv("TRACCAR_BASE_URL", "http://127.0.0.1:8082/api")
TRACCAR_OSMAND_URL = os.getenv("TRACCAR_OSMAND_URL", "http://127.0.0.1:5055")
TRACCAR_API_URL = f"{TRACCAR_BASE_URL}/devices"

TRACCAR_USER = os.getenv("TRACCAR_API_USER", "admin").strip()
TRACCAR_PASS = os.getenv("TRACCAR_API_PASSWORD", "admin").strip()

# --- DEBUG LOGGING KONFIGURATION ---
LOG_SETTINGS = {
    "traccar_api": False,
    "gps_background_worker": False,
    "requests": False,
    "game_actions": False,
    "server_status": False
}
TRACCAR_LOG_FILE = os.path.join(BASE_DIR, 'log.json')
traccar_log_lock = threading.Lock()
_debug_logs_buffer = {}
_debug_logs_dirty = False
_debug_logs_lock = threading.Lock()


def _init_debug_logs():
    global _debug_logs_buffer
    with _debug_logs_lock:
        _debug_logs_buffer = {}
        if os.path.exists(TRACCAR_LOG_FILE):
            try:
                with open(TRACCAR_LOG_FILE, 'r', encoding='utf-8') as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        for cat, entries in loaded.items():
                            if isinstance(entries, list):
                                _debug_logs_buffer[cat] = deque(entries[-1000:], maxlen=1000)
            except Exception as e:
                app.logger.error(f"Fehler beim Laden von {TRACCAR_LOG_FILE}: {e}")


def flush_debug_logs():
    global _debug_logs_dirty
    with _debug_logs_lock:
        if not _debug_logs_dirty:
            return
        try:
            dump_dict = {cat: list(entries) for cat, entries in _debug_logs_buffer.items()}
            temp_file = TRACCAR_LOG_FILE + ".tmp"
            with open(temp_file, 'w', encoding='utf-8') as f:
                json.dump(dump_dict, f, indent=2, ensure_ascii=False)
            os.replace(temp_file, TRACCAR_LOG_FILE)
            _debug_logs_dirty = False
        except Exception as e:
            app.logger.error(f"Fehler beim Schreiben von {TRACCAR_LOG_FILE}: {e}")


def write_debug_log(category, payload):
    """Schreibt Debug-Logs nach Kategorien getrennt thread-sicher in den In-Memory-Puffer."""
    global _debug_logs_dirty
    if not LOG_SETTINGS.get(category, False):
        return

    with _debug_logs_lock:
        if category not in _debug_logs_buffer:
            _debug_logs_buffer[category] = deque(maxlen=1000)
        _debug_logs_buffer[category].append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": payload
        })
        _debug_logs_dirty = True


def _debug_log_flush_worker():
    while True:
        time.sleep(5)
        flush_debug_logs()


_init_debug_logs()
threading.Thread(target=_debug_log_flush_worker, daemon=True).start()
atexit.register(flush_debug_logs)

def write_traccar_api_log(data):
    write_debug_log("traccar_api", data)

traccar_lock = threading.RLock()
install_lock = threading.Lock()
gps_rules_lock = threading.Lock()
traccar_session = requests.Session()
traccar_process = None
traccar_ready = False
traccar_last_error = "Initialisiere..."

# In-Memory Log für das Debug-Dashboard (/traccar_debug-<adminpin>)
recent_traccar_webhooks = deque(maxlen=25)
debug_test_events = {}

# Merkt sich pro Team die zuletzt im Admin-Log gemeldete GPS-Ausfall-Stufe (5, 10, 15, ...)
gps_inactivity_notified_stage = {}




# --- DATENBANK SETUP & MIGRATION ---
def ensure_column(cursor, table_name, column_name, column_type):
    cursor.execute(f"PRAGMA table_info({table_name})")
    existing_cols = [row[1] for row in cursor.fetchall()]
    if column_name not in existing_cols:
        cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")



# --- IN-MEMORY RATE LIMITER FÜR LOGINS ---
class LoginRateLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._failures = {}
        self._lockouts = {}

    def is_blocked(self, ip, target):
        now = time.time()
        with self._lock:
            lockout = self._lockouts.get((ip, target), 0)
            if now < lockout:
                return True
            if (ip, target) in self._lockouts:
                del self._lockouts[(ip, target)]
            fails = [t for t in self._failures.get((ip, target), []) if now - t <= 300]
            if fails:
                self._failures[(ip, target)] = fails
            else:
                self._failures.pop((ip, target), None)
            return False

    def record_failure(self, ip, target):
        now = time.time()
        with self._lock:
            fails = [t for t in self._failures.get((ip, target), []) if now - t <= 300]
            fails.append(now)
            self._failures[(ip, target)] = fails
            if len(fails) >= 5:
                self._lockouts[(ip, target)] = now + 300
                return True
            return False

    def record_success(self, ip, target):
        with self._lock:
            self._failures.pop((ip, target), None)
            self._lockouts.pop((ip, target), None)

    def reset(self, ip=None, target=None):
        with self._lock:
            if ip is not None and target is not None:
                self._failures.pop((ip, target), None)
                self._lockouts.pop((ip, target), None)
            else:
                self._failures.clear()
                self._lockouts.clear()

login_rate_limiter = LoginRateLimiter()

def init_db():
    with sqlite3.connect(DB_FILE, timeout=10) as conn:
        c = conn.cursor()

        c.execute("PRAGMA journal_mode=WAL;")
        c.execute("PRAGMA synchronous=NORMAL;")

        c.execute('''CREATE TABLE IF NOT EXISTS settings (
                        key TEXT PRIMARY KEY,
                        value TEXT
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS teams (
                        id TEXT PRIMARY KEY,
                        display_name TEXT,
                        pin TEXT,
                        role TEXT,
                        next_role TEXT,
                        slug TEXT,
                        deactivated INTEGER,
                        manual_points INTEGER
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS team_stops (
                        team_id TEXT,
                        stop_name TEXT,
                        submitted_at TEXT,
                        actual_timestamp TEXT,
                        action_id TEXT,
                        FOREIGN KEY(team_id) REFERENCES teams(id)
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS team_catches (
                        hunter_id TEXT,
                        prey_id TEXT,
                        submitted_at TEXT,
                        actual_timestamp TEXT,
                        action_id TEXT,
                        FOREIGN KEY(hunter_id) REFERENCES teams(id),
                        FOREIGN KEY(prey_id) REFERENCES teams(id)
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS active_stops (
                        stop_name TEXT
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS bonus_stops (
                        stop_name TEXT
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS stop_history (
                        history_order INTEGER PRIMARY KEY AUTOINCREMENT,
                        stop_name TEXT
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS pending_requests (
                        id TEXT PRIMARY KEY,
                        type TEXT,
                        team TEXT,
                        team_name TEXT,
                        stop TEXT,
                        reporter TEXT,
                        reporter_name TEXT,
                        hunter TEXT,
                        hunter_name TEXT,
                        prey TEXT,
                        prey_name TEXT,
                        timestamp TEXT,
                        is_late INTEGER,
                        gps_check_until TEXT,
                        notified_admin INTEGER,
                        detected_actual_timestamp TEXT,
                        detected_distance REAL
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS action_logs (
                        id TEXT PRIMARY KEY,
                        type TEXT,
                        team TEXT,
                        team_name TEXT,
                        stop TEXT,
                        hunter TEXT,
                        hunter_name TEXT,
                        prey TEXT,
                        prey_name TEXT,
                        timestamp TEXT,
                        actual_timestamp TEXT,
                        desc TEXT,
                        is_late INTEGER,
                        admin_only INTEGER
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS team_locations (
                        team_id TEXT PRIMARY KEY,
                        lat REAL,
                        lon REAL,
                        updated_at TEXT,
                        batteryLevel REAL,
                        charge INTEGER,
                        motion INTEGER,
                        altitude REAL,
                        speed REAL,
                        course REAL,
                        accuracy REAL,
                        FOREIGN KEY(team_id) REFERENCES teams(id)
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS location_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        team_id TEXT,
                        lat REAL,
                        lon REAL,
                        timestamp TEXT,
                        batteryLevel REAL,
                        charge INTEGER,
                        motion INTEGER,
                        altitude REAL,
                        speed REAL,
                        course REAL,
                        accuracy REAL,
                        FOREIGN KEY(team_id) REFERENCES teams(id)
                    )''')

        c.execute('''CREATE INDEX IF NOT EXISTS idx_location_history_team_timestamp
                     ON location_history (team_id, timestamp)''')

        c.execute('''CREATE TABLE IF NOT EXISTS replay_stop_lifecycle (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        stop_name TEXT,
                        active_from TEXT,
                        active_until TEXT
                    )''')

        # NEU: Tabelle für den Rollen-Lebenszyklus
        c.execute('''CREATE TABLE IF NOT EXISTS replay_role_lifecycle (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        team_id TEXT,
                        role TEXT,
                        active_from TEXT,
                        active_until TEXT
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS gps_outages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        team_id TEXT,
                        offline_from TEXT,
                        offline_until TEXT,
                        FOREIGN KEY(team_id) REFERENCES teams(id)
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS geofence_violations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        team_id TEXT,
                        violation_from TEXT,
                        violation_until TEXT,
                        FOREIGN KEY(team_id) REFERENCES teams(id)
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS push_subscriptions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        team_id TEXT,
                        is_admin INTEGER DEFAULT 0,
                        endpoint TEXT UNIQUE NOT NULL,
                        p256dh TEXT NOT NULL,
                        auth TEXT NOT NULL,
                        preferences_json TEXT NOT NULL,
                        created_at TEXT,
                        updated_at TEXT
                    )''')

        c.execute('''CREATE TABLE IF NOT EXISTS powerup_purchases (
                        id TEXT PRIMARY KEY,
                        buyer_team_id TEXT,
                        powerup_type TEXT,
                        cost INTEGER,
                        target_team_id TEXT,
                        target_stop TEXT,
                        payload_json TEXT,
                        created_at TEXT,
                        active_from TEXT,
                        expires_at TEXT,
                        status TEXT,
                        completed_at TEXT,
                        acknowledged_at TEXT
                    )''')

        # Sicherstellen, dass bestehende Datenbanken nahtlos um die neuen Zeitspalten erweitert werden
        ensure_column(c, "teams", "manual_tokens", "INTEGER DEFAULT 0")
        ensure_column(c, "team_stops", "submitted_at", "TEXT")
        ensure_column(c, "team_stops", "actual_timestamp", "TEXT")
        ensure_column(c, "team_stops", "action_id", "TEXT")
        ensure_column(c, "team_stops", "points_override", "REAL")
        ensure_column(c, "team_catches", "submitted_at", "TEXT")
        ensure_column(c, "team_catches", "actual_timestamp", "TEXT")
        ensure_column(c, "team_catches", "action_id", "TEXT")
        ensure_column(c, "pending_requests", "gps_check_until", "TEXT")
        ensure_column(c, "pending_requests", "notified_admin", "INTEGER")
        ensure_column(c, "pending_requests", "detected_actual_timestamp", "TEXT")
        ensure_column(c, "pending_requests", "detected_distance", "REAL")
        ensure_column(c, "pending_requests", "is_catcher_mission", "INTEGER")
        ensure_column(c, "pending_requests", "powerup_purchase_id", "TEXT")
        ensure_column(c, "action_logs", "actual_timestamp", "TEXT")
        ensure_column(c, "action_logs", "admin_only", "INTEGER")

        # Neue Telemetrie-Spalten sicherstellen
        for col_name, col_type in [
            ("batteryLevel", "REAL"),
            ("charge", "INTEGER"),
            ("motion", "INTEGER"),
            ("altitude", "REAL"),
            ("speed", "REAL"),
            ("course", "REAL"),
            ("accuracy", "REAL"),
        ]:
            ensure_column(c, "team_locations", col_name, col_type)
            ensure_column(c, "location_history", col_name, col_type)

        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('admin_slug', ?)", (ADMIN_SLUG,))
        c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('active_stops_dataset', 'Catch_Haltestellen.json')")

    conn.commit()

init_db()
load_active_stops_data()

# === SUBPATH_ROUTING_START ===
# --- DYNAMISCHE SUBPFAD- & TRACCAR-POSITIONS-KONFIGURATION ---
DEFAULT_URL_ROUTING_CONFIG = {
    "base_path_mode": "auto",       # "auto" (X-Forwarded-Prefix) oder "manual"
    "base_path": "",                # z. B. "" (Root / :443) oder "/catchme"
    "position_mode": "auto",        # "auto" (<Website-URL>/position) oder "manual"
    "position_target": "/position"  # z. B. "/catchme/position", "/position", ":5055" oder "https://..."
}

_url_routing_lock = threading.Lock()
_url_routing_cache = None


def normalize_base_path(raw_path):
    p = str(raw_path or "").strip()
    if not p or p == "/":
        return ""
    if not p.startswith("/"):
        p = "/" + p
    return p.rstrip("/")


def get_url_routing_config():
    global _url_routing_cache
    with _url_routing_lock:
        if _url_routing_cache is not None:
            return dict(_url_routing_cache)
        cfg = dict(DEFAULT_URL_ROUTING_CONFIG)
        try:
            with sqlite3.connect(DB_FILE, timeout=5) as conn:
                c = conn.cursor()
                c.execute("SELECT value FROM settings WHERE key = 'url_routing_config'")
                row = c.fetchone()
                if row and row[0]:
                    loaded = json.loads(row[0])
                    if isinstance(loaded, dict):
                        cfg.update(loaded)
        except Exception as e:
            app.logger.warning(f"Konnte url_routing_config nicht laden: {e}")

        cfg["base_path_mode"] = "manual" if cfg.get("base_path_mode") == "manual" else "auto"
        cfg["base_path"] = normalize_base_path(cfg.get("base_path", ""))
        cfg["position_mode"] = "manual" if cfg.get("position_mode") == "manual" else "auto"
        cfg["position_target"] = str(cfg.get("position_target") or "").strip()
        _url_routing_cache = cfg
        return dict(cfg)


def save_url_routing_config(new_cfg):
    global _url_routing_cache
    cfg = get_url_routing_config()
    if "base_path_mode" in new_cfg:
        cfg["base_path_mode"] = "manual" if new_cfg["base_path_mode"] == "manual" else "auto"
    if "base_path" in new_cfg:
        cfg["base_path"] = normalize_base_path(new_cfg["base_path"])
    if "position_mode" in new_cfg:
        cfg["position_mode"] = "manual" if new_cfg["position_mode"] == "manual" else "auto"
    if "position_target" in new_cfg:
        cfg["position_target"] = str(new_cfg["position_target"] or "").strip()

    with _url_routing_lock:
        with sqlite3.connect(DB_FILE, timeout=10) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('url_routing_config', ?)",
                (json.dumps(cfg, ensure_ascii=False),)
            )
            conn.commit()
        _url_routing_cache = dict(cfg)
    return dict(cfg)


def get_effective_base_path():
    cfg = get_url_routing_config()
    if cfg["base_path_mode"] == "manual":
        return cfg["base_path"]
    header_prefix = request.headers.get("X-Forwarded-Prefix", "") or request.script_root or ""
    if "," in header_prefix:
        header_prefix = header_prefix.split(",")[0]
    return normalize_base_path(header_prefix)


def get_external_origin():
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "http").split(",")[0].strip()
    host = (request.headers.get("X-Forwarded-Host") or request.host or "").split(",")[0].strip()
    return f"{proto}://{host}".rstrip("/")


def get_public_base_url():
    return f"{get_external_origin()}{get_effective_base_path()}"


def get_traccar_position_url():
    cfg = get_url_routing_config()
    origin = get_external_origin()
    prefix = get_effective_base_path()

    if cfg["position_mode"] == "manual" and cfg["position_target"]:
        target = cfg["position_target"]
        if target.startswith(("http://", "https://")):
            return target.rstrip("/")
        if target.startswith(":"):
            host_only = (request.headers.get("X-Forwarded-Host") or request.host or "").split(",")[0].strip().split(":")[0]
            return f"http://{host_only}{target}"
        if not target.startswith("/"):
            target = "/" + target
        return f"{origin}{target}"

    return f"{origin}{prefix}/position"


class DynamicPrefixMiddleware:
    """Setzt SCRIPT_NAME aus Debug-Config oder X-Forwarded-Prefix und strippt den Prefix falls nötig."""
    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        cfg = get_url_routing_config()
        if cfg["base_path_mode"] == "manual":
            prefix = cfg["base_path"]
        else:
            raw_hdr = environ.get("HTTP_X_FORWARDED_PREFIX", "")
            prefix = normalize_base_path(raw_hdr.split(",")[0] if raw_hdr else "")

        if prefix:
            environ["SCRIPT_NAME"] = prefix
            path_info = environ.get("PATH_INFO", "")
            if path_info == prefix:
                environ["PATH_INFO"] = "/"
            elif path_info.startswith(prefix + "/"):
                environ["PATH_INFO"] = path_info[len(prefix):]

        return self.wsgi_app(environ, start_response)


app.wsgi_app = DynamicPrefixMiddleware(
    ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=0)
)


@app.context_processor
def inject_url_routing_vars():
    return {
        "app_base_path": get_effective_base_path(),
        "traccar_position_url": get_traccar_position_url()
    }


_HTML_ATTR_RE = re.compile(r'((?<=\s)(?:href|src|action)=["\'])(/(?!/)[^"\']*)')


@app.after_request
def rewrite_html_for_subpath(response):
    """
    1. Injiziert window.__APP_PREFIX__, window.withAppPrefix(), fetch()/XHR-Wrapper sowie
       einen Link-Klick-Schutz in jede HTML-Seite (auch für Hintergrund-Polling & dynamische Links).
    2. Schreibt root-relative HTML-Attribute (href/src/action="/...") auf den aktiven Subpfad um.
    """
    if response.direct_passthrough or response.mimetype != "text/html":
        return response

    prefix = get_effective_base_path()
    try:
        html = response.get_data(as_text=True)
    except Exception:
        return response

    bootstrap_js = f"""<script>
(function() {{
    var P = {json.dumps(prefix)};
    window.__APP_PREFIX__ = P;
    window.withAppPrefix = function(url) {{
        if (typeof url !== 'string' || !P) return url;
        if (!url.startsWith('/') || url.startsWith('//')) return url;
        if (url === P || url.startsWith(P + '/')) return url;
        return P + url;
    }};
    var origFetch = window.fetch;
    if (origFetch) {{
        window.fetch = function(input, init) {{
            if (typeof input === 'string') {{
                input = window.withAppPrefix(input);
            }} else if (input && typeof Request !== 'undefined' && input instanceof Request) {{
                try {{
                    var u = new URL(input.url, window.location.origin);
                    if (u.origin === window.location.origin) {{
                        var rel = u.pathname + u.search + u.hash;
                        var nu = window.withAppPrefix(rel);
                        if (nu !== rel) {{
                            input = new Request(u.origin + nu, input);
                        }}
                    }}
                }} catch (e) {{}}
            }}
            return origFetch.call(this, input, init);
        }};
    }}
    if (typeof XMLHttpRequest !== 'undefined' && XMLHttpRequest.prototype && XMLHttpRequest.prototype.open) {{
        var origXhrOpen = XMLHttpRequest.prototype.open;
        XMLHttpRequest.prototype.open = function(method, url) {{
            if (typeof url === 'string') {{
                arguments[1] = window.withAppPrefix(url);
            }}
            return origXhrOpen.apply(this, arguments);
        }};
    }}
    function fixAnchorHref(ev) {{
        if (!P) return;
        var a = ev.target && ev.target.closest ? ev.target.closest('a[href]') : null;
        if (!a) return;
        var rawHref = a.getAttribute('href');
        if (!rawHref || !rawHref.startsWith('/') || rawHref.startsWith('//')) return;
        if (rawHref === P || rawHref.startsWith(P + '/')) return;
        a.setAttribute('href', P + rawHref);
    }}
    document.addEventListener('click', fixAnchorHref, true);
    document.addEventListener('auxclick', fixAnchorHref, true);
}})();
</script>"""

    if "<head>" in html:
        html = html.replace("<head>", "<head>\n" + bootstrap_js, 1)
    elif "<head " in html:
        html = re.sub(r"(<head[^>]*>)", r"\1\n" + bootstrap_js, html, count=1)

    if prefix:
        def _prefix_attr(match):
            attr_start, path = match.group(1), match.group(2)
            if path == prefix or path.startswith(prefix + "/"):
                return match.group(0)
            return f"{attr_start}{prefix}{path}"

        html = _HTML_ATTR_RE.sub(_prefix_attr, html)

    response.set_data(html)
    return response
# === SUBPATH_ROUTING_END ===


def is_valid_admin_slug(slug):
    return str(slug).strip() == ADMIN_SLUG


# --- GEODÄTISCHE & ZEITLICHE HILFSFUNKTIONEN (TRACCAR SPIELLOGIK) ---
def haversine_meters(lat1, lon1, lat2, lon2):
    R = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * R * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))



@app.template_filter('iso_time')
def format_iso_time(iso_str):
    if not iso_str:
        return ""
    try:
        dt = parse_iso_utc(iso_str)
        if not dt:
            return iso_str
        tz = ZoneInfo("Europe/Berlin")
        local_dt = dt.astimezone(tz)
        return local_dt.strftime("%H:%M:%S Uhr")
    except Exception:
        return str(iso_str)

def parse_iso_utc(iso_str):
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(str(iso_str).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def find_closest_stop_approach(conn, team_id, stop_name, start_dt, end_dt):
    """
    Sucht in location_history (sowie aktuellem Live-Standort) im Zeitfenster [start_dt, end_dt] den Punkt,
    an dem team_id der Haltestelle stop_name am nächsten war.
    Gibt (min_distance_meters, closest_timestamp_iso) oder (None, None) zurück.
    """
    if stop_name not in stops_data:
        return None, None
    stop_lat = stops_data[stop_name]["lat"]
    stop_lon = stops_data[stop_name]["lon"]

    c = conn.cursor()
    c.execute("""
        SELECT lat, lon, timestamp
        FROM location_history
        WHERE team_id = ? AND timestamp >= ? AND timestamp <= ?
        ORDER BY timestamp ASC
    """, (team_id, start_dt.isoformat(), end_dt.isoformat()))
    rows = list(c.fetchall())

    c.execute("""
        SELECT lat, lon, updated_at
        FROM team_locations
        WHERE team_id = ? AND updated_at >= ? AND updated_at <= ?
    """, (team_id, start_dt.isoformat(), end_dt.isoformat()))
    live_row = c.fetchone()
    if live_row:
        rows.append(live_row)

    if not rows:
        return None, None

    min_dist = None
    best_ts = None
    for r in rows:
        d = haversine_meters(r[0], r[1], stop_lat, stop_lon)
        if min_dist is None or d < min_dist:
            min_dist = d
            best_ts = r[2]

    return min_dist, best_ts



def get_stop_active_since(conn, stop_name, team_id=None):
    """Ermittelt das active_from der aktuellen offenen Haltestelle bzw. die effektive Aktivzeit für ein Läufer-Team."""
    c = conn.cursor()
    c.execute("""
        SELECT active_from
        FROM replay_stop_lifecycle
        WHERE stop_name = ? AND active_until IS NULL
        ORDER BY id DESC
        LIMIT 1
    """, (stop_name,))
    row = c.fetchone()
    stop_active_from = parse_iso_utc(row[0]) if (row and row[0]) else None

    role_active_from = None
    if team_id:
        c.execute("""
            SELECT active_from
            FROM replay_role_lifecycle
            WHERE team_id = ? AND role = 'läufer' AND active_until IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (team_id,))
        r_row = c.fetchone()
        if r_row and r_row[0]:
            role_active_from = parse_iso_utc(r_row[0])

    if stop_active_from and role_active_from:
        return max(stop_active_from, role_active_from)
    return stop_active_from or role_active_from


def find_last_historical_visit(conn, team_id, stop_name, start_dt, end_dt, radius_m):
    """
    Sucht im Zeitfenster [start_dt, end_dt] den letzten Besuch des Teams an stop_name innerhalb radius_m.
    Gibt (min_distance_meters, timestamp_iso) des besten Punktes während dieses letzten Aufenthalts zurück,
    oder (None, None).
    """
    if stop_name not in stops_data:
        return None, None
    stop_lat = stops_data[stop_name]["lat"]
    stop_lon = stops_data[stop_name]["lon"]

    c = conn.cursor()
    c.execute("""
        SELECT lat, lon, timestamp
        FROM location_history
        WHERE team_id = ? AND timestamp >= ? AND timestamp <= ?
        ORDER BY timestamp ASC
    """, (team_id, start_dt.isoformat(), end_dt.isoformat()))
    rows = list(c.fetchall())
    if not rows:
        return None, None

    inside_points = []
    for r in rows:
        d = haversine_meters(r[0], r[1], stop_lat, stop_lon)
        if d <= radius_m:
            dt = parse_iso_utc(r[2])
            if dt:
                inside_points.append((d, r[2], dt))

    if not inside_points:
        return None, None

    # Letzten zusammenhängenden Aufenthalt (Cluster) isolieren (max. 180s Lücke)
    last_cluster = [inside_points[-1]]
    for p in reversed(inside_points[:-1]):
        if (last_cluster[-1][2] - p[2]).total_seconds() <= 180:
            last_cluster.append(p)
        else:
            break

    best_point = min(last_cluster, key=lambda x: x[0])
    return best_point[0], best_point[1]

def find_closest_teams_approach(conn, hunter_id, prey_id, ref_dt=None, window_minutes=15, max_distance_meters=250.0):
    """
    Bestimmt den Zeitpunkt, an dem sich Fänger (hunter_id) und Läufer (prey_id)
    im Zeitraum vor ref_dt am nächsten waren (nur bei plausibler Annäherung < max_distance_meters).
    Falls keine passende GPS-Annäherung vorliegt, wird None zurückgegeben.
    """
    if ref_dt is None:
        ref_dt = datetime.now(timezone.utc)
    start_dt = ref_dt - timedelta(minutes=window_minutes)
    end_dt = ref_dt + timedelta(minutes=2)

    c = conn.cursor()
    c.execute("""
        SELECT lat, lon, timestamp
        FROM location_history
        WHERE team_id = ? AND timestamp >= ? AND timestamp <= ?
        ORDER BY timestamp ASC
    """, (hunter_id, start_dt.isoformat(), end_dt.isoformat()))
    hunter_rows = list(c.fetchall())
    c.execute("""
        SELECT lat, lon, updated_at
        FROM team_locations
        WHERE team_id = ? AND updated_at >= ? AND updated_at <= ?
    """, (hunter_id, start_dt.isoformat(), end_dt.isoformat()))
    hunter_live = c.fetchone()
    if hunter_live:
        hunter_rows.append(hunter_live)

    hunter_pts = [(r[0], r[1], parse_iso_utc(r[2]), r[2]) for r in hunter_rows]
    hunter_pts = [p for p in hunter_pts if p[2] is not None]

    c.execute("""
        SELECT lat, lon, timestamp
        FROM location_history
        WHERE team_id = ? AND timestamp >= ? AND timestamp <= ?
        ORDER BY timestamp ASC
    """, (prey_id, start_dt.isoformat(), end_dt.isoformat()))
    prey_rows = list(c.fetchall())
    c.execute("""
        SELECT lat, lon, updated_at
        FROM team_locations
        WHERE team_id = ? AND updated_at >= ? AND updated_at <= ?
    """, (prey_id, start_dt.isoformat(), end_dt.isoformat()))
    prey_live = c.fetchone()
    if prey_live:
        prey_rows.append(prey_live)

    prey_pts = [(r[0], r[1], parse_iso_utc(r[2]), r[2]) for r in prey_rows]
    prey_pts = [p for p in prey_pts if p[2] is not None]

    if not hunter_pts or not prey_pts:
        return None

    min_dist = None
    best_iso = None

    # Für jeden Messpunkt eines Teams den zeitlich nächstgelegenen Punkt des anderen Teams prüfen (max 120s Versatz & < 250m Distanz)
    for h_lat, h_lon, h_dt, h_iso in hunter_pts:
        closest_p = min(prey_pts, key=lambda p: abs((p[2] - h_dt).total_seconds()))
        p_lat, p_lon, p_dt, p_iso = closest_p
        if abs((p_dt - h_dt).total_seconds()) <= 120:
            dist = haversine_meters(h_lat, h_lon, p_lat, p_lon)
            if dist < max_distance_meters and (min_dist is None or dist < min_dist):
                min_dist = dist
                mid_ts = (h_dt.timestamp() + p_dt.timestamp()) / 2.0
                best_iso = datetime.fromtimestamp(mid_ts, tz=timezone.utc).isoformat()

    return best_iso


# --- LOKALER JAVA-TRACCAR MANAGER ---
def is_port_in_use(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex(('127.0.0.1', port)) == 0


def get_java_executable():
    sys_java = shutil.which("java")
    if sys_java:
        return sys_java

    if shutil.which("apt"):
        print("☕ Java wurde nicht gefunden. Installiere 'default-jre-headless'...")
        try:
            subprocess.run(["sudo", "apt", "update"], check=True)
            subprocess.run(["sudo", "apt", "install", "-y", "default-jre-headless"], check=True)
            return shutil.which("java")
        except Exception as e:
            print(f"⚠️ Konnte Java nicht automatisch via apt installieren: {e}")

    return None


def ensure_traccar_xml():
    if os.path.exists(TRACCAR_XML_PATH):
        with open(TRACCAR_XML_PATH, "r", encoding="utf-8") as f:
            content = f.read()
        updated = content
        if "host.docker.internal" in updated:
            updated = updated.replace("host.docker.internal", "127.0.0.1")
        if "<entry key='database.user'>admin</entry>" in updated:
            updated = updated.replace("<entry key='database.user'>admin</entry>", "<entry key='database.user'>sa</entry>")
            updated = re.sub(r"<entry key='database\.password'>.*?</entry>", "<entry key='database.password'></entry>", updated)
        if updated != content:
            print("🔧 Aktualisiere traccar.xml für lokalen Java-Betrieb...")
            with open(TRACCAR_XML_PATH, "w", encoding="utf-8") as f:
                f.write(updated)
        return

    xml_content = """<?xml version='1.0' encoding='UTF-8'?>
<!DOCTYPE properties SYSTEM 'http://java.sun.com/dtd/properties.dtd'>
<properties>
    <entry key='config.default'>./conf/default.xml</entry>
    <entry key='database.driver'>org.h2.Driver</entry>
    <entry key='database.url'>jdbc:h2:./data/database</entry>
    <entry key='database.user'>sa</entry>
    <entry key='database.password'></entry>
    <entry key='web.port'>8082</entry>
    <entry key='osmand.port'>5055</entry>
    <entry key='forward.enable'>true</entry>
    <entry key='forward.type'>json</entry>
    <entry key='forward.url'>http://127.0.0.1:5000/api/traccar</entry>
    <entry key='forward.retry.enable'>true</entry>
</properties>
"""
    with open(TRACCAR_XML_PATH, "w", encoding="utf-8") as f:
        f.write(xml_content)


def ensure_traccar_installed():
    with install_lock:
        ensure_traccar_xml()
        os.makedirs(TRACCAR_DATA_DIR, exist_ok=True)
        os.makedirs(TRACCAR_LOGS_DIR, exist_ok=True)

        if os.path.isfile(TRACCAR_JAR_PATH):
            return True

        print(f"📥 Lade portables Traccar v{TRACCAR_VERSION} (traccar-other) in ./traccar_runtime herunter...")
        os.makedirs(TRACCAR_RUNTIME_DIR, exist_ok=True)

        url = f"https://github.com/traccar/traccar/releases/download/v{TRACCAR_VERSION}/traccar-other-{TRACCAR_VERSION}.zip"
        zip_path = os.path.join(TRACCAR_RUNTIME_DIR, f"traccar-other-{TRACCAR_VERSION}.zip")

        try:
            if os.path.exists(zip_path):
                os.remove(zip_path)

            urllib.request.urlretrieve(url, zip_path)
            print("📦 Entpacke Traccar direkt in ./traccar_runtime ...")
            with zipfile.ZipFile(zip_path, 'r') as zf:
                zf.extractall(TRACCAR_RUNTIME_DIR)

            if os.path.isfile(zip_path):
                os.remove(zip_path)

            if os.path.isfile(TRACCAR_JAR_PATH):
                print("✅ Traccar erfolgreich lokal in ./traccar_runtime bereitgestellt!")
                return True
            else:
                print("❌ Fehler: tracker-server.jar wurde nach dem Entpacken nicht gefunden.")
                return False
        except Exception as e:
            print(f"❌ Download/Entpacken von Traccar fehlgeschlagen: {e}")
            if os.path.exists(zip_path):
                try:
                    os.remove(zip_path)
                except Exception:
                    pass
            return False


def stop_traccar_process():
    global traccar_process
    if traccar_process and traccar_process.poll() is None:
        print("🛑 Beende lokalen Java-Traccar-Server...")
        try:
            traccar_process.terminate()
            traccar_process.wait(timeout=5)
        except Exception:
            try:
                traccar_process.kill()
            except Exception:
                pass
    traccar_process = None

atexit.register(stop_traccar_process)


def start_traccar_server():
    global traccar_process, traccar_last_error

    if not ensure_traccar_installed():
        traccar_last_error = "Traccar-Download in ./traccar_runtime fehlgeschlagen"
        return False

    if traccar_process and traccar_process.poll() is None:
        return True

    if is_port_in_use(8082):
        if ensure_traccar_credentials():
            print("ℹ️ Bestehender lokaler Traccar-Prozess auf Port 8082 gefunden und übernommen.")
            return True
        else:
            print("⚠️ Port 8082 ist bereits belegt (alter Container oder Prozess). Bereinige Port 8082 & 5055...")
            subprocess.run(["fuser", "-k", "8082/tcp"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["fuser", "-k", "5055/tcp"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            time.sleep(1)

    java_bin = get_java_executable()
    if not java_bin:
        traccar_last_error = "Kein Java (JRE) gefunden! Bitte 'sudo apt install default-jre-headless' ausführen."
        print(f"❌ {traccar_last_error}")
        return False

    log_file_path = os.path.join(TRACCAR_LOGS_DIR, "traccar-stdout.log")
    log_file = open(log_file_path, "a", encoding="utf-8")

    print(f"☕ Starte lokalen Java-Traccar-Server ({java_bin} -jar tracker-server.jar)...")
    try:
        traccar_process = subprocess.Popen(
            [java_bin, "-Dfile.encoding=UTF-8", "-jar", TRACCAR_JAR_PATH, TRACCAR_XML_PATH],
            cwd=TRACCAR_RUNTIME_DIR,
            stdout=log_file,
            stderr=subprocess.STDOUT
        )
        print(f"✅ Lokaler Traccar-Prozess gestartet (PID: {traccar_process.pid}).")
        return True
    except Exception as e:
        traccar_last_error = f"Startfehler: {e}"
        print(f"❌ Fehler beim Starten von Java-Traccar: {e}")
        return False


def reset_traccar_process_and_db():
    global traccar_ready, traccar_last_error, traccar_session
    with traccar_lock:
        print("🧨 Setze lokalen Java-Traccar-Server und H2-Datenbank zurück...")
        traccar_ready = False
        traccar_last_error = "Datenbank wird zurückgesetzt..."
        traccar_session = requests.Session()

        stop_traccar_process()
        subprocess.run(["fuser", "-k", "8082/tcp"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        subprocess.run(["fuser", "-k", "5055/tcp"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(1)

        try:
            if os.path.exists(TRACCAR_DATA_DIR):
                shutil.rmtree(TRACCAR_DATA_DIR, ignore_errors=True)
            os.makedirs(TRACCAR_DATA_DIR, exist_ok=True)
            return start_traccar_server()
        except Exception as e:
            traccar_last_error = f"Reset-Fehler: {e}"
            return False


def ensure_traccar_credentials():
    global traccar_ready, traccar_last_error
    with traccar_lock:
        try:
            resp = traccar_session.post(
                f"{TRACCAR_BASE_URL}/session",
                data={"email": TRACCAR_USER, "password": TRACCAR_PASS},
                timeout=3
            )
            if resp.status_code == 200:
                traccar_session.auth = HTTPBasicAuth(TRACCAR_USER, TRACCAR_PASS)
                traccar_ready = True
                traccar_last_error = None
                return True

            reg_payload = {
                "name": TRACCAR_USER,
                "email": TRACCAR_USER,
                "password": TRACCAR_PASS
            }
            reg_resp = requests.post(f"{TRACCAR_BASE_URL}/users", json=reg_payload, timeout=4)
            if reg_resp.status_code in (200, 201):
                print(f"🔐 Frische Traccar-Datenbank erkannt: Admin-User '{TRACCAR_USER}' erfolgreich erstregistriert!")
                login_resp = traccar_session.post(
                    f"{TRACCAR_BASE_URL}/session",
                    data={"email": TRACCAR_USER, "password": TRACCAR_PASS},
                    timeout=3
                )
                if login_resp.status_code == 200:
                    traccar_session.auth = HTTPBasicAuth(TRACCAR_USER, TRACCAR_PASS)
                    traccar_ready = True
                    traccar_last_error = None
                    return True

            resp_default = traccar_session.post(
                f"{TRACCAR_BASE_URL}/session",
                data={"email": "admin", "password": "admin"},
                timeout=3
            )
            if resp_default.status_code == 200:
                user_data = resp_default.json()
                user_id = user_data.get("id")
                user_data["email"] = TRACCAR_USER
                user_data["name"] = TRACCAR_USER
                user_data["password"] = TRACCAR_PASS

                update_resp = traccar_session.put(
                    f"{TRACCAR_BASE_URL}/users/{user_id}",
                    json=user_data,
                    auth=HTTPBasicAuth("admin", "admin"),
                    timeout=5
                )
                if update_resp.status_code == 200:
                    print(f"🔐 Traccar Standard-Login erfolgreich auf '{TRACCAR_USER}' (.env) umgestellt!")
                    traccar_session.post(
                        f"{TRACCAR_BASE_URL}/session",
                        data={"email": TRACCAR_USER, "password": TRACCAR_PASS},
                        timeout=3
                    )
                    traccar_session.auth = HTTPBasicAuth(TRACCAR_USER, TRACCAR_PASS)
                    traccar_ready = True
                    traccar_last_error = None
                    return True
                else:
                    traccar_last_error = f"Admin-Update fehlgeschlagen (HTTP {update_resp.status_code})"
            else:
                traccar_last_error = f"Login abgelehnt (HTTP {resp.status_code}, Reg-HTTP {reg_resp.status_code})"

        except requests.exceptions.ConnectionError:
            traccar_last_error = "Port 8082 bootet noch (H2-Migration läuft)..."
        except requests.exceptions.Timeout:
            traccar_last_error = "Timeout auf Port 8082"
        except Exception as e:
            traccar_last_error = f"Fehler: {e}"

        traccar_ready = False
        return False


def sync_traccar_devices(teams_data=None):
    with traccar_lock:
        if not traccar_ready:
            if not ensure_traccar_credentials():
                return False

        if teams_data is None:
            try:
                with sqlite3.connect(DB_FILE, timeout=10) as conn:
                    conn.row_factory = sqlite3.Row
                    state = get_state(conn)
                    teams_data = state.get("teams_data", {})
            except Exception as e:
                print(f"⚠️ Konnte Teams für Traccar-Sync nicht aus DB lesen: {e}")
                return False

        try:
            resp = traccar_session.get(TRACCAR_API_URL, timeout=5)
            if resp.status_code == 401:
                if not ensure_traccar_credentials():
                    return False
                resp = traccar_session.get(TRACCAR_API_URL, timeout=5)

            if resp.status_code != 200:
                print(f"⚠️ Traccar Sync: Fehler beim Abrufen der Geräte (HTTP {resp.status_code})")
                return False

            existing_devices = resp.json()
            existing_by_slug = {dev["uniqueId"]: dev for dev in existing_devices if "uniqueId" in dev}

            desired_devices = {}
            for t_id, t_data in teams_data.items():
                if not t_data.get("deactivated", False):
                    slug = t_data.get("slug")
                    name = t_data.get("display_name", t_id)
                    if slug:
                        desired_devices[slug] = name

            try:
                with sqlite3.connect(DB_FILE, timeout=5) as conn:
                    c = conn.cursor()
                    c.execute("SELECT value FROM settings WHERE key = 'config'")
                    cfg_row = c.fetchone()
                    if cfg_row and cfg_row[0]:
                        cfg = json.loads(cfg_row[0])
                        if cfg.get("share_admin_location") and cfg.get("admin_traccar_slug"):
                            desired_devices[cfg["admin_traccar_slug"]] = "Admin (Spielleitung)"
            except Exception:
                pass

            for slug, name in desired_devices.items():
                if slug not in existing_by_slug:
                    payload = {"name": name, "uniqueId": slug}
                    create_res = traccar_session.post(TRACCAR_API_URL, json=payload, timeout=5)
                    if create_res.status_code in (200, 201):
                        print(f"✅ Traccar Sync: Gerät '{name}' (ID: {slug}) angelegt.")
                else:
                    dev = existing_by_slug[slug]
                    if dev.get("name") != name:
                        dev["name"] = name
                        upd_res = traccar_session.put(f"{TRACCAR_API_URL}/{dev['id']}", json=dev, timeout=5)
                        if upd_res.status_code == 200:
                            print(f"🔄 Traccar Sync: Gerät '{slug}' in '{name}' umbenannt.")

            for slug, dev in existing_by_slug.items():
                if slug.startswith("debug-koblenz-"):
                    continue
                if slug not in desired_devices:
                    del_res = traccar_session.delete(f"{TRACCAR_API_URL}/{dev['id']}", timeout=5)
                    if del_res.status_code in (200, 204):
                        print(f"🗑️ Traccar Sync: Veraltetes Gerät '{dev.get('name')}' (ID: {slug}) entfernt.")

            return True

        except Exception as e:
            print(f"⚠️ Traccar Sync fehlgeschlagen: {e}")
            return False


def trigger_traccar_sync_async(teams_data=None):
    """Startet die Traccar-Gerätesynchronisation asynchron im Hintergrund."""
    threading.Thread(target=sync_traccar_devices, args=(teams_data,), daemon=True).start()


# --- NEXTBIKE LIVE-API PROXY & CACHE ---
NEXTBIKE_CITIES_TTL = 12 * 3600  # 12 Stunden
NEXTBIKE_LIVE_TTL = 35  # 35 Sekunden
nextbike_cities_cache = {"data": None, "timestamp": 0}
nextbike_cities_lock = threading.Lock()
nextbike_live_cache = {}
nextbike_live_lock = threading.Lock()


def fetch_nextbike_cities():
    """Lädt und cached die weltweite Nextbike-Städteliste (Cache TTL: 12 Stunden)."""
    now_ts = time.time()
    with nextbike_cities_lock:
        if nextbike_cities_cache["data"] is not None and (now_ts - nextbike_cities_cache["timestamp"]) < NEXTBIKE_CITIES_TTL:
            return nextbike_cities_cache["data"]

        try:
            resp = requests.get("https://maps.nextbike.net/maps/nextbike-live.json?list_cities=1", timeout=15)
            resp.raise_for_status()
            raw = resp.json()
            cities = []
            for country in raw.get("countries", []):
                system_name = country.get("name", "")
                domain = country.get("domain", "")
                country_code = country.get("country", "")
                for city in country.get("cities", []):
                    num_places = int(city.get("num_places") or 0)
                    if num_places == 0:
                        continue
                    uid = city.get("uid")
                    if uid is None:
                        continue
                    cities.append({
                        "uid": int(uid),
                        "name": city.get("name", ""),
                        "system_name": system_name,
                        "domain": domain,
                        "country_code": country_code,
                        "lat": float(city.get("lat") or 0.0),
                        "lng": float(city.get("lng") or 0.0),
                        "num_places": num_places,
                        "available_bikes": int(city.get("available_bikes") or 0)
                    })
            nextbike_cities_cache["data"] = cities
            nextbike_cities_cache["timestamp"] = now_ts
            return cities
        except Exception as e:
            app.logger.warning(f"Nextbike Städteliste konnte nicht geladen werden: {e}")
            if nextbike_cities_cache["data"] is not None:
                return nextbike_cities_cache["data"]
            return []


def fetch_nextbike_live_for_cities(city_uids):
    """Lädt und cached Live-Stationen/Räder pro Stadt (Cache TTL: 35s) und dedupliziert über place.uid."""
    unique_uids = []
    seen_uid_arg = set()
    for u in city_uids or []:
        try:
            iu = int(u)
            if iu not in seen_uid_arg:
                seen_uid_arg.add(iu)
                unique_uids.append(iu)
        except (ValueError, TypeError):
            continue

    if not unique_uids:
        return []

    now_ts = time.time()
    merged = []
    seen_place_uids = set()

    with nextbike_live_lock:
        for uid in unique_uids:
            cached = nextbike_live_cache.get(uid)
            if cached is not None and (now_ts - cached["timestamp"]) < NEXTBIKE_LIVE_TTL:
                city_places = cached["places"]
            else:
                city_places = None
                try:
                    resp = requests.get(
                        f"https://maps.nextbike.net/maps/nextbike-live.json?city={uid}&bikes=0",
                        timeout=12
                    )
                    resp.raise_for_status()
                    raw = resp.json()
                    parsed = []
                    for country in raw.get("countries", []):
                        for city in country.get("cities", []):
                            for place in city.get("places", []):
                                p_uid = place.get("uid")
                                lat = place.get("lat")
                                lng = place.get("lng")
                                if p_uid is None or lat is None or lng is None:
                                    continue
                                bikes_avail = place.get("bikes_available_to_rent")
                                if bikes_avail is None:
                                    bikes_avail = place.get("bikes", 0)
                                spot = bool(place.get("spot"))
                                bike_flag = bool(place.get("bike"))
                                parsed.append({
                                    "uid": p_uid,
                                    "name": place.get("name", ""),
                                    "lat": float(lat),
                                    "lon": float(lng),
                                    "bikes": int(bikes_avail or 0),
                                    "racks": int(place.get("bike_racks") or 0),
                                    "free_racks": int(place.get("free_racks") or 0),
                                    "is_station": spot,
                                    "is_free_bike": bool(bike_flag and not spot)
                                })
                    nextbike_live_cache[uid] = {"places": parsed, "timestamp": now_ts}
                    city_places = parsed
                except Exception as e:
                    app.logger.warning(f"Nextbike Live-Daten für Stadt {uid} fehlgeschlagen: {e}")
                    city_places = cached["places"] if cached is not None else []

            for p in city_places:
                p_uid = p.get("uid")
                if p_uid in seen_place_uids:
                    continue
                seen_place_uids.add(p_uid)
                merged.append(p)

    return merged


# --- WEB PUSH & VAPID VERWALTUNG ---
vapid_keys_lock = threading.Lock()


# === VAPID_EMAIL_FIX ===
DEFAULT_VAPID_EMAIL = "tim.beutling@vcd-bs.de"


def _is_invalid_vapid_subject(sub):
    s = str(sub or "").strip().lower()
    if not s:
        return True
    if s.endswith(".local") or "@localhost" in s or "://localhost" in s:
        return True
    if not (s.startswith("mailto:") or s.startswith("https://")):
        return True
    if s.startswith("mailto:"):
        addr = s[7:]
        if "@" not in addr:
            return True
        domain = addr.split("@")[-1]
        if "." not in domain or domain.endswith(".") or domain.startswith("."):
            return True
    return False


def normalize_vapid_subject(raw_val):
    s = str(raw_val or "").strip()
    if not s:
        return ""
    if s.startswith(("mailto:", "https://")):
        return s
    if s.startswith("http://"):
        return "https://" + s[len("http://"):]
    return f"mailto:{s}"


def _clean_vapid_email_display(raw_val):
    s = str(raw_val or "").strip()
    if s.lower().startswith("mailto:"):
        s = s[7:].strip()
    return s


def _resolve_vapid_subject(conn=None):
    cfg_email = ""
    db_sub = ""
    own_conn = conn is None
    try:
        if own_conn:
            conn = sqlite3.connect(DB_FILE, timeout=10)
        c = conn.cursor()
        c.execute("SELECT key, value FROM settings WHERE key IN ('config', 'vapid_subject')")
        rows = {r[0]: r[1] for r in c.fetchall()}
        if rows.get("config"):
            try:
                cfg = json.loads(rows["config"])
                cfg_email = str(cfg.get("vapid_email") or "").strip()
            except Exception:
                pass
        db_sub = (rows.get("vapid_subject") or "").strip()
    except Exception:
        pass
    finally:
        if own_conn and conn is not None:
            conn.close()

    candidates = [
        normalize_vapid_subject(cfg_email),
        normalize_vapid_subject(os.getenv("VAPID_SUBJECT", "")),
        normalize_vapid_subject(db_sub),
        normalize_vapid_subject(DEFAULT_VAPID_EMAIL),
    ]
    for cand in candidates:
        if not _is_invalid_vapid_subject(cand):
            return cand
    return f"mailto:{DEFAULT_VAPID_EMAIL}"


def get_vapid_keys():
    """Liest VAPID-Schlüssel aus .env oder settings-Tabelle; nutzt Kontakt-E-Mail aus Settings (kein .local)."""
    env_pub = os.getenv("VAPID_PUBLIC_KEY", "").strip()
    env_priv = os.getenv("VAPID_PRIVATE_KEY", "").strip()

    if env_pub and env_priv:
        return env_pub, env_priv, _resolve_vapid_subject()

    with vapid_keys_lock:
        with sqlite3.connect(DB_FILE, timeout=10) as conn:
            c = conn.cursor()
            c.execute("SELECT key, value FROM settings WHERE key IN ('vapid_public_key', 'vapid_private_key', 'vapid_subject')")
            rows = {r[0]: r[1] for r in c.fetchall()}
            pub = (rows.get("vapid_public_key") or "").strip()
            priv = (rows.get("vapid_private_key") or "").strip()
            db_sub = (rows.get("vapid_subject") or "").strip()
            sub = _resolve_vapid_subject(conn)

            if pub and priv:
                if sub != db_sub:
                    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('vapid_subject', ?)", (sub,))
                    conn.commit()
                return pub, priv, sub

            vapid = Vapid()
            vapid.generate_keys()
            raw_pub = vapid.public_key.public_bytes(
                serialization.Encoding.X962,
                serialization.PublicFormat.UncompressedPoint
            )
            pub = b64urlencode(raw_pub)
            priv_val = vapid.private_key.private_numbers().private_value.to_bytes(32, "big")
            priv = b64urlencode(priv_val)

            c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('vapid_public_key', ?)", (pub,))
            c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('vapid_private_key', ?)", (priv,))
            c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('vapid_subject', ?)", (sub,))
            conn.commit()
            return pub, priv, sub

def _normalize_push_preferences(raw_prefs):
    prefs = dict(DEFAULT_PUSH_PREFERENCES)
    if isinstance(raw_prefs, str):
        try:
            raw_prefs = json.loads(raw_prefs)
        except Exception:
            raw_prefs = {}
    if isinstance(raw_prefs, dict):
        for k in DEFAULT_PUSH_PREFERENCES:
            if k in raw_prefs:
                prefs[k] = bool(raw_prefs[k])
    return prefs


def _dispatch_web_push(target_team_ids, event_type, title, body, url=None, force=False, exclude_team_ids=None, only_endpoint=None):
    """Sendet Web-Push-Benachrichtigungen an passende Abos und entfernt abgelaufene Endpoints (404/410)."""
    sent_count = 0
    errors = []
    try:
        pub_key, priv_key, subject = get_vapid_keys()
        with sqlite3.connect(DB_FILE, timeout=10) as conn:
            conn.row_factory = sqlite3.Row
            c = conn.cursor()
            c.execute("SELECT id, slug FROM teams")
            slug_map = {r["id"]: r["slug"] for r in c.fetchall()}
            c.execute("SELECT value FROM settings WHERE key = 'admin_slug'")
            adm_row = c.fetchone()
            adm_slug = adm_row["value"] if adm_row else ADMIN_SLUG

            c.execute("SELECT id, team_id, is_admin, endpoint, p256dh, auth, preferences_json FROM push_subscriptions")
            subs = c.fetchall()

        exclude_set = set(exclude_team_ids or [])
        target_set = set(target_team_ids) if target_team_ids is not None else None
        expired_endpoints = []

        for sub in subs:
            if only_endpoint and sub["endpoint"] != only_endpoint:
                continue
            is_admin_sub = bool(sub["is_admin"])
            t_id = "__admin__" if is_admin_sub else sub["team_id"]
            if t_id in exclude_set:
                continue
            if target_set is not None and t_id not in target_set:
                continue

            prefs = _normalize_push_preferences(sub["preferences_json"])
            if not force and event_type and event_type != "test":
                if not prefs.get(event_type, True):
                    continue

            sub_url = url
            if not sub_url:
                if is_admin_sub:
                    sub_url = f"/adminconsole-{adm_slug}"
                elif t_id in slug_map:
                    sub_url = f"/team/{slug_map[t_id]}"
                else:
                    sub_url = "/"

            payload = json.dumps({
                "title": title,
                "body": body,
                "url": sub_url,
                "event_type": event_type or "info"
            }, ensure_ascii=False)

            sub_info = {
                "endpoint": sub["endpoint"],
                "keys": {
                    "p256dh": sub["p256dh"],
                    "auth": sub["auth"]
                }
            }
            try:
                webpush(
                    subscription_info=sub_info,
                    data=payload,
                    vapid_private_key=priv_key,
                    vapid_claims={"sub": subject},
                    timeout=8
                )
                sent_count += 1
            except WebPushException as ex:
                status_code = ex.response.status_code if ex.response is not None else None
                if status_code in (404, 410):
                    expired_endpoints.append(sub["endpoint"])
                errors.append(f"HTTP {status_code or 'Err'}: {str(ex)}")
            except Exception as ex:
                errors.append(str(ex))

        if expired_endpoints:
            with sqlite3.connect(DB_FILE, timeout=10) as conn:
                c = conn.cursor()
                for ep in expired_endpoints:
                    c.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (ep,))
                conn.commit()
    except Exception as e:
        errors.append(str(e))
    return sent_count, errors


def send_push_notification(target_team_ids, event_type, title, body, url=None, force=False, exclude_team_ids=None):
    """Startet Web-Push-Versand asynchron im Hintergrund-Thread."""
    threading.Thread(
        target=_dispatch_web_push,
        args=(target_team_ids, event_type, title, body, url, force, exclude_team_ids),
        daemon=True
    ).start()


def queue_push(state, target_team_ids, event_type, title, body, url=None, force=False, exclude_team_ids=None):
    """Merkt Push-Benachrichtigungen für den Versand nach erfolgreichem DB-Commit vor."""
    state.setdefault("_pending_pushes", []).append({
        "target_team_ids": target_team_ids,
        "event_type": event_type,
        "title": title,
        "body": body,
        "url": url,
        "force": force,
        "exclude_team_ids": exclude_team_ids
    })


def flush_queued_pushes(state):
    pending = state.pop("_pending_pushes", [])
    for item in pending:
        send_push_notification(
            item["target_team_ids"],
            item["event_type"],
            item["title"],
            item["body"],
            url=item.get("url"),
            force=item.get("force", False),
            exclude_team_ids=item.get("exclude_team_ids")
        )


def queue_stop_reached_pushes(state, catching_team_id, reached_stop, new_stop, is_neutral=False):
    """Erstellt rollenabhängige Push-Texte (Läufer sehen neue Haltestelle, Fänger nicht)."""
    teams_data = state.get("teams_data", {})
    if is_neutral:
        runners = [
            t_id for t_id, d in teams_data.items()
            if not d.get("deactivated", False) and d.get("role") == "läufer"
        ]
        if runners:
            msg = f"Haltestelle '{reached_stop}' wurde neutral ausgetauscht."
            if new_stop:
                msg += f" Neu aktiv: '{new_stop}'!"
            queue_push(state, runners, "stop_events", "🔄 Haltestelle ausgetauscht", msg)
        return

    display_name = teams_data.get(catching_team_id, {}).get("display_name", catching_team_id)
    for t_id, d in teams_data.items():
        if d.get("deactivated", False) or t_id == catching_team_id:
            continue
        if d.get("role") == "läufer":
            msg = f"{display_name} hat '{reached_stop}' erreicht."
            if new_stop:
                msg += f" Neu aktiv: '{new_stop}'!"
        else:
            msg = f"{display_name} hat '{reached_stop}' erreicht."
        queue_push(state, [t_id], "stop_events", "📍 Haltestelle erreicht", msg)


# --- POWERUP SHOP & TOKEN ENGINE ---
def get_merged_shop_config(config):
    """Merged die gespeicherte Shop-Konfiguration sauber mit allen Standardwerten."""
    base = copy.deepcopy(DEFAULT_POWERUP_SHOP_CONFIG)
    raw_shop = config.get("powerup_shop")
    if not isinstance(raw_shop, dict):
        return base

    for k in ("enabled", "token_interval_sec", "start_offset_min", "starting_tokens", "halftime_behavior", "limit_scope", "endgame_lock_min"):
        if k in raw_shop and raw_shop[k] is not None:
            base[k] = raw_shop[k]

    raw_cat = raw_shop.get("catalog")
    if isinstance(raw_cat, dict):
        for p_key, p_defaults in base["catalog"].items():
            if isinstance(raw_cat.get(p_key), dict):
                for sub_k, sub_v in raw_cat[p_key].items():
                    if sub_v is not None:
                        p_defaults[sub_k] = sub_v
    return base


def get_admin_traccar_slug(config):
    slug = str(config.get("admin_traccar_slug") or "").strip()
    if not slug:
        slug = f"admin_{uuid.uuid4().hex[:8]}"
        config["admin_traccar_slug"] = slug
    return slug


def _get_current_catcher_phase_start(conn, team_id):
    c = conn.cursor()
    c.execute("""
        SELECT active_from
        FROM replay_role_lifecycle
        WHERE team_id = ? AND role = 'fänger' AND active_until IS NULL
        ORDER BY id DESC
        LIMIT 1
    """, (team_id,))
    row = c.fetchone()
    if row and row[0]:
        return row[0]
    c.execute("""
        SELECT active_from
        FROM replay_role_lifecycle
        WHERE team_id = ? AND role = 'fänger'
        ORDER BY id DESC
        LIMIT 1
    """, (team_id,))
    row = c.fetchone()
    return row[0] if row and row[0] else None


def calculate_team_tokens(conn, state, team_id, phase, start_iso, end_iso, mid_iso, now_dt=None):
    """
    Single Source of Truth für Tokens direkt aus replay_role_lifecycle.
    Kontostand = verdiente_tokens + manual_tokens - sum(cost aller nicht-'undone' Käufe).
    """
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)

    config = state["config"]
    shop_cfg = get_merged_shop_config(config)
    interval_sec = max(1, int(shop_cfg.get("token_interval_sec", 60) or 60))
    start_offset_min = max(0, int(shop_cfg.get("start_offset_min", 0) or 0))
    starting_tokens = int(shop_cfg.get("starting_tokens", 0) or 0)
    halftime_behavior = str(shop_cfg.get("halftime_behavior", "freeze") or "freeze")

    team_data = state.get("teams_data", {}).get(team_id, {})
    manual_tokens = int(team_data.get("manual_tokens", 0) or 0)

    start_dt = parse_iso_utc(start_iso) if start_iso else None
    end_dt = parse_iso_utc(end_iso) if end_iso else None
    counting_start = (start_dt + timedelta(minutes=start_offset_min)) if start_dt else None
    counting_end = min(now_dt, end_dt) if end_dt else now_dt

    c = conn.cursor()
    c.execute("""
        SELECT active_from, active_until
        FROM replay_role_lifecycle
        WHERE team_id = ? AND role = 'fänger'
        ORDER BY id ASC
    """, (team_id,))
    catcher_segments = c.fetchall()

    if halftime_behavior == "reset" and len(catcher_segments) > 1:
        catcher_segments = [catcher_segments[-1]]

    total_catcher_sec = 0.0
    had_catcher_time = False
    latest_seg_start_iso = None
    for seg in catcher_segments:
        s_from = parse_iso_utc(seg[0])
        s_until = parse_iso_utc(seg[1]) or now_dt
        if not s_from:
            continue
        if counting_start:
            s_from = max(s_from, counting_start)
        s_until = min(s_until, counting_end)
        if s_until > s_from:
            had_catcher_time = True
            total_catcher_sec += (s_until - s_from).total_seconds()
            if latest_seg_start_iso is None or seg[0] > latest_seg_start_iso:
                latest_seg_start_iso = seg[0]

    earned_base = starting_tokens if (had_catcher_time or team_data.get("role") == "fänger") else 0
    earned_tokens = earned_base + int(total_catcher_sec // interval_sec)

    if halftime_behavior == "reset" and latest_seg_start_iso:
        c.execute("""
            SELECT COALESCE(SUM(cost), 0)
            FROM powerup_purchases
            WHERE buyer_team_id = ? AND status != 'undone' AND created_at >= ?
        """, (team_id, latest_seg_start_iso))
    else:
        c.execute("""
            SELECT COALESCE(SUM(cost), 0)
            FROM powerup_purchases
            WHERE buyer_team_id = ? AND status != 'undone'
        """, (team_id,))
    spent_row = c.fetchone()
    spent_tokens = int(spent_row[0] if spent_row and spent_row[0] is not None else 0)

    balance = earned_tokens + manual_tokens - spent_tokens
    rem_sec = int(math.ceil(interval_sec - (total_catcher_sec % interval_sec)))
    if rem_sec == 0:
        rem_sec = interval_sec

    return {
        "balance": balance,
        "earned_tokens": earned_tokens,
        "manual_tokens": manual_tokens,
        "spent_tokens": spent_tokens,
        "next_token_in_sec": rem_sec if (phase == "game" and team_data.get("role") == "fänger") else None,
        "interval_sec": interval_sec
    }


def _get_phase_end_dt(state, start_iso, end_iso, mid_iso, now_dt):
    config = state["config"]
    end_dt = parse_iso_utc(end_iso) if end_iso else None
    mid_dt = parse_iso_utc(mid_iso) if mid_iso else None
    if config.get("enable_mid_game_swap", True) and not state.get("roles_swapped", False) and mid_dt and now_dt < mid_dt:
        return mid_dt
    return end_dt


def _expire_outdated_powerups(conn, state, now_dt):
    now_iso = now_dt.isoformat()
    c = conn.cursor()
    c.execute("""
        UPDATE powerup_purchases
        SET status = 'expired'
        WHERE status = 'active' AND expires_at IS NOT NULL AND expires_at <= ?
    """, (now_iso,))



def point_in_polygon(lat, lon, polygon):
    """
    Ray casting algorithm. Prüft, ob ein Punkt (lat, lon) innerhalb eines Polygons liegt.
    polygon ist eine Liste von [lat, lon] Koordinaten oder Dicts {"lat": ..., "lon": ...}.
    """
    if not polygon or not isinstance(polygon, (list, tuple)):
        return False

    pts = []
    for pt in polygon:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            try:
                pts.append((float(pt[0]), float(pt[1])))
            except (ValueError, TypeError):
                continue
        elif isinstance(pt, dict):
            try:
                p_lat = float(pt.get("lat"))
                p_lon = float(pt.get("lon") if pt.get("lon") is not None else pt.get("lng"))
                pts.append((p_lat, p_lon))
            except (ValueError, TypeError):
                continue

    if len(pts) < 3:
        return False

    # Duplizierten Schlusspunkt entfernen falls vorhanden
    if pts[0] == pts[-1] and len(pts) > 3:
        pts = pts[:-1]

    n = len(pts)
    inside = False
    p1_lat, p1_lon = pts[0]
    for i in range(1, n + 1):
        p2_lat, p2_lon = pts[i % n]
        if min(p1_lat, p2_lat) < lat <= max(p1_lat, p2_lat):
            if p1_lat != p2_lat:
                x_inters = (lat - p1_lat) * (p2_lon - p1_lon) / (p2_lat - p1_lat) + p1_lon
                if lon <= x_inters:
                    inside = not inside
        p1_lat, p1_lon = p2_lat, p2_lon

    return inside


# --- HINTERGRUND-PRÜFUNG FÜR GPS-INAKTIVITÄT & 1-MINUTEN-HALTESTELLEN-CHECKS ---
def check_game_gps_rules():
    """
    Wird regelmäßig im Hintergrund ausgeführt:
    1. Prüft offene Haltestellen-Anfragen im 1-Minuten-Nachprüfungsfenster.
    2. Prüft während des aktiven Spiels, ob Teams seit 5, 10, 15... Minuten keinen Standort geschickt haben,
       und trägt dies in die Aktions-Historie des Admins ein.
    """
    if not gps_rules_lock.acquire(blocking=False):
        return

    telegram_messages = []
    now_utc = datetime.now(timezone.utc)
    summary_actions = {
        "auto_approvals": [],
        "new_gps_warnings": [],
        "resolved_gps_warnings": [],
        "geofence_violations": []
    }

    try:
        with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
            conn.row_factory = sqlite3.Row
            state = get_state(conn)
            phase, start_iso, end_iso, _, _ = update_game_time_state(conn, state)
            config = state["config"]
            state_changed = False

            # 0. Abgelaufene Powerups auf 'expired' setzen
            _expire_outdated_powerups(conn, state, now_utc)

            # 1. 1-Minuten-Nachprüfung für offene Haltestellen-Anfragen
            if config.get("auto_approve_stops", False):
                radius_m = float(config.get("stop_radius_meters", 100))
                remaining_requests = []
                for req in state["pending_requests"]:
                    if req.get("type") == "stop" and req.get("gps_check_until"):
                        is_cm = bool(req.get("is_catcher_mission"))
                        if is_cm:
                            p_id = req.get("powerup_purchase_id")
                            c_chk = conn.cursor()
                            c_chk.execute("SELECT status, expires_at FROM powerup_purchases WHERE id = ?", (p_id,))
                            p_row = c_chk.fetchone()
                            if not p_row or p_row[0] != "active":
                                state_changed = True
                                continue
                        elif req.get("stop") not in state["active_stops"]:
                            # Haltestelle ist nicht mehr aktiv (z.B. von anderem Team geholt oder neu gewürfelt) -> verwerfen
                            state_changed = True
                            continue

                        req_dt = parse_iso_utc(req.get("timestamp")) or now_utc
                        until_dt = parse_iso_utc(req.get("gps_check_until"))
                        window_start = req_dt - timedelta(minutes=5)
                        if not is_cm:
                            effective_active_since = get_stop_active_since(conn, req["stop"], req["team"])
                            if effective_active_since:
                                window_start = max(window_start, effective_active_since)
                        window_end = min(now_utc, until_dt) if until_dt else now_utc

                        min_dist, closest_iso = find_closest_stop_approach(
                            conn, req["team"], req["stop"], window_start, window_end
                        )

                        if min_dist is not None and min_dist <= radius_m:
                            pts_ovr = config.get("points_stop_reached", 2) if is_cm else None
                            execute_stop_catch(
                                state, req["stop"], req["team"],
                                is_late=req.get("is_late", False),
                                submitted_ts=req.get("timestamp"),
                                actual_ts=closest_iso,
                                auto_approved=True,
                                points_override=pts_ovr,
                                is_catcher_mission=is_cm,
                                powerup_purchase_id=req.get("powerup_purchase_id")
                            )
                            if is_cm and req.get("powerup_purchase_id"):
                                conn.execute(
                                    "UPDATE powerup_purchases SET status = 'completed', completed_at = ? WHERE id = ?",
                                    (now_utc.isoformat(), req.get("powerup_purchase_id"))
                                )
                            state_changed = True
                            t_name = req.get("team_name", req["team"])
                            summary_actions["auto_approvals"].append({"team": t_name, "stop": req["stop"], "distance": round(min_dist, 1)})
                            telegram_messages.append(
                                f"✅ AUTO-GPS-FREIGABE (Nachprüfung): Team '{t_name}' hat Haltestelle '{req['stop']}' ({int(min_dist)}m) erreicht."
                            )
                            continue
                        elif until_dt and now_utc >= until_dt:
                            # 1 Minute ist abgelaufen -> wird zur regulären manuellen Admin-Anfrage
                            req.pop("gps_check_until", None)
                            if not req.get("notified_admin"):
                                req["notified_admin"] = True
                                t_name = req.get("team_name", req["team"])
                                telegram_messages.append(
                                    f"📬 MANUELLE FREIGABE NÖTIG: Team '{t_name}' möchte Haltestelle '{req['stop']}' eintragen (kein GPS-Punkt im {int(radius_m)}m Radius gefunden)."
                                )
                            state_changed = True
                    remaining_requests.append(req)
                state["pending_requests"] = remaining_requests

            # 2. 5 Minuten Standort-Ausfall-Historie & Geofence-Überwachung
            if phase in ("pre_game", "game", "post_game", "finished"):
                c = conn.cursor()
                c.execute("SELECT team_id, lat, lon, updated_at FROM team_locations")
                loc_rows = c.fetchall()
                loc_map = {r["team_id"]: parse_iso_utc(r["updated_at"]) for r in loc_rows}
                loc_data_map = {r["team_id"]: r for r in loc_rows}
                start_dt_utc = parse_iso_utc(start_iso)
                pre_start_utc = start_dt_utc - timedelta(minutes=5) if start_dt_utc else None
                end_dt_utc = parse_iso_utc(end_iso)
                enable_geofences = bool(config.get("enable_geofences", False))

                for t_id, t_data in state["teams_data"].items():
                    is_active_player = not t_data.get("deactivated", False) and t_data.get("role") in ("läufer", "fänger")
                    if not is_active_player:
                        # Offene Verstöße für inaktive/deaktivierte Teams schließen
                        c.execute("SELECT id FROM geofence_violations WHERE team_id = ? AND violation_until IS NULL", (t_id,))
                        open_gv = c.fetchone()
                        if open_gv:
                            c.execute("UPDATE geofence_violations SET violation_until = ? WHERE id = ?", (now_utc.isoformat(), open_gv["id"]))
                        continue

                    last_dt = loc_map.get(t_id)
                    ref_dt = pre_start_utc if (last_dt and pre_start_utc and last_dt < pre_start_utc) else (last_dt or pre_start_utc)

                    c.execute("SELECT id FROM gps_outages WHERE team_id = ? AND offline_until IS NULL", (t_id,))
                    open_outage = c.fetchone()

                    c.execute("SELECT id FROM geofence_violations WHERE team_id = ? AND violation_until IS NULL", (t_id,))
                    open_gv = c.fetchone()

                    if phase in ("post_game", "finished"):
                        if open_outage:
                            close_time = end_dt_utc.isoformat() if end_dt_utc else now_utc.isoformat()
                            c.execute("UPDATE gps_outages SET offline_until = ? WHERE id = ?", (close_time, open_outage["id"]))
                        if open_gv:
                            close_time = end_dt_utc.isoformat() if end_dt_utc else now_utc.isoformat()
                            c.execute("UPDATE geofence_violations SET violation_until = ? WHERE id = ?", (close_time, open_gv["id"]))
                        continue

                    # --- GPS-Ausfall-Prüfung ---
                    if ref_dt:
                        missing_sec = (now_utc - ref_dt).total_seconds()
                        if missing_sec >= 300:
                            if not open_outage:
                                c.execute("INSERT INTO gps_outages (team_id, offline_from) VALUES (?, ?)", (t_id, ref_dt.isoformat()))
                                t_name = t_data.get("display_name", t_id)
                                summary_actions["new_gps_warnings"].append({"team_id": t_id, "team_name": t_name})
                                state["action_log"].insert(0, {
                                    "id": str(uuid.uuid4()), "type": "gps_warning", "team": t_id, "team_name": t_name,
                                    "timestamp": ref_dt.isoformat(), "actual_timestamp": None, "desc": "Offline-Phase",
                                    "is_late": False, "admin_only": True
                                })
                                queue_push(
                                    state, [t_id], "gps_geofence_warnings",
                                    "⚠️ GPS-Signal fehlt",
                                    "Seit über 5 Minuten wurde kein GPS-Standort empfangen. Bitte prüft eure Traccar-App!"
                                )
                                state_changed = True
                        else:
                            if open_outage:
                                c.execute("UPDATE gps_outages SET offline_until = ? WHERE id = ?", (now_utc.isoformat(), open_outage["id"]))
                                for log in state["action_log"]:
                                    if log.get("type") == "gps_warning" and log.get("team") == t_id and log.get("actual_timestamp") is None:
                                        log["actual_timestamp"] = now_utc.isoformat()
                                        break
                                summary_actions["resolved_gps_warnings"].append(t_id)
                                state_changed = True

                    # --- Geofence-Prüfung direkt in Python ---
                    if enable_geofences and phase in ("pre_game", "game"):
                        loc_row = loc_data_map.get(t_id)
                        if loc_row and loc_row["lat"] is not None and loc_row["lon"] is not None:
                            try:
                                t_lat = float(loc_row["lat"])
                                t_lon = float(loc_row["lon"])
                                t_updated = loc_row["updated_at"] or now_utc.isoformat()
                                loc_dt = parse_iso_utc(loc_row["updated_at"])
                                if pre_start_utc and loc_dt and loc_dt < pre_start_utc:
                                    t_violation_ts = pre_start_utc.isoformat()
                                else:
                                    t_violation_ts = t_updated

                                is_violation = False
                                # 1. Spielfeldbegrenzung: Team muss innerhalb sein
                                if GEOFENCE_OUTER and len(GEOFENCE_OUTER) >= 3:
                                    if not point_in_polygon(t_lat, t_lon, GEOFENCE_OUTER):
                                        is_violation = True

                                # 2. Sperrzonen: Team darf in keiner Sperrzone sein
                                if not is_violation and GEOFENCE_EXCLUSION:
                                    for zone in GEOFENCE_EXCLUSION:
                                        if zone and len(zone) >= 3:
                                            if point_in_polygon(t_lat, t_lon, zone):
                                                is_violation = True
                                                break

                                if is_violation:
                                    if not open_gv:
                                        c.execute("INSERT INTO geofence_violations (team_id, violation_from) VALUES (?, ?)", (t_id, t_violation_ts))
                                        summary_actions["geofence_violations"].append(t_id)
                                        queue_push(
                                            state, [t_id], "gps_geofence_warnings",
                                            "🚨 Geofence-Warnung",
                                            "Ihr habt das Spielfeld verlassen oder eine Sperrzone betreten! Kehrt sofort zurück."
                                        )
                                        state_changed = True
                                else:
                                    if open_gv:
                                        c.execute("UPDATE geofence_violations SET violation_until = ? WHERE id = ?", (t_updated, open_gv["id"]))
                            except Exception as gf_err:
                                print(f"⚠️ Fehler beim Geofence-Check für Team {t_id}: {gf_err}")
                    else:
                        if open_gv:
                            c.execute("UPDATE geofence_violations SET violation_until = ? WHERE id = ?", (now_utc.isoformat(), open_gv["id"]))
            elif phase == "inactive":
                c = conn.cursor()
                c.execute("UPDATE geofence_violations SET violation_until = ? WHERE violation_until IS NULL", (now_utc.isoformat(),))

            if state_changed:
                save_state(conn, state)

    except Exception as e:
        print(f"⚠️ Fehler in check_game_gps_rules: {e}")
    finally:
        gps_rules_lock.release()

    for msg in telegram_messages:
        send_telegram_msg(msg)

    if LOG_SETTINGS.get("gps_background_worker", False):
        total_actions = (len(summary_actions["auto_approvals"]) +
                         len(summary_actions["new_gps_warnings"]) +
                         len(summary_actions["resolved_gps_warnings"]) +
                         len(summary_actions["geofence_violations"]))
        write_debug_log("gps_background_worker", {
            "summary": f"{len(summary_actions['auto_approvals'])} Auto-Approvals, {len(summary_actions['new_gps_warnings'])} Warnungen neu, {len(summary_actions['resolved_gps_warnings'])} Warnungen behoben, {len(summary_actions['geofence_violations'])} Geofence-Verstöße",
            "total_actions": total_actions,
            "actions": summary_actions
        })


def game_rules_background_worker():
    while True:
        time.sleep(5)
        check_game_gps_rules()


def server_status_logger_worker():
    """Hintergrund-Thread: Sammelt alle 2 Sekunden Systemmetriken, falls server_status aktiv ist."""
    while True:
        time.sleep(2)
        try:
            if LOG_SETTINGS.get("server_status", False):
                cpu_percent = psutil.cpu_percent(interval=None)
                ram = psutil.virtual_memory()
                metrics = {
                    "cpu_percent": cpu_percent,
                    "ram_percent": ram.percent,
                    "ram_used_mb": round((ram.total - ram.available) / (1024 ** 2), 1),
                    "ram_total_gb": round(ram.total / (1024 ** 3), 2)
                }
                write_debug_log("server_status", metrics)
        except Exception as e:
            app.logger.error(f"Fehler in server_status_logger_worker: {e}")


def traccar_background_worker():
    if not start_traccar_server():
        return

    print("⏳ Warte auf lokalen Traccar-Server (Port 8082)...")
    auth_401_failures = 0
    loop_count = 0
    auto_reset_done = False

    while True:
        loop_count += 1
        try:
            if traccar_process and traccar_process.poll() is not None:
                print(f"⚠️ Lokaler Traccar-Prozess hat sich beendet (Exit-Code {traccar_process.returncode}). Letzte Log-Zeilen:")
                log_file_path = os.path.join(TRACCAR_LOGS_DIR, "traccar-stdout.log")
                if os.path.exists(log_file_path):
                    with open(log_file_path, "r", encoding="utf-8", errors="ignore") as lf:
                        for line in lf.readlines()[-12:]:
                            print("   [Traccar]", line.strip())
                time.sleep(3)
                start_traccar_server()

            if ensure_traccar_credentials():
                sync_traccar_devices()
                break
            else:
                if loop_count % 3 == 0:
                    print(f"   ... warte auf Traccar ({traccar_last_error})")

                if traccar_last_error and ("HTTP 401" in traccar_last_error or "HTTP 400" in traccar_last_error):
                    auth_401_failures += 1
                    if auth_401_failures >= 3 and not auto_reset_done:
                        print("⚠️ Alte/inkompatible H2-Datenbank erkannt (Login fehlgeschlagen). Setze lokale Traccar-DB automatisch zurück...")
                        auto_reset_done = True
                        reset_traccar_process_and_db()
                        auth_401_failures = 0
                        time.sleep(4)
                        continue
        except Exception as e:
            print(f"Fehler im Traccar-Worker: {e}")
        time.sleep(2)

    print("🚀 Lokaler Java-Traccar-Server ist online, authentifiziert und synchronisiert!")
    while True:
        time.sleep(20)
        try:
            if traccar_process and traccar_process.poll() is not None:
                print("⚠️ Traccar-Prozess ausgefallen! Starte automatisch neu...")
                start_traccar_server()
                time.sleep(5)
            sync_traccar_devices()
        except Exception:
            pass


# --- HILFSFUNKTIONEN FÜR TELEGRAM ---
def parse_telegram_chats(raw_val):
    """
    Konvertiert sowohl das alte kommagetrennte String-Format als auch
    JSON-Listen in eine einheitliche Liste aus Dicts: [{'uid': ..., 'name': ..., 'chat_id': ...}]
    """
    if not raw_val:
        return []
    if isinstance(raw_val, list):
        result = []
        for idx, item in enumerate(raw_val):
            if isinstance(item, dict) and item.get("chat_id"):
                cid = str(item["chat_id"]).strip()
                if cid:
                    result.append({
                        "uid": str(item.get("uid") or uuid.uuid4().hex[:8]),
                        "name": str(item.get("name") or f"Chat {idx + 1}").strip(),
                        "chat_id": cid
                    })
        return result

    raw_str = str(raw_val).strip()
    if not raw_str:
        return []

    # Prüfen, ob es bereits ein JSON-String ist
    if raw_str.startswith("["):
        try:
            parsed = json.loads(raw_str)
            if isinstance(parsed, list):
                return parse_telegram_chats(parsed)
        except Exception:
            pass

    # Fallback: Klassischer kommagetrennter String (z.B. aus .env oder alter DB)
    cids = [c.strip() for c in re.split(r'[,;\s]+', raw_str) if c.strip()]
    return [
        {"uid": uuid.uuid4().hex[:8], "name": f"Empfänger {i + 1}", "chat_id": cid}
        for i, cid in enumerate(cids)
    ]


def mask_secret_string(val, visible_start=3, visible_end=3):
    """Maskiert sensible Strings wie Tokens oder Chat-IDs für die Anzeige."""
    s = str(val or "").strip()
    if not s:
        return ""
    if len(s) <= (visible_start + visible_end):
        return "•" * max(4, len(s))
    return f"{s[:visible_start]}••••{s[-visible_end:]}"


# --- HILFSFUNKTIONEN FÜR STATUS UND AKTIONEN ---
def _send_telegram_msg_async(text):
    try:
        with sqlite3.connect(DB_FILE, timeout=5) as conn:
            conn.row_factory = sqlite3.Row
            c = conn.cursor()
            c.execute("SELECT key, value FROM settings WHERE key IN ('config', 'telegram_enabled', 'telegram_bot_token', 'telegram_chat_ids')")
            rows = {r['key']: r['value'] for r in c.fetchall()}

        enabled = False
        token = ""
        chat_entries = []

        if 'config' in rows and rows['config']:
            try:
                cfg = json.loads(rows['config'])
                enabled = bool(cfg.get("telegram_enabled", False))
                token = str(cfg.get("telegram_bot_token", "")).strip()
                chat_entries = parse_telegram_chats(cfg.get("telegram_chat_ids", []))
            except Exception:
                pass

        if 'telegram_enabled' in rows and rows['telegram_enabled'] is not None:
            val = str(rows['telegram_enabled']).strip().lower()
            enabled = val in ('1', 'true', 'yes')
        if 'telegram_bot_token' in rows and rows['telegram_bot_token'] is not None:
            token = str(rows['telegram_bot_token']).strip()
        if 'telegram_chat_ids' in rows and rows['telegram_chat_ids'] is not None:
            chat_entries = parse_telegram_chats(rows['telegram_chat_ids'])

        # Fallbacks auf Umgebungsvariablen nur, falls noch gar nichts konfiguriert wurde
        if not token and 'telegram_bot_token' not in rows:
            token = os.getenv("TELEGRAM_TOKEN", "").strip()
        if not chat_entries and 'telegram_chat_ids' not in rows:
            chat_entries = parse_telegram_chats(os.getenv("TELEGRAM_CHAT_ID", "").strip())

        if not enabled or not token or not chat_entries:
            return

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        for entry in chat_entries:
            chat_id = entry.get("chat_id")
            if not chat_id:
                continue
            try:
                requests.post(url, data={'chat_id': chat_id, 'text': text}, timeout=5)
            except Exception as e:
                print(f"Telegram error for chat_id {entry.get('name', chat_id)}: {e}")
    except Exception as e:
        print(f"Telegram send error: {e}")



def send_telegram_msg(text):
    threading.Thread(target=_send_telegram_msg_async, args=(text,), daemon=True).start()

def generate_slug(display_name, pin):
    clean_name = re.sub(r'[^a-z0-9]+', '-', display_name.lower()).strip('-')
    return f"{clean_name}_{pin}"


def calculate_next_roles(teams_data):
    for t_id, d in teams_data.items():
        if d.get("deactivated", False):
            d["next_role"] = d.get("role", "keine")
            continue
        current = d.get("role", "keine")
        if current == "fänger":
            d["next_role"] = "läufer"
        elif current == "läufer":
            d["next_role"] = "fänger"
        else:
            d["next_role"] = "keine"


def calculate_score(team_data, config):
    stops = team_data.get("stops", [])
    stop_ts = team_data.get("stop_timestamps", [])
    base_pts = config["points_stop_reached"]

    if stop_ts and len(stop_ts) == len(stops):
        stops_points = 0.0
        for entry in stop_ts:
            if len(entry) >= 5 and entry[4] is not None:
                stops_points += float(entry[4])
            else:
                stops_points += stops_data.get(entry[0], {}).get("factor", 1) * base_pts
    else:
        stops_points = sum(stops_data.get(stop, {}).get("factor", 1) * base_pts for stop in stops)

    raw_score = (
        stops_points
        + (len(team_data.get("caught", [])) * config["points_caught_team"])
        + (len(team_data.get("caught_by", [])) * config["points_was_caught"])
        + team_data.get("manual_points", 0)
    )
    return int(raw_score) if raw_score == int(raw_score) else float(raw_score)


def save_state(conn, state):
    c = conn.cursor()

    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('config', ?)", (json.dumps(state['config']),))
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('roles_assigned', ?)", (1 if state.get('roles_assigned') else 0,))
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('roles_swapped', ?)", (1 if state.get('roles_swapped') else 0,))
    if 'active_stops_dataset' in state:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('active_stops_dataset', ?)", (state['active_stops_dataset'],))

    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('telegram_enabled', ?)", ('1' if state['config'].get('telegram_enabled') else '0',))
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('telegram_bot_token', ?)", (str(state['config'].get('telegram_bot_token', '')),))
    chat_ids_val = state['config'].get('telegram_chat_ids', [])
    if isinstance(chat_ids_val, list):
        chat_ids_serialized = json.dumps(chat_ids_val, ensure_ascii=False)
    else:
        chat_ids_serialized = json.dumps(parse_telegram_chats(chat_ids_val), ensure_ascii=False)
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('telegram_chat_ids', ?)", (chat_ids_serialized,))

    # active_stops: Nur neu schreiben, wenn verändert
    c.execute("SELECT stop_name FROM active_stops")
    db_active = [r[0] for r in c.fetchall()]
    if db_active != state.get('active_stops', []):
        c.execute("DELETE FROM active_stops")
        for stop in state.get('active_stops', []):
            c.execute("INSERT INTO active_stops (stop_name) VALUES (?)", (stop,))

    # bonus_stops: Nur neu schreiben, wenn verändert
    c.execute("SELECT stop_name FROM bonus_stops")
    db_bonus = [r[0] for r in c.fetchall()]
    if db_bonus != state.get('bonus_stops', []):
        c.execute("DELETE FROM bonus_stops")
        for stop in state.get('bonus_stops', []):
            c.execute("INSERT INTO bonus_stops (stop_name) VALUES (?)", (stop,))

    # stop_history: Nur neu schreiben, wenn verändert
    max_history = state["config"].get("max_history", 30)
    history = state.get('history', [])[-max_history:] if len(state.get('history', [])) > max_history else state.get('history', [])
    c.execute("SELECT stop_name FROM stop_history ORDER BY history_order ASC")
    db_history = [r[0] for r in c.fetchall()]
    if db_history != history:
        c.execute("DELETE FROM stop_history")
        for stop in history:
            c.execute("INSERT INTO stop_history (stop_name) VALUES (?)", (stop,))

    # teams: INSERT OR REPLACE INTO teams und DELETE nur für gelöschte Teams
    team_ids = list(state.get('teams_data', {}).keys())
    for t_id, data in state.get('teams_data', {}).items():
        c.execute("""
            INSERT OR REPLACE INTO teams (id, display_name, pin, role, next_role, slug, deactivated, manual_points, manual_tokens)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            t_id, data['display_name'], data['pin'], data.get('role', 'keine'),
            data.get('next_role', 'keine'), data['slug'],
            1 if data.get('deactivated') else 0, data.get('manual_points', 0),
            int(data.get('manual_tokens', 0) or 0)
        ))
    if team_ids:
        placeholders = ','.join('?' for _ in team_ids)
        c.execute(f"DELETE FROM teams WHERE id NOT IN ({placeholders})", tuple(team_ids))
    else:
        c.execute("DELETE FROM teams")

    # team_stops & team_catches: Synchronisiere gezielt über action_id
    desired_stops = []
    for t_id, data in state.get('teams_data', {}).items():
        for entry in data.get('stop_timestamps', []):
            s_name = entry[0]
            sub = entry[1]
            act = entry[2] if len(entry) > 2 else sub
            act_id = entry[3] if len(entry) > 3 else None
            pts_ovr = entry[4] if len(entry) > 4 else None
            desired_stops.append((t_id, s_name, sub, act, act_id, pts_ovr))

    c.execute("SELECT team_id, stop_name, submitted_at, actual_timestamp, action_id FROM team_stops")
    existing_stops = c.fetchall()
    existing_action_ids = {r[4] for r in existing_stops if r[4]}
    desired_action_ids = {item[4] for item in desired_stops if item[4]}

    if desired_action_ids:
        placeholders = ','.join('?' for _ in desired_action_ids)
        c.execute(f"DELETE FROM team_stops WHERE action_id IS NOT NULL AND action_id NOT IN ({placeholders})", tuple(desired_action_ids))
    elif existing_action_ids:
        c.execute("DELETE FROM team_stops WHERE action_id IS NOT NULL")

    for t_id, s_name, sub, act, act_id, pts_ovr in desired_stops:
        if act_id:
            if act_id not in existing_action_ids:
                c.execute("""
                    INSERT INTO team_stops (team_id, stop_name, submitted_at, actual_timestamp, action_id, points_override)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (t_id, s_name, sub, act, act_id, pts_ovr))
        else:
            exists = any(r[0] == t_id and r[1] == s_name and r[2] == sub for r in existing_stops)
            if not exists:
                c.execute("""
                    INSERT INTO team_stops (team_id, stop_name, submitted_at, actual_timestamp, action_id, points_override)
                    VALUES (?, ?, ?, ?, NULL, ?)
                """, (t_id, s_name, sub, act, pts_ovr))

    desired_catches = []
    for t_id, data in state.get('teams_data', {}).items():
        for entry in data.get('catch_timestamps', []):
            p_id = entry[0]
            sub = entry[1]
            act = entry[2] if len(entry) > 2 else sub
            act_id = entry[3] if len(entry) > 3 else None
            desired_catches.append((t_id, p_id, sub, act, act_id))

    c.execute("SELECT hunter_id, prey_id, submitted_at, actual_timestamp, action_id FROM team_catches")
    existing_catches = c.fetchall()
    existing_catch_action_ids = {r[4] for r in existing_catches if r[4]}
    desired_catch_action_ids = {item[4] for item in desired_catches if item[4]}

    if desired_catch_action_ids:
        placeholders = ','.join('?' for _ in desired_catch_action_ids)
        c.execute(f"DELETE FROM team_catches WHERE action_id IS NOT NULL AND action_id NOT IN ({placeholders})", tuple(desired_catch_action_ids))
    elif existing_catch_action_ids:
        c.execute("DELETE FROM team_catches WHERE action_id IS NOT NULL")

    for h_id, p_id, sub, act, act_id in desired_catches:
        if act_id:
            if act_id not in existing_catch_action_ids:
                c.execute("""
                    INSERT INTO team_catches (hunter_id, prey_id, submitted_at, actual_timestamp, action_id)
                    VALUES (?, ?, ?, ?, ?)
                """, (h_id, p_id, sub, act, act_id))
        else:
            exists = any(r[0] == h_id and r[1] == p_id and r[2] == sub for r in existing_catches)
            if not exists:
                c.execute("""
                    INSERT INTO team_catches (hunter_id, prey_id, submitted_at, actual_timestamp, action_id)
                    VALUES (?, ?, ?, ?, NULL)
                """, (h_id, p_id, sub, act))

    # pending_requests: Gezielt INSERT OR REPLACE und DELETE
    req_ids = [r['id'] for r in state.get('pending_requests', [])]
    for req in state.get('pending_requests', []):
        c.execute("""
            INSERT OR REPLACE INTO pending_requests (
                id, type, team, team_name, stop, reporter, reporter_name,
                hunter, hunter_name, prey, prey_name, timestamp,
                is_late, gps_check_until, notified_admin,
                detected_actual_timestamp, detected_distance,
                is_catcher_mission, powerup_purchase_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            req['id'], req['type'], req.get('team'), req.get('team_name'), req.get('stop'),
            req.get('reporter'), req.get('reporter_name'), req.get('hunter'), req.get('hunter_name'),
            req.get('prey'), req.get('prey_name'), req.get('timestamp'),
            1 if req.get('is_late') else 0, req.get('gps_check_until'),
            1 if req.get('notified_admin') else 0,
            req.get('detected_actual_timestamp'), req.get('detected_distance'),
            1 if req.get('is_catcher_mission') else 0, req.get('powerup_purchase_id')
        ))
    if req_ids:
        placeholders = ','.join('?' for _ in req_ids)
        c.execute(f"DELETE FROM pending_requests WHERE id NOT IN ({placeholders})", tuple(req_ids))
    else:
        c.execute("DELETE FROM pending_requests")

    # action_logs: Gezielt INSERT OR REPLACE und DELETE
    log_ids = [l['id'] for l in state.get('action_log', [])]
    for log in state.get('action_log', []):
        c.execute("""
            INSERT OR REPLACE INTO action_logs (
                id, type, team, team_name, stop, hunter, hunter_name,
                prey, prey_name, timestamp, actual_timestamp, desc, is_late, admin_only
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            log['id'], log['type'], log.get('team'), log.get('team_name'), log.get('stop'),
            log.get('hunter'), log.get('hunter_name'), log.get('prey'), log.get('prey_name'),
            log.get('timestamp'), log.get('actual_timestamp'), log.get('desc'),
            1 if log.get('is_late') else 0, 1 if log.get('admin_only') else 0
        ))
    if log_ids:
        placeholders = ','.join('?' for _ in log_ids)
        c.execute(f"DELETE FROM action_logs WHERE id NOT IN ({placeholders})", tuple(log_ids))
    else:
        c.execute("DELETE FROM action_logs")

    # --- REPLAY STOP LIFECYCLE SYNC ---
    now_iso = datetime.now(timezone.utc).isoformat()
    current_active = set(state.get('active_stops', []))
    stop_closed_dict = state.get('_stop_closed_at', {})
    stop_opened_dict = state.get('_stop_opened_at', {})

    c.execute("SELECT id, stop_name FROM replay_stop_lifecycle WHERE active_until IS NULL")
    open_records = c.fetchall()

    open_stops_in_db = set()
    for record in open_records:
        record_id, s_name = record[0], record[1]
        open_stops_in_db.add(s_name)
        if s_name not in current_active:
            closed_at = stop_closed_dict.pop(s_name, now_iso)
            c.execute("UPDATE replay_stop_lifecycle SET active_until = ? WHERE id = ?", (closed_at, record_id))

    for s_name in current_active:
        if s_name not in open_stops_in_db:
            opened_at = stop_opened_dict.pop(s_name, now_iso)
            c.execute("INSERT INTO replay_stop_lifecycle (stop_name, active_from) VALUES (?, ?)", (s_name, opened_at))

    # --- REPLAY ROLE LIFECYCLE SYNC ---
    c.execute("SELECT id, team_id, role FROM replay_role_lifecycle WHERE active_until IS NULL")
    open_roles = {}
    for r in c.fetchall():
        open_roles[r[1]] = {"id": r[0], "role": r[2]}

    for t_id, data in state.get("teams_data", {}).items():
        current_role = data.get("role", "keine")
        if t_id in open_roles:
            if open_roles[t_id]["role"] != current_role:
                c.execute("UPDATE replay_role_lifecycle SET active_until = ? WHERE id = ?", (now_iso, open_roles[t_id]["id"]))
                c.execute("INSERT INTO replay_role_lifecycle (team_id, role, active_from) VALUES (?, ?, ?)", (t_id, current_role, now_iso))
        else:
            c.execute("INSERT INTO replay_role_lifecycle (team_id, role, active_from) VALUES (?, ?, ?)", (t_id, current_role, now_iso))

    conn.commit()
    flush_queued_pushes(state)


def apply_auto_calculate_stops(config, teams_data):
    tot_hst = len(ALL_STOPS)
    if config.get("auto_calculate_stops", True) and tot_hst > 0:
        teams_count = sum(1 for d in teams_data.values() if not d.get("deactivated", False))

        # Formel 1: Aktive Haltestellen
        aktiv = math.ceil(min(tot_hst * 0.6, (tot_hst * 0.3) * max(math.sqrt(teams_count) / 2, 1)))
        aktiv = max(2 * teams_count, aktiv)
        aktiv = min(tot_hst - 6, aktiv)
        config["target_stops"] = max(1, aktiv)

        # Formel 2: Historien-Limit
        history = math.ceil(min(config["target_stops"] * 1.75, tot_hst * 0.8))
        history = max(config["target_stops"] + 3, history)
        history = min(tot_hst - 3, history)
        config["max_history"] = max(1, history)


def maintain_bonus_stops(state):
    if "bonus_stops" not in state or not isinstance(state["bonus_stops"], list):
        state["bonus_stops"] = []

    active_stops = state.get("active_stops", [])
    active_set = set(active_stops)

    # 1. Bereinigen von Haltestellen, die nicht mehr in active_stops sind
    seen = set()
    cleaned = []
    for s in state["bonus_stops"]:
        if s in active_set and s not in seen:
            seen.add(s)
            cleaned.append(s)
    state["bonus_stops"] = cleaned

    # 2. Zielanzahl ermitteln
    num_bonus = state.get("config", {}).get("num_bonus_stops", 1)
    try:
        num_bonus = int(num_bonus)
    except (ValueError, TypeError):
        num_bonus = 1
    if num_bonus < 0:
        num_bonus = 0

    # 3. Ist die Liste zu lang, entsprechend kürzen
    if len(state["bonus_stops"]) > num_bonus:
        state["bonus_stops"] = state["bonus_stops"][:num_bonus]
    # 4. Füllt mit zufälligen Haltestellen aus active_stops auf
    elif len(state["bonus_stops"]) < num_bonus:
        current_bonus_set = set(state["bonus_stops"])
        candidates = [s for s in active_stops if s not in current_bonus_set]
        needed = num_bonus - len(state["bonus_stops"])
        if candidates and needed > 0:
            picked = random.sample(candidates, min(needed, len(candidates)))
            state["bonus_stops"].extend(picked)


def get_state(conn):
    c = conn.cursor()
    c.execute("SELECT key, value FROM settings WHERE key != 'admin_slug'")
    rows = c.fetchall()
    settings_dict = {row['key']: row['value'] for row in rows}

    if not rows or 'config' not in settings_dict:
        load_active_stops_data("Catch_Haltestellen.json")
        config = copy.deepcopy(DEFAULT_CONFIG)
        num_teams = config["num_teams"]
        team_names = config["team_names"]

        teams_data = {}
        for i in range(num_teams):
            team_id = f"Team {i + 1}"
            display_name = team_names[i].strip() if i < len(team_names) and team_names[i].strip() else team_id
            pin = f"{random.randint(0, 9999):04d}"

            teams_data[team_id] = {
                "display_name": display_name,
                "stops": [], "stop_timestamps": [], "caught": [], "catch_timestamps": [], "caught_by": [], "pin": pin, "role": "keine",
                "slug": generate_slug(team_id, pin), "deactivated": False,
                "next_role": "keine", "manual_points": 0, "manual_tokens": 0
            }

        calculate_next_roles(teams_data)
        apply_auto_calculate_stops(config, teams_data)
        initial_active = select_random_stops(config["target_stops"])
        state = {
            "config": config,
            "active_stops_dataset": "Catch_Haltestellen.json",
            "active_stops": initial_active,
            "bonus_stops": [],
            "history": initial_active.copy(),
            "teams_data": teams_data,
            "pending_requests": [],
            "action_log": [],
            "roles_swapped": False,
            "roles_assigned": False
        }
        maintain_bonus_stops(state)
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('active_stops_dataset', ?)", ("Catch_Haltestellen.json",))
        save_state(conn, state)
        return state

    state = {}
    settings_dict = {row['key']: row['value'] for row in rows}

    state['config'] = json.loads(settings_dict.get('config', '{}'))
    state['roles_assigned'] = bool(int(settings_dict.get('roles_assigned', 0)))
    state['roles_swapped'] = bool(int(settings_dict.get('roles_swapped', 0)))
    state['active_stops_dataset'] = settings_dict.get('active_stops_dataset', 'Catch_Haltestellen.json')

    if current_active_dataset != state['active_stops_dataset'] or not stops_data:
        load_active_stops_data(state['active_stops_dataset'])

    c.execute("SELECT stop_name FROM active_stops")
    state['active_stops'] = [r['stop_name'] for r in c.fetchall()]

    c.execute("SELECT stop_name FROM bonus_stops")
    state['bonus_stops'] = [r['stop_name'] for r in c.fetchall()]

    c.execute("SELECT stop_name FROM stop_history ORDER BY history_order ASC")
    state['history'] = [r['stop_name'] for r in c.fetchall()]

    state['teams_data'] = {}
    c.execute("SELECT * FROM teams")
    for t in c.fetchall():
        t_id = t['id']
        t_keys = t.keys()
        state['teams_data'][t_id] = {
            'display_name': t['display_name'],
            'pin': t['pin'],
            'role': t['role'],
            'next_role': t['next_role'],
            'slug': t['slug'],
            'deactivated': bool(t['deactivated']),
            'manual_points': t['manual_points'],
            'manual_tokens': t['manual_tokens'] if ('manual_tokens' in t_keys and t['manual_tokens'] is not None) else 0,
            'stops': [],
            'stop_timestamps': [],
            'caught': [],
            'catch_timestamps': [],
            'caught_by': []
        }

    c.execute("SELECT team_id, stop_name, submitted_at, actual_timestamp, action_id, points_override FROM team_stops")
    for r in c.fetchall():
        if r['team_id'] in state['teams_data']:
            state['teams_data'][r['team_id']]['stops'].append(r['stop_name'])
            if r['submitted_at'] is not None or r['actual_timestamp'] is not None or r['action_id'] is not None or r['points_override'] is not None:
                state['teams_data'][r['team_id']]['stop_timestamps'].append(
                    (r['stop_name'], r['submitted_at'], r['actual_timestamp'], r['action_id'], r['points_override'])
                )

    c.execute("SELECT hunter_id, prey_id, submitted_at, actual_timestamp, action_id FROM team_catches")
    for r in c.fetchall():
        h_id, p_id = r['hunter_id'], r['prey_id']
        if h_id in state['teams_data']:
            state['teams_data'][h_id]['caught'].append(p_id)
            if r['submitted_at'] is not None or r['actual_timestamp'] is not None or r['action_id'] is not None:
                state['teams_data'][h_id]['catch_timestamps'].append(
                    (p_id, r['submitted_at'], r['actual_timestamp'], r['action_id'])
                )
        if p_id in state['teams_data']:
            state['teams_data'][p_id]['caught_by'].append(h_id)

    state['pending_requests'] = []
    c.execute("SELECT * FROM pending_requests")
    for r in c.fetchall():
        req = dict(r)
        req['is_late'] = bool(req.get('is_late'))
        req['notified_admin'] = bool(req.get('notified_admin'))
        req['is_catcher_mission'] = bool(req.get('is_catcher_mission'))
        state['pending_requests'].append({k: v for k, v in req.items() if v is not None})

    state['action_log'] = []
    c.execute("SELECT * FROM action_logs ORDER BY COALESCE(actual_timestamp, timestamp) DESC")
    for r in c.fetchall():
        log = dict(r)
        log['is_late'] = bool(log.get('is_late'))
        log['admin_only'] = bool(log.get('admin_only'))
        d = {k: v for k, v in log.items() if v is not None}
        d['actual_timestamp'] = log.get('actual_timestamp')
        state['action_log'].append(d)

    for k, v in DEFAULT_CONFIG.items():
        if k not in state["config"]:
            state["config"][k] = copy.deepcopy(v)
    state["config"]["powerup_shop"] = get_merged_shop_config(state["config"])

    if "telegram_enabled" in settings_dict and "telegram_enabled" not in state["config"]:
        v = str(settings_dict["telegram_enabled"]).strip().lower()
        state["config"]["telegram_enabled"] = v in ('1', 'true', 'yes')
    if "telegram_bot_token" in settings_dict and "telegram_bot_token" not in state["config"]:
        state["config"]["telegram_bot_token"] = settings_dict["telegram_bot_token"]
    if "telegram_chat_ids" in settings_dict and "telegram_chat_ids" not in state["config"]:
        state["config"]["telegram_chat_ids"] = settings_dict["telegram_chat_ids"]

    return state


def roll_stop_choice(base_stop):
    if base_stop in ALTERNATIVE_PAIRS and random.random() < 0.5:
        return ALTERNATIVE_PAIRS[base_stop]
    return base_stop


def get_new_random_stop(active_stops, history):
    if not ALL_STOPS:
        return ""

    blocked = set(active_stops or []) | set(history or [])
    for stop in list(blocked):
        if stop in ALTERNATIVE_PAIRS:
            blocked.add(ALTERNATIVE_PAIRS[stop])

    available = [s for s in ALL_STOPS if s not in blocked]
    if not available:
        blocked_active = set(active_stops or [])
        for stop in list(blocked_active):
            if stop in ALTERNATIVE_PAIRS:
                blocked_active.add(ALTERNATIVE_PAIRS[stop])
        available = [s for s in ALL_STOPS if s not in blocked_active]

    if not available:
        base_stop = random.choice(ALL_STOPS)
    else:
        base_stop = random.choice(available)

    return roll_stop_choice(base_stop)


def select_random_stops(count):
    if not ALL_STOPS:
        return []
    sample_size = min(count, len(ALL_STOPS))
    return [roll_stop_choice(s) for s in random.sample(ALL_STOPS, sample_size)]


# --- ZEIT- UND PHASENLOGIK ---
def update_game_time_state(conn, state):
    config = state["config"]
    tz_str = config.get("timezone", "Europe/Berlin")
    tz = ZoneInfo(tz_str)
    now = datetime.now(tz)

    start_str = config.get("start_time", "")
    end_str = config.get("end_time", "")

    if not start_str or not end_str:
        return "inactive", None, None, None, now.isoformat()

    try:
        start_dt = datetime.fromisoformat(start_str)
        end_dt = datetime.fromisoformat(end_str)

        if hasattr(tz, 'localize'):
            start_dt = tz.localize(start_dt.replace(tzinfo=None))
            end_dt = tz.localize(end_dt.replace(tzinfo=None))
        else:
            start_dt = start_dt.replace(tzinfo=tz)
            end_dt = end_dt.replace(tzinfo=tz)

    except ValueError:
        return "inactive", None, None, None, now.isoformat()

    role_assign_dt = start_dt - timedelta(minutes=30)
    if now >= role_assign_dt and not state.get("roles_assigned", False):
        active_teams = [t_id for t_id, d in state["teams_data"].items() if not d.get("deactivated", False)]
        num_active = len(active_teams)
        if num_active > 0:
            # Behalte die Rollen aller aktiven Teams, die bereits Läufer oder Fänger sind, strikt bei
            existing_runners = sum(1 for t_id in active_teams if state["teams_data"][t_id].get("role") == "läufer")
            existing_catchers = sum(1 for t_id in active_teams if state["teams_data"][t_id].get("role") == "fänger")
            unassigned_teams = [t_id for t_id in active_teams if state["teams_data"][t_id].get("role") not in ("läufer", "fänger")]

            if random.choice([True, False]):
                target_runners = (num_active + 1) // 2
                target_catchers = num_active - target_runners
            else:
                target_catchers = (num_active + 1) // 2
                target_runners = num_active - target_catchers

            needed_runners = max(0, target_runners - existing_runners)
            needed_catchers = max(0, target_catchers - existing_catchers)

            if needed_runners + needed_catchers != len(unassigned_teams):
                needed_runners = min(needed_runners, len(unassigned_teams))
                needed_catchers = len(unassigned_teams) - needed_runners

            roles_to_assign = ["läufer"] * needed_runners + ["fänger"] * needed_catchers
            random.shuffle(roles_to_assign)

            now_iso = datetime.now(timezone.utc).isoformat()
            for i, t_id in enumerate(unassigned_teams):
                assigned_role = roles_to_assign[i]
                state["teams_data"][t_id]["role"] = assigned_role
                state["action_log"].append({
                    "id": str(uuid.uuid4()),
                    "type": "role_change",
                    "team": t_id,
                    "timestamp": now_iso,
                    "actual_timestamp": now_iso,
                    "desc": assigned_role,
                    "admin_only": True
                })

            calculate_next_roles(state["teams_data"])
            state["roles_assigned"] = True
            if unassigned_teams:
                state["action_log"].append({
                    "id": str(uuid.uuid4()), "type": "system", "timestamp": now_iso,
                    "desc": "🎲 Die Rollen wurden zugewiesen!"
                })
                for t_id in unassigned_teams:
                    r_label = state["teams_data"][t_id].get("role", "").upper()
                    queue_push(
                        state, [t_id], "phase_role_changes",
                        "🎲 Rolle zugewiesen!",
                        f"Eure Rolle für das Spiel wurde zugewiesen: Ihr seid {r_label}!"
                    )
            state["action_log"].sort(key=lambda x: x.get("actual_timestamp") or x.get("timestamp") or "", reverse=True)
            save_state(conn, state)

    mid_dt = None
    if config.get("enable_mid_game_swap", True):
        mid_dt = start_dt + (end_dt - start_dt) / 2
        if now >= mid_dt and not state.get("roles_swapped", False):
            now_iso = datetime.now(timezone.utc).isoformat()
            for t_id, data in state["teams_data"].items():
                if not data.get("deactivated", False):
                    current_role = data.get("role", "keine")
                    new_role = None
                    if current_role == "läufer":
                        new_role = "fänger"
                        data["role"] = "fänger"
                    elif current_role == "fänger":
                        new_role = "läufer"
                        data["role"] = "läufer"
                    if new_role:
                        state["action_log"].insert(0, {
                            "id": str(uuid.uuid4()),
                            "type": "role_change",
                            "team": t_id,
                            "timestamp": now_iso,
                            "actual_timestamp": now_iso,
                            "desc": new_role,
                            "admin_only": True
                        })

            calculate_next_roles(state["teams_data"])
            state["roles_swapped"] = True

            # Beim Rollentausch laufende Powerup-Effekte beenden (Tokens bleiben bei 'freeze' erhalten)
            conn.execute("UPDATE powerup_purchases SET status = 'expired' WHERE status = 'active'")

            # Beim Rollentausch offene Haltestellen-Anfragen von ehemaligen Läufern bereinigen
            state["pending_requests"] = [
                r for r in state["pending_requests"]
                if not (r.get("type") == "stop" and state["teams_data"].get(r.get("team"), {}).get("role") != "läufer")
            ]

            if config.get("shuffle_stops_on_swap", True):
                target_stops = config.get("target_stops", 12)
                state["history"] = []
                new_active_stops = select_random_stops(target_stops)
                state["active_stops"] = new_active_stops
                state["history"] = new_active_stops.copy()
                maintain_bonus_stops(state)
                desc = "🔄 HALBZEIT! Die Rollen wurden getauscht. Haltestellen sind neu gewürfelt und die Historie wurde gelöscht."
            else:
                desc = "🔄 HALBZEIT! Die Rollen der aktiven Teams wurden getauscht."

            state["action_log"].insert(0, {
                "id": str(uuid.uuid4()), "type": "system", "timestamp": datetime.now(timezone.utc).isoformat(),
                "desc": desc
            })
            for t_id, data in state["teams_data"].items():
                if not data.get("deactivated", False):
                    queue_push(
                        state, [t_id], "phase_role_changes",
                        "🔄 Halbzeit-Rollentausch!",
                        f"{desc} Eure neue Rolle: {data.get('role', '').upper()}!"
                    )
            save_state(conn, state)

    pre_start = start_dt - timedelta(minutes=5)
    post_end = end_dt + timedelta(minutes=5)

    if now < pre_start:
        phase = "inactive"
    elif pre_start <= now < start_dt:
        phase = "pre_game"
    elif start_dt <= now <= end_dt:
        phase = "game"
    elif end_dt < now <= post_end:
        phase = "post_game"
    else:
        phase = "finished"

    # Phasenwechsel-Benachrichtigung (einmalig pro Phasenübergang via settings)
    try:
        c = conn.cursor()
        c.execute("SELECT value FROM settings WHERE key = 'last_notified_phase'")
        lp_row = c.fetchone()
        last_notified = lp_row[0] if lp_row else None
        if last_notified != phase:
            c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('last_notified_phase', ?)", (phase,))
            if last_notified is not None and phase in ("pre_game", "game", "post_game", "finished"):
                phase_msgs = {
                    "pre_game": ("⏳ Pre-Game gestartet", "Noch 5 Minuten bis Spielbeginn!"),
                    "game": ("🚀 Das Spiel hat begonnen!", "Viel Erfolg – die Jagd ist eröffnet!"),
                    "post_game": ("🏁 Spielzeit abgelaufen (Post-Game)", "Nachträge sind noch kurz möglich."),
                    "finished": ("🎉 Spiel beendet!", "Die Spielrunde ist vollständig abgeschlossen.")
                }
                p_title, p_body = phase_msgs[phase]
                active_ids = [t_id for t_id, d in state["teams_data"].items() if not d.get("deactivated", False)]
                if active_ids:
                    send_push_notification(active_ids, "phase_role_changes", p_title, p_body)
    except Exception:
        pass

    return phase, start_dt.isoformat(), end_dt.isoformat(), (mid_dt.isoformat() if mid_dt else None), now.isoformat()


# --- SPIEL-AKTIONEN MIT TATSÄCHLICHER ZEIT ---
def execute_stop_catch(state, stop_name, team_id, is_late=False, submitted_ts=None, actual_ts=None, auto_approved=False, action_id=None, points_override=None, is_catcher_mission=False, powerup_purchase_id=None):
    now_iso = datetime.now(timezone.utc).isoformat()
    sub_iso = submitted_ts or now_iso
    eff_act_iso = actual_ts or sub_iso
    if not action_id:
        action_id = str(uuid.uuid4())

    old_bonus = list(state.get('bonus_stops', []))
    is_bonus = (not is_catcher_mission) and (stop_name in state.get('bonus_stops', []))
    is_neutral = not team_id
    display_name = None if is_neutral else "Unbekannt"
    if team_id and team_id in state["teams_data"]:
        state["teams_data"][team_id]["stops"].append(stop_name)
        state["teams_data"][team_id].setdefault("stop_timestamps", []).append(
            (stop_name, sub_iso, eff_act_iso, action_id, points_override)
        )
        display_name = state["teams_data"][team_id]["display_name"]

    new_stop = None
    if not is_catcher_mission and stop_name in state['active_stops']:
        state['active_stops'].remove(stop_name)
        lifecycle_ts = actual_ts or sub_iso
        state.setdefault('_stop_closed_at', {})[stop_name] = lifecycle_ts
        new_stop = get_new_random_stop(state['active_stops'], state['history'])
        if new_stop:
            state.setdefault('_stop_opened_at', {})[new_stop] = lifecycle_ts
            state['active_stops'].append(new_stop)
            state['history'].append(new_stop)

    maintain_bonus_stops(state)

    if is_neutral:
        desc = f"🔄 Haltestelle '{stop_name}' wurde vom System neutral ausgetauscht."
        admin_only = True
    elif is_catcher_mission:
        desc = f"🎯 {display_name} (Fänger-Mission) hat die eigene Haltestelle '{stop_name}' erreicht (+{points_override} Pkt.)."
        if is_late:
            desc += "   (Nachtrag nach Spielende)"
        admin_only = False
    else:
        desc = f"📍 {display_name} hat die Haltestelle '{stop_name}' erreicht."
        if is_late:
            desc += "   (Nachtrag nach Spielende)"
        admin_only = False

    state["action_log"].insert(0, {
        "id": action_id, "type": "stop", "team": team_id if not is_neutral else None, "team_name": display_name, "stop": stop_name,
        "timestamp": sub_iso, "actual_timestamp": actual_ts, "desc": desc, "is_late": is_late,
        "admin_only": admin_only
    })

    if is_bonus and not is_neutral and team_id and team_id in state["teams_data"]:
        state["teams_data"][team_id]["manual_points"] = state["teams_data"][team_id].get("manual_points", 0) + 2
        bonus_desc = f"🎁 Bonus-Haltestelle erreicht: +2 Extrapunkte für {display_name}!"
        state["action_log"].insert(0, {
            "id": str(uuid.uuid4()),
            "type": "manual_points",
            "team": team_id,
            "team_name": display_name,
            "stop": "2",
            "timestamp": sub_iso,
            "actual_timestamp": actual_ts,
            "desc": bonus_desc,
            "is_late": is_late,
            "admin_only": False
        })

    if not is_catcher_mission:
        queue_stop_reached_pushes(state, team_id, stop_name, new_stop, is_neutral=is_neutral)
        if state.get("bonus_stops", []) != old_bonus and int(state.get("config", {}).get("num_bonus_stops", 0) or 0) > 0:
            runners = [t_id for t_id, d in state["teams_data"].items() if not d.get("deactivated", False) and d.get("role") == "läufer"]
            if runners:
                queue_push(
                    state, runners, "bonus_stops",
                    "🎁 Bonus-Haltestellen aktualisiert!",
                    f"Aktuelle Bonus-Haltestelle(n): {', '.join(state['bonus_stops'])}"
                )

    write_debug_log("game_actions", {
        "action": "stop_catch",
        "stop": stop_name,
        "team": team_id if not is_neutral else None,
        "team_name": display_name,
        "is_bonus": is_bonus,
        "is_neutral": is_neutral,
        "is_catcher_mission": is_catcher_mission,
        "auto_approved": auto_approved,
        "is_late": is_late,
        "submitted_ts": sub_iso,
        "actual_ts": actual_ts
    })
    return action_id


def execute_team_catch(state, hunter_id, prey_id, is_late=False, submitted_ts=None, actual_ts=None, action_id=None, conn=None):
    now_iso = datetime.now(timezone.utc).isoformat()
    sub_iso = submitted_ts or now_iso
    eff_act_iso = actual_ts or sub_iso
    if not action_id:
        action_id = str(uuid.uuid4())

    if hunter_id in state['teams_data'] and prey_id in state['teams_data']:
        state['teams_data'][hunter_id]['caught'].append(prey_id)
        state['teams_data'][hunter_id].setdefault('catch_timestamps', []).append((prey_id, sub_iso, eff_act_iso, action_id))
        state['teams_data'][prey_id]['caught_by'].append(hunter_id)

        hunter_name = state['teams_data'][hunter_id]['display_name']
        prey_name = state['teams_data'][prey_id]['display_name']

        desc = f"⚔️ {hunter_name} (Fänger) hat {prey_name} (Läufer) gefangen."
        if is_late:
            desc += "   (Nachtrag nach Spielende)"

        state["action_log"].insert(0, {
            "id": action_id, "type": "catch", "hunter": hunter_id, "prey": prey_id,
            "hunter_name": hunter_name, "prey_name": prey_name,
            "timestamp": sub_iso, "actual_timestamp": actual_ts, "desc": desc, "is_late": is_late
        })

        # Kopfgeld-Prüfung (bounty): Zeitfenster [active_from, expires_at] = [created_at + 5m, created_at + 20m]
        catch_dt = parse_iso_utc(eff_act_iso)
        if catch_dt:
            try:
                own_conn = False
                if conn is None:
                    conn = sqlite3.connect(DB_FILE, timeout=10)
                    own_conn = True
                c = conn.cursor()
                c.execute("""
                    SELECT id, buyer_team_id, active_from, expires_at, payload_json
                    FROM powerup_purchases
                    WHERE powerup_type = 'bounty' AND target_team_id = ? AND status = 'active'
                """, (prey_id,))
                bounties = c.fetchall()
                shop_cfg = get_merged_shop_config(state["config"])
                default_extra = int(shop_cfg["catalog"].get("bounty", {}).get("extra_points", 3) or 3)
                for b_id, b_buyer, b_from, b_exp, b_payload_raw in bounties:
                    if b_buyer and b_buyer != hunter_id:
                        continue
                    dt_from = parse_iso_utc(b_from)
                    dt_exp = parse_iso_utc(b_exp)
                    if dt_from and dt_exp and dt_from <= catch_dt <= dt_exp:
                        extra_pts = default_extra
                        try:
                            pl = json.loads(b_payload_raw or "{}")
                            if pl.get("extra_points") is not None:
                                extra_pts = int(pl["extra_points"])
                        except Exception:
                            pass
                        state["teams_data"][hunter_id]["manual_points"] = state["teams_data"][hunter_id].get("manual_points", 0) + extra_pts
                        bounty_desc = f"🎯 Kopfgeld kassiert: +{extra_pts} Extrapunkte für {hunter_name} (Fang von {prey_name})!"
                        state["action_log"].insert(0, {
                            "id": str(uuid.uuid4()),
                            "type": "manual_points",
                            "team": hunter_id,
                            "team_name": hunter_name,
                            "stop": str(extra_pts),
                            "timestamp": sub_iso,
                            "actual_timestamp": actual_ts,
                            "desc": bounty_desc,
                            "is_late": is_late,
                            "admin_only": False
                        })
                        c.execute(
                            "UPDATE powerup_purchases SET status = 'completed', completed_at = ? WHERE id = ?",
                            (eff_act_iso, b_id)
                        )
                if own_conn:
                    conn.commit()
                    conn.close()
            except Exception as b_err:
                app.logger.warning(f"Bounty-Check Fehler: {b_err}")

        active_ids = [t_id for t_id, d in state["teams_data"].items() if not d.get("deactivated", False)]
        if active_ids:
            queue_push(
                state, active_ids, "catch_events",
                "⚔️ Fang gemeldet!",
                f"{hunter_name} hat {prey_name} gefangen."
            )

        write_debug_log("game_actions", {
            "action": "team_catch",
            "hunter": hunter_id,
            "prey": prey_id,
            "hunter_name": hunter_name,
            "prey_name": prey_name,
            "is_late": is_late,
            "submitted_ts": sub_iso,
            "actual_ts": actual_ts
        })
        return True
    return False


# --- ROUTEN ---
@app.route('/')
def index():
    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, end_iso, mid_iso, now_iso = update_game_time_state(conn, state)

    config = state["config"]
    leaderboard = []
    teams_list = []

    for t_id, d in state["teams_data"].items():
        if d.get("deactivated", False):
            continue

        teams_list.append({"id": t_id, "name": d["display_name"]})
        score = calculate_score(d, config)

        leaderboard.append({
            "id": t_id, "display_name": d["display_name"], "score": score,
            "role": d.get("role", "keine"), "next_role": d.get("next_role", "")
        })

    leaderboard.sort(key=lambda x: x["score"], reverse=True)
    teams_list.sort(key=lambda x: x["name"].lower())

    public_log = [e for e in state.get("action_log", []) if not e.get("admin_only")]

    return render_template('index.html', teams=teams_list, leaderboard=leaderboard,
                           phase=phase, start_time=start_iso, end_time=end_iso,
                           mid_time=mid_iso, now_time=now_iso,
                           enable_swap=config.get("enable_mid_game_swap", True),
                           roles_swapped=state.get("roles_swapped", False),
                           action_log=public_log)


@app.route('/rules.html')
def rules():
    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
    return render_template('rules.html', config=state["config"])


@app.route('/team/<slug>')
def team_dashboard(slug):
    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, end_iso, mid_iso, now_iso = update_game_time_state(conn, state)

    config = state["config"]
    team_id = None
    team_data = None
    for t_id, d in state["teams_data"].items():
        if d.get("slug") == slug:
            team_id = t_id
            team_data = d
            break

    if not team_id:
        return "Team nicht gefunden", 404

    role = team_data.get("role", "keine")
    next_role = team_data.get("next_role", "")
    is_deactivated = team_data.get("deactivated", False)

    leaderboard = []
    laeufer_teams = []
    faenger_teams = []

    for t_id_iter, d in state["teams_data"].items():
        if d.get("deactivated", False):
            continue

        t_role = d.get("role", "keine")
        if t_role == "läufer" and t_id_iter != team_id:
            laeufer_teams.append({"id": t_id_iter, "name": d["display_name"]})
        elif t_role == "fänger" and t_id_iter != team_id:
            faenger_teams.append({"id": t_id_iter, "name": d["display_name"]})

        score = calculate_score(d, config)

        leaderboard.append({
            "id": t_id_iter, "display_name": d["display_name"], "score": score,
            "role": t_role, "next_role": d.get("next_role", "")
        })

    leaderboard.sort(key=lambda x: x["score"], reverse=True)

    team_log = [
        entry for entry in state["action_log"]
        if not entry.get("admin_only") and (
            entry.get("team") == team_id or entry.get("hunter") == team_id or entry.get("prey") == team_id or entry.get("type") == "system"
        )
    ]

    host_ip = request.host.split(':')[0]

    my_pending_requests = [
        r for r in state.get("pending_requests", [])
        if (r.get("type") == "stop" and r.get("team") == team_id) or (r.get("type") == "catch" and r.get("reporter") == team_id)
    ]

    open_opponent_catches = [
        r for r in state.get("pending_requests", [])
        if r.get("type") == "catch" and r.get("prey") == team_id and r.get("reporter") != team_id
    ]

    shop_cfg = get_merged_shop_config(config)
    push_prefs = dict(DEFAULT_PUSH_PREFERENCES)
    try:
        with sqlite3.connect(DB_FILE, timeout=5) as pconn:
            pconn.row_factory = sqlite3.Row
            pc = pconn.cursor()
            pc.execute("SELECT preferences_json FROM push_subscriptions WHERE team_id = ? ORDER BY updated_at DESC LIMIT 1", (team_id,))
            prow = pc.fetchone()
            if prow and prow["preferences_json"]:
                push_prefs = _normalize_push_preferences(prow["preferences_json"])
    except Exception:
        pass

    return render_template('team.html', team_id=team_id, team_name=team_data["display_name"],
                           role=role, next_role=next_role, slug=slug,
                           laeufer_teams=laeufer_teams, faenger_teams=faenger_teams,
                           leaderboard=leaderboard, log=team_log, phase=phase,
                           start_time=start_iso, end_time=end_iso, mid_time=mid_iso,
                           now_time=now_iso, enable_swap=config.get("enable_mid_game_swap", True),
                           roles_swapped=state.get("roles_swapped", False),
                           is_deactivated=is_deactivated, host_ip=host_ip,
                           points_stop_reached=config.get("points_stop_reached", 2),
                           my_pending_requests=my_pending_requests, open_opponent_catches=open_opponent_catches,
                           nextbike_enabled=bool(config.get("nextbike_cities")),
                           push_preferences=push_prefs,
                           powerup_shop_enabled=bool(shop_cfg.get("enabled", True)))


@app.route('/api/team_locations')
def api_team_locations():
    """
    Liefert die für das anfragende Team sichtbaren Live-Standorte sowie den GPS-Warnstatus:
    - Eigenes Team: Immer sichtbar (solange Karte aktiv).
    - Fänger: Sehen zusätzlich ab 5 Minuten vor Spielstart (pre_game, game, post_game) die Standorte aller Läufer.
      (Bei Rollentausch wird die aktuelle Rolle aus der DB geprüft, sodass ehemalige Fänger sofort keine Läufer mehr sehen).
    - GPS-Warnung: Wenn das Team (Läufer oder Fänger) seit > 2 Minuten keinen Standort mehr gesendet hat.
    """
    team_slug = request.args.get('slug')
    if not team_slug:
        return jsonify({'success': False, 'error': 'Slug fehlt'}), 400

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, _, _, now_iso = update_game_time_state(conn, state)

        my_team_id = None
        my_team_data = None
        for t_id, d in state["teams_data"].items():
            if d.get("slug") == team_slug:
                my_team_id = t_id
                my_team_data = d
                break

        if not my_team_id:
            return jsonify({'success': False, 'error': 'Team nicht gefunden'}), 404

        my_role = my_team_data.get("role", "keine")
        now_utc = datetime.now(timezone.utc)
        now_iso_utc = now_utc.isoformat()
        _expire_outdated_powerups(conn, state, now_utc)
        conn.commit()

        c = conn.cursor()
        c.execute("SELECT team_id, lat, lon, updated_at, accuracy, speed, course FROM team_locations")
        all_locs = {r["team_id"]: r for r in c.fetchall()}

        # Aktive Powerups prüfen
        c.execute("""
            SELECT id, buyer_team_id, powerup_type, target_team_id, target_stop, payload_json, created_at, active_from, expires_at, acknowledged_at
            FROM powerup_purchases
            WHERE status = 'active'
        """)
        active_powerups_rows = c.fetchall()

        alliance_active = False
        catch_admin_active = False
        telemetry_targets = set()
        blocked_stops = []
        active_alarms = []
        active_own_powerups = []

        shop_cfg = get_merged_shop_config(state["config"])
        route_hist_min = int(shop_cfg["catalog"].get("telemetry_scan", {}).get("route_history_min", 6) or 6)

        for pr in active_powerups_rows:
            p_type = pr["powerup_type"]
            p_buyer = pr["buyer_team_id"]
            p_target = pr["target_team_id"]
            p_exp = pr["expires_at"]
            p_exp_dt = parse_iso_utc(p_exp) if p_exp else None
            if p_exp_dt and p_exp_dt <= now_utc:
                continue

            payload_obj = {}
            try:
                payload_obj = json.loads(pr["payload_json"] or "{}")
            except Exception:
                payload_obj = {}

            if p_buyer == my_team_id and my_role == "fänger":
                rem_sec = int(max(0, (p_exp_dt - now_utc).total_seconds())) if p_exp_dt else None
                own_pl = dict(payload_obj)
                if p_type == "nextbike_flat_tire" and own_pl.get("runner_response") != "bike_yes":
                    own_pl.pop("station", None)
                active_own_powerups.append({
                    "id": pr["id"],
                    "powerup_type": p_type,
                    "target_team_id": p_target,
                    "target_stop": pr["target_stop"],
                    "expires_at": p_exp,
                    "remaining_sec": rem_sec,
                    "payload": own_pl
                })
                if p_type == "catcher_alliance":
                    alliance_active = True
                elif p_type == "catch_admin":
                    catch_admin_active = True
                elif p_type == "telemetry_scan" and p_target:
                    telemetry_targets.add(p_target)

            if p_type == "stop_construction" and pr["target_stop"]:
                rem_sec = int(max(0, (p_exp_dt - now_utc).total_seconds())) if p_exp_dt else 0
                blocked_stops.append({
                    "stop": pr["target_stop"],
                    "expires_at": p_exp,
                    "remaining_sec": rem_sec
                })

            if p_target == my_team_id and my_role == "läufer":
                if p_type == "force_exit" and not pr["acknowledged_at"]:
                    active_alarms.append({
                        "id": pr["id"],
                        "powerup_type": "force_exit",
                        "created_at": pr["created_at"],
                        "payload": payload_obj
                    })
                elif p_type == "nextbike_flat_tire":
                    resp_val = payload_obj.get("runner_response")
                    if not pr["acknowledged_at"] or resp_val == "bike_yes":
                        rem_sec = int(max(0, (p_exp_dt - now_utc).total_seconds())) if p_exp_dt else 0
                        active_alarms.append({
                            "id": pr["id"],
                            "powerup_type": "nextbike_flat_tire",
                            "created_at": pr["created_at"],
                            "expires_at": p_exp,
                            "remaining_sec": rem_sec,
                            "acknowledged": bool(pr["acknowledged_at"]),
                            "runner_response": resp_val,
                            "payload": payload_obj
                        })
                elif p_type == "bounty":
                    dt_from = parse_iso_utc(pr["active_from"])
                    active_alarms.append({
                        "id": pr["id"],
                        "powerup_type": "bounty",
                        "created_at": pr["created_at"],
                        "active_from": pr["active_from"],
                        "expires_at": pr["expires_at"],
                        "is_counting": bool(dt_from and now_utc >= dt_from),
                        "payload": payload_obj
                    })

        visible_locations = []
        # Ab 5 Min vor Spielbeginn (pre_game, game, post_game) sehen Fänger die Läufer
        catcher_can_see_runners = (my_role == "fänger" and phase in ("pre_game", "game", "post_game"))

        for t_id, loc_row in all_locs.items():
            t_data = state["teams_data"].get(t_id)
            if not t_data or t_data.get("deactivated", False):
                continue

            t_role = t_data.get("role", "keine")
            is_self = (t_id == my_team_id)

            if is_self or (catcher_can_see_runners and t_role == "läufer") or (alliance_active and t_role == "fänger"):
                dt = parse_iso_utc(loc_row["updated_at"])
                ts_epoch = dt.timestamp() if dt else time.time()
                visible_locations.append({
                    "id": t_id,
                    "name": t_data["display_name"],
                    "role": t_role,
                    "lat": loc_row["lat"],
                    "lon": loc_row["lon"],
                    "updated_at": ts_epoch,
                    "accuracy": loc_row["accuracy"],
                    "is_self": is_self
                })

        # Telemetrie-Scan Daten für gewählte Läufer
        telemetry_scans = {}
        if my_role == "fänger" and telemetry_targets:
            since_iso = (now_utc - timedelta(minutes=route_hist_min)).isoformat()
            for target_tid in telemetry_targets:
                t_loc = all_locs.get(target_tid)
                c.execute("""
                    SELECT lat, lon, timestamp
                    FROM location_history
                    WHERE team_id = ? AND timestamp >= ?
                    ORDER BY timestamp ASC
                """, (target_tid, since_iso))
                route_pts = [{"lat": r["lat"], "lon": r["lon"], "ts": r["timestamp"]} for r in c.fetchall()]
                spd_ms = t_loc["speed"] if t_loc and t_loc["speed"] is not None else None
                telemetry_scans[target_tid] = {
                    "team_id": target_tid,
                    "team_name": state["teams_data"].get(target_tid, {}).get("display_name", target_tid),
                    "route": route_pts,
                    "speed_kmh": round(float(spd_ms) * 3.6, 1) if spd_ms is not None else None,
                    "course": round(float(t_loc["course"]), 0) if (t_loc and t_loc["course"] is not None) else None,
                    "updated_at": t_loc["updated_at"] if t_loc else None
                }

        # Admin-Standort nur bei aktivem catch_admin Powerup
        admin_location = None
        if my_role == "fänger" and catch_admin_active and state["config"].get("share_admin_location", False):
            adm_loc = all_locs.get("__admin__")
            if adm_loc and adm_loc["lat"] is not None and adm_loc["lon"] is not None:
                dt_adm = parse_iso_utc(adm_loc["updated_at"])
                admin_location = {
                    "id": "__admin__",
                    "name": "👑 Admin",
                    "role": "admin",
                    "lat": adm_loc["lat"],
                    "lon": adm_loc["lon"],
                    "updated_at": dt_adm.timestamp() if dt_adm else time.time(),
                    "accuracy": adm_loc["accuracy"]
                }

        c.execute("SELECT id FROM geofence_violations WHERE team_id = ? AND violation_until IS NULL", (my_team_id,))
        geofence_violation_active = (c.fetchone() is not None)

        # Prüfung auf > 2 Minuten keinen Standort (für Läufer und Fänger im Spiel / Pre-Game)
        gps_warning = False
        missing_minutes = 0

        if phase in ("pre_game", "game") and my_role in ("läufer", "fänger") and not my_team_data.get("deactivated", False):
            my_loc = all_locs.get(my_team_id)
            if my_loc and my_loc["updated_at"]:
                last_dt = parse_iso_utc(my_loc["updated_at"])
                if last_dt:
                    diff_sec = (now_utc - last_dt).total_seconds()
                    if diff_sec >= 120:
                        gps_warning = True
                        missing_minutes = max(2, int(diff_sec // 60))
            else:
                # Noch gar kein Standort gesendet seit Pre-Game Beginn
                start_dt = parse_iso_utc(start_iso)
                pre_start_dt = (start_dt - timedelta(minutes=5)) if start_dt else None
                if pre_start_dt:
                    diff_sec = (now_utc - pre_start_dt).total_seconds()
                    if diff_sec >= 120:
                        gps_warning = True
                        missing_minutes = max(2, int(diff_sec // 60))

    enable_gf = bool(state["config"].get("enable_geofences", False))
    return jsonify({
        "success": True,
        "role": my_role,
        "phase": phase,
        "locations": visible_locations,
        "admin_location": admin_location,
        "telemetry_scans": telemetry_scans,
        "blocked_stops": blocked_stops if my_role == "läufer" else [],
        "active_alarms": active_alarms,
        "active_own_powerups": active_own_powerups,
        "gps_warning": gps_warning,
        "missing_minutes": missing_minutes,
        "geofence_violation_active": geofence_violation_active,
        "geofence_outer": GEOFENCE_OUTER if enable_gf else [],
        "geofence_exclusion": GEOFENCE_EXCLUSION if enable_gf else []
    })


@app.route('/api/login_team', methods=['POST'])
def login_team():
    data = request.json or {}
    team_id = data.get('team_id')
    pin = data.get('pin')
    ip = request.remote_addr or '127.0.0.1'
    target = str(team_id) if team_id else 'unknown'

    if login_rate_limiter.is_blocked(ip, target):
        return jsonify({'success': False, 'error': 'Zu viele Fehlversuche. Bitte warte 5 Minuten.'}), 429

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='DEFERRED') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)

    team_data = state["teams_data"].get(team_id)

    if team_data and str(team_data.get("pin")) == str(pin).strip():
        login_rate_limiter.record_success(ip, target)
        return jsonify({'success': True, 'slug': team_data["slug"]})

    login_rate_limiter.record_failure(ip, target)
    return jsonify({'success': False, 'error': 'Falscher PIN oder Team nicht gefunden!'})


@app.route('/api/login_admin', methods=['POST'])
def login_admin():
    data = request.json or {}
    pw = str(data.get('password', '')).strip()
    ip = request.remote_addr or '127.0.0.1'
    target = 'admin'

    if login_rate_limiter.is_blocked(ip, target):
        return jsonify({'success': False, 'error': 'Zu viele Fehlversuche. Bitte warte 5 Minuten.'}), 429

    if pw == ADMIN_PASSWORD:
        login_rate_limiter.record_success(ip, target)
        return jsonify({'success': True, 'redirect_url': f"{get_effective_base_path()}/adminconsole-{ADMIN_SLUG}"})

    login_rate_limiter.record_failure(ip, target)
    return jsonify({'success': False, 'error': 'Falsches Admin-Passwort!'})


def compute_admin_leaderboard(conn, state, start_iso, end_iso):
    config = state["config"]
    tz = ZoneInfo(config.get("timezone", "Europe/Berlin"))
    now_utc = datetime.now(timezone.utc)

    start_dt_utc = parse_iso_utc(start_iso)
    game_end_utc = parse_iso_utc(end_iso)
    pre_start_utc = start_dt_utc - timedelta(minutes=5) if start_dt_utc else None

    c = conn.cursor()
    c.execute("SELECT team_id, offline_from, offline_until FROM gps_outages")
    all_outages = c.fetchall()

    c.execute("SELECT team_id, violation_from, violation_until FROM geofence_violations")
    all_violations = c.fetchall()

    c.execute("""
        SELECT team_id, lat, lon, updated_at, batteryLevel, charge, motion, altitude, speed, course, accuracy
        FROM team_locations
    """)
    locations_by_team = {row["team_id"]: dict(row) for row in c.fetchall()}

    _expire_outdated_powerups(conn, state, now_utc)
    c.execute("""
        SELECT id, buyer_team_id, powerup_type, target_team_id, target_stop, expires_at
        FROM powerup_purchases
        WHERE status = 'active'
    """)
    active_pu_by_team = {}
    shop_cfg = get_merged_shop_config(config)
    for pr in c.fetchall():
        b_id = pr["buyer_team_id"]
        pu_name = shop_cfg["catalog"].get(pr["powerup_type"], {}).get("name", pr["powerup_type"])
        active_pu_by_team.setdefault(b_id, []).append({
            "id": pr["id"],
            "type": pr["powerup_type"],
            "name": pu_name,
            "target_team_id": pr["target_team_id"],
            "target_stop": pr["target_stop"],
            "expires_at": pr["expires_at"]
        })

    # Phase für Token-Countdown ermitteln
    lb_phase = "game" if (start_dt_utc and game_end_utc and start_dt_utc <= now_utc <= game_end_utc) else "other"

    leaderboard = []
    for t_id, data in state["teams_data"].items():
        score = calculate_score(data, config)
        token_info = calculate_team_tokens(conn, state, t_id, lb_phase, start_iso, end_iso, None, now_dt=now_utc)

        total_offline_seconds = 0
        formatted_offline_warnings = []
        team_outages = [o for o in all_outages if o["team_id"] == t_id]

        for outage in team_outages:
            o_start = parse_iso_utc(outage["offline_from"])
            o_end = parse_iso_utc(outage["offline_until"]) or (game_end_utc if (game_end_utc and now_utc > game_end_utc) else now_utc)

            if not o_start or not o_end:
                continue

            if pre_start_utc and o_start < pre_start_utc:
                o_start = pre_start_utc
            if game_end_utc and o_end > game_end_utc:
                o_end = game_end_utc

            if o_start < o_end:
                total_offline_seconds += (o_end - o_start).total_seconds()
                formatted_offline_warnings.append({
                    "start_time_str": o_start.astimezone(tz).strftime("%H:%M"),
                    "end_time_str": o_end.astimezone(tz).strftime("%H:%M") if outage["offline_until"] else None
                })

        total_violation_seconds = 0
        formatted_violations = []
        team_violations = [v for v in all_violations if v["team_id"] == t_id]

        for v in team_violations:
            v_start = parse_iso_utc(v["violation_from"])
            v_end = parse_iso_utc(v["violation_until"]) or (game_end_utc if (game_end_utc and now_utc > game_end_utc) else now_utc)

            if not v_start or not v_end:
                continue

            if pre_start_utc and v_start < pre_start_utc:
                v_start = pre_start_utc
            if game_end_utc and v_end > game_end_utc:
                v_end = game_end_utc

            if v_start < v_end:
                total_violation_seconds += (v_end - v_start).total_seconds()
                formatted_violations.append({
                    "start_time_str": v_start.astimezone(tz).strftime("%H:%M"),
                    "end_time_str": v_end.astimezone(tz).strftime("%H:%M") if v["violation_until"] else None
                })

        loc_row = locations_by_team.get(t_id)
        telemetry = None
        if loc_row:
            has_telemetry = any(loc_row.get(k) is not None for k in [
                'batteryLevel', 'charge', 'motion', 'altitude', 'speed', 'course', 'accuracy'
            ])
            if has_telemetry:
                telemetry = {
                    "batteryLevel": loc_row.get('batteryLevel'),
                    "charge": loc_row.get('charge'),
                    "motion": loc_row.get('motion'),
                    "altitude": loc_row.get('altitude'),
                    "speed": loc_row.get('speed'),
                    "course": loc_row.get('course'),
                    "accuracy": loc_row.get('accuracy'),
                    "updated_at": loc_row.get('updated_at')
                }

        leaderboard.append({
            "id": t_id, "display_name": data["display_name"], "score": score, "role": data.get("role", "keine"),
            "next_role": data.get("next_role", ""),
            "stops": data.get("stops", []), "caught": data.get("caught", []), "caught_by": data.get("caught_by", []),
            "deactivated": data.get("deactivated", False),
            "manual_points": data.get("manual_points", 0),
            "tokens": token_info["balance"],
            "active_powerups": active_pu_by_team.get(t_id, []),
            "total_offline_seconds": total_offline_seconds,
            "offline_warnings": formatted_offline_warnings,
            "total_violation_seconds": total_violation_seconds,
            "geofence_violations": formatted_violations,
            "telemetry": telemetry
        })

    leaderboard.sort(key=lambda x: x["score"], reverse=True)
    return leaderboard


@app.route('/adminconsole-<admin_slug>')
def admin(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, end_iso, mid_iso, now_iso = update_game_time_state(conn, state)
        leaderboard = compute_admin_leaderboard(conn, state, start_iso, end_iso)

    config = state["config"]
    team_urls = {}
    teams_list = []
    base_url = get_public_base_url()
    team_names_map = {t_id: d["display_name"] for t_id, d in state["teams_data"].items()}

    for t_id, data in state["teams_data"].items():
        team_urls[data["display_name"]] = f"{base_url}/team/{data['slug']}"
        teams_list.append({"id": t_id, "name": data["display_name"]})

    teams_list.sort(key=lambda x: x["name"].lower())

    return render_template('admin.html', active_stops=state['active_stops'], teams=teams_list,
                           leaderboard=leaderboard, admin_url=ADMIN_SLUG, team_urls=team_urls,
                           pending_requests=state["pending_requests"], action_log=state["action_log"],
                           phase=phase, start_time=start_iso, end_time=end_iso, mid_time=mid_iso,
                           now_time=now_iso, team_names_map=team_names_map,
                           enable_swap=config.get("enable_mid_game_swap", True),
                           roles_swapped=state.get("roles_swapped", False),
                           points_stop_reached=config.get("points_stop_reached", 2),
                           bonus_stops=state.get("bonus_stops", []),
                           nextbike_enabled=bool(config.get("nextbike_cities")),
                           share_admin_location=bool(config.get("share_admin_location", False)))


@app.route('/api/admin_data/<admin_slug>')
def api_admin_data(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, end_iso, mid_iso, now_iso = update_game_time_state(conn, state)
        leaderboard = compute_admin_leaderboard(conn, state, start_iso, end_iso)

        c = conn.cursor()
        c.execute("""
            SELECT team_id, lat, lon, updated_at, batteryLevel, charge, motion, altitude, speed, course, accuracy
            FROM team_locations
        """)
        locations = c.fetchall()

        team_locs = []
        admin_loc_obj = None
        for loc in locations:
            t_id = loc['team_id']
            if t_id == '__admin__':
                dt = parse_iso_utc(loc['updated_at'])
                ts_epoch = dt.timestamp() if dt else time.time()
                admin_loc_obj = {
                    "id": "__admin__",
                    "name": "👑 Admin",
                    "role": "admin",
                    "lat": loc['lat'],
                    "lon": loc['lon'],
                    "updated_at": ts_epoch,
                    "accuracy": loc['accuracy']
                }
                continue
            team_data = state["teams_data"].get(t_id)
            if team_data and not team_data.get("deactivated", False):
                dt = parse_iso_utc(loc['updated_at'])
                ts_epoch = dt.timestamp() if dt else time.time()
                team_locs.append({
                    "id": t_id,
                    "name": team_data["display_name"],
                    "role": team_data.get("role", "keine"),
                    "lat": loc['lat'],
                    "lon": loc['lon'],
                    "updated_at": ts_epoch,
                    "batteryLevel": loc['batteryLevel'],
                    "charge": bool(loc['charge']) if loc['charge'] is not None else None,
                    "motion": bool(loc['motion']) if loc['motion'] is not None else None,
                    "altitude": loc['altitude'],
                    "speed": loc['speed'],
                    "course": loc['course'],
                    "accuracy": loc['accuracy']
                })

        location_hist = []

    config = state["config"]
    team_names_map = {t_id: d["display_name"] for t_id, d in state["teams_data"].items()}
    enable_swap = config.get("enable_mid_game_swap", True)
    roles_swapped = state.get("roles_swapped", False)
    enable_gf = bool(config.get("enable_geofences", False))

    return jsonify({
        'success': True,
        'pending_requests': state.get("pending_requests", []),
        'action_log': state.get("action_log", []),
        'phase': phase,
        'now_time': now_iso,
        'active_stops': state.get("active_stops", []),
        'bonus_stops': state.get("bonus_stops", []),
        'team_locations': team_locs,
        'admin_location': admin_loc_obj if config.get("share_admin_location") else None,
        'location_history': location_hist,
        'geofence_outer': GEOFENCE_OUTER if enable_gf else [],
        'geofence_exclusion': GEOFENCE_EXCLUSION if enable_gf else [],
        'leaderboard': leaderboard,
        'team_names_map': team_names_map,
        'enable_swap': enable_swap,
        'roles_swapped': roles_swapped
    })


@app.route('/adminconsole-<admin_slug>/settings', methods=['GET', 'POST'])
def admin_settings(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        config = state["config"]

        if request.method == 'GET':
            all_sorted = sorted(state["teams_data"].items(), key=lambda x: int(re.sub(r'[^0-9]', '', x[0]) or 999))
            mister_x_teams = [t for t in all_sorted if t[1].get('role') == 'mister_x' or t[0].startswith('mister')]
            hunter_teams = [t for t in all_sorted if t not in mister_x_teams]
            available_datasets = [f for f in sorted(os.listdir(STOPS_DIR)) if f.endswith('.json') and os.path.isfile(os.path.join(STOPS_DIR, f))]
            active_dataset = state.get("active_stops_dataset", "Catch_Haltestellen.json")
            if not available_datasets:
                available_datasets = [active_dataset]

            if not config.get("vapid_email") or str(config.get("vapid_email")).lower().endswith(".local"):
                config["vapid_email"] = _clean_vapid_email_display(_resolve_vapid_subject(conn))

            # Telegram-Daten für das Template maskieren (keine Klartext-Ausgabe!)
            raw_token = str(config.get("telegram_bot_token", "")).strip()
            has_telegram_token = bool(raw_token)
            masked_telegram_token = mask_secret_string(raw_token, 4, 4) if has_telegram_token else ""

            parsed_chats = parse_telegram_chats(config.get("telegram_chat_ids", []))
            # Falls neue UIDs beim Parsen alter Daten vergeben wurden, kurz im State festhalten
            if parsed_chats != config.get("telegram_chat_ids"):
                config["telegram_chat_ids"] = parsed_chats
                save_state(conn, state)

            masked_telegram_chats = [
                {
                    "uid": item["uid"],
                    "name": item["name"],
                    "masked_id": mask_secret_string(item["chat_id"], 2, 3)
                }
                for item in parsed_chats
            ]

            admin_traccar_slug = get_admin_traccar_slug(config)
            if not config.get("admin_traccar_slug"):
                config["admin_traccar_slug"] = admin_traccar_slug
                save_state(conn, state)

            host_ip = request.host.split(':')[0]
            powerup_shop = get_merged_shop_config(config)

            return render_template(
                'settings.html',
                config=config,
                has_telegram_token=has_telegram_token,
                masked_telegram_token=masked_telegram_token,
                masked_telegram_chats=masked_telegram_chats,
                mister_x_teams=mister_x_teams,
                hunter_teams=hunter_teams,
                sorted_teams=all_sorted,
                admin_url=ADMIN_SLUG,
                available_datasets=available_datasets,
                active_stops_dataset=active_dataset,
                host_ip=host_ip,
                admin_traccar_slug=admin_traccar_slug,
                powerup_shop=powerup_shop,
                nextbike_cities=config.get("nextbike_cities", [])
            )

        data = request.json
        old_start = config.get("start_time")
        old_end = config.get("end_time")
        old_swap = config.get("enable_mid_game_swap")

        config["start_time"] = data.get("start_time", config.get("start_time"))
        config["end_time"] = data.get("end_time", config.get("end_time"))
        config["timezone"] = data.get("timezone", "Europe/Berlin")
        config["enable_mid_game_swap"] = data.get("enable_mid_game_swap", True)
        config["shuffle_stops_on_swap"] = data.get("shuffle_stops_on_swap", True)

        config["auto_approve_stops"] = bool(data.get("auto_approve_stops", config.get("auto_approve_stops", False)))
        config["stop_radius_meters"] = float(data.get("stop_radius_meters", config.get("stop_radius_meters", 100)))
        config["enable_geofences"] = bool(data.get("enable_geofences", config.get("enable_geofences", False)))
        config["telegram_enabled"] = bool(data.get("telegram_enabled", False))

        # Web-Push / VAPID Kontakt-E-Mail speichern & validieren
        if "vapid_email" in data:
            raw_vapid_email = str(data.get("vapid_email") or "").strip()
            if raw_vapid_email:
                norm_sub = normalize_vapid_subject(raw_vapid_email)
                if _is_invalid_vapid_subject(norm_sub):
                    return jsonify({
                        'success': False,
                        'error': 'Ungültige Web-Push E-Mail-Adresse (bitte echte Domain verwenden, kein .local oder localhost).'
                    }), 400
                config["vapid_email"] = _clean_vapid_email_display(raw_vapid_email) if not raw_vapid_email.startswith("https://") else raw_vapid_email
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('vapid_subject', ?)", (norm_sub,))
            else:
                config["vapid_email"] = ""

        # Nextbike-Städte speichern
        if "nextbike_cities" in data and isinstance(data["nextbike_cities"], list):
            cleaned_nb = []
            seen_nb_uids = set()
            for nb in data["nextbike_cities"]:
                if isinstance(nb, dict) and nb.get("uid") is not None:
                    try:
                        uid_val = int(nb["uid"])
                        if uid_val in seen_nb_uids:
                            continue
                        seen_nb_uids.add(uid_val)
                        cleaned_nb.append({
                            "uid": uid_val,
                            "name": str(nb.get("name", "")).strip(),
                            "system_name": str(nb.get("system_name", "")).strip(),
                            "domain": str(nb.get("domain", "")).strip(),
                            "lat": float(nb.get("lat", 0.0)),
                            "lon": float(nb.get("lon") if nb.get("lon") is not None else nb.get("lng", 0.0))
                        })
                    except (ValueError, TypeError):
                        continue
            config["nextbike_cities"] = cleaned_nb

        # Admin-GPS-Tracking speichern
        if "share_admin_location" in data:
            config["share_admin_location"] = bool(data["share_admin_location"])
        if config.get("share_admin_location") and not config.get("admin_traccar_slug"):
            config["admin_traccar_slug"] = get_admin_traccar_slug(config)

        # Powerup-Shop Konfiguration speichern
        if isinstance(data.get("powerup_shop"), dict):
            incoming_shop = data["powerup_shop"]
            merged_shop = get_merged_shop_config(config)
            if "enabled" in incoming_shop:
                merged_shop["enabled"] = bool(incoming_shop["enabled"])
            for int_field, min_v in [("token_interval_sec", 5), ("start_offset_min", 0), ("starting_tokens", 0), ("endgame_lock_min", 0)]:
                if int_field in incoming_shop:
                    try:
                        merged_shop[int_field] = max(min_v, int(incoming_shop[int_field]))
                    except (ValueError, TypeError):
                        pass
            if incoming_shop.get("halftime_behavior") in ("freeze", "reset"):
                merged_shop["halftime_behavior"] = incoming_shop["halftime_behavior"]
            if incoming_shop.get("limit_scope") in ("per_phase", "per_game"):
                merged_shop["limit_scope"] = incoming_shop["limit_scope"]
            if isinstance(incoming_shop.get("catalog"), dict):
                for p_key, p_cfg in merged_shop["catalog"].items():
                    in_p = incoming_shop["catalog"].get(p_key)
                    if isinstance(in_p, dict):
                        if "enabled" in in_p:
                            p_cfg["enabled"] = bool(in_p["enabled"])
                        for num_field, min_v in [("cost", 0), ("min_cost", 1), ("max_cost", 1), ("duration_min", 0), ("cooldown_min", 0), ("limit", 0), ("endgame_lock_min", 0), ("extra_points", 0)]:
                            if num_field in in_p:
                                try:
                                    p_cfg[num_field] = max(min_v, int(in_p[num_field]))
                                except (ValueError, TypeError):
                                    pass
            config["powerup_shop"] = merged_shop

        # 1. Telegram Bot-Token: Löschen, neu setzen oder bestehenden behalten
        if data.get("clear_telegram_token"):
            config["telegram_bot_token"] = ""
        else:
            new_token = str(data.get("new_telegram_bot_token", "")).strip()
            if new_token:
                config["telegram_bot_token"] = new_token

        # 2. Telegram Chat-IDs: Bestehende über UID filtern/umbenennen + neue hinzufügen
        existing_chats = parse_telegram_chats(config.get("telegram_chat_ids", []))
        existing_by_uid = {c["uid"]: c for c in existing_chats}

        kept_chats_payload = data.get("kept_telegram_chats")
        updated_chats = []
        if isinstance(kept_chats_payload, list):
            for item in kept_chats_payload:
                if isinstance(item, dict):
                    uid = str(item.get("uid", "")).strip()
                    if uid in existing_by_uid:
                        clean_name = str(item.get("name", "")).replace('<', '').replace('>', '').strip()
                        updated_chats.append({
                            "uid": uid,
                            "name": clean_name or existing_by_uid[uid]["name"],
                            "chat_id": existing_by_uid[uid]["chat_id"]
                        })
        else:
            updated_chats = existing_chats

        new_chats_payload = data.get("new_telegram_chats", [])
        if isinstance(new_chats_payload, list):
            for item in new_chats_payload:
                if isinstance(item, dict):
                    cid = str(item.get("chat_id", "")).replace('<', '').replace('>', '').strip()
                    cname = str(item.get("name", "")).replace('<', '').replace('>', '').strip()
                    if cid:
                        updated_chats.append({
                            "uid": uuid.uuid4().hex[:8],
                            "name": cname or f"Empfänger {len(updated_chats) + 1}",
                            "chat_id": cid
                        })

        config["telegram_chat_ids"] = updated_chats

        if old_start != config["start_time"] or old_end != config["end_time"] or old_swap != config["enable_mid_game_swap"]:
            state["roles_swapped"] = False

        team_list = data.get("teams_list", [])
        old_teams_data = state.get("teams_data", {})
        new_teams_data = {}

        now_iso = datetime.now(timezone.utc).isoformat()
        for t in team_list:
            team_id = str(t["team_id"]).strip()
            display_name = str(t["new_name"]).replace('<', '').replace('>', '').strip() or team_id
            role = t["role"]
            pin = str(t["pin"]).replace('<', '').replace('>', '').strip()
            active = bool(t["active"])

            if team_id and team_id in old_teams_data:
                team_data = old_teams_data[team_id]
                old_role = team_data.get("role", "keine")
                if role != old_role:
                    state["action_log"].insert(0, {
                        "id": str(uuid.uuid4()),
                        "type": "role_change",
                        "team": team_id,
                        "timestamp": now_iso,
                        "actual_timestamp": now_iso,
                        "desc": role,
                        "admin_only": True
                    })
                team_data["display_name"] = display_name
                team_data["role"] = role
                team_data["pin"] = pin
                team_data["slug"] = generate_slug(team_id, pin)
                team_data["deactivated"] = not active
                new_teams_data[team_id] = team_data
            else:
                if role != "keine":
                    state["action_log"].insert(0, {
                        "id": str(uuid.uuid4()),
                        "type": "role_change",
                        "team": team_id,
                        "timestamp": now_iso,
                        "actual_timestamp": now_iso,
                        "desc": role,
                        "admin_only": True
                    })
                new_teams_data[team_id] = {
                    "display_name": display_name,
                    "stops": [], "stop_timestamps": [], "caught": [], "catch_timestamps": [], "caught_by": [], "pin": pin,
                    "role": role, "slug": generate_slug(team_id, pin),
                    "deactivated": not active,
                    "manual_points": 0
                }

        calculate_next_roles(new_teams_data)
        state["teams_data"] = new_teams_data

        active_has_keine = any(d["role"] == "keine" for d in new_teams_data.values() if not d["deactivated"])
        if active_has_keine:
            state["roles_assigned"] = False
        elif not state.get("roles_assigned"):
            state["roles_assigned"] = True

        config["num_teams"] = len(new_teams_data)
        config["points_stop_reached"] = int(data.get("points_stop_reached", config["points_stop_reached"]))
        config["points_was_caught"] = int(data.get("points_was_caught", config["points_was_caught"]))
        config["points_caught_team"] = int(data.get("points_caught_team", config["points_caught_team"]))
        config["auto_calculate_stops"] = data.get("auto_calculate_stops", True)
        if "num_bonus_stops" in data:
            try:
                config["num_bonus_stops"] = max(0, int(data["num_bonus_stops"]))
            except (ValueError, TypeError):
                pass

        # Datensatz-Änderung prüfen
        new_dataset = data.get("active_stops_dataset")
        old_dataset = state.get("active_stops_dataset", "Catch_Haltestellen.json")
        if new_dataset and new_dataset != old_dataset:
            state["active_stops_dataset"] = new_dataset
            c = conn.cursor()
            c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('active_stops_dataset', ?)", (new_dataset,))
            load_active_stops_data(new_dataset)
            apply_auto_calculate_stops(config, new_teams_data)
            if not config["auto_calculate_stops"]:
                config["target_stops"] = int(data.get("target_stops", config["target_stops"]))
                config["max_history"] = int(data.get("max_history", config["max_history"]))

            target = config["target_stops"]
            state["history"] = []
            new_active = select_random_stops(target)
            state["active_stops"] = new_active
            state["history"] = new_active.copy()

            state["action_log"].insert(0, {
                "id": str(uuid.uuid4()),
                "type": "system",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "desc": f"📁 Haltestellen-Datensatz geändert auf '{new_dataset}'. Haltestellen wurden neu ausgewürfelt.",
                "admin_only": True
            })
        else:
            if config["auto_calculate_stops"]:
                apply_auto_calculate_stops(config, new_teams_data)
            else:
                config["target_stops"] = int(data.get("target_stops", config["target_stops"]))
                config["max_history"] = int(data.get("max_history", config["max_history"]))

                # Warnung prüfen (Spielfeld zu klein)
        warning_msg = None
        tot_hst = len(ALL_STOPS)
        if tot_hst > 0 and config["target_stops"] > tot_hst * 0.75:
            warning_msg = f"Achtung: Die Anzahl der aktiven Haltestellen ({config['target_stops']}) überschreitet 75% der Gesamthaltestellen ({tot_hst}). Bitte wähle ein größeres Spielfeld!"

        current_active_count = len(state["active_stops"])
        target = config["target_stops"]
        if current_active_count < target:
            needed = target - current_active_count
            for _ in range(needed):
                new_stop = get_new_random_stop(state["active_stops"], state["history"])
                if new_stop and new_stop not in state["active_stops"]:
                    state["active_stops"].append(new_stop)
                    state["history"].append(new_stop)
        elif current_active_count > target:
            state["active_stops"] = state["active_stops"][:target]

        maintain_bonus_stops(state)
        save_state(conn, state)
        trigger_traccar_sync_async(state["teams_data"])
        threading.Thread(target=check_game_gps_rules, daemon=True).start()

    return jsonify({'success': True, 'new_admin_url': ADMIN_SLUG, 'warning': warning_msg})


@app.route('/adminconsole-<admin_slug>/reset', methods=['POST'])
def reset_game(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Verboten'}), 403

    # 1. In-Memory-Caches & Statusvariablen zurücksetzen
    gps_inactivity_notified_stage.clear()
    recent_traccar_webhooks.clear()
    debug_test_events.clear()

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)

        # 2. Konfigurierte Spiel- und Intervallzeiten zurücksetzen
        # (Alle anderen Einstellungen wie Punkte, Intervall-Dauer, Geofences & Telegram bleiben erhalten)
        state["config"]["start_time"] = ""
        state["config"]["end_time"] = ""
        state["config"]["first_broadcast_time"] = ""

        # 3. Offene Anfragen und Aktions-Historie leeren
        state["pending_requests"] = []
        state["action_log"] = []
        state["roles_swapped"] = False

        # 4. Team-Spielstände zurücksetzen (Teams, Namen, Rollen & PINs bleiben erhalten)
        for t_id in state["teams_data"]:
            state["teams_data"][t_id]["stops"] = []
            state["teams_data"][t_id]["stop_timestamps"] = []
            state["teams_data"][t_id]["caught"] = []
            state["teams_data"][t_id]["catch_timestamps"] = []
            state["teams_data"][t_id]["caught_by"] = []
            state["teams_data"][t_id]["manual_points"] = 0
            state["teams_data"][t_id]["manual_tokens"] = 0

        # 5. Alle Datenbank-Tabellen mit Koordinaten, Historie und Spielereignissen restlos leeren
        c = conn.cursor()
        c.execute("DELETE FROM team_locations")
        c.execute("DELETE FROM location_history")
        c.execute("DELETE FROM geofence_violations")
        c.execute("DELETE FROM gps_outages")
        c.execute("DELETE FROM team_stops")
        c.execute("DELETE FROM team_catches")
        c.execute("DELETE FROM replay_stop_lifecycle")
        c.execute("DELETE FROM replay_role_lifecycle")
        for legacy_table in ("mister_pending_inputs", "mister_broadcasts"):
            c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (legacy_table,))
            if c.fetchone():
                c.execute(f"DELETE FROM {legacy_table}")
        c.execute("DELETE FROM powerup_purchases")
        c.execute("DELETE FROM pending_requests")
        c.execute("DELETE FROM action_logs")
        c.execute("DELETE FROM settings WHERE key = 'last_notified_phase'")

        # Zeitpunkt des Resets merken, damit verspätete Alt-Pakete von Traccar verworfen werden können
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('last_reset_ts', ?)", (str(time.time()),))

        save_state(conn, state)

    # 6. Traccar-Datenbank im Hintergrund ebenfalls frisch aufsetzen, damit keine alten 
    # Koordinaten aus der H2-DB von Traccar nachgeladen werden
    def _reset_and_resync_traccar():
        if reset_traccar_process_and_db():
            for _ in range(15):
                time.sleep(1)
                if ensure_traccar_credentials():
                    sync_traccar_devices(state["teams_data"])
                    break

    threading.Thread(target=_reset_and_resync_traccar, daemon=True).start()

    return jsonify({'success': True})


@app.route('/adminconsole-<admin_slug>/randomize_roles', methods=['POST'])
def randomize_roles(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Verboten'}), 403

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        active_teams = [t_id for t_id, d in state["teams_data"].items() if not d.get("deactivated", False)]
        num_active = len(active_teams)

        if num_active > 0:
            if random.choice([True, False]):
                num_laeufer = (num_active + 1) // 2
                num_faenger = num_active - num_laeufer
            else:
                num_faenger = (num_active + 1) // 2
                num_laeufer = num_active - num_faenger

            roles = ["fänger"] * num_faenger + ["läufer"] * num_laeufer
            random.shuffle(roles)

            for i, t_id in enumerate(active_teams):
                state["teams_data"][t_id]["role"] = roles[i]

            calculate_next_roles(state["teams_data"])
            state["roles_assigned"] = True
            save_state(conn, state)

    return jsonify({'success': True})


@app.route('/adminconsole-<admin_slug>/shuffle_stops', methods=['POST'])
def shuffle_stops(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Verboten'}), 403

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        config = state["config"]
        target = config.get("target_stops", 12)

        new_active_stops = select_random_stops(target)
        state["active_stops"] = new_active_stops
        state["history"] = new_active_stops.copy()
        maintain_bonus_stops(state)

        state["action_log"].insert(0, {
            "id": str(uuid.uuid4()), "type": "system",
            "timestamp": datetime.now(timezone.utc).isoformat(), "desc": "🔀 Haltestellen wurden manuell neu gewürfelt und die Historie zurückgesetzt.",
            "admin_only": True
        })
        save_state(conn, state)

    return jsonify({'success': True})


@app.route('/adminconsole-<admin_slug>/randomize_pins', methods=['POST'])
def randomize_pins(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Verboten'}), 403

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        teams_data = state.get('teams_data', {})

        used_pins = set()
        for t_id, t_data in teams_data.items():
            while True:
                pin = f"{random.randint(1000, 9999)}"
                if pin not in used_pins:
                    used_pins.add(pin)
                    break
            t_data['pin'] = pin
            t_data['slug'] = generate_slug(t_id, pin)

        state['action_log'].insert(0, {
            'id': str(uuid.uuid4()),
            'type': 'system',
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'desc': '🔑 Neue Team-PINs wurden manuell ausgewürfelt.',
            'admin_only': True
        })

        save_state(conn, state)
        trigger_traccar_sync_async(state['teams_data'])

    return jsonify({'success': True})







# --- HALTESTELLEN & GTFS MANAGEMENT ---
@app.route('/adminconsole-<admin_slug>/stop_config')
def admin_stop_config(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403
    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
    return render_template('stop_config.html', admin_url=ADMIN_SLUG, points_stop_reached=state["config"].get("points_stop_reached", 2))


@app.route('/api/stop_datasets')
def api_stop_datasets():
    admin_slug = request.args.get('admin_slug')
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"error": "Zugriff verweigert"}), 403
    try:
        if not os.path.exists(STOPS_DIR):
            os.makedirs(STOPS_DIR, exist_ok=True)
        files = [f for f in sorted(os.listdir(STOPS_DIR)) if f.endswith('.json') and os.path.isfile(os.path.join(STOPS_DIR, f))]
        return jsonify(files)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/stop_dataset/<path:filename>')
def api_stop_dataset(filename):
    admin_slug = request.args.get('admin_slug')
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"error": "Zugriff verweigert"}), 403
    safe_filename = os.path.basename(filename)
    if not safe_filename.endswith('.json'):
        return jsonify({"error": "Ungültiges Dateiformat. Nur .json erlaubt."}), 400
    filepath = os.path.join(STOPS_DIR, safe_filename)
    if not os.path.exists(filepath):
        base_fallback = os.path.join(BASE_DIR, safe_filename)
        if os.path.exists(base_fallback):
            filepath = base_fallback
        else:
            return jsonify({"error": "Datei nicht gefunden."}), 404
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            content = json.load(f)
        return jsonify(content)
    except Exception as e:
        return jsonify({"error": f"Fehler beim Lesen der Datei: {str(e)}"}), 500


@app.route('/api/save_stop_dataset', methods=['POST'])
def api_save_stop_dataset():
    req_json = request.get_json(silent=True) or {}
    admin_slug = req_json.get('admin_slug') or request.args.get('admin_slug')
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    req_data = req_json
    filename = req_data.get('filename', '').strip()

    if not filename:
        return jsonify({"success": False, "error": "Kein Dateiname angegeben."}), 400

    if not filename.endswith('.json'):
        filename += '.json'
    safe_filename = os.path.basename(filename)

    if 'data' in req_data and isinstance(req_data['data'], dict):
        stops = req_data['data']
    elif 'stops' in req_data and isinstance(req_data['stops'], dict):
        stops = req_data['stops']
    elif 'dataset' in req_data and isinstance(req_data['dataset'], dict):
        stops = req_data['dataset']
    else:
        stops = {k: v for k, v in req_data.items() if k != 'filename'}

    if not isinstance(stops, dict):
        return jsonify({"success": False, "error": "Ungültiges Format für Haltestellen-Datensatz."}), 400

    os.makedirs(STOPS_DIR, exist_ok=True)
    target_path = os.path.join(STOPS_DIR, safe_filename)

    try:
        with open(target_path, 'w', encoding='utf-8') as f:
            json.dump(stops, f, indent=4, ensure_ascii=False)
    except Exception as e:
        return jsonify({"success": False, "error": f"Fehler beim Speichern: {str(e)}"}), 500

    active_dataset = "Catch_Haltestellen.json"
    try:
        with sqlite3.connect(DB_FILE, timeout=10) as conn:
            c = conn.cursor()
            c.execute("SELECT value FROM settings WHERE key = 'active_stops_dataset'")
            row = c.fetchone()
            if row and row[0]:
                active_dataset = row[0]
    except Exception:
        pass

    if safe_filename == active_dataset:
        load_active_stops_data(safe_filename)
        threading.Thread(target=check_game_gps_rules, daemon=True).start()

    return jsonify({"success": True, "filename": safe_filename, "count": len(stops)})


# --- GLOBALE CACHE VARIABLE FÜR GTFS ---
gtfs_cache = {
    "data": None,
    "timestamp": 0
}
gtfs_cache_lock = threading.Lock()

@app.route('/api/search_gtfs', methods=['POST'])
def api_search_gtfs():
    req_json = request.get_json(silent=True) or {}
    admin_slug = req_json.get('admin_slug') or request.args.get('admin_slug')
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    if not os.path.exists(GTFS_STOPS_FILE):
        return jsonify({"error": "GTFS-Datei 'stops.txt' wurde im Ordner 'stops_data' nicht gefunden.", "results": []}), 404

    req_data = req_json
    if not req_data and request.form:
        req_data = request.form

    stadt = req_data.get('stadt', '').strip()
    stadtteil = req_data.get('stadtteil', '').strip()
    name = req_data.get('name', '').strip()

    if not name and not stadt and not stadtteil:
        return jsonify([])

    global gtfs_cache
    current_time = time.time()

    # Cache-Prüfung (120 Sekunden = 2 Minuten)
    with gtfs_cache_lock:
        if gtfs_cache["data"] is None or (current_time - gtfs_cache["timestamp"]) > 120:
            try:
                with open(GTFS_STOPS_FILE, 'r', encoding='utf-8-sig', errors='replace') as f:
                    sample = f.read(4096)
                    f.seek(0)
                    delimiter = ';' if ';' in sample and sample.count(';') > sample.count(',') else ','
                    reader = csv.DictReader(f, delimiter=delimiter)

                    parsed_data = []
                    for row in reader:
                        s_name = row.get('stop_name') or row.get('STOP_NAME') or ''
                        s_desc = row.get('stop_desc') or row.get('STOP_DESC') or ''
                        s_lat = row.get('stop_lat') or row.get('STOP_LAT') or ''
                        s_lon = row.get('stop_lon') or row.get('STOP_LON') or ''

                        if not s_name or not s_lat or not s_lon:
                            continue

                        try:
                            lat = float(str(s_lat).replace(',', '.'))
                            lon = float(str(s_lon).replace(',', '.'))
                        except ValueError:
                            continue

                        parsed_data.append({
                            "name": s_name,
                            "lat": lat,
                            "lon": lon,
                            "combined": f"{s_name} {s_desc}".lower()
                        })
                    
                    gtfs_cache["data"] = parsed_data
                    gtfs_cache["timestamp"] = current_time
            except Exception as e:
                return jsonify({"error": f"Fehler beim Lesen der GTFS-Datei: {str(e)}"}), 500

        cached_stops = gtfs_cache["data"]

    # Suche im (nun garantiert geladenen) Cache
    results = []
    seen = set()

    q_name = name.lower()
    q_stadt = stadt.lower()
    q_stadtteil = stadtteil.lower()

    tokens_both = [t for t in f"{q_stadt} {q_name}".split() if len(t) > 0]
    tokens_name = [t for t in q_name.split() if len(t) > 0]

    candidates_both = []
    candidates_name = []

    for item in cached_stops:
        s_name = item["name"]
        lat = item["lat"]
        lon = item["lon"]
        combined = item["combined"]

        if tokens_both and all(t in combined for t in tokens_both):
            candidates_both.append((s_name, lat, lon, combined))
        elif tokens_name and all(t in combined for t in tokens_name):
            candidates_name.append((s_name, lat, lon, combined))

    chosen = candidates_both if candidates_both else candidates_name

    if q_stadtteil:
        chosen.sort(key=lambda c: 0 if q_stadtteil in c[3] else 1)

    for s_name, lat, lon, _ in chosen:
        key = (s_name, round(lat, 5), round(lon, 5))
        if key in seen:
            continue
        seen.add(key)
        results.append({
            "name": s_name,
            "lat": lat,
            "lon": lon
        })
        if len(results) >= 100:
            break

    return jsonify(results)


# --- PLAYER ACTIONS API ---
@app.route('/api/request_stop', methods=['POST'])
def request_stop():
    data = request.json
    team_slug = data.get('slug')
    stop_name = data.get('stop')
    msg_to_send = None
    response_msg = f'Anfrage für "{stop_name}" erfolgreich gesendet.'

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, _, _, _, _ = update_game_time_state(conn, state)

        if phase not in ["game", "post_game"]:
            return jsonify({'success': False, 'error': 'Einträge sind nur während des aktiven Spiels oder kurz danach möglich!'}), 403

        is_late = (phase == "post_game")

        team_id = next((t_id for t_id, d in state["teams_data"].items() if d.get("slug") == team_slug), None)
        if not team_id:
            return jsonify({'success': False, 'error': 'Team ungültig.'}), 400

        if state["teams_data"][team_id].get("deactivated", False):
            return jsonify({'success': False, 'error': 'Dein Team ist deaktiviert.'}), 403

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        _expire_outdated_powerups(conn, state, now_utc)
        team_role = state["teams_data"][team_id].get("role")
        is_catcher_mission = False
        powerup_purchase_id = None
        mission_created_dt = None

        c_req = conn.cursor()
        if team_role == "läufer":
            if stop_name not in state['active_stops']:
                return jsonify({'success': False, 'error': 'Haltestelle nicht mehr aktiv oder ungültig.'}), 400
            c_req.execute("""
                SELECT expires_at
                FROM powerup_purchases
                WHERE powerup_type = 'stop_construction' AND target_stop = ? AND status = 'active'
                  AND (expires_at IS NULL OR expires_at > ?)
                LIMIT 1
            """, (stop_name, now_iso))
            blk_row = c_req.fetchone()
            if blk_row:
                exp_dt = parse_iso_utc(blk_row[0]) if blk_row[0] else None
                rem_total = int(max(0, (exp_dt - now_utc).total_seconds())) if exp_dt else 0
                rem_m, rem_s = divmod(rem_total, 60)
                return jsonify({
                    'success': False,
                    'error': f"🚧 Haltestelle '{stop_name}' ist durch eine Baustelle blockiert (noch {rem_m} Min. {rem_s:02d} Sek.)!"
                }), 403
        elif team_role == "fänger":
            c_req.execute("""
                SELECT id, created_at
                FROM powerup_purchases
                WHERE buyer_team_id = ? AND powerup_type = 'catcher_stop' AND target_stop = ? AND status = 'active'
                  AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY created_at DESC
                LIMIT 1
            """, (team_id, stop_name, now_iso))
            cm_row = c_req.fetchone()
            if not cm_row:
                return jsonify({'success': False, 'error': 'Nur Läufer (oder Fänger mit aktiver Fänger-Mission für diese Haltestelle) können Haltestellen eintragen!'}), 403
            is_catcher_mission = True
            powerup_purchase_id = cm_row[0]
            mission_created_dt = parse_iso_utc(cm_row[1])
        else:
            return jsonify({'success': False, 'error': 'Nur Läufer können Haltestellen eintragen!'}), 403

        display_name = state["teams_data"][team_id]["display_name"]
        config = state["config"]
        pts_override = config.get("points_stop_reached", 2) if is_catcher_mission else None

        # Automatische GPS-Prüfung (letzte 5 Minuten ab Haltestellen-Aktivierung + ggf. 1 Minute Nachprüfung oder historischer Treffer)
        if config.get("auto_approve_stops", False):
            radius_m = float(config.get("stop_radius_meters", 100))
            if is_catcher_mission:
                effective_active_since = mission_created_dt or (now_utc - timedelta(minutes=30))
            else:
                effective_active_since = get_stop_active_since(conn, stop_name, team_id) or (now_utc - timedelta(hours=3))
            window_start_5m = max(now_utc - timedelta(minutes=5), effective_active_since)

            min_dist, closest_iso = find_closest_stop_approach(conn, team_id, stop_name, window_start_5m, now_utc)

            if min_dist is not None and min_dist <= radius_m:
                state["pending_requests"] = [
                    r for r in state["pending_requests"]
                    if not (r["type"] == "stop" and r["team"] == team_id and r["stop"] == stop_name)
                ]
                execute_stop_catch(
                    state, stop_name, team_id,
                    is_late=is_late,
                    submitted_ts=now_iso,
                    actual_ts=closest_iso,
                    auto_approved=True,
                    points_override=pts_override,
                    is_catcher_mission=is_catcher_mission,
                    powerup_purchase_id=powerup_purchase_id
                )
                if is_catcher_mission and powerup_purchase_id:
                    conn.execute(
                        "UPDATE powerup_purchases SET status = 'completed', completed_at = ? WHERE id = ?",
                        (now_iso, powerup_purchase_id)
                    )
                save_state(conn, state)
                msg_to_send = f"✅ AUTO-GPS-FREIGABE: Team '{display_name}' hat Haltestelle '{stop_name}' ({int(min_dist)}m Abstand) automatisch gutgeschrieben bekommen."
                response_msg = f"✅ Haltestelle '{stop_name}' wurde per GPS automatisch bestätigt und gutgeschrieben!"
            else:
                # Prüfe historisches Fenster von effective_active_since bis (now_utc - timedelta(minutes=5))
                hist_end = now_utc - timedelta(minutes=5)
                hist_dist, hist_iso = (None, None)
                if effective_active_since < hist_end:
                    hist_dist, hist_iso = find_last_historical_visit(conn, team_id, stop_name, effective_active_since, hist_end, radius_m)

                if hist_dist is not None and hist_iso:
                    already_pending = next((
                        r for r in state["pending_requests"]
                        if r["type"] == "stop" and r["team"] == team_id and r["stop"] == stop_name
                    ), None)
                    if not already_pending:
                        state["pending_requests"].append({
                            "id": str(uuid.uuid4()),
                            "type": "stop",
                            "team": team_id,
                            "team_name": display_name,
                            "stop": stop_name,
                            "timestamp": now_iso,
                            "is_late": is_late,
                            "notified_admin": True,
                            "detected_actual_timestamp": hist_iso,
                            "detected_distance": round(hist_dist, 1),
                            "is_catcher_mission": is_catcher_mission,
                            "powerup_purchase_id": powerup_purchase_id
                        })
                    else:
                        already_pending["detected_actual_timestamp"] = hist_iso
                        already_pending["detected_distance"] = round(hist_dist, 1)
                        already_pending["gps_check_until"] = None
                        already_pending["notified_admin"] = True
                        already_pending["is_catcher_mission"] = is_catcher_mission
                        already_pending["powerup_purchase_id"] = powerup_purchase_id
                    save_state(conn, state)
                    msg_to_send = f"📬 VERZÖGERTE ANFRAGE: Team '{display_name}' war an Haltestelle '{stop_name}' (erkannt um {hist_iso[11:19]} UTC, {int(hist_dist)}m) – liegt Spielleiter vor."
                    response_msg = f"⏳ Anfrage für '{stop_name}' eingereicht. Ein früherer Besuch vor Ort wurde erkannt und liegt dem Spielleiter zur Bestätigung vor."
                else:
                    already_pending = next((
                        r for r in state["pending_requests"]
                        if r["type"] == "stop" and r["team"] == team_id and r["stop"] == stop_name
                    ), None)
                    check_until_iso = (now_utc + timedelta(minutes=1)).isoformat()
                    if not already_pending:
                        state["pending_requests"].append({
                            "id": str(uuid.uuid4()),
                            "type": "stop",
                            "team": team_id,
                            "team_name": display_name,
                            "stop": stop_name,
                            "timestamp": now_iso,
                            "is_late": is_late,
                            "gps_check_until": check_until_iso,
                            "notified_admin": False,
                            "is_catcher_mission": is_catcher_mission,
                            "powerup_purchase_id": powerup_purchase_id
                        })
                        save_state(conn, state)
                    elif not already_pending.get("gps_check_until"):
                        already_pending["gps_check_until"] = check_until_iso
                        already_pending["timestamp"] = now_iso
                        already_pending["is_late"] = is_late
                        already_pending["is_catcher_mission"] = is_catcher_mission
                        already_pending["powerup_purchase_id"] = powerup_purchase_id
                        save_state(conn, state)
                    response_msg = (
                        f"⏳ Anfrage für '{stop_name}' eingereicht. Noch kein GPS-Punkt im Radius ({int(radius_m)}m) gefunden – "
                        f"wird für 1 Minute automatisch weitergeprüft, danach kann der Spielleiter manuell freigeben."
                    )
        else:
            already_pending = next((
                r for r in state["pending_requests"]
                if r["type"] == "stop" and r["team"] == team_id and r["stop"] == stop_name
            ), None)

            if not already_pending:
                state["pending_requests"].append({
                    "id": str(uuid.uuid4()), "type": "stop", "team": team_id, "team_name": display_name, "stop": stop_name,
                    "timestamp": now_iso, "is_late": is_late, "notified_admin": True,
                    "is_catcher_mission": is_catcher_mission,
                    "powerup_purchase_id": powerup_purchase_id
                })
                save_state(conn, state)
                msg_to_send = f"📬 NEUE ANFRAGE: Team '{display_name}' möchte die Haltestelle '{stop_name}' eintragen lassen."
            else:
                response_msg = f'Anfrage für "{stop_name}" liegt bereits zur Prüfung vor.'

    if msg_to_send:
        send_telegram_msg(msg_to_send)

    return jsonify({'success': True, 'message': response_msg})


@app.route('/api/report_catch', methods=['POST'])
def report_catch():
    data = request.json or {}
    reporter_slug = data.get('reporter_slug')
    hunter_id = data.get('hunter')
    prey_id = data.get('prey')

    msg_to_send = None
    result = None

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, end_iso, mid_iso, now_iso = update_game_time_state(conn, state)

        if phase not in ["game", "post_game"]:
            return jsonify({'success': False,
                            'error': 'Fänge können nur während des aktiven Spiels oder kurz danach gemeldet werden!'}), 403

        is_late = (phase == "post_game")

        reporter_id = next((t_id for t_id, d in state["teams_data"].items() if d.get("slug") == reporter_slug), None)
        if not reporter_id or not hunter_id or not prey_id:
            return jsonify({'success': False, 'error': 'Ungültige Daten übermittelt.'}), 400

        if hunter_id not in state["teams_data"] or prey_id not in state["teams_data"]:
            return jsonify({'success': False, 'error': 'Eines der übermittelten Teams existiert nicht.'}), 400

        if state["teams_data"].get(reporter_id, {}).get("deactivated", False):
            return jsonify({'success': False, 'error': 'Dein Team ist deaktiviert.'}), 403

        now_utc = datetime.now(timezone.utc)
        mid_dt = parse_iso_utc(mid_iso) if mid_iso else None

        # 1. ZUERST prüfen, ob in pending_requests bereits ein passendes matching_req der Gegenseite vorliegt
        matching_req = next((r for r in state["pending_requests"] if
                             r["type"] == "catch" and r["hunter"] == hunter_id and r["prey"] == prey_id and r[
                                 "reporter"] != reporter_id), None)

        if matching_req:
            # Matching request existiert -> Rollenprüfung überspringen und Fang sofort ausführen!
            state["pending_requests"].remove(matching_req)
            sub_ts = matching_req.get("timestamp") or now_utc.isoformat()
            closest_catch_iso = find_closest_teams_approach(conn, hunter_id, prey_id, ref_dt=now_utc)
            actual_ts = closest_catch_iso or None

            execute_team_catch(
                state, hunter_id, prey_id,
                is_late=is_late,
                submitted_ts=sub_ts,
                actual_ts=actual_ts,
                conn=conn
            )
            save_state(conn, state)

            h_name = state['teams_data'][hunter_id]['display_name']
            p_name = state['teams_data'][prey_id]['display_name']
            msg_to_send = f"✅ AUTO-APPROVE: Beidseitig bestätigt! '{h_name}' hat '{p_name}' gefangen."
            result = {'success': True, 'message': 'Beidseitig bestätigt! Der Fang wurde sofort eingetragen.'}
        else:
            # Rollenprüfung
            valid_roles = (state["teams_data"][hunter_id].get("role") == "fänger" and state["teams_data"][prey_id].get("role") == "läufer")
            # Nachmeldefenster für die 1. Halbzeit: wenn Rollen getauscht wurden und mid_dt <= 5 Minuten her ist
            if not valid_roles and state.get("roles_swapped") and mid_dt and (now_utc - mid_dt).total_seconds() <= 300:
                if state["teams_data"][hunter_id].get("role") == "läufer" and state["teams_data"][prey_id].get("role") == "fänger":
                    valid_roles = True

            if not valid_roles:
                return jsonify({'success': False, 'error': 'Ungültige Rollen! Bitte App neu laden, ggf. gab es gerade einen Rollentausch.'}), 400

            recent_catches = [log for log in state["action_log"] if
                              log["type"] == "catch" and log["hunter"] == hunter_id and log["prey"] == prey_id]

            if recent_catches:
                last_ts = parse_iso_utc(recent_catches[0]["timestamp"])
                if last_ts and (now_utc - last_ts).total_seconds() < 300:
                    return jsonify({'success': True, 'message': 'Fang wurde bereits vor kurzem registriert!'})

            already_pending = next((r for r in state["pending_requests"] if
                                    r["type"] == "catch" and r["hunter"] == hunter_id and r["prey"] == prey_id and r[
                                        "reporter"] == reporter_id), None)
            if not already_pending:
                r_name = state['teams_data'][reporter_id]['display_name']
                h_name = state['teams_data'][hunter_id]['display_name']
                p_name = state['teams_data'][prey_id]['display_name']

                state["pending_requests"].append({
                    "id": str(uuid.uuid4()), "type": "catch", "reporter": reporter_id, "reporter_name": r_name,
                    "hunter": hunter_id, "hunter_name": h_name, "prey": prey_id, "prey_name": p_name,
                    "timestamp": now_utc.isoformat(), "is_late": is_late
                })
                other_team_id = prey_id if reporter_id == hunter_id else hunter_id
                queue_push(
                    state, [other_team_id], "catch_events",
                    "⚔️ Fang-Bestätigung angefragt",
                    f"{r_name} meldet: {h_name} hat {p_name} gefangen. Bitte in der App bestätigen!"
                )
                save_state(conn, state)
                msg_to_send = f"📬 NEUE FANG-ANFRAGE: '{r_name}' meldet, dass '{h_name}' das Team '{p_name}' gefangen hat."

            result = {'success': True, 'message': 'Anfrage gesendet. Warte auf Bestätigung der Gegenseite oder des Admins.'}

    if msg_to_send:
        send_telegram_msg(msg_to_send)

    return jsonify(result)


# --- ADMIN ACTIONS API ---
@app.route('/api/resolve_request', methods=['POST'])
def resolve_request():
    req_json = request.get_json(silent=True) or {}
    admin_slug = req_json.get('admin_slug') or request.args.get('admin_slug')
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    data = req_json
    req_id = data.get('id')
    action = data.get('action')

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)

        req = next((r for r in state["pending_requests"] if r["id"] == req_id), None)
        if not req:
            return jsonify({'success': False, 'error': 'Anfrage nicht gefunden.'}), 404

        state["pending_requests"].remove(req)
        is_late = req.get("is_late", False)
        sub_ts = req.get("timestamp") or datetime.now(timezone.utc).isoformat()

        if action == 'approve':
            now_iso = datetime.now(timezone.utc).isoformat()
            if req["type"] == "stop":
                is_cm = bool(req.get("is_catcher_mission"))
                if not is_cm:
                    state["pending_requests"] = [
                        r for r in state["pending_requests"]
                        if not (r.get("type") == "stop" and r.get("stop") == req["stop"] and not r.get("is_catcher_mission"))
                    ]
                # Bei manueller Genehmigung durch den Spielleiter wird nur eine echte GPS-Zeit hinterlegt,
                # sofern ein früherer Besuch vor Ort erkannt wurde (detected_actual_timestamp).
                actual_ts = req.get("detected_actual_timestamp") or None
                pts_ovr = state["config"].get("points_stop_reached", 2) if is_cm else None
                execute_stop_catch(
                    state, req["stop"], req["team"],
                    is_late=is_late,
                    submitted_ts=sub_ts,
                    actual_ts=actual_ts,
                    auto_approved=False,
                    points_override=pts_ovr,
                    is_catcher_mission=is_cm,
                    powerup_purchase_id=req.get("powerup_purchase_id")
                )
                if is_cm and req.get("powerup_purchase_id"):
                    conn.execute(
                        "UPDATE powerup_purchases SET status = 'completed', completed_at = ? WHERE id = ?",
                        (now_iso, req.get("powerup_purchase_id"))
                    )
            elif req["type"] == "catch":
                state["pending_requests"] = [r for r in state["pending_requests"] if not (
                            r["type"] == "catch" and r["hunter"] == req["hunter"] and r["prey"] == req["prey"])]
                ref_dt = parse_iso_utc(sub_ts) or datetime.now(timezone.utc)
                closest_catch_iso = find_closest_teams_approach(conn, req["hunter"], req["prey"], ref_dt=ref_dt)
                actual_ts = closest_catch_iso or None
                execute_team_catch(
                    state, req["hunter"], req["prey"],
                    is_late=is_late,
                    submitted_ts=sub_ts,
                    actual_ts=actual_ts,
                    conn=conn
                )
            elif req["type"] == "admin_catch":
                hunter_id = req.get("hunter") or req.get("team")
                if hunter_id and hunter_id in state["teams_data"]:
                    shop_cfg = get_merged_shop_config(state["config"])
                    extra_pts = int(shop_cfg["catalog"].get("catch_admin", {}).get("extra_points", 3) or 3)
                    state["teams_data"][hunter_id]["manual_points"] = state["teams_data"][hunter_id].get("manual_points", 0) + extra_pts
                    h_name = state["teams_data"][hunter_id]["display_name"]
                    state["action_log"].insert(0, {
                        "id": str(uuid.uuid4()),
                        "type": "manual_points",
                        "team": hunter_id,
                        "team_name": h_name,
                        "stop": str(extra_pts),
                        "timestamp": now_iso,
                        "actual_timestamp": now_iso,
                        "desc": f"👑 Admin gefangen! +{extra_pts} Extrapunkte für {h_name}!",
                        "is_late": is_late,
                        "admin_only": False
                    })
                    if req.get("powerup_purchase_id"):
                        conn.execute(
                            "UPDATE powerup_purchases SET status = 'completed', completed_at = ? WHERE id = ?",
                            (now_iso, req.get("powerup_purchase_id"))
                        )
                    queue_push(
                        state, [hunter_id], "powerup_alarms",
                        "👑 Admin-Fang bestätigt!",
                        f"Glückwunsch! +{extra_pts} Extrapunkte gutgeschrieben."
                    )

        save_state(conn, state)

    return jsonify({'success': True})


@app.route('/api/undo_request', methods=['POST'])
def api_undo_request():
    data = request.get_json(silent=True) or {}
    slug = data.get("slug")
    request_id = data.get("request_id")
    if not slug or not request_id:
        return jsonify({'success': False, 'error': 'Slug oder Request-ID fehlt.'}), 400

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)

        team_id = next((t_id for t_id, d in state["teams_data"].items() if d.get("slug") == slug), None)
        if not team_id:
            return jsonify({'success': False, 'error': 'Team nicht gefunden.'}), 404

        req = next((r for r in state.get("pending_requests", []) if r.get("id") == request_id), None)
        if not req:
            return jsonify({'success': False, 'error': 'Anfrage nicht gefunden oder bereits bearbeitet.'}), 404

        if not ((req.get("type") == "stop" and req.get("team") == team_id) or (req.get("type") == "catch" and req.get("reporter") == team_id)):
            return jsonify({'success': False, 'error': 'Nicht berechtigt.'}), 403

        state["pending_requests"].remove(req)
        save_state(conn, state)

    return jsonify({'success': True})


@app.route('/api/update_team_profile', methods=['POST'])
def api_update_team_profile():
    data = request.get_json(silent=True) or {}
    slug = data.get("slug")
    new_name = (data.get("new_name") or "").replace('<', '').replace('>', '').strip()
    new_pin_input = data.get("new_pin")

    if not slug:
        return jsonify({'success': False, 'error': 'Slug fehlt.'}), 400
    if not new_name:
        return jsonify({'success': False, 'error': 'Teamname darf nicht leer sein.'}), 400
    if len(new_name) > 40:
        return jsonify({'success': False, 'error': 'Teamname darf maximal 40 Zeichen lang sein.'}), 400

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)

        team_id = next((t_id for t_id, d in state["teams_data"].items() if d.get("slug") == slug), None)
        if not team_id:
            return jsonify({'success': False, 'error': 'Team nicht gefunden.'}), 404

        old_pin = state["teams_data"][team_id].get("pin", "")
        if new_pin_input is not None and str(new_pin_input).strip() != "":
            new_pin = str(new_pin_input).replace('<', '').replace('>', '').strip()
        else:
            new_pin = old_pin

        state["teams_data"][team_id]["display_name"] = new_name
        state["teams_data"][team_id]["pin"] = new_pin
        new_slug = generate_slug(team_id, new_pin)
        state["teams_data"][team_id]["slug"] = new_slug

        # Update in pending_requests
        for req in state.get("pending_requests", []):
            if req.get("team") == team_id:
                req["team_name"] = new_name
            if req.get("reporter") == team_id:
                req["reporter_name"] = new_name
            if req.get("hunter") == team_id:
                req["hunter_name"] = new_name
            if req.get("prey") == team_id:
                req["prey_name"] = new_name

        # Update in action_log
        for entry in state.get("action_log", []):
            if entry.get("team") == team_id:
                entry["team_name"] = new_name
            if entry.get("reporter") == team_id:
                entry["reporter_name"] = new_name
            if entry.get("hunter") == team_id:
                entry["hunter_name"] = new_name
            if entry.get("prey") == team_id:
                entry["prey_name"] = new_name

        save_state(conn, state)
        trigger_traccar_sync_async(state["teams_data"])

    return jsonify({
        'success': True,
        'new_slug': new_slug,
        'pin_changed': (old_pin != new_pin)
    })


@app.route('/api/undo_action', methods=['POST'])
def undo_action():
    req_json = request.get_json(silent=True) or {}
    admin_slug = req_json.get('admin_slug') or request.args.get('admin_slug')
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    data = req_json
    action_id = data.get('id')

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        action = next((a for a in state["action_log"] if a["id"] == action_id), None)
        if not action:
            c = conn.cursor()
            c.execute("SELECT id FROM powerup_purchases WHERE id = ?", (action_id,))
            if c.fetchone():
                c.execute("UPDATE powerup_purchases SET status = 'undone' WHERE id = ?", (action_id,))
                conn.commit()
                return jsonify({'success': True})
            return jsonify({'success': False, 'error': 'Aktion im Log nicht gefunden.'}), 404

        c = conn.cursor()
        if action["type"] == "stop":
            team_id = action.get("team")
            stop = action["stop"]
            sub_ts = action.get("timestamp")
            is_cm = "Fänger-Mission" in str(action.get("desc", ""))
            if team_id and team_id in state["teams_data"] and stop in state["teams_data"][team_id]["stops"]:
                state["teams_data"][team_id]["stops"].remove(stop)
                ts_list = state["teams_data"][team_id].get("stop_timestamps", [])
                removed = False
                for idx, entry in enumerate(ts_list):
                    if len(entry) >= 4 and entry[3] == action_id:
                        ts_list.pop(idx)
                        removed = True
                        break
                if not removed:
                    for idx, entry in enumerate(ts_list):
                        if entry[0] == stop and (sub_ts is None or entry[1] == sub_ts):
                            ts_list.pop(idx)
                            break
                c.execute("DELETE FROM team_stops WHERE action_id = ?", (action_id,))
                if c.rowcount == 0 and sub_ts:
                    c.execute("DELETE FROM team_stops WHERE rowid IN (SELECT rowid FROM team_stops WHERE team_id = ? AND stop_name = ? AND submitted_at = ? LIMIT 1)", (team_id, stop, sub_ts))

            if not is_cm and stop not in state["active_stops"]:
                state["active_stops"].append(stop)

            # Verwaiste Bonuspunkte bereinigen (Point 14)
            bonus_entry = next((
                l for l in state.get("action_log", [])
                if l.get("type") == "manual_points"
                and l.get("team") == team_id
                and l.get("timestamp") == action.get("timestamp")
                and "Bonus-Haltestelle" in l.get("desc", "")
            ), None)
            if bonus_entry and team_id and team_id in state["teams_data"]:
                state["teams_data"][team_id]["manual_points"] = state["teams_data"][team_id].get("manual_points", 0) - 2
                state["action_log"].remove(bonus_entry)

        elif action["type"] == "catch":
            hunter_id = action.get("hunter")
            prey_id = action.get("prey")
            sub_ts = action.get("timestamp")
            if hunter_id and hunter_id in state["teams_data"] and prey_id in state["teams_data"][hunter_id]["caught"]:
                state["teams_data"][hunter_id]["caught"].remove(prey_id)
                ts_list = state["teams_data"][hunter_id].get("catch_timestamps", [])
                removed = False
                for idx, entry in enumerate(ts_list):
                    if len(entry) >= 4 and entry[3] == action_id:
                        ts_list.pop(idx)
                        removed = True
                        break
                if not removed:
                    for idx, entry in enumerate(ts_list):
                        if entry[0] == prey_id and (sub_ts is None or entry[1] == sub_ts):
                            ts_list.pop(idx)
                            break
                c.execute("DELETE FROM team_catches WHERE action_id = ?", (action_id,))
                if c.rowcount == 0 and sub_ts:
                    c.execute("DELETE FROM team_catches WHERE rowid IN (SELECT rowid FROM team_catches WHERE hunter_id = ? AND prey_id = ? AND submitted_at = ? LIMIT 1)", (hunter_id, prey_id, sub_ts))
            if prey_id and prey_id in state["teams_data"] and hunter_id in state["teams_data"][prey_id]["caught_by"]:
                state["teams_data"][prey_id]["caught_by"].remove(hunter_id)

        elif action["type"] == "manual_points":
            team_id = action.get("team")
            points = 0
            if action.get("stop") is not None:
                try:
                    points = int(float(action.get("stop")))
                except (ValueError, TypeError):
                    points = 0
            if points == 0 and action.get("desc"):
                m = re.search(r'([+-]?\d+(?:\.\d+)?)', str(action.get("desc")))
                if m:
                    try:
                        points = int(float(m.group(1)))
                    except (ValueError, TypeError):
                        points = 0
            if team_id and team_id in state["teams_data"]:
                current = state["teams_data"][team_id].get("manual_points", 0)
                state["teams_data"][team_id]["manual_points"] = current - points

        elif action["type"] == "powerup":
            c.execute("UPDATE powerup_purchases SET status = 'undone' WHERE id = ?", (action_id,))

        state["action_log"].remove(action)
        save_state(conn, state)

    return jsonify({'success': True})


@app.route('/api/toggle', methods=['POST'])
def toggle():
    req_json = request.get_json(silent=True) or {}
    admin_slug = req_json.get('admin_slug') or request.args.get('admin_slug')
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    data = req_json
    stop_name = data.get('name')
    team_id = data.get('team_id')

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        if stop_name in state['active_stops']:
            now_iso = datetime.now(timezone.utc).isoformat()
            if execute_stop_catch(state, stop_name, team_id, submitted_ts=now_iso, actual_ts=None):
                save_state(conn, state)
                return jsonify({'success': True})

    return jsonify({'success': False}), 400


@app.route('/api/catch_team', methods=['POST'])
def catch_team():
    req_json = request.get_json(silent=True) or {}
    admin_slug = req_json.get('admin_slug') or request.args.get('admin_slug')
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    data = req_json
    hunter_id = data.get('hunter')
    prey_id = data.get('prey')

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        if hunter_id and prey_id:
            if hunter_id == prey_id:
                return jsonify({'success': False, 'error': 'Ein Team kann sich nicht selbst fangen!'}), 400
            now_utc = datetime.now(timezone.utc)
            now_iso = now_utc.isoformat()
            closest_catch_iso = find_closest_teams_approach(conn, hunter_id, prey_id, ref_dt=now_utc)
            actual_ts = closest_catch_iso or None
            if execute_team_catch(state, hunter_id, prey_id, submitted_ts=now_iso, actual_ts=actual_ts, conn=conn):
                save_state(conn, state)
                return jsonify({'success': True})
            return jsonify({'success': False, 'error': 'Fehler bei der Zuweisung.'}), 400

    return jsonify({'success': False, 'error': 'Ungültige Teams übergeben.'}), 400


@app.route('/api/add_manual_points', methods=['POST'])
def add_manual_points():
    req_json = request.get_json(silent=True) or {}
    admin_slug = req_json.get('admin_slug') or request.args.get('admin_slug')
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    data = req_json
    team_id = data.get('team_id')
    points_str = data.get('points', 0)

    try:
        points = int(points_str)
    except ValueError:
        return jsonify({'success': False, 'error': 'Ungültige Punktzahl.'}), 400

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        if team_id in state["teams_data"]:
            current = state["teams_data"][team_id].get("manual_points", 0)
            state["teams_data"][team_id]["manual_points"] = current + points

            display_name = state["teams_data"][team_id]["display_name"]
            desc = f"🔧 Manuelle Punktekorrektur für {display_name}: {points:+} Punkte."

            now_iso = datetime.now(timezone.utc).isoformat()
            state["action_log"].insert(0, {
                "id": str(uuid.uuid4()),
                "type": "manual_points",
                "team": team_id,
                "team_name": display_name,
                "stop": str(points),
                "timestamp": now_iso,
                "actual_timestamp": None,
                "desc": desc,
                "admin_only": False
            })
            save_state(conn, state)
            return jsonify({'success': True})

    return jsonify({'success': False, 'error': 'Team nicht gefunden.'}), 400


@app.route('/api/stops')
def api_stops():
    team_slug = request.args.get('slug')

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, _, _, _, _ = update_game_time_state(conn, state)

        if not team_slug:
            return jsonify({'error': 'Slug fehlt'}), 400

        team_data = next((d for d in state["teams_data"].values() if d.get("slug") == team_slug), None)

        if not team_data:
            return jsonify({'error': 'Team nicht gefunden'}), 404

        if team_data.get("role") != "läufer":
            return jsonify({'error': 'Nicht berechtigt'}), 403

        if phase not in ["pre_game", "game", "post_game"]:
            return jsonify({'error': 'Haltestellen sind noch nicht freigeschaltet'}), 403

        points_stop_reached = state["config"].get("points_stop_reached", 2)
        result = []
        for name in state['active_stops']:
            if name in stops_data:
                factor = stops_data[name].get('factor', 1)
                result.append({
                    'name': name,
                    'lat': stops_data[name]['lat'],
                    'lon': stops_data[name]['lon'],
                    'factor': factor,
                    'points': round(factor * points_stop_reached, 2),
                    'points_stop_reached': points_stop_reached,
                    'reached': False
                })

        now_utc = datetime.now(timezone.utc)
        _expire_outdated_powerups(conn, state, now_utc)
        c_blk = conn.cursor()
        c_blk.execute("""
            SELECT target_stop, expires_at
            FROM powerup_purchases
            WHERE powerup_type = 'stop_construction' AND status = 'active'
              AND (expires_at IS NULL OR expires_at > ?)
        """, (now_utc.isoformat(),))
        blocked_stops = []
        for br in c_blk.fetchall():
            exp_dt = parse_iso_utc(br[1]) if br[1] else None
            rem_sec = int(max(0, (exp_dt - now_utc).total_seconds())) if exp_dt else 0
            blocked_stops.append({"stop": br[0], "expires_at": br[1], "remaining_sec": rem_sec})

        enable_gf = bool(state["config"].get("enable_geofences", False))
        return jsonify({
            'stops': result,
            'bonus_stops': state.get("bonus_stops", []),
            'blocked_stops': blocked_stops,
            'points_stop_reached': points_stop_reached,
            'geofence_outer': GEOFENCE_OUTER if enable_gf else [],
            'geofence_exclusion': GEOFENCE_EXCLUSION if enable_gf else []
        })


@app.route('/api/all_stops')
def api_all_stops():
    admin_slug = request.args.get('admin_slug')
    slug = request.args.get('slug')
    replay_param = request.args.get('replay')

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='DEFERRED') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, end_iso, mid_iso, now_iso = update_game_time_state(conn, state)

    allowed = False
    if is_valid_admin_slug(admin_slug):
        allowed = True
    elif slug:
        team_data = next((d for d in state["teams_data"].values() if d.get("slug") == slug), None)
        if team_data:
            role = team_data.get("role", "keine")
            if role == 'fänger' or (role == 'läufer' and phase in ['pre_game', 'game', 'post_game']):
                allowed = True
    elif replay_param == '1':
        now_dt = parse_iso_utc(now_iso)
        mid_dt = parse_iso_utc(mid_iso) if mid_iso else None
        is_second_half = bool(mid_dt and now_dt >= mid_dt)
        if phase in ['post_game', 'finished'] or (phase == 'game' and is_second_half):
            allowed = True

    if not allowed:
        return jsonify({'error': 'Zugriff verweigert'}), 403

    points_stop_reached = state["config"].get("points_stop_reached", 2)
    result = []
    for name, data in stops_data.items():
        factor = data.get('factor', 1)
        result.append({
            'name': name,
            'lat': data['lat'],
            'lon': data['lon'],
            'factor': factor,
            'points': round(factor * points_stop_reached, 2),
            'points_stop_reached': points_stop_reached
        })
    return jsonify(result)


@app.route('/api/ticker_data')
def api_ticker_data():
    slug = request.args.get('slug')
    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='DEFERRED') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        config = state["config"]

        leaderboard = []
        for t_id, d in state["teams_data"].items():
            if d.get("deactivated", False):
                continue

            score = calculate_score(d, config)

            leaderboard.append({
                "id": t_id, "display_name": d["display_name"], "score": score,
                "role": d.get("role", "keine"), "next_role": d.get("next_role", "")
            })

        leaderboard.sort(key=lambda x: x["score"], reverse=True)
        public_log = [e for e in state.get("action_log", []) if not e.get("admin_only")]

        resp_data = {
            'success': True,
            'action_log': public_log,
            'leaderboard': leaderboard,
            'bonus_stops': state.get("bonus_stops", [])
        }

        if slug:
            team_id = next((t_id for t_id, d in state["teams_data"].items() if d.get("slug") == slug), None)
            if team_id:
                resp_data["my_pending_requests"] = [
                    r for r in state.get("pending_requests", [])
                    if (r.get("type") == "stop" and r.get("team") == team_id) or (r.get("type") == "catch" and r.get("reporter") == team_id)
                ]
                resp_data["open_opponent_catches"] = [
                    r for r in state.get("pending_requests", [])
                    if r.get("type") == "catch" and (r.get("hunter") == team_id or r.get("prey") == team_id) and r.get("reporter") != team_id
                ]

        return jsonify(resp_data)


@app.route('/api/replay_data')
def api_replay_data():
    admin_param = request.args.get('admin', '')
    is_admin = False
    if admin_param:
        if is_valid_admin_slug(admin_param):
            is_admin = True
        else:
            return jsonify({"error": "Zugriff verweigert"}), 403

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='DEFERRED') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, end_iso, mid_iso, now_iso = update_game_time_state(conn, state)

        if not start_iso or not end_iso:
            return jsonify({"error": "Keine Spielzeiten konfiguriert."})

        start_dt = parse_iso_utc(start_iso)
        end_dt = parse_iso_utc(end_iso)
        now_dt = parse_iso_utc(now_iso)
        mid_dt = parse_iso_utc(mid_iso) if mid_iso else None

        is_second_half = bool(mid_dt and now_dt >= mid_dt)
        replay_start = start_dt - timedelta(minutes=5)

        # --- LOGIK FÜR SICHTBARKEIT & ZEITFENSTER ---
        if not is_admin:
            # Spieler / Öffentlich
            if phase in ["inactive", "roles_assigned", "pre_game"] or (phase == "game" and not is_second_half):
                return jsonify({"error": "Das Replay ist während der 1. Halbzeit nicht verfügbar. Es wird zur Halbzeitpause für die erste Spielhälfte freigeschaltet."})
            elif phase == "game" and is_second_half:
                replay_end = mid_dt  # Zeige in der 2. Halbzeit nur das Replay bis zur Halbzeit
            else:
                replay_end = end_dt + timedelta(minutes=3)  # Spiel ist komplett vorbei
        else:
            # Admin (Live-Modus mit 30 Sekunden Verzögerung)
            if phase in ["inactive", "roles_assigned", "pre_game"]:
                replay_end = start_dt
            elif phase == "game":
                replay_end = now_dt - timedelta(seconds=30)
                if replay_end > end_dt:
                    replay_end = end_dt
            else:
                replay_end = end_dt + timedelta(minutes=3)

        if replay_end < replay_start:
            replay_end = replay_start

        c = conn.cursor()

        # 1. GPS-Punkte
        sql_start = (replay_start - timedelta(minutes=1)).isoformat()
        sql_end = (replay_end + timedelta(minutes=1)).isoformat()
        c.execute("""
            SELECT team_id, lat, lon, timestamp
            FROM location_history
            WHERE timestamp >= ? AND timestamp <= ?
            ORDER BY timestamp ASC
        """, (sql_start, sql_end))

        locations = {t_id: [] for t_id in state["teams_data"]}
        for row in c.fetchall():
            t_id = row["team_id"]
            pt_dt = parse_iso_utc(row["timestamp"])
            if pt_dt and replay_start <= pt_dt <= replay_end:
                if t_id not in locations:
                    locations[t_id] = []
                locations[t_id].append({"lat": row["lat"], "lon": row["lon"], "ts": int(pt_dt.timestamp() * 1000)})

        # 2. Events (Aktionen)
        c.execute("SELECT action_id, points_override FROM team_stops WHERE action_id IS NOT NULL AND points_override IS NOT NULL")
        stop_points_override_map = {r["action_id"]: r["points_override"] for r in c.fetchall()}

        c.execute("""
            SELECT id, type, team, team_name, stop, hunter, hunter_name, prey, prey_name, timestamp, actual_timestamp, desc, is_late, admin_only
            FROM action_logs ORDER BY timestamp ASC
        """)

        def find_closest_coords(pts, target_ts_ms, max_diff_ms=10 * 60 * 1000):
            if not pts: return None, None
            closest = min(pts, key=lambda p: abs(p["ts"] - target_ts_ms))
            if abs(closest["ts"] - target_ts_ms) <= max_diff_ms:
                return closest["lat"], closest["lon"]
            return None, None

        events = []
        for row in c.fetchall():
            if row["admin_only"] and row["type"] not in ("role_change", "manual_points", "powerup"): continue
            if row["type"] == "stop" and not row["team"]: continue

            act_dt = parse_iso_utc(row["actual_timestamp"]) or parse_iso_utc(row["timestamp"])
            if not act_dt: continue

            act_ts_ms = int(act_dt.timestamp() * 1000)
            lat, lon = None, None

            if replay_start <= act_dt <= replay_end:
                if row["type"] == "stop":
                    stop_name = row["stop"]
                    if stop_name and stop_name in stops_data:
                        lat = stops_data[stop_name]["lat"]
                        lon = stops_data[stop_name]["lon"]
                    else:
                        lat, lon = find_closest_coords(locations.get(row["team"], []), act_ts_ms)
                elif row["type"] == "catch":
                    lat, lon = find_closest_coords(locations.get(row["prey"], []), act_ts_ms)
                    if lat is None:
                        lat, lon = find_closest_coords(locations.get(row["hunter"], []), act_ts_ms)
                elif row["type"] == "powerup":
                    stop_name = row["stop"]
                    if stop_name and stop_name in stops_data:
                        lat = stops_data[stop_name]["lat"]
                        lon = stops_data[stop_name]["lon"]
                    elif row["team"]:
                        lat, lon = find_closest_coords(locations.get(row["team"], []), act_ts_ms)

                events.append({
                    "id": row["id"], "type": row["type"], "ts": act_ts_ms, "desc": row["desc"],
                    "team": row["team"], "team_name": row["team_name"], "stop": row["stop"],
                    "hunter": row["hunter"], "hunter_name": row["hunter_name"], "prey": row["prey"],
                    "prey_name": row["prey_name"], "lat": lat, "lon": lon,
                    "points_override": stop_points_override_map.get(row["id"]) if row["type"] == "stop" else None
                })
        events.sort(key=lambda e: e["ts"])

        # 3. Teams Grunddaten
        teams_dict = {t_id: {"id": t_id, "display_name": d.get("display_name", t_id), "deactivated": bool(d.get("deactivated", False))} for t_id, d in state["teams_data"].items()}

        # 4. Stop Lifecycle (gefiltert auf replay_end_ms)
        c.execute("SELECT stop_name, active_from, active_until FROM replay_stop_lifecycle")
        stop_lifecycle = []
        replay_end_ms = int(replay_end.timestamp() * 1000)
        for r in c.fetchall():
            f_dt = parse_iso_utc(r["active_from"])
            u_dt = parse_iso_utc(r["active_until"]) if r["active_until"] else None
            if f_dt:
                from_ms = int(f_dt.timestamp() * 1000)
                if from_ms > replay_end_ms:
                    continue
                until_ms = int(u_dt.timestamp() * 1000) if u_dt else None
                if until_ms is not None and until_ms > replay_end_ms:
                    until_ms = None
                stop_lifecycle.append({"stop_name": r["stop_name"], "from": from_ms, "until": until_ms})

        # 5. Role Lifecycle (gefiltert auf replay_end_ms)
        c.execute("SELECT team_id, role, active_from, active_until FROM replay_role_lifecycle")
        role_lifecycle = []
        for r in c.fetchall():
            f_dt = parse_iso_utc(r["active_from"])
            u_dt = parse_iso_utc(r["active_until"]) if r["active_until"] else None
            if f_dt:
                from_ms = int(f_dt.timestamp() * 1000)
                if from_ms > replay_end_ms:
                    continue
                until_ms = int(u_dt.timestamp() * 1000) if u_dt else None
                if until_ms is not None and until_ms > replay_end_ms:
                    until_ms = None
                role_lifecycle.append({"team_id": r["team_id"], "role": r["role"], "from": from_ms, "until": until_ms})

        enable_gf = bool(state["config"].get("enable_geofences", False))
        has_admin_loc = bool(locations.get("__admin__"))
        return jsonify({
            "start_ts": int(replay_start.timestamp() * 1000),
            "end_ts": int(replay_end.timestamp() * 1000),
            "config": state["config"],
            "teams": teams_dict,
            "locations": locations,
            "admin_tracking": has_admin_loc,
            "events": events,
            "stop_lifecycle": stop_lifecycle,
            "role_lifecycle": role_lifecycle,
            "geofence_outer": GEOFENCE_OUTER if enable_gf else [],
            "geofence_exclusion": GEOFENCE_EXCLUSION if enable_gf else []
        })


@app.route('/adminconsole-<admin_slug>/replay')
def admin_replay(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='DEFERRED') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, end_iso, mid_iso, now_iso = update_game_time_state(conn, state)

    return render_template('replay.html', phase=phase, start_time=start_iso, end_time=end_iso, is_admin=True, admin_url=ADMIN_SLUG, points_stop_reached=state["config"].get("points_stop_reached", 2))


@app.route('/replay')
def replay():
    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='DEFERRED') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, end_iso, mid_iso, now_iso = update_game_time_state(conn, state)

    return render_template('replay.html', phase=phase, start_time=start_iso, end_time=end_iso, points_stop_reached=state["config"].get("points_stop_reached", 2))


# --- NEXTBIKE API ROUTEN ---
@app.route('/api/nextbike/cities')
def api_nextbike_cities():
    admin_slug = request.args.get('admin_slug')
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    dataset_name = request.args.get('dataset')
    coords = []
    if dataset_name:
        safe_fn = os.path.basename(dataset_name)
        fp = os.path.join(STOPS_DIR, safe_fn)
        if not os.path.exists(fp):
            fp = os.path.join(BASE_DIR, safe_fn)
        if os.path.exists(fp):
            try:
                with open(fp, 'r', encoding='utf-8') as f:
                    raw_ds = json.load(f)
                for k, v in raw_ds.items():
                    if str(k).startswith("_") or not isinstance(v, dict):
                        continue
                    lat_v = v.get("lat")
                    lon_v = v.get("lon")
                    if lat_v is not None and lon_v is not None:
                        coords.append((float(lat_v), float(lon_v)))
            except Exception as e:
                app.logger.warning(f"Dataset-Lesefehler für Nextbike-Schwerpunkt: {e}")

    if not coords:
        for k, v in stops_data.items():
            if not str(k).startswith("_") and v.get("lat") is not None and v.get("lon") is not None:
                coords.append((float(v["lat"]), float(v["lon"])))

    if coords:
        avg_lat = sum(c[0] for c in coords) / len(coords)
        avg_lon = sum(c[1] for c in coords) / len(coords)
    else:
        avg_lat, avg_lon = 52.268874, 10.526770

    cities = fetch_nextbike_cities()
    enriched = []
    for city in cities:
        dist_km = round(haversine_meters(avg_lat, avg_lon, city["lat"], city["lng"]) / 1000.0, 2)
        item = dict(city)
        item["distance_km"] = dist_km
        enriched.append(item)

    enriched.sort(key=lambda x: x["distance_km"])
    return jsonify({
        "success": True,
        "centroid": {"lat": round(avg_lat, 6), "lon": round(avg_lon, 6)},
        "cities": enriched
    })


@app.route('/api/nextbike/live')
def api_nextbike_live():
    admin_slug = request.args.get('admin_slug')
    slug = request.args.get('slug')

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='DEFERRED') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, _, _, _, _ = update_game_time_state(conn, state)

    allowed = False
    if is_valid_admin_slug(admin_slug):
        allowed = True
    elif slug:
        team_data = next((d for d in state["teams_data"].values() if d.get("slug") == slug), None)
        if team_data and not team_data.get("deactivated", False) and phase != "finished":
            allowed = True

    if not allowed:
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    configured_cities = state["config"].get("nextbike_cities", []) or []
    if not configured_cities:
        return jsonify({"success": True, "enabled": False, "places": []})

    uids = [c.get("uid") for c in configured_cities if isinstance(c, dict) and c.get("uid") is not None]
    places = fetch_nextbike_live_for_cities(uids)
    return jsonify({
        "success": True,
        "enabled": True,
        "places": places,
        "updated_at": datetime.now(timezone.utc).isoformat()
    })


# --- WEB PUSH & PWA ROUTEN ---
@app.route('/sw.js')
def service_worker_js():
    sw_code = """
self.addEventListener('install', function(event) {
    self.skipWaiting();
});

self.addEventListener('activate', function(event) {
    event.waitUntil(self.clients.claim());
});

self.addEventListener('push', function(event) {
    let payload = { title: 'Catch Me', body: 'Neue Spielbenachrichtigung', url: '/' };
    if (event.data) {
        try {
            payload = Object.assign(payload, event.data.json());
        } catch (e) {
            payload.body = event.data.text() || payload.body;
        }
    }
    const scopePath = new URL(self.registration.scope).pathname.replace(/\\/+$/, '');
    const iconUrl = scopePath + '/static/Logo_RGB_ohne_UZ_NI01.png';
    const options = {
        body: payload.body,
        icon: iconUrl,
        badge: iconUrl,
        tag: payload.event_type || 'catchme-push',
        renotify: true,
        vibrate: [200, 100, 200],
        data: { url: payload.url || '/' }
    };
    event.waitUntil(self.registration.showNotification(payload.title || 'Catch Me', options));
});

self.addEventListener('notificationclick', function(event) {
    event.notification.close();
    const scopePath = new URL(self.registration.scope).pathname.replace(/\\/+$/, '');
    let target = (event.notification.data && event.notification.data.url) || '';
    if (!target) {
        target = scopePath + '/';
    } else if (target.startsWith('/') && scopePath && !target.startsWith(scopePath + '/') && target !== scopePath) {
        target = scopePath + target;
    }
    const fullUrl = new URL(target, self.location.origin).href;

    event.waitUntil(
        self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(function(clientList) {
            for (let i = 0; i < clientList.length; i++) {
                const client = clientList[i];
                if (client.url === fullUrl && 'focus' in client) {
                    return client.focus();
                }
            }
            for (let i = 0; i < clientList.length; i++) {
                const client = clientList[i];
                if ('focus' in client && client.url.indexOf(self.location.origin + scopePath) === 0) {
                    client.focus();
                    if ('navigate' in client) return client.navigate(fullUrl);
                    return client;
                }
            }
            if (self.clients.openWindow) {
                return self.clients.openWindow(fullUrl);
            }
        })
    );
});
""".lstrip()
    return Response(sw_code, mimetype='application/javascript', headers={'Service-Worker-Allowed': '/', 'Cache-Control': 'no-cache'})


@app.route('/team/<slug>/manifest.json')
def team_manifest(slug):
    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='DEFERRED') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)

    team_data = next((d for d in state["teams_data"].values() if d.get("slug") == slug), None)
    if not team_data:
        return jsonify({"error": "Team nicht gefunden"}), 404

    prefix = get_effective_base_path()
    team_name = team_data.get("display_name", "Team")
    manifest = {
        "name": f"Catch Me - {team_name}",
        "short_name": team_name[:20],
        "start_url": f"{prefix}/team/{slug}",
        "scope": f"{prefix}/",
        "display": "standalone",
        "background_color": "#f4f7f6",
        "theme_color": "#049EAB",
        "icons": [
            {
                "src": f"{prefix}/static/Logo_RGB_ohne_UZ_NI01.png",
                "sizes": "192x192",
                "type": "image/png"
            },
            {
                "src": f"{prefix}/static/Logo_RGB_ohne_UZ_NI01.png",
                "sizes": "512x512",
                "type": "image/png"
            }
        ]
    }
    return Response(json.dumps(manifest, ensure_ascii=False), mimetype='application/manifest+json')


@app.route('/api/push/public_key')
def api_push_public_key():
    pub, _, _ = get_vapid_keys()
    return jsonify({"success": True, "public_key": pub})


def _resolve_push_actor(conn, data):
    admin_slug = data.get("admin_slug")
    slug = data.get("slug")
    if admin_slug and is_valid_admin_slug(admin_slug):
        return True, None
    if slug:
        state = get_state(conn)
        team_id = next((t_id for t_id, d in state["teams_data"].items() if d.get("slug") == slug), None)
        if team_id:
            return False, team_id
    return None, None


@app.route('/api/push/subscribe', methods=['POST'])
def api_push_subscribe():
    data = request.get_json(silent=True) or {}
    sub = data.get("subscription") or {}
    endpoint = str(sub.get("endpoint") or data.get("endpoint") or "").strip()
    keys = sub.get("keys") or {}
    p256dh = str(keys.get("p256dh") or data.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or data.get("auth") or "").strip()

    if not endpoint or not p256dh or not auth:
        return jsonify({"success": False, "error": "Ungültige Push-Subscription (endpoint/keys fehlen)."}), 400

    now_iso = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        is_admin, team_id = _resolve_push_actor(conn, data)
        if is_admin is None:
            return jsonify({"success": False, "error": "Zugriff verweigert oder Team nicht gefunden."}), 403

        c = conn.cursor()
        raw_prefs = data.get("preferences")
        if raw_prefs is None and not is_admin:
            c.execute("SELECT preferences_json FROM push_subscriptions WHERE team_id = ? ORDER BY updated_at DESC LIMIT 1", (team_id,))
            existing_row = c.fetchone()
            if existing_row and existing_row["preferences_json"]:
                raw_prefs = existing_row["preferences_json"]
        prefs = _normalize_push_preferences(raw_prefs)

        c.execute("""
            INSERT INTO push_subscriptions (team_id, is_admin, endpoint, p256dh, auth, preferences_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                team_id = excluded.team_id,
                is_admin = excluded.is_admin,
                p256dh = excluded.p256dh,
                auth = excluded.auth,
                preferences_json = excluded.preferences_json,
                updated_at = excluded.updated_at
        """, (
            None if is_admin else team_id,
            1 if is_admin else 0,
            endpoint,
            p256dh,
            auth,
            json.dumps(prefs, ensure_ascii=False),
            now_iso,
            now_iso
        ))
        conn.commit()

    return jsonify({"success": True, "preferences": prefs})


@app.route('/api/push/unsubscribe', methods=['POST'])
def api_push_unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "").strip()

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        is_admin, team_id = _resolve_push_actor(conn, data)
        if is_admin is None:
            return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

        c = conn.cursor()
        if endpoint:
            if is_admin:
                c.execute("DELETE FROM push_subscriptions WHERE endpoint = ? AND is_admin = 1", (endpoint,))
            else:
                c.execute("DELETE FROM push_subscriptions WHERE endpoint = ? AND team_id = ?", (endpoint, team_id))
        else:
            if is_admin:
                c.execute("DELETE FROM push_subscriptions WHERE is_admin = 1")
            else:
                c.execute("DELETE FROM push_subscriptions WHERE team_id = ?", (team_id,))
        conn.commit()

    return jsonify({"success": True})


@app.route('/api/push/preferences', methods=['GET', 'POST'])
def api_push_preferences():
    if request.method == 'GET':
        data = request.args.to_dict()
        with sqlite3.connect(DB_FILE, timeout=10, isolation_level='DEFERRED') as conn:
            conn.row_factory = sqlite3.Row
            is_admin, team_id = _resolve_push_actor(conn, data)
            if is_admin is None:
                return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
            c = conn.cursor()
            if is_admin:
                c.execute("SELECT preferences_json FROM push_subscriptions WHERE is_admin = 1 ORDER BY updated_at DESC LIMIT 1")
            else:
                c.execute("SELECT preferences_json FROM push_subscriptions WHERE team_id = ? ORDER BY updated_at DESC LIMIT 1", (team_id,))
            row = c.fetchone()
            prefs = _normalize_push_preferences(row["preferences_json"] if row else None)
            return jsonify({"success": True, "preferences": prefs})

    data = request.get_json(silent=True) or {}
    now_iso = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        is_admin, team_id = _resolve_push_actor(conn, data)
        if is_admin is None:
            return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

        prefs = _normalize_push_preferences(data.get("preferences"))
        prefs_json = json.dumps(prefs, ensure_ascii=False)
        c = conn.cursor()
        if is_admin:
            c.execute("UPDATE push_subscriptions SET preferences_json = ?, updated_at = ? WHERE is_admin = 1", (prefs_json, now_iso))
        else:
            c.execute("UPDATE push_subscriptions SET preferences_json = ?, updated_at = ? WHERE team_id = ?", (prefs_json, now_iso, team_id))
        conn.commit()

    return jsonify({"success": True, "preferences": prefs, "updated": c.rowcount})


@app.route('/api/push/test', methods=['POST'])
def api_push_test():
    data = request.get_json(silent=True) or {}
    only_endpoint = str(data.get("endpoint") or "").strip() or None

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='DEFERRED') as conn:
        conn.row_factory = sqlite3.Row
        is_admin, team_id = _resolve_push_actor(conn, data)
        if is_admin is None:
            return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

        c = conn.cursor()
        if only_endpoint:
            c.execute("SELECT COUNT(*) FROM push_subscriptions WHERE endpoint = ?", (only_endpoint,))
        elif is_admin:
            c.execute("SELECT COUNT(*) FROM push_subscriptions WHERE is_admin = 1")
        else:
            c.execute("SELECT COUNT(*) FROM push_subscriptions WHERE team_id = ?", (team_id,))
        cnt = c.fetchone()[0]
        if cnt == 0:
            return jsonify({"success": False, "error": "Kein aktives Push-Abo für dieses Gerät/Team gefunden."}), 400

    target_ids = ["__admin__"] if is_admin else [team_id]
    sent, errors = _dispatch_web_push(
        target_ids,
        "test",
        "🔔 Testbenachrichtigung",
        "Catch Me Push funktioniert!",
        force=True,
        only_endpoint=only_endpoint
    )
    if sent == 0 and errors:
        return jsonify({"success": False, "sent": 0, "error": errors[0], "errors": errors}), 500
    return jsonify({"success": True, "sent": sent, "errors": errors})


# --- POWERUP SHOP API ---
def _check_powerup_prerequisites(p_type, config, has_admin_loc):
    if p_type == "nextbike_flat_tire":
        if not config.get("nextbike_cities"):
            return False, "Kein Nextbike-Standort konfiguriert."
    elif p_type == "bonus_sabotage":
        if int(config.get("num_bonus_stops", 0) or 0) <= 0:
            return False, "Bonushaltestellen sind deaktiviert (Anzahl = 0)."
    elif p_type == "catch_admin":
        if not config.get("share_admin_location"):
            return False, "Admin-Standort teilen ist deaktiviert."
        if not has_admin_loc:
            return False, "Aktuell liegt kein Admin-GPS-Standort vor."
    return True, None


def _get_limit_and_cooldown_info(conn, state, shop_cfg, p_type, p_cfg, team_id, phase_start_iso, now_utc):
    c = conn.cursor()
    effective_limit_scope = p_cfg.get("limit_scope") or shop_cfg.get("limit_scope", "per_phase")
    if p_type == "catch_admin":
        effective_limit_scope = "per_game"

    limit_val = int(p_cfg.get("limit", 0) or 0)
    if effective_limit_scope == "per_game" or not phase_start_iso:
        c.execute("""
            SELECT COUNT(*) FROM powerup_purchases
            WHERE buyer_team_id = ? AND powerup_type = ? AND status != 'undone'
        """, (team_id, p_type))
    else:
        c.execute("""
            SELECT COUNT(*) FROM powerup_purchases
            WHERE buyer_team_id = ? AND powerup_type = ? AND status != 'undone' AND created_at >= ?
        """, (team_id, p_type, phase_start_iso))
    used_count = int(c.fetchone()[0])

    cooldown_min = int(p_cfg.get("cooldown_min", 0) or 0)
    cooldown_scope = str(p_cfg.get("cooldown_scope", "self") or "self")
    cooldown_rem_sec = 0
    target_cooldowns = {}
    stop_cooldowns = {}

    if cooldown_min > 0:
        cutoff_dt = now_utc - timedelta(minutes=cooldown_min)
        cutoff_iso = cutoff_dt.isoformat()
        if cooldown_scope == "self":
            c.execute("""
                SELECT created_at FROM powerup_purchases
                WHERE buyer_team_id = ? AND powerup_type = ? AND status != 'undone' AND created_at > ?
                ORDER BY created_at DESC LIMIT 1
            """, (team_id, p_type, cutoff_iso))
            r = c.fetchone()
            if r:
                c_dt = parse_iso_utc(r[0])
                if c_dt:
                    cooldown_rem_sec = max(0, int(math.ceil((c_dt + timedelta(minutes=cooldown_min) - now_utc).total_seconds())))
        elif cooldown_scope == "global":
            c.execute("""
                SELECT created_at FROM powerup_purchases
                WHERE powerup_type = ? AND status != 'undone' AND created_at > ?
                ORDER BY created_at DESC LIMIT 1
            """, (p_type, cutoff_iso))
            r = c.fetchone()
            if r:
                c_dt = parse_iso_utc(r[0])
                if c_dt:
                    cooldown_rem_sec = max(0, int(math.ceil((c_dt + timedelta(minutes=cooldown_min) - now_utc).total_seconds())))
        elif cooldown_scope == "target":
            c.execute("""
                SELECT target_team_id, MAX(created_at) FROM powerup_purchases
                WHERE powerup_type = ? AND status != 'undone' AND created_at > ? AND target_team_id IS NOT NULL
                GROUP BY target_team_id
            """, (p_type, cutoff_iso))
            for r in c.fetchall():
                c_dt = parse_iso_utc(r[1])
                if c_dt:
                    rem = max(0, int(math.ceil((c_dt + timedelta(minutes=cooldown_min) - now_utc).total_seconds())))
                    if rem > 0:
                        target_cooldowns[r[0]] = rem
        elif cooldown_scope == "stop":
            c.execute("""
                SELECT target_stop, MAX(created_at) FROM powerup_purchases
                WHERE powerup_type = ? AND status != 'undone' AND created_at > ? AND target_stop IS NOT NULL
                GROUP BY target_stop
            """, (p_type, cutoff_iso))
            for r in c.fetchall():
                c_dt = parse_iso_utc(r[1])
                if c_dt:
                    rem = max(0, int(math.ceil((c_dt + timedelta(minutes=cooldown_min) - now_utc).total_seconds())))
                    if rem > 0:
                        stop_cooldowns[r[0]] = rem

    return {
        "used_count": used_count,
        "limit": limit_val,
        "limit_scope": effective_limit_scope,
        "cooldown_scope": cooldown_scope,
        "cooldown_remaining_sec": cooldown_rem_sec,
        "target_cooldowns": target_cooldowns,
        "stop_cooldowns": stop_cooldowns
    }


@app.route('/api/powerups/status')
def api_powerups_status():
    slug = request.args.get('slug')
    if not slug:
        return jsonify({'success': False, 'error': 'Slug fehlt'}), 400

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, end_iso, mid_iso, now_iso = update_game_time_state(conn, state)

        team_id = next((t_id for t_id, d in state["teams_data"].items() if d.get("slug") == slug), None)
        if not team_id:
            return jsonify({'success': False, 'error': 'Team nicht gefunden'}), 404

        now_utc = datetime.now(timezone.utc)
        _expire_outdated_powerups(conn, state, now_utc)
        conn.commit()

        config = state["config"]
        shop_cfg = get_merged_shop_config(config)
        team_data = state["teams_data"][team_id]
        role = team_data.get("role", "keine")
        token_info = calculate_team_tokens(conn, state, team_id, phase, start_iso, end_iso, mid_iso, now_dt=now_utc)

        c = conn.cursor()
        c.execute("SELECT lat, lon, updated_at FROM team_locations WHERE team_id = '__admin__'")
        adm_row = c.fetchone()
        has_admin_loc = bool(adm_row and adm_row["lat"] is not None and adm_row["lon"] is not None)

        phase_start_iso = _get_current_catcher_phase_start(conn, team_id)
        phase_end_dt = _get_phase_end_dt(state, start_iso, end_iso, mid_iso, now_utc)

        catalog_out = {}
        for p_key, p_cfg in shop_cfg["catalog"].items():
            prereq_ok, prereq_reason = _check_powerup_prerequisites(p_key, config, has_admin_loc)
            visible = bool(p_cfg.get("enabled", True))
            if p_key in ("nextbike_flat_tire", "catch_admin") and not prereq_ok:
                visible = False

            lc_info = _get_limit_and_cooldown_info(conn, state, shop_cfg, p_key, p_cfg, team_id, phase_start_iso, now_utc)
            lock_min = int(p_cfg.get("endgame_lock_min", shop_cfg.get("endgame_lock_min", 5)) or 0)
            endgame_locked = False
            if phase == "game" and phase_end_dt and lock_min > 0:
                if (phase_end_dt - now_utc).total_seconds() < lock_min * 60:
                    endgame_locked = True

            item_out = dict(p_cfg)
            item_out.update(lc_info)
            item_out["visible"] = visible
            item_out["prereq_ok"] = prereq_ok
            item_out["prereq_reason"] = prereq_reason
            item_out["endgame_locked"] = endgame_locked
            catalog_out[p_key] = item_out

        # Aktive eigene Powerups + Radar-Snapshot + Fänger-Mission + Admin-Fang-Status
        c.execute("""
            SELECT id, powerup_type, cost, target_team_id, target_stop, payload_json, created_at, active_from, expires_at, status, acknowledged_at
            FROM powerup_purchases
            WHERE buyer_team_id = ? AND status IN ('active', 'completed')
            ORDER BY created_at DESC
        """, (team_id,))
        own_purchases = c.fetchall()

        active_own = []
        recent_feedback = []
        radar_stops = []
        pending_admin_catch = any(
            r.get("type") == "admin_catch" and (r.get("hunter") == team_id or r.get("team") == team_id)
            for r in state.get("pending_requests", [])
        )

        for pr in own_purchases:
            pl = {}
            try:
                pl = json.loads(pr["payload_json"] or "{}")
            except Exception:
                pl = {}
            exp_dt = parse_iso_utc(pr["expires_at"]) if pr["expires_at"] else None
            rem_sec = int(max(0, (exp_dt - now_utc).total_seconds())) if exp_dt else None
            if pr["status"] == "active":
                own_pl = dict(pl)
                if pr["powerup_type"] == "nextbike_flat_tire" and own_pl.get("runner_response") != "bike_yes":
                    own_pl.pop("station", None)
                active_own.append({
                    "id": pr["id"],
                    "powerup_type": pr["powerup_type"],
                    "cost": pr["cost"],
                    "target_team_id": pr["target_team_id"],
                    "target_team_name": state["teams_data"].get(pr["target_team_id"], {}).get("display_name") if pr["target_team_id"] else None,
                    "target_stop": pr["target_stop"],
                    "created_at": pr["created_at"],
                    "active_from": pr["active_from"],
                    "expires_at": pr["expires_at"],
                    "remaining_sec": rem_sec,
                    "payload": own_pl,
                    "acknowledged": bool(pr["acknowledged_at"]),
                    "pending_admin_catch": pending_admin_catch if pr["powerup_type"] == "catch_admin" else False
                })
                if pr["powerup_type"] == "reveal_stops" and isinstance(pl.get("stops"), list):
                    radar_stops = pl["stops"]
            elif pr["powerup_type"] == "nextbike_flat_tire" and pl.get("runner_response"):
                recent_feedback.append({
                    "id": pr["id"],
                    "powerup_type": pr["powerup_type"],
                    "target_team_name": state["teams_data"].get(pr["target_team_id"], {}).get("display_name"),
                    "runner_response": pl.get("runner_response"),
                    "station": pl.get("station")
                })

        # Aktive Alarme gegen das eigene Team (falls Läufer)
        c.execute("""
            SELECT id, powerup_type, payload_json, created_at, active_from, expires_at, acknowledged_at
            FROM powerup_purchases
            WHERE target_team_id = ? AND status = 'active'
            ORDER BY created_at DESC
        """, (team_id,))
        active_alarms = []
        for pr in c.fetchall():
            pl = {}
            try:
                pl = json.loads(pr["payload_json"] or "{}")
            except Exception:
                pl = {}
            if pr["powerup_type"] == "force_exit" and not pr["acknowledged_at"]:
                active_alarms.append({
                    "id": pr["id"], "powerup_type": "force_exit", "created_at": pr["created_at"], "payload": pl
                })
            elif pr["powerup_type"] == "nextbike_flat_tire":
                resp_val = pl.get("runner_response")
                if not pr["acknowledged_at"] or resp_val == "bike_yes":
                    exp_dt = parse_iso_utc(pr["expires_at"]) if pr["expires_at"] else None
                    active_alarms.append({
                        "id": pr["id"],
                        "powerup_type": "nextbike_flat_tire",
                        "created_at": pr["created_at"],
                        "expires_at": pr["expires_at"],
                        "remaining_sec": int(max(0, (exp_dt - now_utc).total_seconds())) if exp_dt else 0,
                        "acknowledged": bool(pr["acknowledged_at"]),
                        "runner_response": resp_val,
                        "payload": pl
                    })
            elif pr["powerup_type"] == "bounty":
                dt_from = parse_iso_utc(pr["active_from"])
                active_alarms.append({
                    "id": pr["id"],
                    "powerup_type": "bounty",
                    "created_at": pr["created_at"],
                    "active_from": pr["active_from"],
                    "expires_at": pr["expires_at"],
                    "is_counting": bool(dt_from and now_utc >= dt_from),
                    "payload": pl
                })

        runner_teams = [
            {"id": tid, "name": td["display_name"]}
            for tid, td in state["teams_data"].items()
            if not td.get("deactivated", False) and td.get("role") == "läufer"
        ]

        return jsonify({
            "success": True,
            "shop_enabled": bool(shop_cfg.get("enabled", True)),
            "role": role,
            "phase": phase,
            "tokens": token_info,
            "catalog": catalog_out,
            "active_own_powerups": active_own,
            "recent_feedback": recent_feedback,
            "radar_stops": radar_stops,
            "active_alarms": active_alarms,
            "runner_teams": runner_teams
        })


@app.route('/api/powerups/buy', methods=['POST'])
def api_powerups_buy():
    data = request.get_json(silent=True) or {}
    slug = data.get('slug')
    p_type = data.get('powerup_type')
    target_team_id = data.get('target_team_id')
    target_stop = data.get('target_stop')
    custom_cost = data.get('cost')

    if not slug or not p_type:
        return jsonify({'success': False, 'error': 'Slug oder powerup_type fehlt.'}), 400

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, start_iso, end_iso, mid_iso, _ = update_game_time_state(conn, state)

        team_id = next((t_id for t_id, d in state["teams_data"].items() if d.get("slug") == slug), None)
        if not team_id:
            return jsonify({'success': False, 'error': 'Team nicht gefunden.'}), 404

        team_data = state["teams_data"][team_id]
        if team_data.get("deactivated", False):
            return jsonify({'success': False, 'error': 'Dein Team ist deaktiviert.'}), 403

        if phase != "game":
            return jsonify({'success': False, 'error': 'Powerups können nur während des aktiven Spiels gekauft werden.'}), 403

        if team_data.get("role") != "fänger":
            return jsonify({'success': False, 'error': 'Nur Fänger-Teams können im Powerup-Shop einkaufen!'}), 403

        config = state["config"]
        shop_cfg = get_merged_shop_config(config)
        if not shop_cfg.get("enabled", True):
            return jsonify({'success': False, 'error': 'Der Powerup-Shop ist deaktiviert.'}), 403

        if p_type not in shop_cfg["catalog"]:
            return jsonify({'success': False, 'error': 'Unbekanntes Powerup.'}), 400

        p_cfg = shop_cfg["catalog"][p_type]
        if not p_cfg.get("enabled", True):
            return jsonify({'success': False, 'error': 'Dieses Powerup ist deaktiviert.'}), 403

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        _expire_outdated_powerups(conn, state, now_utc)

        c = conn.cursor()
        c.execute("SELECT lat, lon, updated_at FROM team_locations WHERE team_id = '__admin__'")
        adm_row = c.fetchone()
        has_admin_loc = bool(adm_row and adm_row["lat"] is not None and adm_row["lon"] is not None)

        prereq_ok, prereq_reason = _check_powerup_prerequisites(p_type, config, has_admin_loc)
        if not prereq_ok:
            return jsonify({'success': False, 'error': prereq_reason}), 400

        # Endspiel-Sperre prüfen
        lock_min = int(p_cfg.get("endgame_lock_min", shop_cfg.get("endgame_lock_min", 5)) or 0)
        phase_end_dt = _get_phase_end_dt(state, start_iso, end_iso, mid_iso, now_utc)
        if phase_end_dt and lock_min > 0 and (phase_end_dt - now_utc).total_seconds() < lock_min * 60:
            return jsonify({'success': False, 'error': f'Kauf gesperrt: Weniger als {lock_min} Min. bis Halbzeit/Spielende.'}), 403

        # Kosten ermitteln (variabel bei catch_admin)
        if p_type == "catch_admin":
            try:
                cost = int(custom_cost if custom_cost is not None else p_cfg.get("cost", 20))
            except (ValueError, TypeError):
                return jsonify({'success': False, 'error': 'Ungültiger Token-Betrag.'}), 400
            min_c = int(p_cfg.get("min_cost", 5) or 1)
            max_c = int(p_cfg.get("max_cost", 60) or 60)
            if cost < min_c or cost > max_c:
                return jsonify({'success': False, 'error': f'Token-Einsatz muss zwischen {min_c} und {max_c} liegen.'}), 400
        else:
            cost = int(p_cfg.get("cost", 0) or 0)

        # Kontostand prüfen
        token_info = calculate_team_tokens(conn, state, team_id, phase, start_iso, end_iso, mid_iso, now_dt=now_utc)
        if token_info["balance"] < cost:
            return jsonify({'success': False, 'error': f'Nicht genug Tokens ({token_info["balance"]} vorhanden, {cost} benötigt).'}), 400

        # Limit prüfen
        phase_start_iso = _get_current_catcher_phase_start(conn, team_id)
        lc = _get_limit_and_cooldown_info(conn, state, shop_cfg, p_type, p_cfg, team_id, phase_start_iso, now_utc)
        if lc["limit"] > 0 and lc["used_count"] >= lc["limit"]:
            return jsonify({'success': False, 'error': f'Kauf-Limit ({lc["limit"]}x) erreicht.'}), 400

        # Ziel-Team Validierung für zielgerichtete Powerups
        if p_type in ("force_exit", "nextbike_flat_tire", "telemetry_scan", "stop_veto", "bounty"):
            if not target_team_id or target_team_id not in state["teams_data"]:
                return jsonify({'success': False, 'error': 'Bitte wähle ein gültiges Läufer-Team aus.'}), 400
            t_target = state["teams_data"][target_team_id]
            if t_target.get("deactivated", False) or t_target.get("role") != "läufer":
                return jsonify({'success': False, 'error': 'Zielteam muss ein aktives Läufer-Team sein.'}), 400

        # Cooldown prüfen
        if lc["cooldown_scope"] in ("self", "global") and lc["cooldown_remaining_sec"] > 0:
            return jsonify({'success': False, 'error': f'Cooldown aktiv (noch {lc["cooldown_remaining_sec"]}s).'}), 400
        if lc["cooldown_scope"] == "target" and target_team_id in lc["target_cooldowns"]:
            return jsonify({'success': False, 'error': f'Cooldown auf dieses Zielteam aktiv (noch {lc["target_cooldowns"][target_team_id]}s).'}), 400
        if lc["cooldown_scope"] == "stop" and target_stop in lc["stop_cooldowns"]:
            return jsonify({'success': False, 'error': f'Cooldown auf diese Haltestelle aktiv (noch {lc["stop_cooldowns"][target_stop]}s).'}), 400

        # Powerup-spezifische Logik & Payload
        purchase_id = str(uuid.uuid4())
        buyer_name = team_data["display_name"]
        duration_min = cost if p_type == "catch_admin" else int(p_cfg.get("duration_min", 0) or 0)
        active_from_iso = now_iso
        expires_at_iso = (now_utc + timedelta(minutes=duration_min)).isoformat() if duration_min > 0 else None
        status = "active"
        completed_at_iso = None
        payload_obj = {}
        action_log_admin_only = True
        response_message_override = None
        action_log_desc = f"🛒 {buyer_name} kauft Powerup '{p_cfg['name']}' ({cost} Tokens)."

        if p_type == "reveal_stops":
            bonus_set = set(state.get("bonus_stops", []))
            snap_stops = []
            for s_name in state.get("active_stops", []):
                if s_name in stops_data:
                    snap_stops.append({
                        "name": s_name,
                        "lat": stops_data[s_name]["lat"],
                        "lon": stops_data[s_name]["lon"],
                        "factor": stops_data[s_name].get("factor", 1),
                        "is_bonus": s_name in bonus_set
                    })
            payload_obj = {"snapshot_at": now_iso, "stops": snap_stops}

        elif p_type == "catcher_stop":
            if not target_stop or target_stop not in stops_data:
                return jsonify({'success': False, 'error': 'Bitte wähle eine gültige Haltestelle aus.'}), 400
            c.execute("""
                SELECT COUNT(*) FROM powerup_purchases
                WHERE buyer_team_id = ? AND powerup_type = 'catcher_stop' AND status = 'active'
            """, (team_id,))
            if c.fetchone()[0] >= int(p_cfg.get("max_concurrent", 1) or 1):
                return jsonify({'success': False, 'error': 'Es läuft bereits eine aktive Fänger-Mission.'}), 400

            c.execute("SELECT lat, lon, updated_at FROM team_locations WHERE team_id = ?", (team_id,))
            b_loc = c.fetchone()
            if not b_loc or b_loc["lat"] is None or b_loc["lon"] is None or not b_loc["updated_at"]:
                return jsonify({'success': False, 'error': 'Kein aktueller eigener GPS-Standort verfügbar.'}), 400
            b_dt = parse_iso_utc(b_loc["updated_at"])
            max_age = int(p_cfg.get("max_gps_age_sec", 90) or 90)
            if not b_dt or (now_utc - b_dt).total_seconds() > max_age:
                return jsonify({'success': False, 'error': f'Dein GPS-Signal ist älter als {max_age} Sekunden.'}), 400

            stop_info = stops_data[target_stop]
            dist_m = haversine_meters(float(b_loc["lat"]), float(b_loc["lon"]), float(stop_info["lat"]), float(stop_info["lon"]))
            min_dist_m = float(p_cfg.get("min_distance_km", 3) or 3) * 1000.0
            if dist_m < min_dist_m:
                return jsonify({'success': False, 'error': f'Haltestelle zu nah ({round(dist_m / 1000.0, 2)} km, mind. {p_cfg.get("min_distance_km", 3)} km nötig).'}), 400

            payload_obj = {"distance_km": round(dist_m / 1000.0, 2), "lat": stop_info["lat"], "lon": stop_info["lon"]}
            action_log_admin_only = False
            action_log_desc = f"🎯 {buyer_name} startet Fänger-Mission zu '{target_stop}'."

        elif p_type == "force_exit":
            target_name = state["teams_data"][target_team_id]["display_name"]
            payload_obj = {"show_30min_rule_hint": bool(p_cfg.get("show_30min_rule_hint", True))}
            action_log_admin_only = False
            action_log_desc = f"🚨 {buyer_name} aktiviert Zwangsausstieg gegen {target_name}!"
            queue_push(
                state, [target_team_id], "powerup_alarms",
                "🚨 ZWANGSAUSSTIEG!",
                "Sofort an der nächsten Haltestelle aussteigen! (Ausnahme: 30-Min.-Takt -> ggf. bis Knotenpunkt). Bitte in der App bestätigen!",
                force=True
            )

        elif p_type == "nextbike_flat_tire":
            c.execute("SELECT lat, lon FROM team_locations WHERE team_id = ?", (target_team_id,))
            t_loc = c.fetchone()
            if not t_loc or t_loc["lat"] is None or t_loc["lon"] is None:
                return jsonify({'success': False, 'error': 'Zielteam hat keinen aktuellen GPS-Standort.'}), 400

            uids = [nb.get("uid") for nb in (config.get("nextbike_cities") or []) if isinstance(nb, dict) and nb.get("uid") is not None]
            places = fetch_nextbike_live_for_cities(uids)
            stations = [p for p in places if p.get("is_station")]

            min_r = float(p_cfg.get("min_radius_m", 250) or 250)
            max_r = float(p_cfg.get("max_radius_m", 1500) or 1500)
            fb_r = float(p_cfg.get("fallback_radius_m", 3000) or 3000)

            t_lat, t_lon = float(t_loc["lat"]), float(t_loc["lon"])
            with_dist = []
            for st in stations:
                d_m = haversine_meters(t_lat, t_lon, st["lat"], st["lon"])
                with_dist.append((d_m, st))

            candidates = [(d, s) for d, s in with_dist if min_r <= d <= max_r]
            if not candidates:
                candidates = [(d, s) for d, s in with_dist if min_r <= d <= fb_r]
            if not candidates:
                candidates = [(d, s) for d, s in with_dist if d <= fb_r]
            if not candidates:
                return jsonify({'success': False, 'error': 'Keine Nextbike-Station im Umkreis von 3000m um das Zielteam gefunden.'}), 400

            chosen_dist, chosen_st = random.choice(candidates)
            target_name = state["teams_data"][target_team_id]["display_name"]
            payload_obj = {
                "station": {
                    "uid": chosen_st["uid"],
                    "name": chosen_st["name"],
                    "lat": chosen_st["lat"],
                    "lon": chosen_st["lon"],
                    "distance_m": round(chosen_dist)
                },
                "ban_after_return_min": int(p_cfg.get("ban_after_return_min", 5) or 5),
                "runner_response": None
            }
            action_log_admin_only = True
            action_log_desc = f"🚲 {buyer_name} aktiviert Plattfuß gegen {target_name} (Station: {chosen_st['name']})."
            response_message_override = f"🚲 Plattfuß gegen {target_name} aktiviert! Warte auf Antwort des Zielteams."
            queue_push(
                state, [target_team_id], "powerup_alarms",
                "🚲 PLATTFUSS-ALARM!",
                f"Fahrt ihr Nextbike? Dann müsst ihr es sofort an '{chosen_st['name']}' abstellen! Bitte in der App antworten.",
                force=True
            )

        elif p_type == "telemetry_scan":
            target_name = state["teams_data"][target_team_id]["display_name"]
            action_log_desc = f"📡 {buyer_name} aktiviert Telemetrie-Scan auf {target_name}."

        elif p_type == "catcher_alliance":
            action_log_desc = f"🤝 {buyer_name} aktiviert Fänger-Allianz (Team-Radar)."

        elif p_type == "bonus_sabotage":
            old_bonus = set(state.get("bonus_stops", []))
            num_bonus = max(1, int(config.get("num_bonus_stops", 1) or 1))
            candidates = [s for s in state.get("active_stops", []) if s not in old_bonus]
            if len(candidates) < num_bonus:
                candidates = list(state.get("active_stops", []))
            new_bonus = random.sample(candidates, min(num_bonus, len(candidates))) if candidates else []
            state["bonus_stops"] = new_bonus
            status = "completed"
            completed_at_iso = now_iso
            payload_obj = {"new_bonus_stops": new_bonus}
            action_log_admin_only = False
            action_log_desc = f"💥 Bonus-Sabotage durch {buyer_name}! Bonus-Haltestellen wurden neu ausgewürfelt."
            runners = [tid for tid, td in state["teams_data"].items() if not td.get("deactivated", False) and td.get("role") == "läufer"]
            if runners:
                queue_push(
                    state, runners, "bonus_stops",
                    "💥 Bonus-Sabotage!",
                    f"Die Bonus-Haltestellen wurden neu ausgewürfelt: {', '.join(new_bonus)}"
                )

        elif p_type == "stop_veto":
            c.execute("SELECT lat, lon FROM team_locations WHERE team_id = ?", (target_team_id,))
            t_loc = c.fetchone()
            if not t_loc or t_loc["lat"] is None or t_loc["lon"] is None:
                return jsonify({'success': False, 'error': 'Zielteam hat keinen aktuellen GPS-Standort.'}), 400
            active_candidates = [s for s in state.get("active_stops", []) if s in stops_data]
            if not active_candidates:
                return jsonify({'success': False, 'error': 'Keine aktiven Haltestellen vorhanden.'}), 400
            t_lat, t_lon = float(t_loc["lat"]), float(t_loc["lon"])
            closest_stop = min(
                active_candidates,
                key=lambda s: haversine_meters(t_lat, t_lon, float(stops_data[s]["lat"]), float(stops_data[s]["lon"]))
            )
            execute_stop_catch(state, closest_stop, None, submitted_ts=now_iso, actual_ts=now_iso)
            status = "completed"
            completed_at_iso = now_iso
            payload_obj = {"vetoed_stop": closest_stop}
            action_log_admin_only = False
            action_log_desc = f"🚫 Haltestellen-Veto durch {buyer_name}! Eine Haltestelle wurde neutral ausgetauscht."

        elif p_type == "stop_construction":
            if not target_stop or target_stop not in state.get("active_stops", []):
                return jsonify({'success': False, 'error': 'Die gewählte Haltestelle ist nicht aktiv.'}), 400
            # Prüfen, ob Fänger ein aktives Haltestellen-Radar hat, in dem die Haltestelle vorkommt
            c.execute("""
                SELECT payload_json FROM powerup_purchases
                WHERE buyer_team_id = ? AND powerup_type = 'reveal_stops' AND status = 'active'
                  AND (expires_at IS NULL OR expires_at > ?)
            """, (team_id, now_iso))
            radar_rows = c.fetchall()
            radar_known = set()
            for rr in radar_rows:
                try:
                    for rs in json.loads(rr[0] or "{}").get("stops", []):
                        radar_known.add(rs.get("name"))
                except Exception:
                    pass
            if target_stop not in radar_known:
                return jsonify({'success': False, 'error': 'Haltestelle muss durch euer aktives Haltestellen-Radar bekannt sein.'}), 400

            c.execute("""
                SELECT COUNT(*) FROM powerup_purchases
                WHERE powerup_type = 'stop_construction' AND target_stop = ? AND status = 'active'
                  AND (expires_at IS NULL OR expires_at > ?)
            """, (target_stop, now_iso))
            if c.fetchone()[0] > 0:
                return jsonify({'success': False, 'error': 'Diese Haltestelle ist bereits durch eine Baustelle blockiert.'}), 400

            action_log_admin_only = False
            action_log_desc = f"🚧 Baustelle durch {buyer_name}: Haltestelle '{target_stop}' für {duration_min} Min. gesperrt!"
            runners = [tid for tid, td in state["teams_data"].items() if not td.get("deactivated", False) and td.get("role") == "läufer"]
            if runners:
                queue_push(
                    state, runners, "powerup_alarms",
                    "🚧 Haltestelle blockiert!",
                    f"Haltestelle '{target_stop}' ist für {duration_min} Minuten wegen Baustelle gesperrt!"
                )

        elif p_type == "bounty":
            c.execute("""
                SELECT COUNT(*) FROM powerup_purchases
                WHERE buyer_team_id = ? AND powerup_type = 'bounty' AND status = 'active'
                  AND (expires_at IS NULL OR expires_at > ?)
            """, (team_id, now_iso))
            if c.fetchone()[0] >= int(p_cfg.get("max_concurrent", 1) or 1):
                return jsonify({'success': False, 'error': 'Es läuft bereits ein aktives Kopfgeld.'}), 400

            delay_min = int(p_cfg.get("delay_start_min", 5) or 5)
            extra_pts = int(p_cfg.get("extra_points", 3) or 3)
            active_from_dt = now_utc + timedelta(minutes=delay_min)
            expires_at_dt = active_from_dt + timedelta(minutes=duration_min)
            active_from_iso = active_from_dt.isoformat()
            expires_at_iso = expires_at_dt.isoformat()
            target_name = state["teams_data"][target_team_id]["display_name"]
            payload_obj = {"extra_points": extra_pts, "delay_start_min": delay_min}
            action_log_admin_only = False
            action_log_desc = f"🎯 {buyer_name} setzt Kopfgeld (+{extra_pts} Pkt.) auf {target_name} aus!"

            tz_str = config.get("timezone", "Europe/Berlin")
            local_start_str = active_from_dt.astimezone(ZoneInfo(tz_str)).strftime("%H:%M Uhr")
            queue_push(
                state, [target_team_id], "powerup_alarms",
                "🎯 Kopfgeld auf euch aktiviert!",
                f"Zählt ab {local_start_str} für {duration_min} Minuten (+{extra_pts} Extrapunkte für Fänger)!"
            )

        elif p_type == "catch_admin":
            extra_pts = int(p_cfg.get("extra_points", 3) or 3)
            payload_obj = {"extra_points": extra_pts, "duration_min": duration_min}
            action_log_admin_only = False
            action_log_desc = f"👑 {buyer_name} aktiviert 'Catch the Admin' ({cost} Tokens = {duration_min} Min.)!"

        c.execute("""
            INSERT INTO powerup_purchases (
                id, buyer_team_id, powerup_type, cost, target_team_id, target_stop,
                payload_json, created_at, active_from, expires_at, status, completed_at, acknowledged_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
        """, (
            purchase_id, team_id, p_type, cost, target_team_id, target_stop,
            json.dumps(payload_obj, ensure_ascii=False),
            now_iso, active_from_iso, expires_at_iso, status, completed_at_iso
        ))

        state["action_log"].insert(0, {
            "id": purchase_id,
            "type": "powerup",
            "team": team_id,
            "team_name": buyer_name,
            "stop": target_stop,
            "prey": target_team_id,
            "timestamp": now_iso,
            "actual_timestamp": now_iso,
            "desc": action_log_desc,
            "is_late": False,
            "admin_only": action_log_admin_only
        })

        save_state(conn, state)

    response_payload = dict(payload_obj)
    if p_type == "nextbike_flat_tire":
        response_payload.pop("station", None)
    return jsonify({
        "success": True,
        "purchase_id": purchase_id,
        "powerup_type": p_type,
        "cost": cost,
        "expires_at": expires_at_iso,
        "payload": response_payload,
        "message": response_message_override or action_log_desc
    })


@app.route('/api/powerups/acknowledge', methods=['POST'])
def api_powerups_acknowledge():
    data = request.get_json(silent=True) or {}
    slug = data.get('slug')
    purchase_id = data.get('purchase_id')
    response_val = data.get('response')  # z.B. 'acknowledged', 'bike_yes', 'bike_no'

    if not slug or not purchase_id:
        return jsonify({'success': False, 'error': 'Slug oder purchase_id fehlt.'}), 400

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        team_id = next((t_id for t_id, d in state["teams_data"].items() if d.get("slug") == slug), None)
        if not team_id:
            return jsonify({'success': False, 'error': 'Team nicht gefunden.'}), 404

        c = conn.cursor()
        c.execute("SELECT * FROM powerup_purchases WHERE id = ? AND target_team_id = ?", (purchase_id, team_id))
        pr = c.fetchone()
        if not pr:
            return jsonify({'success': False, 'error': 'Alarm nicht gefunden.'}), 404

        now_iso = datetime.now(timezone.utc).isoformat()
        p_type = pr["powerup_type"]
        pl = {}
        try:
            pl = json.loads(pr["payload_json"] or "{}")
        except Exception:
            pl = {}

        t_name = state["teams_data"][team_id]["display_name"]
        buyer_id = pr["buyer_team_id"]

        if p_type == "force_exit":
            c.execute("""
                UPDATE powerup_purchases
                SET acknowledged_at = ?, status = 'completed', completed_at = ?
                WHERE id = ?
            """, (now_iso, now_iso, purchase_id))
            state["action_log"].insert(0, {
                "id": str(uuid.uuid4()),
                "type": "system",
                "team": team_id,
                "team_name": t_name,
                "timestamp": now_iso,
                "desc": f"✅ {t_name} hat den Zwangsausstieg bestätigt.",
                "admin_only": False
            })
            save_state(conn, state)

        elif p_type == "nextbike_flat_tire":
            if response_val not in ("bike_yes", "bike_no"):
                return jsonify({'success': False, 'error': 'Ungültige Antwort (bike_yes oder bike_no erwartet).'}), 400
            pl["runner_response"] = response_val
            st_name = (pl.get("station") or {}).get("name", "Nextbike-Station")
            if response_val == "bike_yes":
                c.execute("""
                    UPDATE powerup_purchases
                    SET acknowledged_at = ?, payload_json = ?
                    WHERE id = ?
                """, (now_iso, json.dumps(pl, ensure_ascii=False), purchase_id))
                feedback = f"🎯 Treffer! Ziel muss zu Station '{st_name}'."
                if buyer_id:
                    queue_push(state, [buyer_id], "powerup_alarms", "🚲 Plattfuß-Treffer!", feedback)
                state["action_log"].insert(0, {
                    "id": str(uuid.uuid4()),
                    "type": "system",
                    "team": team_id,
                    "team_name": t_name,
                    "timestamp": now_iso,
                    "desc": f"🚲 {t_name} bestätigt Fahrrad-Nutzung und fährt zur Station '{st_name}'.",
                    "admin_only": False
                })
                save_state(conn, state)
                return jsonify({"success": True, "response": "bike_yes", "feedback": feedback, "station": pl.get("station")})
            else:
                c.execute("""
                    UPDATE powerup_purchases
                    SET acknowledged_at = ?, status = 'completed', completed_at = ?, payload_json = ?
                    WHERE id = ?
                """, (now_iso, now_iso, json.dumps(pl, ensure_ascii=False), purchase_id))
                if buyer_id:
                    queue_push(state, [buyer_id], "powerup_alarms", "🚲 Plattfuß verpufft", f"{t_name} fährt kein Nextbike.")
                state["action_log"].insert(0, {
                    "id": str(uuid.uuid4()),
                    "type": "system",
                    "team": team_id,
                    "team_name": t_name,
                    "timestamp": now_iso,
                    "desc": f"🚶 Plattfuß-Prüfung: {t_name} gibt an, kein Nextbike zu nutzen (prüfbar über Buchungshistorie).",
                    "admin_only": True
                })
                save_state(conn, state)
                return jsonify({"success": True, "response": "bike_no"})
        else:
            c.execute("UPDATE powerup_purchases SET acknowledged_at = ? WHERE id = ?", (now_iso, purchase_id))
            conn.commit()

    return jsonify({"success": True})


@app.route('/api/powerups/report_admin_catch', methods=['POST'])
def api_powerups_report_admin_catch():
    data = request.get_json(silent=True) or {}
    slug = data.get('slug')
    if not slug:
        return jsonify({'success': False, 'error': 'Slug fehlt.'}), 400

    with sqlite3.connect(DB_FILE, timeout=10, isolation_level='IMMEDIATE') as conn:
        conn.row_factory = sqlite3.Row
        state = get_state(conn)
        phase, _, _, _, _ = update_game_time_state(conn, state)

        if phase not in ("game", "post_game"):
            return jsonify({'success': False, 'error': 'Admin-Fang nur während des Spiels möglich.'}), 403

        team_id = next((t_id for t_id, d in state["teams_data"].items() if d.get("slug") == slug), None)
        if not team_id:
            return jsonify({'success': False, 'error': 'Team nicht gefunden.'}), 404

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        _expire_outdated_powerups(conn, state, now_utc)

        c = conn.cursor()
        c.execute("""
            SELECT id FROM powerup_purchases
            WHERE buyer_team_id = ? AND powerup_type = 'catch_admin' AND status = 'active'
              AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY created_at DESC LIMIT 1
        """, (team_id, now_iso))
        pr = c.fetchone()
        if not pr:
            return jsonify({'success': False, 'error': 'Kein aktives Catch-the-Admin-Powerup vorhanden.'}), 403

        already_pending = any(
            r.get("type") == "admin_catch" and (r.get("hunter") == team_id or r.get("team") == team_id)
            for r in state.get("pending_requests", [])
        )
        if already_pending:
            return jsonify({'success': True, 'message': 'Admin-Fang-Anfrage liegt bereits zur Bestätigung vor.'})

        t_name = state["teams_data"][team_id]["display_name"]
        state["pending_requests"].append({
            "id": str(uuid.uuid4()),
            "type": "admin_catch",
            "team": team_id,
            "team_name": t_name,
            "hunter": team_id,
            "hunter_name": t_name,
            "reporter": team_id,
            "reporter_name": t_name,
            "powerup_purchase_id": pr["id"],
            "timestamp": now_iso,
            "is_late": (phase == "post_game"),
            "notified_admin": True
        })
        queue_push(
            state, ["__admin__"], "catch_events",
            "👑 Admin-Fang gemeldet!",
            f"{t_name} meldet: Admin gefangen! Bitte in der Admin-Konsole bestätigen."
        )
        save_state(conn, state)

    send_telegram_msg(f"👑 ADMIN-FANG GEMELDET: Team '{t_name}' möchte den Admin-Fang bestätigen lassen!")
    return jsonify({'success': True, 'message': 'Admin-Fang gemeldet! Warte auf Bestätigung durch den Admin.'})


# --- TRACCAR WEBHOOK ROUTE ---
@app.route('/api/traccar', methods=['GET', 'POST'])
def traccar_webhook():
    payload = request.get_json(silent=True) or {}
    
    # NEU: Traccar API in log.json schreiben (falls aktiviert)
    log_data = {
        "method": request.method,
        "args": request.args.to_dict(),
        "form": request.form.to_dict(),
        "json": payload
    }
    write_debug_log("traccar_api", log_data)

    identifier = (
        request.args.get('id')
        or request.args.get('deviceid')
        or request.args.get('deviceId')
        or request.args.get('uniqueId')
        or request.form.get('id')
        or request.form.get('deviceId')
        or request.form.get('uniqueId')
        or payload.get('uniqueId')
        or payload.get('deviceId')
        or payload.get('id')
    )

    lat = (
        request.args.get('lat')
        or request.args.get('latitude')
        or request.form.get('lat')
        or request.form.get('latitude')
    )

    lon = (
        request.args.get('lon')
        or request.args.get('longitude')
        or request.form.get('lon')
        or request.form.get('longitude')
    )

    raw_ts = (
        request.args.get('timestamp')
        or request.args.get('fixTime')
        or request.form.get('timestamp')
        or request.form.get('fixTime')
        or payload.get('fixTime')
        or payload.get('deviceTime')
        or payload.get('serverTime')
        or payload.get('timestamp')
    )

    if lat is None:
        lat = payload.get('latitude')
        if lat is None:
            lat = payload.get('lat')

    if lon is None:
        lon = payload.get('longitude')
        if lon is None:
            lon = payload.get('lon')

    device = payload.get('device')
    position = payload.get('position')

    if isinstance(device, dict) and not identifier:
        identifier = (
            device.get('uniqueId')
            or device.get('id')
            or device.get('deviceId')
        )

    if isinstance(position, dict):
        if lat is None:
            lat = position.get('latitude')
        if lon is None:
            lon = position.get('longitude')
        if not raw_ts:
            raw_ts = (
                position.get('fixTime')
                or position.get('deviceTime')
                or position.get('serverTime')
            )

    if identifier is None or lat is None or lon is None:
        app.logger.warning(
            "Traccar-Webhook: Pflichtfelder fehlen. JSON-Felder: %s",
            list(payload.keys()) if isinstance(payload, dict) else []
        )
        return jsonify({
            'success': False,
            'error': 'Fehlende Parameter',
            'received': {
                'identifier': identifier is not None,
                'latitude': lat is not None,
                'longitude': lon is not None
            }
        }), 400

    try:
        lat = float(lat)
        lon = float(lon)

        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("Koordinaten außerhalb des gültigen Bereichs")

    except (ValueError, TypeError):
        return jsonify({
            'success': False,
            'error': 'Ungültige Koordinaten'
        }), 400

    if lat == 0.0 and lon == 0.0:
        return jsonify({
            'success': True,
            'ignored': 'GPS 0.0/0.0 ignoriert'
        }), 200

    packet_time = time.time()

    if raw_ts is not None and str(raw_ts).strip():
        try:
            ts_string = str(raw_ts).strip()

            if ts_string.replace('.', '', 1).isdigit():
                ts_value = float(ts_string)
                packet_time = (
                    ts_value / 1000.0
                    if ts_value > 10000000000
                    else ts_value
                )
            else:
                dt = datetime.fromisoformat(
                    ts_string.replace('Z', '+00:00')
                )

                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)

                packet_time = dt.timestamp()

        except (ValueError, TypeError, OverflowError):
            app.logger.warning(
                "Traccar-Webhook: Zeitstempel nicht lesbar: %r",
                raw_ts
            )

    # Zukunftspakete / vorgehende Smartphone-Uhrzeit deckeln
    packet_time = min(packet_time, time.time() + 5)

    # Zusätzliche Telemetrie-Daten auslesen (position bzw. position.attributes)
    pos_dict = position if isinstance(position, dict) else {}
    pos_attrs = pos_dict.get('attributes') if isinstance(pos_dict.get('attributes'), dict) else {}
    payload_attrs = payload.get('attributes') if isinstance(payload.get('attributes'), dict) else {}

    # batteryLevel (REAL)
    raw_battery = (
        pos_attrs.get('batteryLevel')
        if pos_attrs.get('batteryLevel') is not None
        else pos_attrs.get('battery')
        if pos_attrs.get('battery') is not None
        else payload_attrs.get('batteryLevel')
        if payload_attrs.get('batteryLevel') is not None
        else payload.get('batteryLevel')
        if payload.get('batteryLevel') is not None
        else request.args.get('batteryLevel')
        or request.args.get('batt')
        or request.args.get('battery')
        or request.form.get('batteryLevel')
        or request.form.get('batt')
    )
    battery_level = None
    if raw_battery is not None:
        try:
            battery_level = float(raw_battery)
        except (ValueError, TypeError):
            battery_level = None

    # charge (INTEGER/BOOLEAN)
    raw_charge = (
        pos_attrs.get('charge')
        if pos_attrs.get('charge') is not None
        else pos_attrs.get('charging')
        if pos_attrs.get('charging') is not None
        else payload_attrs.get('charge')
        if payload_attrs.get('charge') is not None
        else payload.get('charge')
        if payload.get('charge') is not None
        else request.args.get('charge')
        or request.form.get('charge')
    )
    charge = None
    if raw_charge is not None:
        if isinstance(raw_charge, bool):
            charge = 1 if raw_charge else 0
        elif isinstance(raw_charge, (int, float)):
            charge = 1 if int(raw_charge) != 0 else 0
        elif isinstance(raw_charge, str):
            charge = 1 if raw_charge.strip().lower() in ('true', '1', 'yes') else 0

    # motion (INTEGER/BOOLEAN)
    raw_motion = (
        pos_attrs.get('motion')
        if pos_attrs.get('motion') is not None
        else payload_attrs.get('motion')
        if payload_attrs.get('motion') is not None
        else payload.get('motion')
        if payload.get('motion') is not None
        else request.args.get('motion')
        or request.form.get('motion')
    )
    motion = None
    if raw_motion is not None:
        if isinstance(raw_motion, bool):
            motion = 1 if raw_motion else 0
        elif isinstance(raw_motion, (int, float)):
            motion = 1 if int(raw_motion) != 0 else 0
        elif isinstance(raw_motion, str):
            motion = 1 if raw_motion.strip().lower() in ('true', '1', 'yes') else 0

    # altitude (REAL)
    raw_altitude = (
        pos_dict.get('altitude')
        if pos_dict.get('altitude') is not None
        else payload.get('altitude')
        if payload.get('altitude') is not None
        else request.args.get('altitude')
        or request.args.get('alt')
        or request.form.get('altitude')
        or request.form.get('alt')
    )
    altitude = None
    if raw_altitude is not None:
        try:
            altitude = float(raw_altitude)
        except (ValueError, TypeError):
            altitude = None

    # speed (REAL)
    raw_speed = (
        pos_dict.get('speed')
        if pos_dict.get('speed') is not None
        else payload.get('speed')
        if payload.get('speed') is not None
        else request.args.get('speed')
        or request.form.get('speed')
    )
    speed = None
    if raw_speed is not None:
        try:
            speed = float(raw_speed)  * 0.51444
        except (ValueError, TypeError):
            speed = None

    # course (REAL)
    raw_course = (
        pos_dict.get('course')
        if pos_dict.get('course') is not None
        else payload.get('course')
        if payload.get('course') is not None
        else request.args.get('course')
        or request.args.get('bearing')
        or request.form.get('course')
        or request.form.get('bearing')
    )
    course = None
    if raw_course is not None:
        try:
            course = float(raw_course)
        except (ValueError, TypeError):
            course = None

    # accuracy (REAL)
    raw_accuracy = (
        pos_dict.get('accuracy')
        if pos_dict.get('accuracy') is not None
        else payload.get('accuracy')
        if payload.get('accuracy') is not None
        else request.args.get('accuracy')
        or request.form.get('accuracy')
    )
    accuracy = None
    if raw_accuracy is not None:
        try:
            accuracy = float(raw_accuracy)
        except (ValueError, TypeError):
            accuracy = None

    clean_id = str(identifier).strip()

    if not clean_id:
        return jsonify({
            'success': False,
            'error': 'Leere Gerätekennung'
        }), 400

    time_str = datetime.now().strftime("%H:%M:%S")

    if clean_id.startswith("debug-koblenz-"):
        debug_test_events[clean_id] = {
            "lat": lat,
            "lon": lon,
            "timestamp": packet_time
        }

        return jsonify({
            'success': True,
            'debug_test': True
        }), 200

    try:
        with sqlite3.connect(
            DB_FILE,
            timeout=10,
            isolation_level='IMMEDIATE'
        ) as conn:
            c = conn.cursor()

            # NEU: Alte GPS-Pakete ignorieren, die zeitlich vor dem letzten Spiel-Reset liegen
            c.execute("SELECT value FROM settings WHERE key = 'last_reset_ts'")
            reset_row = c.fetchone()
            if reset_row and reset_row[0]:
                try:
                    if packet_time < float(reset_row[0]):
                        return jsonify({
                            'success': True,
                            'ignored': 'Paket stammt aus der Zeit vor dem letzten Spiel-Reset'
                        }), 200
                except (ValueError, TypeError):
                    pass

            c.execute("""
                SELECT id, display_name
                FROM teams
                WHERE slug = ?
                LIMIT 1
            """, (clean_id,))

            team_row = c.fetchone()

            if not team_row:
                c.execute("SELECT value FROM settings WHERE key = 'config'")
                cfg_row = c.fetchone()
                is_admin_slug_match = False
                if cfg_row and cfg_row[0]:
                    try:
                        cfg_data = json.loads(cfg_row[0])
                        if cfg_data.get("share_admin_location") and cfg_data.get("admin_traccar_slug") == clean_id:
                            is_admin_slug_match = True
                    except Exception:
                        pass

                if is_admin_slug_match:
                    team_row = ("__admin__", "Admin (Spielleitung)")
                else:
                    app.logger.warning(
                        "Traccar-Webhook: Unbekannte Kennung %r",
                        clean_id
                    )

                    return jsonify({
                        'success': True,
                        'ignored': f"Unbekannte Kennung '{clean_id}'"
                    }), 200

            resolved_team_id, resolved_name = team_row

            packet_time_iso = datetime.fromtimestamp(packet_time, tz=timezone.utc).isoformat()

            # Nur in location_history schreiben, wenn der letzte Eintrag mehr als 1 Sekunde her ist
            c.execute("""
                SELECT timestamp
                FROM location_history
                WHERE team_id = ?
                ORDER BY timestamp DESC
                LIMIT 1
            """, (resolved_team_id,))
            last_hist = c.fetchone()

            save_history = False
            if last_hist is None or last_hist[0] is None:
                save_history = True
            else:
                last_hist_dt = parse_iso_utc(last_hist[0])
                if last_hist_dt is None or (packet_time - last_hist_dt.timestamp()) > 1:
                    save_history = True

            if save_history:
                c.execute("""
                    INSERT INTO location_history
                        (team_id, lat, lon, timestamp, batteryLevel, charge, motion, altitude, speed, course, accuracy)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    resolved_team_id,
                    lat,
                    lon,
                    packet_time_iso,
                    battery_level,
                    charge,
                    motion,
                    altitude,
                    speed,
                    course,
                    accuracy
                ))

            c.execute("""
                SELECT updated_at
                FROM team_locations
                WHERE team_id = ?
            """, (resolved_team_id,))

            existing_loc = c.fetchone()



            update_live = False
            if existing_loc is None or existing_loc[0] is None:
                update_live = True
            else:
                existing_dt = parse_iso_utc(existing_loc[0])
                if existing_dt is None or datetime.fromtimestamp(packet_time, tz=timezone.utc) >= existing_dt:
                    update_live = True

            if update_live:
                c.execute("""
                    INSERT INTO team_locations
                        (team_id, lat, lon, updated_at, batteryLevel, charge, motion, altitude, speed, course, accuracy)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(team_id) DO UPDATE SET
                        lat = excluded.lat,
                        lon = excluded.lon,
                        updated_at = excluded.updated_at,
                        batteryLevel = excluded.batteryLevel,
                        charge = excluded.charge,
                        motion = excluded.motion,
                        altitude = excluded.altitude,
                        speed = excluded.speed,
                        course = excluded.course,
                        accuracy = excluded.accuracy
                    WHERE team_locations.updated_at IS NULL
                       OR excluded.updated_at >= team_locations.updated_at
                """, (
                    resolved_team_id,
                    lat,
                    lon,
                    packet_time_iso,
                    battery_level,
                    charge,
                    motion,
                    altitude,
                    speed,
                    course,
                    accuracy
                ))



            # Sobald ein Standort eintrifft, GPS-Ausfall-Stufe für dieses Team zurücksetzen
            gps_inactivity_notified_stage[resolved_team_id] = 0

            conn.commit()

    except sqlite3.Error:
        app.logger.exception(
            "Traccar-Webhook: Datenbankfehler für %r",
            clean_id
        )

        return jsonify({
            'success': False,
            'error': 'Datenbankfehler'
        }), 500

    recent_traccar_webhooks.appendleft({
        "time_str": time_str,
        "identifier": clean_id,
        "lat": lat,
        "lon": lon,
        "batteryLevel": battery_level,
        "charge": charge,
        "motion": motion,
        "altitude": altitude,
        "speed": speed,
        "course": course,
        "accuracy": accuracy,
        "matched": True,
        "status": f"OK ({resolved_name})"
    })

    #app.logger.info(f'{resolved_team_id} ({resolved_name}): {lat}, {lon} um {packet_time} ')

    return jsonify({
        'success': True,
        'team_id': resolved_team_id,
        'team_name': resolved_name,
        'history_saved': save_history,
        'live_updated': update_live,
        'timestamp': packet_time
    }), 200


# --- TRACCAR DEBUG DASHBOARD & E2E-TEST ROUTEN (MIT -{adminpin} UND _{adminpin} UNTERSTÜTZUNG) ---
@app.route('/api/traccar_debug/<admin_slug>/log_settings', methods=['GET', 'POST'])
def traccar_debug_log_settings(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403
    
    global LOG_SETTINGS
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        new_settings = data.get('settings')
        if isinstance(new_settings, dict):
            for k in LOG_SETTINGS:
                if k in new_settings:
                    LOG_SETTINGS[k] = bool(new_settings[k])
        elif 'category' in data and 'enabled' in data:
            cat = data['category']
            if cat in LOG_SETTINGS:
                LOG_SETTINGS[cat] = bool(data['enabled'])
        else:
            for k in LOG_SETTINGS:
                if k in data:
                    LOG_SETTINGS[k] = bool(data[k])
    
    return jsonify({
        'success': True,
        'settings': LOG_SETTINGS,
        'file_exists': os.path.exists(TRACCAR_LOG_FILE)
    })


# === SUBPATH_DEBUG_ROUTE ===
@app.route('/api/traccar_debug/<admin_slug>/url_config', methods=['GET', 'POST'])
def traccar_debug_url_config(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        cfg = save_url_routing_config(data)
    else:
        cfg = get_url_routing_config()

    return jsonify({
        'success': True,
        'config': cfg,
        'detected': {
            'host': request.headers.get('X-Forwarded-Host') or request.host,
            'proto': request.headers.get('X-Forwarded-Proto') or request.scheme,
            'forwarded_prefix': request.headers.get('X-Forwarded-Prefix', ''),
            'effective_base_path': get_effective_base_path(),
            'public_base_url': get_public_base_url(),
            'traccar_position_url': get_traccar_position_url()
        }
    })


@app.route('/api/traccar_debug/<admin_slug>/download_log')
def traccar_debug_download_log(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403

    flush_debug_logs()
    if os.path.exists(TRACCAR_LOG_FILE):
        return send_file(TRACCAR_LOG_FILE, as_attachment=True, download_name='log.json')
    
    # Falls noch keine Logdatei existiert, eine leere JSON-Liste zurückgeben
    return jsonify([]), 200


@app.route('/traccar_debug-<admin_slug>')
@app.route('/traccar_debug_<admin_slug>')
def traccar_debug_page(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403
    return render_template('traccar_debug.html', admin_url=ADMIN_SLUG)


@app.route('/api/traccar_debug/<admin_slug>/status')
def traccar_debug_status(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    api_online = False
    api_error = None
    devices = []

    try:
        with traccar_lock:
            if ensure_traccar_credentials():
                resp = traccar_session.get(TRACCAR_API_URL, timeout=4)
                if resp.status_code == 200:
                    api_online = True
                    devices = resp.json()
                else:
                    api_error = f"HTTP {resp.status_code} auf /api/devices"
            else:
                api_error = traccar_last_error or "Auth fehlgeschlagen / Offline"
    except Exception as e:
        api_error = str(e)

    osmand_open = is_port_in_use(5055)

    global traccar_process
    proc_running = (traccar_process is not None and traccar_process.poll() is None)
    proc_pid = traccar_process.pid if proc_running else None

    java_bin = get_java_executable()
    java_installed = bool(java_bin)

    jar_exists = os.path.isfile(TRACCAR_JAR_PATH)
    xml_exists = os.path.isfile(TRACCAR_XML_PATH)
    traccar_db_exists = os.path.isfile(os.path.join(TRACCAR_DATA_DIR, "database.mv.db"))

    game_db_size = os.path.getsize(DB_FILE) if os.path.exists(DB_FILE) else 0
    game_db_size_kb = round(game_db_size / 1024, 2)
    active_threads = threading.active_count()
    python_version = sys.version.split()[0]

    try:
        with sqlite3.connect(DB_FILE, timeout=10) as conn:
            conn.row_factory = sqlite3.Row
            state = get_state(conn)
            phase, _, _, _, _ = update_game_time_state(conn, state)
            num_teams = len(state.get("teams_data", {}))
    except Exception:
        phase = "Fehler beim Lesen"
        num_teams = 0

    # --- SYSTEM-METRIKEN (Robust & Erweitert) ---
    sys_info = {
        "node": "Unbekannt",
        "os": "Unbekannt",
        "cpu_percent": 0.0,
        "cpu_cores": 0,
        "ram_percent": 0.0,
        "ram_total_gb": 0.0,
        "disk_percent": 0.0,
        "disk_total_gb": 0.0,
        "battery_percent": None,
        "battery_plugged": None,
        "wifi_ssid": "Nicht verfügbar",
        "wifi_signal": "",
        "temperatures": [],
        "fans": [],
        "net_io": {"sys_sent_mb": 0.0, "sys_recv_mb": 0.0, "app_sent_mb": 0.0, "app_recv_mb": 0.0},
        "top_processes_ram": [],
        "top_processes_cpu": []
    }

    try:
        sys_info["node"] = platform.node() or "Unbekannt"
    except Exception:
        pass

    try:
        sys_info["os"] = f"{platform.system()} {platform.release()}"
    except Exception:
        pass

    try:
        sys_info["cpu_percent"] = psutil.cpu_percent(interval=None)
        sys_info["cpu_cores"] = psutil.cpu_count(logical=True)
    except Exception:
        pass

    try:
        ram = psutil.virtual_memory()
        sys_info["ram_percent"] = ram.percent
        sys_info["ram_total_gb"] = round(ram.total / (1024**3), 2)
    except Exception:
        pass

    try:
        disk = psutil.disk_usage('/')
        sys_info["disk_percent"] = disk.percent
        sys_info["disk_total_gb"] = round(disk.total / (1024**3), 2)
    except Exception:
        pass

    try:
        batt = psutil.sensors_battery()
        if batt:
            sys_info["battery_percent"] = round(batt.percent, 1)
            sys_info["battery_plugged"] = batt.power_plugged
    except Exception:
        pass

    # Temperaturen & Lüfter
    try:
        if hasattr(psutil, "sensors_temperatures"):
            temps = psutil.sensors_temperatures()
            for name, entries in temps.items():
                for entry in entries:
                    sys_info["temperatures"].append({
                        "label": entry.label or name,
                        "current": entry.current,
                        "high": entry.high
                    })
    except Exception:
        pass

    try:
        if hasattr(psutil, "sensors_fans"):
            fans = psutil.sensors_fans()
            for name, entries in fans.items():
                for entry in entries:
                    sys_info["fans"].append({
                        "label": entry.label or name,
                        "current": entry.current
                    })
    except Exception:
        pass

    # Netzwerk-Traffic (App-spezifisch vs. System-weit)
    try:
        net = psutil.net_io_counters()
        sys_info["net_io"] = {
            "sys_sent_mb": round(net.bytes_sent / (1024 ** 2), 1),
            "sys_recv_mb": round(net.bytes_recv / (1024 ** 2), 1),
            "app_sent_mb": round(flask_traffic_tx / (1024 ** 2), 3),
            "app_recv_mb": round(flask_traffic_rx / (1024 ** 2), 3)
        }
    except Exception:
        pass

    # Top 10 Prozesse nach RAM und CPU
    try:
        procs = []
        for p in psutil.process_iter(['pid', 'name', 'cpu_percent', 'memory_percent']):
            try:
                pinfo = p.info
                pinfo['cpu_percent'] = p.cpu_percent(interval=None) or 0.0
                pinfo['memory_percent'] = round(p.memory_percent() or 0.0, 1)
                procs.append(pinfo)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
        sys_info["top_processes_ram"] = sorted(procs, key=lambda x: x['memory_percent'], reverse=True)[:10]
        sys_info["top_processes_cpu"] = sorted(procs, key=lambda x: x['cpu_percent'], reverse=True)[:10]
    except Exception:
        pass

    try:
        if platform.system() == "Linux":
            env = os.environ.copy()
            env["LC_ALL"] = "C"
            env["LANG"] = "C"

            try:
                out = subprocess.check_output(
                    ["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi"],
                    text=True, stderr=subprocess.DEVNULL, env=env, timeout=2
                )
                for line in out.splitlines():
                    if line.lower().startswith(("yes:", "ja:")):
                        parts = line.rsplit(":", 2)
                        if len(parts) == 3 and parts[1]:
                            sys_info["wifi_ssid"] = parts[1].replace("\\:", ":")
                            sys_info["wifi_signal"] = f"{parts[2]}%"
                            break
            except Exception:
                pass

            if sys_info["wifi_ssid"] == "Nicht verfügbar":
                try:
                    ssid = subprocess.check_output(
                        ["iwgetid", "-r"], text=True, stderr=subprocess.DEVNULL, timeout=2
                    ).strip()
                    if ssid:
                        sys_info["wifi_ssid"] = ssid
                except Exception:
                    pass

                if os.path.exists("/proc/net/wireless"):
                    with open("/proc/net/wireless", "r") as f:
                        lines = f.readlines()
                        if len(lines) > 2:
                            parts = lines[2].split()
                            if len(parts) >= 3:
                                qual = float(parts[2].rstrip("."))
                                pct = min(100, max(0, int((qual / 70.0) * 100)))
                                sys_info["wifi_signal"] = f"{pct}%"
                                if sys_info["wifi_ssid"] == "Nicht verfügbar":
                                    iface = parts[0].rstrip(":")
                                    sys_info["wifi_ssid"] = f"WLAN ({iface})"

            if sys_info["wifi_ssid"] == "Nicht verfügbar":
                stats = psutil.net_if_stats()
                for iface, st in stats.items():
                    if st.isup and not iface.startswith(("lo", "docker", "veth", "br-", "virbr", "tun", "tap", "wg")):
                        sys_info["wifi_ssid"] = f"LAN ({iface})"
                        sys_info["wifi_signal"] = f"{st.speed} Mbit/s" if st.speed > 0 else "Verbunden"
                        break
    except Exception:
        pass

    return jsonify({
        "api_online": api_online,
        "api_error": api_error,
        "osmand_port_open": osmand_open,
        "traccar_user": TRACCAR_USER,
        "devices": devices,
        "recent_webhooks": list(recent_traccar_webhooks),
        "process_running": proc_running,
        "process_pid": proc_pid,
        "java_installed": java_installed,
        "jar_exists": jar_exists,
        "xml_exists": xml_exists,
        "db_exists": traccar_db_exists,
        "game_db_size_kb": game_db_size_kb,
        "active_threads": active_threads,
        "python_version": python_version,
        "game_phase": phase,
        "num_teams": num_teams,
        "sys_info": sys_info
    })


@app.route('/api/traccar_debug/<admin_slug>/sync', methods=['POST'])
def traccar_debug_sync(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403
    ok = sync_traccar_devices()
    return jsonify({'success': ok, 'error': traccar_last_error})


@app.route('/api/traccar_debug/<admin_slug>/hard_reset', methods=['POST'])
def traccar_debug_hard_reset(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Zugriff verweigert'}), 403

    ok = reset_traccar_process_and_db()
    if not ok:
        return jsonify({'success': False, 'error': traccar_last_error})

    for _ in range(15):
        time.sleep(2)
        if ensure_traccar_credentials():
            sync_traccar_devices()
            return jsonify({'success': True})

    return jsonify({'success': False, 'error': f"Java-Server neu gestartet, bootet noch ({traccar_last_error}). Bitte 5s warten."})


import subprocess
import sys
import os


@app.route(f'/adminconsole-<admin_slug>/api/restart_traccar', methods=['POST'])
def api_restart_traccar(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Verboten'}), 403

    try:
        stop_traccar_process()
        success = start_traccar_server()
        return jsonify({'success': success})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route(f'/adminconsole-<admin_slug>/api/restart_flask', methods=['POST'])
def api_restart_flask(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Verboten'}), 403

    # Wichtig: Funktioniert zuverlässig, wenn systemd oder ein Service-Manager die App neu startet
    def delayed_restart():
        time.sleep(1)
        stop_traccar_process()
        python = sys.executable
        os.execl(python, python, *sys.argv)

    threading.Thread(target=delayed_restart, daemon=True).start()
    return jsonify({'success': True, 'message': 'Flask startet neu...'})


@app.route(f'/api/traccar_debug/<admin_slug>/run_update', methods=['POST'])
def api_run_update(admin_slug):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({'success': False, 'error': 'Verboten'}), 403

    update_script_path = os.path.join(BASE_DIR, 'update.py')
    
    if not os.path.exists(update_script_path):
        return jsonify({'success': False, 'error': f"Die Datei {update_script_path} wurde nicht gefunden."})

    try:
        # Führt die update.py aus und fängt den Output (stdout + stderr) ab
        result = subprocess.run(
            [sys.executable, update_script_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=BASE_DIR,
            timeout=300 # Maximal 5 Minuten Ausführungszeit
        )
        return jsonify({'success': True, 'output': result.stdout, 'returncode': result.returncode})
    except subprocess.TimeoutExpired:
        return jsonify({'success': False, 'error': 'Das Skript hat zu lange gebraucht und wurde abgebrochen (Timeout).'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


# Hintergrund-Worker auf Modul-Ebene starten (für Gunicorn & Flask-Entwicklungsserver)
threading.Thread(target=traccar_background_worker, daemon=True).start()
threading.Thread(target=game_rules_background_worker, daemon=True).start()
threading.Thread(target=server_status_logger_worker, daemon=True).start()


if __name__ == '__main__':
    print(f"🔑 Admin-Konsole: http://127.0.0.1:5000/adminconsole-{ADMIN_SLUG}")
    print(f"🛰️ Traccar-Debug: http://127.0.0.1:5000/traccar_debug-{ADMIN_SLUG}")
    app.run(debug=True, use_reloader=False, host='0.0.0.0', port=5000)

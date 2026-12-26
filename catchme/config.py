"""Central configuration, filesystem paths, defaults, and powerup catalog."""
from __future__ import annotations

import copy
import os
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(BASE_DIR, ".env"))

DB_PATH = os.environ.get("CATCHME_DB_PATH") or os.path.join(BASE_DIR, "game.db")
STOPS_DATA_DIR = os.path.join(BASE_DIR, "stops_data")
GTFS_STOPS_FILE = os.path.join(STOPS_DATA_DIR, "stops.txt")
STATIC_DIR = os.path.join(BASE_DIR, "static")
LOGOS_DIR = os.path.join(STATIC_DIR, "logos")
TRACCAR_DIR = os.path.join(BASE_DIR, "traccar_runtime")
TRACCAR_XML_PATH = os.path.join(BASE_DIR, "traccar.xml")
LOG_JSON_PATH = os.path.join(BASE_DIR, "log.json")

TRACCAR_VERSION = "5.12"
TRACCAR_API_URL = os.environ.get("TRACCAR_API_URL", "http://127.0.0.1:8082")
TRACCAR_OSMAND_PORT = int(os.environ.get("TRACCAR_OSMAND_PORT", "5055"))
TRACCAR_API_USER = os.environ.get("TRACCAR_API_USER", "admin")
TRACCAR_API_PASSWORD = os.environ.get("TRACCAR_API_PASSWORD", "admin")

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
TELEGRAM_ENV_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_ENV_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

VAPID_ENV_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_ENV_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_ENV_SUBJECT = os.environ.get("VAPID_SUBJECT", "")

ALLOWED_LOGO_EXTENSIONS = {".png", ".svg", ".webp", ".jpg", ".jpeg"}
MAX_LOGO_FILE_BYTES = 2 * 1024 * 1024  # 2 MB

ADMIN_LOCATION_ID = "__admin__"

EVENT_TYPES = {
    "stop_reached",
    "bonus_stop_award",
    "catcher_mission_completed",
    "catch_hunter_reward",
    "catch_prey_penalty",
    "bounty_reward",
    "admin_catch_reward",
    "manual_adjustment",
}

PUSH_CATEGORIES = [
    ("phase_changes", "Spielphasen & Halbzeit"),
    ("stop_updates", "Haltestellen & Bonus"),
    ("catches", "Fänge & Anfragen"),
    ("powerups", "Powerups & Alarme"),
    ("gps_alerts", "GPS- & Geofence-Warnungen"),
    ("admin_notices", "Admin-Mitteilungen"),
]

POWERUP_CATALOG = {
    "reveal_stops": {
        "key": "reveal_stops",
        "name": "Haltestellen-Radar",
        "icon": "radar",
        "short_desc": "Zeigt 3 Min. lang einen stillen Snapshot aller aktiven und Bonus-Haltestellen.",
        "needs_target_team": False,
        "needs_target_stop": False,
        "needs_custom_coords": False,
        "needs_token_amount": False,
        "default": {
            "enabled": True,
            "cost": 8,
            "duration_sec": 180,
            "cooldown_sec": 300,
            "cooldown_scope": "self",
            "limit": 3,
            "endgame_lock": False,
        },
    },
    "catcher_stop": {
        "key": "catcher_stop",
        "name": "Eigene Haltestelle (Fänger-Mission)",
        "icon": "flag",
        "short_desc": "Eigene Ziel-Haltestelle außerhalb des 3-km-Sperrkreises wählen (25 Min., feste Punkte).",
        "needs_target_team": False,
        "needs_target_stop": False,
        "needs_custom_coords": True,
        "needs_token_amount": False,
        "default": {
            "enabled": True,
            "cost": 10,
            "duration_sec": 1500,
            "cooldown_sec": 120,
            "cooldown_scope": "self",
            "limit": 3,
            "min_distance_m": 3000,
            "max_gps_age_sec": 90,
            "reward_points": 10,
            "endgame_lock": True,
        },
    },
    "force_exit": {
        "key": "force_exit",
        "name": "Zwangsausstieg",
        "icon": "exit",
        "short_desc": "Sofortiger Ausstiegs-Alarm beim Ziel-Läufer (mit 30-Min.-Takt-Ausnahme).",
        "needs_target_team": True,
        "needs_target_stop": False,
        "needs_custom_coords": False,
        "needs_token_amount": False,
        "default": {
            "enabled": True,
            "cost": 12,
            "duration_sec": 0,
            "cooldown_sec": 300,
            "cooldown_scope": "target",
            "limit": 3,
            "endgame_lock": True,
        },
    },
    "nextbike_flat_tire": {
        "key": "nextbike_flat_tire",
        "name": "Plattfuß",
        "icon": "bike",
        "short_desc": "Zwingt radelnde Läufer zur Rückgabe an einer zufälligen Nextbike-Station (10 Min. + 5 Min. Sperre).",
        "needs_target_team": True,
        "needs_target_stop": False,
        "needs_custom_coords": False,
        "needs_token_amount": False,
        "default": {
            "enabled": True,
            "cost": 10,
            "duration_sec": 600,
            "lock_after_sec": 300,
            "cooldown_sec": 300,
            "cooldown_scope": "target",
            "limit": 2,
            "min_dist_m": 250,
            "max_dist_m": 1500,
            "fallback_dist_m": 3000,
            "endgame_lock": True,
        },
    },
    "telemetry_scan": {
        "key": "telemetry_scan",
        "name": "Telemetrie-Scan",
        "icon": "activity",
        "short_desc": "Zeigt 3 Min. still die letzten 6 Min. Route, Geschwindigkeit (km/h) und Kurs eines Läufers.",
        "needs_target_team": True,
        "needs_target_stop": False,
        "needs_custom_coords": False,
        "needs_token_amount": False,
        "default": {
            "enabled": True,
            "cost": 6,
            "duration_sec": 180,
            "history_window_sec": 360,
            "cooldown_sec": 180,
            "cooldown_scope": "target",
            "limit": 4,
            "endgame_lock": False,
        },
    },
    "catcher_alliance": {
        "key": "catcher_alliance",
        "name": "Fänger-Allianz",
        "icon": "users",
        "short_desc": "Zeigt 10 Min. die Live-Standorte aller anderen Fänger-Teams auf der Karte.",
        "needs_target_team": False,
        "needs_target_stop": False,
        "needs_custom_coords": False,
        "needs_token_amount": False,
        "default": {
            "enabled": True,
            "cost": 7,
            "duration_sec": 600,
            "cooldown_sec": 300,
            "cooldown_scope": "self",
            "limit": 3,
            "endgame_lock": False,
        },
    },
    "bonus_sabotage": {
        "key": "bonus_sabotage",
        "name": "Bonus-Sabotage",
        "icon": "shuffle",
        "short_desc": "Würfelt alle Bonus-Haltestellen sofort neu aus und benachrichtigt die Läufer.",
        "needs_target_team": False,
        "needs_target_stop": False,
        "needs_custom_coords": False,
        "needs_token_amount": False,
        "default": {
            "enabled": True,
            "cost": 9,
            "duration_sec": 0,
            "cooldown_sec": 420,
            "cooldown_scope": "global",
            "limit": 2,
            "endgame_lock": True,
        },
    },
    "stop_veto": {
        "key": "stop_veto",
        "name": "Haltestellen-Veto",
        "icon": "refresh",
        "short_desc": "Tauscht heimlich die dem Ziel-Läufer nächstgelegene aktive Haltestelle neutral aus.",
        "needs_target_team": True,
        "needs_target_stop": False,
        "needs_custom_coords": False,
        "needs_token_amount": False,
        "default": {
            "enabled": True,
            "cost": 8,
            "duration_sec": 0,
            "cooldown_sec": 300,
            "cooldown_scope": "target",
            "limit": 3,
            "endgame_lock": True,
        },
    },
    "stop_construction": {
        "key": "stop_construction",
        "name": "Haltestellen-Baustelle",
        "icon": "cone",
        "short_desc": "Blockiert eine durch aktives Radar bekannte Haltestelle 25 Min. für alle Läufer.",
        "needs_target_team": False,
        "needs_target_stop": True,
        "needs_custom_coords": False,
        "needs_token_amount": False,
        "default": {
            "enabled": True,
            "cost": 11,
            "duration_sec": 1500,
            "cooldown_sec": 300,
            "cooldown_scope": "stop",
            "limit": 2,
            "endgame_lock": True,
        },
    },
    "bounty": {
        "key": "bounty",
        "name": "Kopfgeld",
        "icon": "target",
        "short_desc": "Warnt Ziel-Läufer sofort; nach 5 Min. startet ein 15-Min.-Fenster mit Extrapunkten bei Fang durch Käufer.",
        "needs_target_team": True,
        "needs_target_stop": False,
        "needs_custom_coords": False,
        "needs_token_amount": False,
        "default": {
            "enabled": True,
            "cost": 10,
            "delay_sec": 300,
            "duration_sec": 900,
            "cooldown_sec": 300,
            "cooldown_scope": "target",
            "limit": 2,
            "reward_points": 10,
            "endgame_lock": True,
        },
    },
    "catch_admin": {
        "key": "catch_admin",
        "name": "Catch the Admin",
        "icon": "shield",
        "short_desc": "Deckt gegen wählbaren Einsatz (5–60 Tokens = 1 Min./Token) den Admin-Standort auf (1× pro Spiel).",
        "needs_target_team": False,
        "needs_target_stop": False,
        "needs_custom_coords": False,
        "needs_token_amount": True,
        "default": {
            "enabled": True,
            "cost": 5,
            "min_tokens": 5,
            "max_tokens": 60,
            "sec_per_token": 60,
            "cooldown_sec": 0,
            "cooldown_scope": "self",
            "limit": 1,
            "reward_points": 15,
            "endgame_lock": True,
        },
    },
}


def default_game_config() -> dict:
    return {
        "start_time": "",
        "end_time": "",
        "timezone": "Europe/Berlin",
        "active_dataset": "Braunschweig.json",
        "base_stop_points": 10,
        "catch_hunter_points": 15,
        "catch_prey_penalty": -10,
        "stop_radius_meters": 100,
        "num_bonus_stops": 1,
        "bonus_stop_points": 2,
        "halftime_swap": True,
        "halftime_reroll_stops": True,
        "auto_target_stops": True,
        "target_stops": 3,
        "auto_max_history": True,
        "max_history": 12,
        "share_admin_location": True,
        "auto_role_assign_min": 30,
        "pre_game_min": 5,
        "post_game_min": 5,
    }


def default_powerup_config() -> dict:
    return {
        "enabled": True,
        "token_interval_sec": 60,
        "start_offset_min": 0,
        "starting_tokens": 5,
        "halftime_behavior": "freeze",
        "limit_scope": "per_phase",
        "endgame_lock_min": 5,
        "items": {
            key: copy.deepcopy(meta["default"])
            for key, meta in POWERUP_CATALOG.items()
        },
    }


def default_branding_config() -> dict:
    return {
        "organization_name": "VCD Kreisverband",
        "contact_name": "Spielleitung",
        "contact_email": "",
        "logo_header": "",
        "logo_hero": "",
        "logo_dark": "",
        "logo_app_icon": "",
    }


def default_notification_config() -> dict:
    return {
        "nextbike_cities": [],
        "telegram_enabled": False,
        "telegram_bot_token": "",
        "telegram_recipients": [],
        "vapid_public_key": "",
        "vapid_private_key": "",
        "vapid_subject": "",
    }


def default_url_routing_config() -> dict:
    return {
        "subpath_mode": "auto",
        "manual_subpath": "",
        "traccar_url_mode": "auto",
        "manual_traccar_url": "",
    }


def default_runtime_flags() -> dict:
    return {
        "last_reset_ts": 0.0,
        "admin_slug": "",
        "logging": {
            "traccar_api": True,
            "gps_background_worker": True,
            "requests": False,
            "game_actions": True,
            "powerups": True,
            "nextbike_api": True,
            "web_push": True,
            "server_status": False,
        },
    }


DEFAULT_SETTINGS_MAP = {
    "game_config": default_game_config,
    "powerup_config": default_powerup_config,
    "branding_config": default_branding_config,
    "notification_config": default_notification_config,
    "url_routing_config": default_url_routing_config,
    "runtime_flags": default_runtime_flags,
}

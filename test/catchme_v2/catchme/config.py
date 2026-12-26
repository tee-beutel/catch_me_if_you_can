"""Zentrale Konfiguration, Pfade und Standardwerte für Catch Me v2."""
from __future__ import annotations

import copy
import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

STOPS_DIR = BASE_DIR / "stops_data"
GTFS_STOPS_FILE = STOPS_DIR / "stops.txt"
LOGOS_DIR = BASE_DIR / "static" / "logos"
DB_FILE = BASE_DIR / "game.db"
DEBUG_LOG_FILE = BASE_DIR / "log.json"

TRACCAR_RUNTIME_DIR = BASE_DIR / "traccar_runtime"
TRACCAR_DATA_DIR = TRACCAR_RUNTIME_DIR / "data"
TRACCAR_LOGS_DIR = TRACCAR_RUNTIME_DIR / "logs"
TRACCAR_JAR_PATH = TRACCAR_RUNTIME_DIR / "tracker-server.jar"
TRACCAR_XML_PATH = BASE_DIR / "traccar.xml"
TRACCAR_VERSION = "5.12"

TRACCAR_BASE_URL = os.getenv("TRACCAR_BASE_URL", "http://127.0.0.1:8082/api").rstrip("/")
TRACCAR_OSMAND_URL = os.getenv("TRACCAR_OSMAND_URL", "http://127.0.0.1:5055").rstrip("/")
TRACCAR_API_URL = f"{TRACCAR_BASE_URL}/devices"
TRACCAR_USER = os.getenv("TRACCAR_API_USER", "admin").strip()
TRACCAR_PASS = os.getenv("TRACCAR_API_PASSWORD", "admin").strip()

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "1234-5").strip()
ADMIN_SLUG = ADMIN_PASSWORD

DEFAULT_VAPID_EMAIL = "tim.beutling@vcd-bs.de"

ALLOWED_LOGO_EXTENSIONS = {".png", ".svg", ".jpg", ".jpeg", ".webp"}
MAX_LOGO_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB

DEFAULT_PUSH_PREFERENCES = {
    "powerup_alarms": True,
    "catch_events": True,
    "stop_events": True,
    "bonus_stops": True,
    "phase_role_changes": True,
    "gps_geofence_warnings": True,
}

DEFAULT_LOG_SETTINGS = {
    "traccar_api": False,
    "gps_background_worker": False,
    "requests": False,
    "game_actions": False,
    "server_status": False,
    "nextbike_api": False,
    "web_push": False,
    "powerups": False,
}

DEFAULT_URL_ROUTING_CONFIG = {
    "base_path_mode": "auto",       # "auto" (X-Forwarded-Prefix) oder "manual"
    "base_path": "",                # "" (Root) oder z. B. "/catchme"
    "position_mode": "auto",        # "auto" (<Website-URL>/position) oder "manual"
    "position_target": "/position", # "/catchme/position", "/position", ":5055", "https://..."
}

DEFAULT_LOGOS_CONFIG = {
    "header": "VCD-Logo_UZ-unten_RGB_NI01.png",
    "header_dark": "VCD_Logo_ohneRahmen_UZ_unten_weiss.png",
    "startpage": "VCD-Logo_UZ-unten_RGB_NI01.png",
    "pwa_icon": "Logo_RGB_ohne_UZ_NI01.png",
}

DEFAULT_BRANDING_CONFIG = {
    "organization_name": "VCD Kreisverband Braunschweig",
    "contact_name": "Tim Beutling",
    "contact_email": "tim.beutling@vcd-bs.de",
    "game_area_hint": "Braunschweig",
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
        "visibility": "silent",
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
        "max_concurrent": 1,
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
        "show_30min_rule_hint": True,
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
        "catcher_feedback": "hit_with_station",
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
        "show_course": True,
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
        "notify_other_catchers": False,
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
        "notify_runners": True,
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
        "keep_stop_secret": True,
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
        "selection_mode": "free_with_radar",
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
        "max_concurrent": 1,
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
        "extra_points": 3,
    },
}

DEFAULT_POWERUP_SHOP_CONFIG = {
    "enabled": True,
    "token_interval_sec": 60,
    "start_offset_min": 0,
    "starting_tokens": 0,
    "halftime_behavior": "freeze",
    "limit_scope": "per_phase",
    "endgame_lock_min": 5,
    "catalog": DEFAULT_POWERUP_CATALOG,
}


def get_default_config() -> dict:
    env_vapid = os.getenv("VAPID_SUBJECT", "").replace("mailto:", "").strip()
    if not env_vapid or env_vapid.lower().endswith(".local"):
        env_vapid = DEFAULT_VAPID_EMAIL

    return {
        "target_stops": 12,
        "max_history": 30,
        "num_bonus_stops": 1,
        "bonus_stop_extra_points": 2,
        "num_teams": 4,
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
        "logos": copy.deepcopy(DEFAULT_LOGOS_CONFIG),
        "branding": copy.deepcopy(DEFAULT_BRANDING_CONFIG),
        "powerup_shop": copy.deepcopy(DEFAULT_POWERUP_SHOP_CONFIG),
        "vapid_email": env_vapid,
        "telegram_enabled": os.getenv("TELEGRAM_ENABLED", "false").lower() in ("true", "1", "yes"),
        "telegram_bot_token": os.getenv("TELEGRAM_TOKEN", ""),
        "telegram_chat_ids": os.getenv("TELEGRAM_CHAT_ID", ""),
    }


def merge_shop_config(raw_shop: dict | None) -> dict:
    base = copy.deepcopy(DEFAULT_POWERUP_SHOP_CONFIG)
    if not isinstance(raw_shop, dict):
        return base

    for key in (
        "enabled",
        "token_interval_sec",
        "start_offset_min",
        "starting_tokens",
        "halftime_behavior",
        "limit_scope",
        "endgame_lock_min",
    ):
        if key in raw_shop and raw_shop[key] is not None:
            base[key] = raw_shop[key]

    raw_catalog = raw_shop.get("catalog")
    if isinstance(raw_catalog, dict):
        for p_key, defaults in base["catalog"].items():
            incoming = raw_catalog.get(p_key)
            if isinstance(incoming, dict):
                for sub_k, sub_v in incoming.items():
                    if sub_v is not None:
                        defaults[sub_k] = sub_v
    return base


def merge_full_config(loaded: dict | None) -> dict:
    cfg = get_default_config()
    if isinstance(loaded, dict):
        for k, v in loaded.items():
            if k == "powerup_shop":
                cfg["powerup_shop"] = merge_shop_config(v)
            elif k == "logos" and isinstance(v, dict):
                cfg["logos"].update({lk: lv for lk, lv in v.items() if lv is not None})
            elif k == "branding" and isinstance(v, dict):
                cfg["branding"].update({bk: bv for bk, bv in v.items() if bv is not None})
            elif v is not None:
                cfg[k] = v
    else:
        cfg["powerup_shop"] = merge_shop_config(None)
    return cfg

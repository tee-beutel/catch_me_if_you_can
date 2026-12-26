"""Powerup-Shop & Token-Engine: Alle 11 Fänger-Powerups sauber gekapselt."""
from __future__ import annotations

import json
import math
import random
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:
    import pytz

    def ZoneInfo(tz_str: str):
        return pytz.timezone(tz_str)

from catchme.config import merge_shop_config
from catchme.db.repository import (
    get_active_stops,
    get_all_teams,
    get_bonus_stops,
    get_config,
    get_flag,
    get_pending_requests,
    insert_action_log,
)
from catchme.services.geo import haversine_meters, parse_iso_utc
from catchme.services.nextbike_service import fetch_nextbike_live_for_cities
from catchme.services.stops_service import get_stops_snapshot
from catchme.services.system_service import write_debug_log


def expire_outdated_powerups(conn: sqlite3.Connection, now_dt: datetime | None = None) -> int:
    now_iso = (now_dt or datetime.now(timezone.utc)).isoformat()
    cur = conn.execute(
        "UPDATE powerup_purchases SET status = 'expired' WHERE status = 'active' AND expires_at IS NOT NULL AND expires_at <= ?",
        (now_iso,),
    )
    return cur.rowcount


def _get_current_catcher_phase_start(conn: sqlite3.Connection, team_id: str) -> str | None:
    row = conn.execute(
        "SELECT active_from FROM replay_role_lifecycle WHERE team_id = ? AND role = 'fänger' AND active_until IS NULL ORDER BY id DESC LIMIT 1",
        (team_id,),
    ).fetchone()
    if row:
        return row["active_from"]
    row = conn.execute(
        "SELECT active_from FROM replay_role_lifecycle WHERE team_id = ? AND role = 'fänger' ORDER BY id DESC LIMIT 1",
        (team_id,),
    ).fetchone()
    return row["active_from"] if row else None


def calculate_team_tokens(
    conn: sqlite3.Connection,
    config: dict,
    team_id: str,
    team_data: dict,
    phase: str,
    start_iso: str | None,
    end_iso: str | None,
    now_dt: datetime | None = None,
) -> dict:
    """Single Source of Truth für Tokens direkt aus replay_role_lifecycle."""
    now_dt = now_dt or datetime.now(timezone.utc)
    shop_cfg = merge_shop_config(config.get("powerup_shop"))
    interval_sec = max(1, int(shop_cfg.get("token_interval_sec", 60) or 60))
    start_offset_min = max(0, int(shop_cfg.get("start_offset_min", 0) or 0))
    starting_tokens = int(shop_cfg.get("starting_tokens", 0) or 0)
    halftime_behavior = str(shop_cfg.get("halftime_behavior", "freeze") or "freeze")
    manual_tokens = int(team_data.get("manual_tokens", 0) or 0)

    start_dt = parse_iso_utc(start_iso) if start_iso else None
    end_dt = parse_iso_utc(end_iso) if end_iso else None
    counting_start = (start_dt + timedelta(minutes=start_offset_min)) if start_dt else None
    counting_end = min(now_dt, end_dt) if end_dt else now_dt

    segments = conn.execute(
        "SELECT active_from, active_until FROM replay_role_lifecycle WHERE team_id = ? AND role = 'fänger' ORDER BY id ASC",
        (team_id,),
    ).fetchall()

    if halftime_behavior == "reset" and len(segments) > 1:
        segments = [segments[-1]]

    total_sec = 0.0
    had_catcher = False
    latest_seg_start = None
    for seg in segments:
        s_from = parse_iso_utc(seg["active_from"])
        s_until = parse_iso_utc(seg["active_until"]) or now_dt
        if not s_from:
            continue
        if counting_start:
            s_from = max(s_from, counting_start)
        s_until = min(s_until, counting_end)
        if s_until > s_from:
            had_catcher = True
            total_sec += (s_until - s_from).total_seconds()
            if latest_seg_start is None or seg["active_from"] > latest_seg_start:
                latest_seg_start = seg["active_from"]

    earned_base = starting_tokens if (had_catcher or team_data.get("role") == "fänger") else 0
    earned_tokens = earned_base + int(total_sec // interval_sec)

    if halftime_behavior == "reset" and latest_seg_start:
        spent = conn.execute(
            "SELECT COALESCE(SUM(cost), 0) FROM powerup_purchases WHERE buyer_team_id = ? AND status != 'undone' AND created_at >= ?",
            (team_id, latest_seg_start),
        ).fetchone()[0]
    else:
        spent = conn.execute(
            "SELECT COALESCE(SUM(cost), 0) FROM powerup_purchases WHERE buyer_team_id = ? AND status != 'undone'",
            (team_id,),
        ).fetchone()[0]
    spent_tokens = int(spent or 0)

    balance = earned_tokens + manual_tokens - spent_tokens
    rem_sec = int(math.ceil(interval_sec - (total_sec % interval_sec))) or interval_sec

    return {
        "balance": balance,
        "earned_tokens": earned_tokens,
        "manual_tokens": manual_tokens,
        "spent_tokens": spent_tokens,
        "next_token_in_sec": rem_sec if (phase == "game" and team_data.get("role") == "fänger") else None,
        "interval_sec": interval_sec,
    }


def _check_prereqs(p_type: str, config: dict, has_admin_loc: bool) -> tuple[bool, str | None]:
    if p_type == "nextbike_flat_tire" and not config.get("nextbike_cities"):
        return False, "Kein Nextbike-Standort konfiguriert."
    if p_type == "bonus_sabotage" and int(config.get("num_bonus_stops", 0) or 0) <= 0:
        return False, "Bonushaltestellen sind deaktiviert (Anzahl = 0)."
    if p_type == "catch_admin":
        if not config.get("share_admin_location"):
            return False, "Admin-Standort teilen ist deaktiviert."
        if not has_admin_loc:
            return False, "Aktuell liegt kein Admin-GPS-Standort vor."
    return True, None


def _get_phase_end_dt(conn: sqlite3.Connection, config: dict, phase_info: dict, now_dt: datetime) -> datetime | None:
    end_dt = parse_iso_utc(phase_info.get("end_iso"))
    mid_dt = parse_iso_utc(phase_info.get("mid_iso"))
    if config.get("enable_mid_game_swap", True) and not get_flag(conn, "roles_swapped", False) and mid_dt and now_dt < mid_dt:
        return mid_dt
    return end_dt


def _get_limit_and_cooldowns(
    conn: sqlite3.Connection,
    shop_cfg: dict,
    p_type: str,
    p_cfg: dict,
    team_id: str,
    phase_start_iso: str | None,
    now_utc: datetime,
) -> dict:
    limit_scope = "per_game" if p_type == "catch_admin" else (p_cfg.get("limit_scope") or shop_cfg.get("limit_scope", "per_phase"))
    limit_val = int(p_cfg.get("limit", 0) or 0)

    if limit_scope == "per_game" or not phase_start_iso:
        used = conn.execute(
            "SELECT COUNT(*) FROM powerup_purchases WHERE buyer_team_id = ? AND powerup_type = ? AND status != 'undone'",
            (team_id, p_type),
        ).fetchone()[0]
    else:
        used = conn.execute(
            "SELECT COUNT(*) FROM powerup_purchases WHERE buyer_team_id = ? AND powerup_type = ? AND status != 'undone' AND created_at >= ?",
            (team_id, p_type, phase_start_iso),
        ).fetchone()[0]

    cd_min = int(p_cfg.get("cooldown_min", 0) or 0)
    cd_scope = str(p_cfg.get("cooldown_scope", "self") or "self")
    cd_rem = 0
    target_cds: dict[str, int] = {}
    stop_cds: dict[str, int] = {}

    if cd_min > 0:
        cutoff_iso = (now_utc - timedelta(minutes=cd_min)).isoformat()
        if cd_scope == "self":
            r = conn.execute(
                "SELECT created_at FROM powerup_purchases WHERE buyer_team_id = ? AND powerup_type = ? AND status != 'undone' AND created_at > ? ORDER BY created_at DESC LIMIT 1",
                (team_id, p_type, cutoff_iso),
            ).fetchone()
            if r:
                dt = parse_iso_utc(r["created_at"])
                if dt:
                    cd_rem = max(0, int(math.ceil((dt + timedelta(minutes=cd_min) - now_utc).total_seconds())))
        elif cd_scope == "global":
            r = conn.execute(
                "SELECT created_at FROM powerup_purchases WHERE powerup_type = ? AND status != 'undone' AND created_at > ? ORDER BY created_at DESC LIMIT 1",
                (p_type, cutoff_iso),
            ).fetchone()
            if r:
                dt = parse_iso_utc(r["created_at"])
                if dt:
                    cd_rem = max(0, int(math.ceil((dt + timedelta(minutes=cd_min) - now_utc).total_seconds())))
        elif cd_scope == "target":
            for r in conn.execute(
                "SELECT target_team_id, MAX(created_at) AS last_ts FROM powerup_purchases WHERE powerup_type = ? AND status != 'undone' AND created_at > ? AND target_team_id IS NOT NULL GROUP BY target_team_id",
                (p_type, cutoff_iso),
            ).fetchall():
                dt = parse_iso_utc(r["last_ts"])
                if dt:
                    rem = max(0, int(math.ceil((dt + timedelta(minutes=cd_min) - now_utc).total_seconds())))
                    if rem > 0:
                        target_cds[r["target_team_id"]] = rem
        elif cd_scope == "stop":
            for r in conn.execute(
                "SELECT target_stop, MAX(created_at) AS last_ts FROM powerup_purchases WHERE powerup_type = ? AND status != 'undone' AND created_at > ? AND target_stop IS NOT NULL GROUP BY target_stop",
                (p_type, cutoff_iso),
            ).fetchall():
                dt = parse_iso_utc(r["last_ts"])
                if dt:
                    rem = max(0, int(math.ceil((dt + timedelta(minutes=cd_min) - now_utc).total_seconds())))
                    if rem > 0:
                        stop_cds[r["target_stop"]] = rem

    return {
        "used_count": int(used),
        "limit": limit_val,
        "limit_scope": limit_scope,
        "cooldown_scope": cd_scope,
        "cooldown_remaining_sec": cd_rem,
        "target_cooldowns": target_cds,
        "stop_cooldowns": stop_cds,
    }


def get_powerup_status_for_team(conn: sqlite3.Connection, team_data: dict, phase_info: dict) -> dict:
    now_utc = datetime.now(timezone.utc)
    expire_outdated_powerups(conn, now_utc)

    config = get_config(conn)
    shop_cfg = merge_shop_config(config.get("powerup_shop"))
    teams = get_all_teams(conn, include_deactivated=True)
    team_id = team_data["id"]
    phase = phase_info["phase"]

    token_info = calculate_team_tokens(
        conn, config, team_id, team_data, phase, phase_info.get("start_iso"), phase_info.get("end_iso"), now_dt=now_utc
    )

    adm_loc = conn.execute("SELECT lat, lon FROM team_locations WHERE team_id = '__admin__'").fetchone()
    has_admin_loc = bool(adm_loc and adm_loc["lat"] is not None and adm_loc["lon"] is not None)
    phase_start_iso = _get_current_catcher_phase_start(conn, team_id)
    phase_end_dt = _get_phase_end_dt(conn, config, phase_info, now_utc)

    catalog_out = {}
    for p_key, p_cfg in shop_cfg["catalog"].items():
        prereq_ok, prereq_reason = _check_prereqs(p_key, config, has_admin_loc)
        visible = bool(p_cfg.get("enabled", True))
        if p_key in ("nextbike_flat_tire", "catch_admin") and not prereq_ok:
            visible = False

        lc = _get_limit_and_cooldowns(conn, shop_cfg, p_key, p_cfg, team_id, phase_start_iso, now_utc)
        lock_min = int(p_cfg.get("endgame_lock_min", shop_cfg.get("endgame_lock_min", 5)) or 0)
        endgame_locked = bool(phase == "game" and phase_end_dt and lock_min > 0 and (phase_end_dt - now_utc).total_seconds() < lock_min * 60)

        entry = dict(p_cfg)
        entry.update(lc)
        entry["visible"] = visible
        entry["prereq_ok"] = prereq_ok
        entry["prereq_reason"] = prereq_reason
        entry["endgame_locked"] = endgame_locked
        catalog_out[p_key] = entry

    pending_admin_catch = any(
        r["type"] == "admin_catch" and (r["hunter"] == team_id or r["team"] == team_id)
        for r in get_pending_requests(conn)
    )

    active_own = []
    recent_feedback = []
    radar_stops = []

    for pr in conn.execute(
        "SELECT * FROM powerup_purchases WHERE buyer_team_id = ? AND status IN ('active', 'completed') ORDER BY created_at DESC",
        (team_id,),
    ).fetchall():
        pl = {}
        try:
            pl = json.loads(pr["payload_json"] or "{}")
        except Exception:
            pass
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
                "target_team_name": teams[pr["target_team_id"]]["display_name"] if pr["target_team_id"] in teams else None,
                "target_stop": pr["target_stop"],
                "created_at": pr["created_at"],
                "active_from": pr["active_from"],
                "expires_at": pr["expires_at"],
                "remaining_sec": rem_sec,
                "payload": own_pl,
                "acknowledged": bool(pr["acknowledged_at"]),
                "pending_admin_catch": pending_admin_catch if pr["powerup_type"] == "catch_admin" else False,
            })
            if pr["powerup_type"] == "reveal_stops" and isinstance(pl.get("stops"), list):
                radar_stops = pl["stops"]
        elif pr["powerup_type"] == "nextbike_flat_tire" and pl.get("runner_response"):
            recent_feedback.append({
                "id": pr["id"],
                "powerup_type": pr["powerup_type"],
                "target_team_name": teams[pr["target_team_id"]]["display_name"] if pr["target_team_id"] in teams else None,
                "runner_response": pl.get("runner_response"),
                "station": pl.get("station") if pl.get("runner_response") == "bike_yes" else None,
            })

    active_alarms = get_active_alarms_for_team(conn, team_id, now_utc)
    runners = [
        {"id": tid, "name": td["display_name"]}
        for tid, td in teams.items()
        if not td["deactivated"] and td["role"] == "läufer"
    ]

    return {
        "success": True,
        "shop_enabled": bool(shop_cfg.get("enabled", True)),
        "role": team_data["role"],
        "phase": phase,
        "tokens": token_info,
        "catalog": catalog_out,
        "active_own_powerups": active_own,
        "recent_feedback": recent_feedback[:5],
        "radar_stops": radar_stops,
        "active_alarms": active_alarms,
        "runner_teams": runners,
    }


def get_active_alarms_for_team(conn: sqlite3.Connection, team_id: str, now_utc: datetime | None = None) -> list[dict]:
    now_utc = now_utc or datetime.now(timezone.utc)
    alarms = []
    for pr in conn.execute(
        "SELECT * FROM powerup_purchases WHERE target_team_id = ? AND status = 'active' ORDER BY created_at DESC",
        (team_id,),
    ).fetchall():
        exp_dt = parse_iso_utc(pr["expires_at"]) if pr["expires_at"] else None
        if exp_dt and exp_dt <= now_utc:
            continue
        pl = {}
        try:
            pl = json.loads(pr["payload_json"] or "{}")
        except Exception:
            pass

        if pr["powerup_type"] == "force_exit" and not pr["acknowledged_at"]:
            alarms.append({"id": pr["id"], "powerup_type": "force_exit", "created_at": pr["created_at"], "payload": pl})
        elif pr["powerup_type"] == "nextbike_flat_tire":
            resp_val = pl.get("runner_response")
            if not pr["acknowledged_at"] or resp_val == "bike_yes":
                alarms.append({
                    "id": pr["id"],
                    "powerup_type": "nextbike_flat_tire",
                    "created_at": pr["created_at"],
                    "expires_at": pr["expires_at"],
                    "remaining_sec": int(max(0, (exp_dt - now_utc).total_seconds())) if exp_dt else 0,
                    "acknowledged": bool(pr["acknowledged_at"]),
                    "runner_response": resp_val,
                    "payload": pl,
                })
        elif pr["powerup_type"] == "bounty":
            dt_from = parse_iso_utc(pr["active_from"])
            alarms.append({
                "id": pr["id"],
                "powerup_type": "bounty",
                "created_at": pr["created_at"],
                "active_from": pr["active_from"],
                "expires_at": pr["expires_at"],
                "is_counting": bool(dt_from and now_utc >= dt_from),
                "payload": pl,
            })
    return alarms


def buy_powerup(
    conn: sqlite3.Connection,
    *,
    team_data: dict,
    phase_info: dict,
    p_type: str,
    target_team_id: str | None = None,
    target_stop: str | None = None,
    custom_cost=None,
) -> tuple[dict, int, list[dict]]:
    from catchme.services.game_engine import execute_stop_catch

    team_id = team_data["id"]
    if team_data["deactivated"]:
        return {"success": False, "error": "Dein Team ist deaktiviert."}, 403, []
    if phase_info["phase"] != "game":
        return {"success": False, "error": "Powerups können nur während des aktiven Spiels gekauft werden."}, 403, []
    if team_data["role"] != "fänger":
        return {"success": False, "error": "Nur Fänger-Teams können im Powerup-Shop einkaufen."}, 403, []

    config = get_config(conn)
    shop_cfg = merge_shop_config(config.get("powerup_shop"))
    if not shop_cfg.get("enabled", True):
        return {"success": False, "error": "Der Powerup-Shop ist deaktiviert."}, 403, []
    if p_type not in shop_cfg["catalog"]:
        return {"success": False, "error": "Unbekanntes Powerup."}, 400, []

    p_cfg = shop_cfg["catalog"][p_type]
    if not p_cfg.get("enabled", True):
        return {"success": False, "error": "Dieses Powerup ist deaktiviert."}, 403, []

    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()
    expire_outdated_powerups(conn, now_utc)

    adm_row = conn.execute("SELECT lat, lon FROM team_locations WHERE team_id = '__admin__'").fetchone()
    has_admin_loc = bool(adm_row and adm_row["lat"] is not None and adm_row["lon"] is not None)
    ok_pre, pre_err = _check_prereqs(p_type, config, has_admin_loc)
    if not ok_pre:
        return {"success": False, "error": pre_err}, 400, []

    lock_min = int(p_cfg.get("endgame_lock_min", shop_cfg.get("endgame_lock_min", 5)) or 0)
    phase_end_dt = _get_phase_end_dt(conn, config, phase_info, now_utc)
    if phase_end_dt and lock_min > 0 and (phase_end_dt - now_utc).total_seconds() < lock_min * 60:
        return {"success": False, "error": f"Kauf gesperrt: Weniger als {lock_min} Min. bis Halbzeit/Spielende."}, 403, []

    if p_type == "catch_admin":
        try:
            cost = int(custom_cost if custom_cost is not None else p_cfg.get("cost", 20))
        except (ValueError, TypeError):
            return {"success": False, "error": "Ungültiger Token-Betrag."}, 400, []
        min_c = int(p_cfg.get("min_cost", 5) or 1)
        max_c = int(p_cfg.get("max_cost", 60) or 60)
        if cost < min_c or cost > max_c:
            return {"success": False, "error": f"Token-Einsatz muss zwischen {min_c} und {max_c} liegen."}, 400, []
    else:
        cost = int(p_cfg.get("cost", 0) or 0)

    tok = calculate_team_tokens(
        conn, config, team_id, team_data, phase_info["phase"],
        phase_info.get("start_iso"), phase_info.get("end_iso"), now_dt=now_utc
    )
    if tok["balance"] < cost:
        return {"success": False, "error": f"Nicht genug Tokens ({tok['balance']} vorhanden, {cost} benötigt)."}, 400, []

    phase_start_iso = _get_current_catcher_phase_start(conn, team_id)
    lc = _get_limit_and_cooldowns(conn, shop_cfg, p_type, p_cfg, team_id, phase_start_iso, now_utc)
    if lc["limit"] > 0 and lc["used_count"] >= lc["limit"]:
        return {"success": False, "error": f"Kauf-Limit ({lc['limit']}x) erreicht."}, 400, []

    teams = get_all_teams(conn, include_deactivated=True)
    if p_type in ("force_exit", "nextbike_flat_tire", "telemetry_scan", "stop_veto", "bounty"):
        if not target_team_id or target_team_id not in teams:
            return {"success": False, "error": "Bitte wähle ein gültiges Läufer-Team aus."}, 400, []
        if teams[target_team_id]["deactivated"] or teams[target_team_id]["role"] != "läufer":
            return {"success": False, "error": "Zielteam muss ein aktives Läufer-Team sein."}, 400, []

    if lc["cooldown_scope"] in ("self", "global") and lc["cooldown_remaining_sec"] > 0:
        return {"success": False, "error": f"Cooldown aktiv (noch {lc['cooldown_remaining_sec']}s)."}, 400, []
    if lc["cooldown_scope"] == "target" and target_team_id in lc["target_cooldowns"]:
        return {"success": False, "error": f"Cooldown auf Zielteam aktiv (noch {lc['target_cooldowns'][target_team_id]}s)."}, 400, []
    if lc["cooldown_scope"] == "stop" and target_stop in lc["stop_cooldowns"]:
        return {"success": False, "error": f"Cooldown auf Haltestelle aktiv (noch {lc['stop_cooldowns'][target_stop]}s)."}, 400, []

    snap = get_stops_snapshot()
    stops_map = snap["stops_data"]
    purchase_id = str(uuid.uuid4())
    buyer_name = team_data["display_name"]
    duration_min = cost if p_type == "catch_admin" else int(p_cfg.get("duration_min", 0) or 0)
    active_from_iso = now_iso
    expires_at_iso = (now_utc + timedelta(minutes=duration_min)).isoformat() if duration_min > 0 else None
    status = "active"
    completed_at_iso = None
    payload_obj: dict = {}
    admin_only = True
    response_msg_override = None
    log_desc = f"{buyer_name} kauft Powerup '{p_cfg['name']}' ({cost} Tokens)."
    pushes: list[dict] = []

    if p_type == "reveal_stops":
        bonus_set = set(get_bonus_stops(conn))
        snap_stops = [
            {
                "name": s,
                "lat": stops_map[s]["lat"],
                "lon": stops_map[s]["lon"],
                "factor": stops_map[s]["factor"],
                "is_bonus": s in bonus_set,
            }
            for s in get_active_stops(conn)
            if s in stops_map
        ]
        payload_obj = {"snapshot_at": now_iso, "stops": snap_stops}

    elif p_type == "catcher_stop":
        if not target_stop or target_stop not in stops_map:
            return {"success": False, "error": "Bitte wähle eine gültige Haltestelle aus."}, 400, []
        active_cnt = conn.execute(
            "SELECT COUNT(*) FROM powerup_purchases WHERE buyer_team_id = ? AND powerup_type = 'catcher_stop' AND status = 'active'",
            (team_id,),
        ).fetchone()[0]
        if active_cnt >= int(p_cfg.get("max_concurrent", 1) or 1):
            return {"success": False, "error": "Es läuft bereits eine aktive Fänger-Mission."}, 400, []

        b_loc = conn.execute("SELECT lat, lon, updated_at FROM team_locations WHERE team_id = ?", (team_id,)).fetchone()
        if not b_loc:
            return {"success": False, "error": "Kein aktueller eigener GPS-Standort verfügbar."}, 400, []
        b_dt = parse_iso_utc(b_loc["updated_at"])
        max_age = int(p_cfg.get("max_gps_age_sec", 90) or 90)
        if not b_dt or (now_utc - b_dt).total_seconds() > max_age:
            return {"success": False, "error": f"Dein GPS-Signal ist älter als {max_age} Sekunden."}, 400, []

        s_info = stops_map[target_stop]
        dist_m = haversine_meters(float(b_loc["lat"]), float(b_loc["lon"]), s_info["lat"], s_info["lon"])
        min_km = float(p_cfg.get("min_distance_km", 3) or 3)
        if dist_m < min_km * 1000.0:
            return {"success": False, "error": f"Haltestelle zu nah ({dist_m / 1000.0:.2f} km, mind. {min_km} km nötig)."}, 400, []

        payload_obj = {"distance_km": round(dist_m / 1000.0, 2), "lat": s_info["lat"], "lon": s_info["lon"]}
        admin_only = False
        log_desc = f"{buyer_name} startet Fänger-Mission zu '{target_stop}'."

    elif p_type == "force_exit":
        t_name = teams[target_team_id]["display_name"]
        payload_obj = {"show_30min_rule_hint": bool(p_cfg.get("show_30min_rule_hint", True))}
        admin_only = False
        log_desc = f"{buyer_name} aktiviert Zwangsausstieg gegen {t_name}!"
        pushes.append({
            "targets": [target_team_id],
            "event_type": "powerup_alarms",
            "title": "ZWANGSAUSSTIEG!",
            "body": "Sofort an der nächsten Haltestelle aussteigen! (30-Min.-Takt-Ausnahme beachten). Bitte in der App bestätigen!",
            "force": True,
        })

    elif p_type == "nextbike_flat_tire":
        t_loc = conn.execute("SELECT lat, lon FROM team_locations WHERE team_id = ?", (target_team_id,)).fetchone()
        if not t_loc:
            return {"success": False, "error": "Zielteam hat keinen aktuellen GPS-Standort."}, 400, []
        uids = [nb.get("uid") for nb in (config.get("nextbike_cities") or []) if isinstance(nb, dict) and nb.get("uid") is not None]
        stations = [p for p in fetch_nextbike_live_for_cities(uids) if p.get("is_station")]

        min_r = float(p_cfg.get("min_radius_m", 250) or 250)
        max_r = float(p_cfg.get("max_radius_m", 1500) or 1500)
        fb_r = float(p_cfg.get("fallback_radius_m", 3000) or 3000)
        t_lat, t_lon = float(t_loc["lat"]), float(t_loc["lon"])

        with_dist = [(haversine_meters(t_lat, t_lon, st["lat"], st["lon"]), st) for st in stations]
        candidates = [(d, s) for d, s in with_dist if min_r <= d <= max_r] or [(d, s) for d, s in with_dist if min_r <= d <= fb_r] or [(d, s) for d, s in with_dist if d <= fb_r]
        if not candidates:
            return {"success": False, "error": "Keine Nextbike-Station im Umkreis von 3000 m gefunden."}, 400, []

        chosen_dist, chosen_st = random.choice(candidates)
        t_name = teams[target_team_id]["display_name"]
        payload_obj = {
            "station": {
                "uid": chosen_st["uid"],
                "name": chosen_st["name"],
                "lat": chosen_st["lat"],
                "lon": chosen_st["lon"],
                "distance_m": round(chosen_dist),
            },
            "ban_after_return_min": int(p_cfg.get("ban_after_return_min", 5) or 5),
            "runner_response": None,
        }
        admin_only = True
        log_desc = f"{buyer_name} aktiviert Plattfuß gegen {t_name} (Station: {chosen_st['name']})."
        response_msg_override = f"Plattfuß gegen {t_name} aktiviert! Warte auf Antwort des Zielteams."
        pushes.append({
            "targets": [target_team_id],
            "event_type": "powerup_alarms",
            "title": "PLATTFUSS-ALARM!",
            "body": f"Fahrt ihr Nextbike? Dann sofort an '{chosen_st['name']}' abstellen! Bitte in der App antworten.",
            "force": True,
        })

    elif p_type == "telemetry_scan":
        t_name = teams[target_team_id]["display_name"]
        log_desc = f"{buyer_name} aktiviert Telemetrie-Scan auf {t_name}."

    elif p_type == "catcher_alliance":
        log_desc = f"{buyer_name} aktiviert Fänger-Allianz (Team-Radar)."

    elif p_type == "bonus_sabotage":
        old_bonus = set(get_bonus_stops(conn))
        active = get_active_stops(conn)
        num_bonus = max(1, int(config.get("num_bonus_stops", 1) or 1))
        candidates = [s for s in active if s not in old_bonus] or list(active)
        new_bonus = random.sample(candidates, min(num_bonus, len(candidates))) if candidates else []
        conn.execute("DELETE FROM bonus_stops")
        for b in new_bonus:
            conn.execute("INSERT OR IGNORE INTO bonus_stops (stop_name, activated_at) VALUES (?, ?)", (b, now_iso))
        status = "completed"
        completed_at_iso = now_iso
        payload_obj = {"new_bonus_stops": new_bonus}
        admin_only = False
        log_desc = f"Bonus-Sabotage durch {buyer_name}! Bonus-Haltestellen wurden neu ausgewürfelt."
        runners = [tid for tid, td in teams.items() if not td["deactivated"] and td["role"] == "läufer"]
        if runners:
            pushes.append({
                "targets": runners,
                "event_type": "bonus_stops",
                "title": "Bonus-Sabotage!",
                "body": f"Die Bonus-Haltestellen wurden neu ausgewürfelt: {', '.join(new_bonus)}",
            })

    elif p_type == "stop_veto":
        t_loc = conn.execute("SELECT lat, lon FROM team_locations WHERE team_id = ?", (target_team_id,)).fetchone()
        if not t_loc:
            return {"success": False, "error": "Zielteam hat keinen aktuellen GPS-Standort."}, 400, []
        active_cands = [s for s in get_active_stops(conn) if s in stops_map]
        if not active_cands:
            return {"success": False, "error": "Keine aktiven Haltestellen vorhanden."}, 400, []
        t_lat, t_lon = float(t_loc["lat"]), float(t_loc["lon"])
        closest_stop = min(active_cands, key=lambda s: haversine_meters(t_lat, t_lon, stops_map[s]["lat"], stops_map[s]["lon"]))
        _, stop_pushes = execute_stop_catch(conn, stop_name=closest_stop, team_id=None, submitted_ts=now_iso, actual_ts=now_iso)
        pushes.extend(stop_pushes)
        status = "completed"
        completed_at_iso = now_iso
        payload_obj = {"vetoed_stop": closest_stop}
        admin_only = False
        log_desc = f"Haltestellen-Veto durch {buyer_name}! Eine Haltestelle wurde neutral ausgetauscht."

    elif p_type == "stop_construction":
        if not target_stop or target_stop not in set(get_active_stops(conn)):
            return {"success": False, "error": "Die gewählte Haltestelle ist nicht aktiv."}, 400, []
        radar_known: set[str] = set()
        for rr in conn.execute(
            "SELECT payload_json FROM powerup_purchases WHERE buyer_team_id = ? AND powerup_type = 'reveal_stops' AND status = 'active' AND (expires_at IS NULL OR expires_at > ?)",
            (team_id, now_iso),
        ).fetchall():
            try:
                for rs in json.loads(rr["payload_json"] or "{}").get("stops", []):
                    radar_known.add(rs.get("name"))
            except Exception:
                pass
        if target_stop not in radar_known:
            return {"success": False, "error": "Haltestelle muss durch euer aktives Haltestellen-Radar bekannt sein."}, 400, []

        already_blk = conn.execute(
            "SELECT COUNT(*) FROM powerup_purchases WHERE powerup_type = 'stop_construction' AND target_stop = ? AND status = 'active' AND (expires_at IS NULL OR expires_at > ?)",
            (target_stop, now_iso),
        ).fetchone()[0]
        if already_blk > 0:
            return {"success": False, "error": "Diese Haltestelle ist bereits blockiert."}, 400, []

        admin_only = False
        log_desc = f"Baustelle durch {buyer_name}: Haltestelle '{target_stop}' für {duration_min} Min. gesperrt!"
        runners = [tid for tid, td in teams.items() if not td["deactivated"] and td["role"] == "läufer"]
        if runners:
            pushes.append({
                "targets": runners,
                "event_type": "powerup_alarms",
                "title": "Haltestelle blockiert!",
                "body": f"Haltestelle '{target_stop}' ist für {duration_min} Minuten wegen Baustelle gesperrt!",
            })

    elif p_type == "bounty":
        cnt = conn.execute(
            "SELECT COUNT(*) FROM powerup_purchases WHERE buyer_team_id = ? AND powerup_type = 'bounty' AND status = 'active' AND (expires_at IS NULL OR expires_at > ?)",
            (team_id, now_iso),
        ).fetchone()[0]
        if cnt >= int(p_cfg.get("max_concurrent", 1) or 1):
            return {"success": False, "error": "Es läuft bereits ein aktives Kopfgeld."}, 400, []

        delay_min = int(p_cfg.get("delay_start_min", 5) or 5)
        extra_pts = int(p_cfg.get("extra_points", 3) or 3)
        active_from_dt = now_utc + timedelta(minutes=delay_min)
        expires_at_dt = active_from_dt + timedelta(minutes=duration_min)
        active_from_iso = active_from_dt.isoformat()
        expires_at_iso = expires_at_dt.isoformat()
        t_name = teams[target_team_id]["display_name"]
        payload_obj = {"extra_points": extra_pts, "delay_start_min": delay_min}
        admin_only = False
        log_desc = f"{buyer_name} setzt Kopfgeld (+{extra_pts} Pkt.) auf {t_name} aus!"

        tz = ZoneInfo(config.get("timezone", "Europe/Berlin"))
        local_start = active_from_dt.astimezone(tz).strftime("%H:%M Uhr")
        pushes.append({
            "targets": [target_team_id],
            "event_type": "powerup_alarms",
            "title": "Kopfgeld auf euch aktiviert!",
            "body": f"Zählt ab {local_start} für {duration_min} Minuten (+{extra_pts} Extrapunkte für Fänger)!",
        })

    elif p_type == "catch_admin":
        extra_pts = int(p_cfg.get("extra_points", 3) or 3)
        payload_obj = {"extra_points": extra_pts, "duration_min": duration_min}
        admin_only = False
        log_desc = f"{buyer_name} aktiviert 'Catch the Admin' ({cost} Tokens = {duration_min} Min.)!"

    conn.execute(
        """
        INSERT INTO powerup_purchases (
            id, buyer_team_id, powerup_type, cost, target_team_id, target_stop,
            payload_json, created_at, active_from, expires_at, status, completed_at, acknowledged_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
        """,
        (
            purchase_id, team_id, p_type, cost, target_team_id, target_stop,
            json.dumps(payload_obj, ensure_ascii=False),
            now_iso, active_from_iso, expires_at_iso, status, completed_at_iso,
        ),
    )

    insert_action_log(
        conn,
        log_id=purchase_id,
        log_type="powerup",
        team_id=team_id,
        stop_name=target_stop,
        prey_id=target_team_id,
        timestamp=now_iso,
        actual_timestamp=now_iso,
        description=log_desc,
        admin_only=admin_only,
        metadata={"powerup_type": p_type, "cost": cost},
    )

    write_debug_log("powerups", {
        "event": "buy",
        "buyer": team_id,
        "type": p_type,
        "cost": cost,
        "target_team": target_team_id,
        "target_stop": target_stop,
    })

    resp_pl = dict(payload_obj)
    if p_type == "nextbike_flat_tire":
        resp_pl.pop("station", None)

    return {
        "success": True,
        "purchase_id": purchase_id,
        "powerup_type": p_type,
        "cost": cost,
        "expires_at": expires_at_iso,
        "payload": resp_pl,
        "message": response_msg_override or log_desc,
    }, 200, pushes


def acknowledge_powerup(
    conn: sqlite3.Connection,
    team_data: dict,
    purchase_id: str,
    response_val: str | None,
) -> tuple[dict, int, list[dict]]:
    team_id = team_data["id"]
    pr = conn.execute(
        "SELECT * FROM powerup_purchases WHERE id = ? AND target_team_id = ?",
        (purchase_id, team_id),
    ).fetchone()
    if not pr:
        return {"success": False, "error": "Alarm nicht gefunden."}, 404, []

    now_iso = datetime.now(timezone.utc).isoformat()
    p_type = pr["powerup_type"]
    pl = {}
    try:
        pl = json.loads(pr["payload_json"] or "{}")
    except Exception:
        pass

    t_name = team_data["display_name"]
    buyer_id = pr["buyer_team_id"]
    pushes: list[dict] = []

    if p_type == "force_exit":
        conn.execute(
            "UPDATE powerup_purchases SET acknowledged_at = ?, status = 'completed', completed_at = ? WHERE id = ?",
            (now_iso, now_iso, purchase_id),
        )
        insert_action_log(
            conn,
            log_id=str(uuid.uuid4()),
            log_type="system",
            team_id=team_id,
            timestamp=now_iso,
            description=f"{t_name} hat den Zwangsausstieg bestätigt.",
        )
        return {"success": True}, 200, pushes

    if p_type == "nextbike_flat_tire":
        if response_val not in ("bike_yes", "bike_no"):
            return {"success": False, "error": "Antwort 'bike_yes' oder 'bike_no' erwartet."}, 400, []
        pl["runner_response"] = response_val
        st_name = (pl.get("station") or {}).get("name", "Nextbike-Station")

        if response_val == "bike_yes":
            conn.execute(
                "UPDATE powerup_purchases SET acknowledged_at = ?, payload_json = ? WHERE id = ?",
                (now_iso, json.dumps(pl, ensure_ascii=False), purchase_id),
            )
            fb = f"Treffer! {t_name} muss zur Station '{st_name}'."
            if buyer_id:
                pushes.append({"targets": [buyer_id], "event_type": "powerup_alarms", "title": "Plattfuß-Treffer!", "body": fb})
            insert_action_log(
                conn,
                log_id=str(uuid.uuid4()),
                log_type="system",
                team_id=team_id,
                timestamp=now_iso,
                description=f"{t_name} bestätigt Fahrrad-Nutzung und fährt zur Station '{st_name}'.",
            )
            return {"success": True, "response": "bike_yes", "feedback": fb, "station": pl.get("station")}, 200, pushes
        else:
            conn.execute(
                "UPDATE powerup_purchases SET acknowledged_at = ?, status = 'completed', completed_at = ?, payload_json = ? WHERE id = ?",
                (now_iso, now_iso, json.dumps(pl, ensure_ascii=False), purchase_id),
            )
            if buyer_id:
                pushes.append({"targets": [buyer_id], "event_type": "powerup_alarms", "title": "Plattfuß verpufft", "body": f"{t_name} fährt kein Nextbike."})
            insert_action_log(
                conn,
                log_id=str(uuid.uuid4()),
                log_type="system",
                team_id=team_id,
                timestamp=now_iso,
                description=f"Plattfuß-Prüfung: {t_name} gibt an, kein Nextbike zu nutzen.",
                admin_only=True,
            )
            return {"success": True, "response": "bike_no"}, 200, pushes

    conn.execute("UPDATE powerup_purchases SET acknowledged_at = ? WHERE id = ?", (now_iso, purchase_id))
    return {"success": True}, 200, pushes


def get_powerup_diagnostics(conn: sqlite3.Connection) -> dict:
    config = get_config(conn)
    shop_cfg = merge_shop_config(config.get("powerup_shop"))
    teams = get_all_teams(conn, include_deactivated=True)
    expire_outdated_powerups(conn)

    total = conn.execute("SELECT COUNT(*) FROM powerup_purchases WHERE status != 'undone'").fetchone()[0]
    undone = conn.execute("SELECT COUNT(*) FROM powerup_purchases WHERE status = 'undone'").fetchone()[0]
    active_rows = conn.execute(
        "SELECT id, buyer_team_id, powerup_type, target_team_id, target_stop, expires_at FROM powerup_purchases WHERE status = 'active' ORDER BY created_at DESC"
    ).fetchall()

    active_list = []
    for r in active_rows:
        active_list.append({
            "id": r["id"],
            "buyer": teams[r["buyer_team_id"]]["display_name"] if r["buyer_team_id"] in teams else r["buyer_team_id"],
            "type": r["powerup_type"],
            "name": shop_cfg["catalog"].get(r["powerup_type"], {}).get("name", r["powerup_type"]),
            "target_team": teams[r["target_team_id"]]["display_name"] if r["target_team_id"] in teams else None,
            "target_stop": r["target_stop"],
            "expires_at": r["expires_at"],
        })

    return {
        "enabled": bool(shop_cfg.get("enabled", True)),
        "token_interval_sec": int(shop_cfg.get("token_interval_sec", 60)),
        "total_purchases": int(total),
        "undone_purchases": int(undone),
        "active_count": len(active_list),
        "active_powerups": active_list,
    }

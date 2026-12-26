"""Powerup & Token Engine supporting all 11 catcher powerups, cooldown scopes, limits, and endgame lock."""
from __future__ import annotations

import math
import random
import time

import pytz
from datetime import datetime

from catchme import config
from catchme.db.connection import db_session
from catchme.db.repositories import (
    game_repo,
    geo_repo,
    ledger_repo,
    powerup_repo,
    settings_repo,
    team_repo,
)
from catchme.services import (
    diagnostics_service,
    geo_service,
    nextbike_service,
    push_service,
    stops_service,
)


def parse_game_bounds(game_cfg: dict) -> tuple[float | None, float | None, float | None]:
    """Return (start_ts, end_ts, halftime_ts) in epoch seconds."""
    tz_name = game_cfg.get("timezone") or "Europe/Berlin"
    try:
        tz = pytz.timezone(tz_name)
    except Exception:
        tz = pytz.timezone("Europe/Berlin")

    def _parse(val: str) -> float | None:
        if not val or not str(val).strip():
            return None
        s = str(val).strip()
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = tz.localize(dt)
            return dt.timestamp()
        except Exception:
            return None

    start_ts = _parse(game_cfg.get("start_time", ""))
    end_ts = _parse(game_cfg.get("end_time", ""))
    halftime_ts = None
    if start_ts is not None and end_ts is not None and end_ts > start_ts:
        halftime_ts = start_ts + (end_ts - start_ts) / 2.0
    return start_ts, end_ts, halftime_ts


def compute_team_tokens(team_id: str, now: float | None = None, conn=None) -> dict:
    """Deterministically compute earned, spent, adjusted, and available tokens for a team."""
    ts = now if now is not None else time.time()
    game_cfg = settings_repo.get_setting("game_config", conn=conn)
    pu_cfg = settings_repo.get_setting("powerup_config", conn=conn)
    flags = settings_repo.get_setting("runtime_flags", conn=conn)
    start_ts, end_ts, halftime_ts = parse_game_bounds(game_cfg)

    interval = max(1, int(pu_cfg.get("token_interval_sec", 60)))
    offset_sec = max(0, int(pu_cfg.get("start_offset_min", 0))) * 60
    starting_tokens = max(0, int(pu_cfg.get("starting_tokens", 5)))
    halftime_behavior = pu_cfg.get("halftime_behavior", "freeze")

    # Determine window reset point
    reset_ts = 0.0
    swapped_at = float(flags.get("halftime_swapped_at") or 0.0)
    eff_halftime = swapped_at if swapped_at > 0 else halftime_ts
    past_halftime = bool(eff_halftime is not None and ts >= eff_halftime and game_cfg.get("halftime_swap", True))
    if halftime_behavior == "reset" and past_halftime and eff_halftime is not None:
        reset_ts = eff_halftime

    eff_start = (start_ts + offset_sec) if start_ts is not None else 0.0
    eff_end = min(ts, end_ts) if end_ts is not None else ts

    roles = team_repo.get_role_history(team_id, conn=conn)
    catcher_seconds = 0.0
    ever_catcher_in_window = False

    for seg in roles:
        if seg["role"] != "catcher":
            continue
        seg_start = max(float(seg["started_at"]), eff_start, reset_ts)
        seg_end = min(float(seg["ended_at"]) if seg["ended_at"] is not None else ts, eff_end)
        if seg_end > seg_start:
            ever_catcher_in_window = True
            catcher_seconds += (seg_end - seg_start)

    # Also handle starting_tokens if team is catcher and game hasn't exceeded start_offset yet
    if not ever_catcher_in_window:
        team = team_repo.get_team_by_id(team_id, conn=conn)
        if team and team["role"] == "catcher" and (start_ts is None or ts >= start_ts):
            ever_catcher_in_window = True

    earned_from_time = int(catcher_seconds // interval)
    base_grant = starting_tokens if ever_catcher_in_window else 0

    if reset_ts > 0:
        purchases = powerup_repo.list_purchases(buyer_team_id=team_id, since_ts=reset_ts, conn=conn)
        spent = sum(p["cost"] for p in purchases if p["status"] != "undone")
        adj_rows = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM token_adjustments WHERE team_id = ? AND is_undone = 0 AND created_at >= ?",
            (team_id, reset_ts),
        ).fetchone() if conn else _adj_sum_since(team_id, reset_ts)
        adjustments = int(adj_rows["s"] or 0)
    else:
        spent = powerup_repo.get_spent_tokens(team_id, conn=conn)
        adjustments = ledger_repo.get_token_adjustment_sum(team_id, conn=conn)

    available = max(0, base_grant + earned_from_time + adjustments - spent)

    next_token_in = None
    team = team_repo.get_team_by_id(team_id, conn=conn)
    if team and team["role"] == "catcher" and pu_cfg.get("enabled", True):
        if start_ts is not None and ts < start_ts + offset_sec:
            next_token_in = int(math.ceil((start_ts + offset_sec) - ts))
        elif end_ts is None or ts < end_ts:
            rem = interval - (catcher_seconds % interval)
            next_token_in = max(1, int(math.ceil(rem)))

    return {
        "available": available,
        "earned": base_grant + earned_from_time,
        "spent": spent,
        "adjustments": adjustments,
        "catcher_seconds": round(catcher_seconds, 1),
        "next_token_in_sec": next_token_in,
        "interval_sec": interval,
    }


def _adj_sum_since(team_id: str, since_ts: float):
    with db_session(write=False) as c:
        return c.execute(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM token_adjustments WHERE team_id = ? AND is_undone = 0 AND created_at >= ?",
            (team_id, since_ts),
        ).fetchone()


def _is_powerup_visible(key: str, game_cfg: dict, notif_cfg: dict, conn=None) -> tuple[bool, str]:
    if key == "nextbike_flat_tire":
        cities = notif_cfg.get("nextbike_cities") or []
        if not cities:
            return False, "Keine Nextbike-Städte konfiguriert"
    if key == "bonus_sabotage" and int(game_cfg.get("num_bonus_stops", 1)) <= 0:
        return False, "Keine Bonushaltestellen konfiguriert"
    if key == "catch_admin":
        if not game_cfg.get("share_admin_location", True):
            return False, "Admin-Standortfreigabe deaktiviert"
        admin_loc = geo_repo.get_location(config.ADMIN_LOCATION_ID, conn=conn)
        if not admin_loc:
            return False, "Kein Admin-GPS-Standort vorhanden"
    return True, ""


def _count_usage(team_id: str, powerup_type: str, pu_cfg: dict, halftime_ts: float | None, now: float, conn=None) -> int:
    limit_scope = pu_cfg.get("limit_scope", "per_phase")
    # catch_admin is always 1x per game
    if powerup_type == "catch_admin":
        limit_scope = "per_game"
    since_ts = None
    if limit_scope == "per_phase" and halftime_ts is not None and now >= halftime_ts:
        since_ts = halftime_ts
    rows = powerup_repo.list_purchases(
        buyer_team_id=team_id,
        powerup_type=powerup_type,
        since_ts=since_ts,
        conn=conn,
    )
    return sum(1 for r in rows if r["status"] != "undone")


def _cooldown_remaining(
    powerup_type: str,
    item_cfg: dict,
    buyer_id: str,
    target_team_id: str | None,
    target_stop: str | None,
    now: float,
    conn=None,
) -> int:
    cd = int(item_cfg.get("cooldown_sec", 0))
    if cd <= 0:
        return 0
    scope = item_cfg.get("cooldown_scope", "self")
    if scope == "global":
        rows = powerup_repo.list_purchases(powerup_type=powerup_type, conn=conn)
    elif scope == "target":
        if not target_team_id:
            return 0
        rows = powerup_repo.list_purchases(powerup_type=powerup_type, target_team_id=target_team_id, conn=conn)
    elif scope == "stop":
        if not target_stop:
            return 0
        rows = [
            r for r in powerup_repo.list_purchases(powerup_type=powerup_type, conn=conn)
            if r.get("target_stop") == target_stop
        ]
    else:
        rows = powerup_repo.list_purchases(buyer_team_id=buyer_id, powerup_type=powerup_type, conn=conn)

    valid = [r for r in rows if r["status"] != "undone"]
    if not valid:
        return 0
    latest = max(valid, key=lambda r: r["created_at"])
    rem = (float(latest["created_at"]) + cd) - now
    return max(0, int(math.ceil(rem)))


def get_shop_state_for_team(team_id: str, now: float | None = None, conn=None) -> dict:
    """Return token status, shop items with live availability/cooldown/limits, active effects, and radar stops."""
    ts = now if now is not None else time.time()
    powerup_repo.expire_due_purchases(now=ts, conn=conn)

    game_cfg = settings_repo.get_setting("game_config", conn=conn)
    pu_cfg = settings_repo.get_setting("powerup_config", conn=conn)
    notif_cfg = settings_repo.get_setting("notification_config", conn=conn)
    _, end_ts, halftime_ts = parse_game_bounds(game_cfg)
    endgame_lock_sec = max(0, int(pu_cfg.get("endgame_lock_min", 5))) * 60
    in_endgame = bool(end_ts is not None and (end_ts - ts) <= endgame_lock_sec)

    tokens = compute_team_tokens(team_id, now=ts, conn=conn)

    active_purchases = powerup_repo.list_purchases(statuses=["active"], conn=conn)
    my_active = [p for p in active_purchases if p["buyer_team_id"] == team_id]

    # Stops known via active radar (reveal_stops)
    radar_known_stops: dict[str, dict] = {}
    for p in my_active:
        if p["powerup_type"] == "reveal_stops":
            snap = (p.get("payload") or {}).get("snapshot") or {}
            for s in snap.get("active", []):
                radar_known_stops[s["name"]] = {**s, "is_bonus": False}
            for s in snap.get("bonus", []):
                radar_known_stops[s["name"]] = {**s, "is_bonus": True}

    items_out = []
    for key, meta in config.POWERUP_CATALOG.items():
        item_cfg = pu_cfg.get("items", {}).get(key, meta["default"])
        visible, vis_reason = _is_powerup_visible(key, game_cfg, notif_cfg, conn=conn)
        enabled = bool(pu_cfg.get("enabled", True)) and bool(item_cfg.get("enabled", True)) and visible
        cost = int(item_cfg.get("cost", meta["default"]["cost"]))
        limit = int(item_cfg.get("limit", meta["default"].get("limit", 1)))
        used = _count_usage(team_id, key, pu_cfg, halftime_ts, ts, conn=conn)
        cd_self = _cooldown_remaining(key, item_cfg, team_id, None, None, ts, conn=conn)
        locked_endgame = bool(item_cfg.get("endgame_lock", False)) and in_endgame

        disabled_reason = ""
        if not visible:
            disabled_reason = vis_reason
        elif not pu_cfg.get("enabled", True) or not item_cfg.get("enabled", True):
            disabled_reason = "Deaktiviert"
        elif locked_endgame:
            disabled_reason = f"Endspiel-Sperre (letzte {int(pu_cfg.get('endgame_lock_min', 5))} Min.)"
        elif limit > 0 and used >= limit:
            disabled_reason = f"Limit erreicht ({used}/{limit})"
        elif cd_self > 0:
            disabled_reason = f"Cooldown ({cd_self}s)"
        elif key == "catcher_stop" and any(p["powerup_type"] == "catcher_stop" for p in my_active):
            disabled_reason = "Bereits 1 Fänger-Mission aktiv"
        elif key == "stop_construction" and not radar_known_stops:
            disabled_reason = "Erfordert aktives Haltestellen-Radar"
        elif tokens["available"] < cost:
            disabled_reason = f"Zu wenig Tokens ({tokens['available']}/{cost})"

        items_out.append(
            {
                "key": key,
                "name": meta["name"],
                "icon": meta["icon"],
                "short_desc": meta["short_desc"],
                "visible": visible,
                "enabled": enabled,
                "cost": cost,
                "min_tokens": item_cfg.get("min_tokens"),
                "max_tokens": item_cfg.get("max_tokens"),
                "duration_sec": int(item_cfg.get("duration_sec", 0)),
                "cooldown_sec": int(item_cfg.get("cooldown_sec", 0)),
                "cooldown_scope": item_cfg.get("cooldown_scope", "self"),
                "cooldown_remaining": cd_self,
                "used": used,
                "limit": limit,
                "endgame_locked": locked_endgame,
                "can_buy": enabled and not disabled_reason,
                "disabled_reason": disabled_reason,
                "needs_target_team": meta["needs_target_team"],
                "needs_target_stop": meta["needs_target_stop"],
                "needs_custom_coords": meta["needs_custom_coords"],
                "needs_token_amount": meta["needs_token_amount"],
                "extra": item_cfg,
            }
        )

    return {
        "enabled": bool(pu_cfg.get("enabled", True)),
        "tokens": tokens,
        "items": items_out,
        "radar_known_stops": list(radar_known_stops.values()),
    }


def buy_powerup(
    buyer_team_id: str,
    powerup_type: str,
    target_team_id: str | None = None,
    target_stop: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    label: str | None = None,
    token_amount: int | None = None,
    now: float | None = None,
) -> dict:
    """Validate and execute a powerup purchase atomically."""
    if powerup_type not in config.POWERUP_CATALOG:
        raise ValueError("Unbekanntes Powerup.")

    ts = now if now is not None else time.time()
    meta = config.POWERUP_CATALOG[powerup_type]

    with db_session(write=True) as conn:
        powerup_repo.expire_due_purchases(now=ts, conn=conn)
        buyer = team_repo.get_team_by_id(buyer_team_id, conn=conn)
        if not buyer or buyer["deactivated"]:
            raise ValueError("Team nicht gefunden oder deaktiviert.")
        if buyer["role"] != "catcher":
            raise ValueError("Nur Fänger-Teams können Powerups kaufen.")

        game_cfg = settings_repo.get_setting("game_config", conn=conn)
        pu_cfg = settings_repo.get_setting("powerup_config", conn=conn)
        notif_cfg = settings_repo.get_setting("notification_config", conn=conn)
        if not pu_cfg.get("enabled", True):
            raise ValueError("Der Powerup-Shop ist deaktiviert.")

        item_cfg = pu_cfg.get("items", {}).get(powerup_type, meta["default"])
        if not item_cfg.get("enabled", True):
            raise ValueError(f"{meta['name']} ist deaktiviert.")

        visible, vis_reason = _is_powerup_visible(powerup_type, game_cfg, notif_cfg, conn=conn)
        if not visible:
            raise ValueError(vis_reason)

        start_ts, end_ts, halftime_ts = parse_game_bounds(game_cfg)
        endgame_lock_sec = max(0, int(pu_cfg.get("endgame_lock_min", 5))) * 60
        if item_cfg.get("endgame_lock", False) and end_ts is not None and (end_ts - ts) <= endgame_lock_sec:
            raise ValueError("Dieses Powerup ist in der Endspiel-Sperrzeit nicht mehr verfügbar.")

        # Limit check
        limit = int(item_cfg.get("limit", 0))
        used = _count_usage(buyer_team_id, powerup_type, pu_cfg, halftime_ts, ts, conn=conn)
        if limit > 0 and used >= limit:
            raise ValueError(f"Kauf-Limit für {meta['name']} erreicht ({used}/{limit}).")

        # Determine cost
        if powerup_type == "catch_admin":
            min_t = int(item_cfg.get("min_tokens", 5))
            max_t = int(item_cfg.get("max_tokens", 60))
            cost = int(token_amount if token_amount is not None else min_t)
            if cost < min_t or cost > max_t:
                raise ValueError(f"Token-Einsatz muss zwischen {min_t} und {max_t} liegen.")
        else:
            cost = int(item_cfg.get("cost", 0))

        tokens = compute_team_tokens(buyer_team_id, now=ts, conn=conn)
        if tokens["available"] < cost:
            raise ValueError(f"Nicht genug Tokens ({tokens['available']} vorhanden, {cost} benötigt).")

        # Validate target team if required
        target_team = None
        if meta["needs_target_team"]:
            if not target_team_id:
                raise ValueError("Bitte ein Ziel-Team auswählen.")
            target_team = team_repo.get_team_by_id(target_team_id, conn=conn)
            if not target_team or target_team["deactivated"] or target_team["role"] != "runner":
                raise ValueError("Ziel-Team muss ein aktives Läufer-Team sein.")

        # Cooldown check (including target/stop scopes)
        cd = _cooldown_remaining(powerup_type, item_cfg, buyer_team_id, target_team_id, target_stop, ts, conn=conn)
        if cd > 0:
            raise ValueError(f"Cooldown aktiv: noch {cd} Sekunden.")

        active_all = powerup_repo.list_purchases(statuses=["active"], conn=conn)
        my_active = [p for p in active_all if p["buyer_team_id"] == buyer_team_id]

        # Powerup-specific execution & payload construction
        duration_sec = int(item_cfg.get("duration_sec", 0))
        active_from = ts
        expires_at = (ts + duration_sec) if duration_sec > 0 else None
        status = "active" if duration_sec > 0 else "completed"
        payload: dict = {}
        push_jobs: list[dict] = []

        if powerup_type == "reveal_stops":
            parsed = stops_service.parse_dataset(game_cfg.get("active_dataset"))
            act_names = [r["stop_name"] for r in game_repo.get_active_stops(conn=conn)]
            bon_names = [r["stop_name"] for r in game_repo.get_bonus_stops(conn=conn)]
            payload["snapshot"] = {
                "active": [
                    {
                        "name": n,
                        "lat": parsed["stops"][n]["lat"],
                        "lon": parsed["stops"][n]["lon"],
                        "factor": parsed["stops"][n]["factor"],
                    }
                    for n in act_names if n in parsed["stops"]
                ],
                "bonus": [
                    {
                        "name": n,
                        "lat": parsed["stops"][n]["lat"],
                        "lon": parsed["stops"][n]["lon"],
                        "factor": parsed["stops"][n]["factor"],
                    }
                    for n in bon_names if n in parsed["stops"]
                ],
            }

        elif powerup_type == "catcher_stop":
            if any(p["powerup_type"] == "catcher_stop" for p in my_active):
                raise ValueError("Maximal 1 aktive Fänger-Mission gleichzeitig erlaubt.")
            if lat is None or lon is None:
                raise ValueError("Bitte Zielpunkt auf der Karte auswählen.")
            buyer_loc = geo_repo.get_location(buyer_team_id, conn=conn)
            max_age = int(item_cfg.get("max_gps_age_sec", 90))
            if not buyer_loc or (ts - float(buyer_loc["timestamp"])) > max_age:
                raise ValueError(f"Aktuelles GPS-Signal erforderlich (Alter ≤ {max_age}s).")
            min_dist = float(item_cfg.get("min_distance_m", 3000))
            dist = geo_service.haversine_m(float(buyer_loc["lat"]), float(buyer_loc["lon"]), float(lat), float(lon))
            if dist < min_dist:
                raise ValueError(f"Zielpunkt liegt im roten Sperrkreis ({int(dist)} m < {int(min_dist)} m).")
            payload = {
                "lat": float(lat),
                "lon": float(lon),
                "label": (label or "Fänger-Ziel").strip()[:80],
                "distance_at_purchase_m": round(dist, 1),
                "reward_points": float(item_cfg.get("reward_points", 10)),
            }

        elif powerup_type == "force_exit":
            status = "active"  # stays active until runner acknowledges
            expires_at = None
            payload = {
                "note": "Sofortiger Ausstieg an der nächsten Haltestelle! Ausnahme: Linien im 30-Min.-Takt oder seltener.",
                "requires_ack": True,
            }
            push_jobs.append(
                {
                    "title": "Zwangsausstieg!",
                    "body": f"{buyer['display_name']} hat einen Zwangsausstieg gegen euch ausgelöst!",
                    "category": "powerups",
                    "team_ids": [target_team_id],
                }
            )

        elif powerup_type == "nextbike_flat_tire":
            t_loc = geo_repo.get_location(target_team_id, conn=conn)
            if not t_loc:
                raise ValueError("Ziel-Läufer hat derzeit keinen bekannten GPS-Standort.")
            nb_data = nextbike_service.get_all_live_data()
            stations = nb_data.get("stations", [])
            min_d = float(item_cfg.get("min_dist_m", 250))
            max_d = float(item_cfg.get("max_dist_m", 1500))
            fb_d = float(item_cfg.get("fallback_dist_m", 3000))
            in_band = []
            fallback = []
            for st in stations:
                d = geo_service.haversine_m(float(t_loc["lat"]), float(t_loc["lon"]), st["lat"], st["lon"])
                if min_d <= d <= max_d:
                    in_band.append((st, d))
                elif min_d <= d <= fb_d:
                    fallback.append((st, d))
            pool = in_band or fallback
            if not pool:
                raise ValueError("Keine geeignete Nextbike-Station im Umkreis des Zielteams gefunden.")
            chosen_st, chosen_dist = random.choice(pool)
            status = "active"
            expires_at = None  # starts 10 min countdown once runner confirms riding a bike
            payload = {
                "station_uid": chosen_st["uid"],
                "station_name": chosen_st["name"],
                "station_lat": chosen_st["lat"],
                "station_lon": chosen_st["lon"],
                "distance_m": round(chosen_dist, 1),
                "confirmed_bike": None,
                "revealed_to_buyer": False,
                "requires_ack": True,
                "return_duration_sec": int(item_cfg.get("duration_sec", 600)),
                "lock_after_sec": int(item_cfg.get("lock_after_sec", 300)),
            }
            push_jobs.append(
                {
                    "title": "Plattfuß!",
                    "body": f"{buyer['display_name']} prüft, ob ihr ein Fahrrad nutzt. Bitte sofort im Team-Dashboard antworten!",
                    "category": "powerups",
                    "team_ids": [target_team_id],
                }
            )

        elif powerup_type == "telemetry_scan":
            payload = {"history_window_sec": int(item_cfg.get("history_window_sec", 360))}

        elif powerup_type == "catcher_alliance":
            payload = {}

        elif powerup_type == "bonus_sabotage":
            new_bonus = stops_service.reroll_bonus_stops(conn=conn, reason="bonus_sabotage")
            payload = {"new_bonus_stops": new_bonus}
            runners = [t["id"] for t in team_repo.list_teams(include_deactivated=False, conn=conn) if t["role"] == "runner"]
            if runners:
                push_jobs.append(
                    {
                        "title": "Bonus-Sabotage!",
                        "body": f"Neue Bonushaltestelle(n): {', '.join(new_bonus) if new_bonus else 'Aktualisiert'}",
                        "category": "stop_updates",
                        "team_ids": runners,
                    }
                )

        elif powerup_type == "stop_veto":
            t_loc = geo_repo.get_location(target_team_id, conn=conn)
            if not t_loc:
                raise ValueError("Ziel-Läufer hat derzeit keinen GPS-Standort.")
            parsed = stops_service.parse_dataset(game_cfg.get("active_dataset"))
            act_rows = game_repo.get_active_stops(conn=conn)
            candidates = [r["stop_name"] for r in act_rows if r["stop_name"] in parsed["stops"]]
            if not candidates:
                raise ValueError("Keine aktiven Haltestellen zum Tauschen vorhanden.")
            nearest_stop = min(
                candidates,
                key=lambda s: geo_service.haversine_m(
                    float(t_loc["lat"]),
                    float(t_loc["lon"]),
                    parsed["stops"][s]["lat"],
                    parsed["stops"][s]["lon"],
                ),
            )
            replacement = stops_service.draw_replacement_stop(parsed, extra_exclude={nearest_stop}, conn=conn)
            if not replacement:
                raise ValueError("Keine Ersatzhaltestelle im Pool verfügbar.")
            game_repo.remove_active_stop(nearest_stop, at_ts=ts, reason="stop_veto", conn=conn)
            game_repo.add_active_stop(replacement, at_ts=ts, reason="stop_veto", conn=conn)
            payload = {"removed_stop": nearest_stop, "added_stop": replacement}

        elif powerup_type == "stop_construction":
            if not target_stop:
                raise ValueError("Bitte eine durch dein aktives Radar bekannte Haltestelle auswählen.")
            known_names = set()
            for p in my_active:
                if p["powerup_type"] == "reveal_stops":
                    snap = (p.get("payload") or {}).get("snapshot") or {}
                    for s in snap.get("active", []) + snap.get("bonus", []):
                        known_names.add(s["name"])
            if target_stop not in known_names:
                raise ValueError("Haltestelle muss aus deinem aktuell aktiven Haltestellen-Radar stammen.")
            if any(p["powerup_type"] == "stop_construction" and p.get("target_stop") == target_stop for p in active_all):
                raise ValueError(f"'{target_stop}' ist bereits als Baustelle gesperrt.")
            payload = {"blocked_stop": target_stop}
            runners = [t["id"] for t in team_repo.list_teams(include_deactivated=False, conn=conn) if t["role"] == "runner"]
            if runners:
                push_jobs.append(
                    {
                        "title": "Haltestellen-Baustelle!",
                        "body": f"'{target_stop}' ist für {duration_sec // 60} Min. gesperrt!",
                        "category": "stop_updates",
                        "team_ids": runners,
                    }
                )

        elif powerup_type == "bounty":
            delay_sec = int(item_cfg.get("delay_sec", 300))
            active_from = ts + delay_sec
            expires_at = active_from + duration_sec
            payload = {
                "delay_sec": delay_sec,
                "reward_points": float(item_cfg.get("reward_points", 10)),
            }
            push_jobs.append(
                {
                    "title": "Kopfgeld ausgesetzt!",
                    "body": f"{buyer['display_name']} hat ein Kopfgeld auf euch ausgesetzt (Wertungsfenster startet in {delay_sec // 60} Min.)!",
                    "category": "powerups",
                    "team_ids": [target_team_id],
                }
            )

        elif powerup_type == "catch_admin":
            sec_per_token = int(item_cfg.get("sec_per_token", 60))
            dur = cost * sec_per_token
            status = "active"
            expires_at = ts + dur
            payload = {
                "token_amount": cost,
                "duration_sec": dur,
                "reward_points": float(item_cfg.get("reward_points", 15)),
            }

        purchase = powerup_repo.create_purchase(
            buyer_team_id=buyer_team_id,
            powerup_type=powerup_type,
            cost=cost,
            target_team_id=target_team_id,
            target_stop=target_stop,
            payload=payload,
            created_at=ts,
            active_from=active_from,
            expires_at=expires_at,
            status=status,
            conn=conn,
        )

        # Log purchase for admin visibility
        target_label = f" → {target_team['display_name']}" if target_team else (f" → {target_stop}" if target_stop else "")
        game_repo.create_action_log(
            team_id=buyer_team_id,
            action_type="powerup_purchase",
            visibility="admin_only",
            description=f"{buyer['display_name']} kauft Powerup '{meta['name']}' ({cost} Tokens){target_label}",
            submitted_at=ts,
            actual_at=ts,
            metadata={"purchase_id": purchase["id"], "powerup_type": powerup_type},
            conn=conn,
        )

    diagnostics_service.log_event(
        "powerups",
        f"Powerup gekauft: {buyer_team_id} -> {powerup_type} ({cost} Tokens)",
        {"purchase_id": purchase["id"], "target_team_id": target_team_id, "target_stop": target_stop},
    )
    for job in push_jobs:
        push_service.send_push_notification(**job)

    return purchase


def acknowledge_powerup_alert(purchase_id: int, team_id: str, bike_response: bool | None = None, now: float | None = None) -> dict:
    """Runner acknowledges force_exit or answers nextbike_flat_tire ('Ja/Nein')."""
    ts = now if now is not None else time.time()
    with db_session(write=True) as conn:
        p = powerup_repo.get_purchase(purchase_id, conn=conn)
        if not p or p["target_team_id"] != team_id:
            raise ValueError("Powerup-Alarm nicht gefunden.")

        payload = dict(p.get("payload") or {})
        if p["powerup_type"] == "force_exit":
            updated = powerup_repo.update_purchase(
                purchase_id,
                acknowledged_at=ts,
                completed_at=ts,
                status="completed",
                conn=conn,
            )
            return updated

        if p["powerup_type"] == "nextbike_flat_tire":
            if bike_response is None:
                raise ValueError("Bitte angeben, ob ihr ein Fahrrad nutzt (Ja/Nein).")
            payload["confirmed_bike"] = bool(bike_response)
            if bike_response:
                ret_dur = int(payload.get("return_duration_sec", 600))
                lock_dur = int(payload.get("lock_after_sec", 300))
                payload["revealed_to_buyer"] = True
                payload["lock_until"] = ts + ret_dur + lock_dur
                updated = powerup_repo.update_purchase(
                    purchase_id,
                    acknowledged_at=ts,
                    expires_at=ts + ret_dur,
                    status="active",
                    payload=payload,
                    conn=conn,
                )
            else:
                payload["revealed_to_buyer"] = False
                payload["admin_audit_note"] = "Läufer gab 'Nein, kein Fahrrad' an – Bitte per Geschwindigkeit prüfen."
                team = team_repo.get_team_by_id(team_id, conn=conn)
                game_repo.create_action_log(
                    team_id=team_id,
                    action_type="flat_tire_denied",
                    visibility="admin_only",
                    description=f"Plattfuß-Prüfhinweis: {team['display_name'] if team else team_id} antwortete 'Nein, kein Fahrrad'.",
                    submitted_at=ts,
                    actual_at=ts,
                    metadata={"purchase_id": purchase_id},
                    conn=conn,
                )
                updated = powerup_repo.update_purchase(
                    purchase_id,
                    acknowledged_at=ts,
                    completed_at=ts,
                    status="completed",
                    payload=payload,
                    conn=conn,
                )
            return updated

        raise ValueError("Dieses Powerup erfordert keine Quittierung.")


def get_blocked_stops_for_runners(now: float | None = None, conn=None) -> list[dict]:
    ts = now if now is not None else time.time()
    powerup_repo.expire_due_purchases(now=ts, conn=conn)
    active = powerup_repo.list_purchases(powerup_type="stop_construction", statuses=["active"], conn=conn)
    out = []
    for p in active:
        if p.get("target_stop") and (p.get("expires_at") is None or float(p["expires_at"]) > ts):
            out.append(
                {
                    "purchase_id": p["id"],
                    "stop_name": p["target_stop"],
                    "expires_at": p["expires_at"],
                    "remaining_sec": max(0, int((p["expires_at"] or ts) - ts)),
                }
            )
    return out


def get_active_bounty(hunter_id: str, prey_id: str, at_ts: float, conn=None) -> dict | None:
    """Return active bounty purchased by hunter_id on prey_id whose scoring window contains at_ts."""
    rows = powerup_repo.list_purchases(
        buyer_team_id=hunter_id,
        target_team_id=prey_id,
        powerup_type="bounty",
        conn=conn,
    )
    for r in rows:
        if r["status"] == "undone":
            continue
        af = float(r["active_from"])
        ex = float(r["expires_at"] or 0)
        if af <= at_ts <= ex:
            return r
    return None


def get_team_active_effects(team_id: str, role: str, now: float | None = None, conn=None) -> dict:
    """Return active powerup effects and telemetry overlays visible to `team_id` (respecting secrets!)."""
    ts = now if now is not None else time.time()
    powerup_repo.expire_due_purchases(now=ts, conn=conn)
    active = powerup_repo.list_purchases(statuses=["active"], conn=conn)
    all_teams = {t["id"]: t for t in team_repo.list_teams(include_deactivated=True, conn=conn)}
    locs = geo_repo.get_all_locations(conn=conn)

    outgoing = []
    incoming_alerts = []
    map_overlays = {
        "radar_stops": [],
        "catcher_mission": None,
        "telemetry_scans": [],
        "alliance_catchers": [],
        "admin_location": None,
        "flat_tire_station": None,
        "blocked_stops": get_blocked_stops_for_runners(now=ts, conn=conn),
    }

    for p in active:
        ptype = p["powerup_type"]
        payload = p.get("payload") or {}
        rem_sec = max(0, int((p["expires_at"] or ts) - ts)) if p.get("expires_at") else None

        if p["buyer_team_id"] == team_id and role == "catcher":
            eff = {
                "id": p["id"],
                "powerup_type": ptype,
                "name": config.POWERUP_CATALOG[ptype]["name"],
                "target_team_id": p["target_team_id"],
                "target_team_name": all_teams[p["target_team_id"]]["display_name"] if p["target_team_id"] in all_teams else None,
                "target_stop": p["target_stop"],
                "active_from": p["active_from"],
                "expires_at": p["expires_at"],
                "remaining_sec": rem_sec,
            }
            if ptype == "reveal_stops":
                snap = payload.get("snapshot") or {}
                map_overlays["radar_stops"].extend(snap.get("active", []) + [{**s, "is_bonus": True} for s in snap.get("bonus", [])])
            elif ptype == "catcher_stop":
                eff["mission"] = payload
                map_overlays["catcher_mission"] = {**payload, "purchase_id": p["id"], "expires_at": p["expires_at"]}
            elif ptype == "telemetry_scan" and p["target_team_id"]:
                win = int(payload.get("history_window_sec", 360))
                pts = geo_repo.get_location_history(p["target_team_id"], since_ts=ts - win, until_ts=ts, conn=conn)
                live = locs.get(p["target_team_id"])
                map_overlays["telemetry_scans"].append(
                    {
                        "team_id": p["target_team_id"],
                        "team_name": eff["target_team_name"],
                        "speed_kmh": round(float(live["speed"]) * 3.6, 1) if live else 0.0,
                        "course": float(live["course"]) if live else 0.0,
                        "points": [{"lat": pt["lat"], "lon": pt["lon"], "ts": pt["timestamp"]} for pt in pts[-120:]],
                    }
                )
            elif ptype == "catcher_alliance":
                for tid, t in all_teams.items():
                    if tid != team_id and not t["deactivated"] and t["role"] == "catcher" and tid in locs:
                        map_overlays["alliance_catchers"].append(
                            {
                                "team_id": tid,
                                "display_name": t["display_name"],
                                "lat": locs[tid]["lat"],
                                "lon": locs[tid]["lon"],
                                "timestamp": locs[tid]["timestamp"],
                            }
                        )
            elif ptype == "catch_admin":
                aloc = locs.get(config.ADMIN_LOCATION_ID)
                if aloc:
                    map_overlays["admin_location"] = {
                        "lat": aloc["lat"],
                        "lon": aloc["lon"],
                        "timestamp": aloc["timestamp"],
                        "expires_at": p["expires_at"],
                        "purchase_id": p["id"],
                    }
            elif ptype == "nextbike_flat_tire":
                # Station stays SECRET until runner confirms bike usage!
                if payload.get("revealed_to_buyer"):
                    eff["station"] = {
                        "name": payload.get("station_name"),
                        "lat": payload.get("station_lat"),
                        "lon": payload.get("station_lon"),
                    }
                    map_overlays["flat_tire_station"] = eff["station"]
            elif ptype == "bounty":
                eff["bounty_active_now"] = float(p["active_from"]) <= ts <= float(p["expires_at"] or 0)
                eff["starts_in_sec"] = max(0, int(float(p["active_from"]) - ts))
            outgoing.append(eff)

        if p["target_team_id"] == team_id and role == "runner":
            alert = {
                "id": p["id"],
                "powerup_type": ptype,
                "name": config.POWERUP_CATALOG[ptype]["name"],
                "buyer_name": all_teams[p["buyer_team_id"]]["display_name"] if p["buyer_team_id"] in all_teams else "Fänger",
                "acknowledged": p["acknowledged_at"] is not None,
                "expires_at": p["expires_at"],
                "remaining_sec": rem_sec,
            }
            if ptype == "force_exit":
                alert["note"] = payload.get("note", "")
                incoming_alerts.append(alert)
            elif ptype == "nextbike_flat_tire":
                alert["confirmed_bike"] = payload.get("confirmed_bike")
                if payload.get("confirmed_bike") is True:
                    alert["station"] = {
                        "name": payload.get("station_name"),
                        "lat": payload.get("station_lat"),
                        "lon": payload.get("station_lon"),
                        "distance_m": payload.get("distance_m"),
                    }
                    map_overlays["flat_tire_station"] = alert["station"]
                incoming_alerts.append(alert)
            elif ptype == "bounty":
                alert["bounty_active_now"] = float(p["active_from"]) <= ts <= float(p["expires_at"] or 0)
                alert["starts_in_sec"] = max(0, int(float(p["active_from"]) - ts))
                incoming_alerts.append(alert)

    return {
        "outgoing": outgoing,
        "incoming_alerts": incoming_alerts,
        "map_overlays": map_overlays,
    }


def expire_all_active_for_halftime(now: float | None = None, conn=None) -> int:
    ts = now if now is not None else time.time()
    sql = """
        UPDATE powerup_purchases
        SET status = 'expired', completed_at = COALESCE(completed_at, ?)
        WHERE status = 'active'
    """
    if conn is not None:
        return conn.execute(sql, (ts,)).rowcount
    with db_session(write=True) as c:
        return c.execute(sql, (ts,)).rowcount

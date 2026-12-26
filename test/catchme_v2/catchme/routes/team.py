"""Team-Dashboard, konsolidierter Live-Sync und Spieler-Aktionen."""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from flask import Blueprint, jsonify, render_template, request

from catchme.config import DEFAULT_PUSH_PREFERENCES, merge_shop_config
from catchme.db.connection import get_db
from catchme.db.repository import (
    get_action_logs,
    get_active_stops,
    get_all_teams,
    get_bonus_stops,
    get_config,
    get_pending_requests,
    get_team_by_slug,
)
from catchme.security import generate_team_slug, sanitize_display_text
from catchme.services.game_engine import (
    build_public_leaderboard,
    dispatch_queued_pushes,
    evaluate_and_advance_game_phase,
    execute_stop_catch,
    execute_team_catch,
)
from catchme.services.geo import (
    find_closest_stop_approach,
    find_closest_teams_approach,
    find_last_historical_visit,
    get_stop_active_since,
    parse_iso_utc,
)
from catchme.services.powerup_service import (
    expire_outdated_powerups,
    get_active_alarms_for_team,
    get_powerup_status_for_team,
)
from catchme.services.push_service import normalize_push_preferences
from catchme.services.stops_service import get_stops_snapshot
from catchme.services.telegram_service import send_telegram_msg
from catchme.services.traccar_service import trigger_traccar_sync_async

team_bp = Blueprint("team", __name__)


def _build_team_locations_payload(conn, team: dict, phase_info: dict) -> dict:
    config = get_config(conn)
    teams = get_all_teams(conn, include_deactivated=True)
    snap = get_stops_snapshot()
    now_utc = datetime.now(timezone.utc)
    expire_outdated_powerups(conn, now_utc)

    my_id = team["id"]
    my_role = team["role"]
    phase = phase_info["phase"]

    all_locs = {r["team_id"]: dict(r) for r in conn.execute("SELECT * FROM team_locations").fetchall()}
    active_pu_rows = conn.execute("SELECT * FROM powerup_purchases WHERE status = 'active'").fetchall()

    alliance_active = False
    catch_admin_active = False
    telemetry_targets: set[str] = set()
    blocked_stops = []
    active_own = []

    shop_cfg = merge_shop_config(config.get("powerup_shop"))
    route_hist_min = int(shop_cfg["catalog"].get("telemetry_scan", {}).get("route_history_min", 6) or 6)

    for pr in active_pu_rows:
        exp_dt = parse_iso_utc(pr["expires_at"]) if pr["expires_at"] else None
        if exp_dt and exp_dt <= now_utc:
            continue
        pl = {}
        try:
            pl = json.loads(pr["payload_json"] or "{}")
        except Exception:
            pass

        p_type = pr["powerup_type"]
        if pr["buyer_team_id"] == my_id and my_role == "fänger":
            rem_sec = int(max(0, (exp_dt - now_utc).total_seconds())) if exp_dt else None
            own_pl = dict(pl)
            if p_type == "nextbike_flat_tire" and own_pl.get("runner_response") != "bike_yes":
                own_pl.pop("station", None)
            active_own.append({
                "id": pr["id"],
                "powerup_type": p_type,
                "target_team_id": pr["target_team_id"],
                "target_stop": pr["target_stop"],
                "expires_at": pr["expires_at"],
                "remaining_sec": rem_sec,
                "payload": own_pl,
            })
            if p_type == "catcher_alliance":
                alliance_active = True
            elif p_type == "catch_admin":
                catch_admin_active = True
            elif p_type == "telemetry_scan" and pr["target_team_id"]:
                telemetry_targets.add(pr["target_team_id"])

        if p_type == "stop_construction" and pr["target_stop"]:
            blocked_stops.append({
                "stop": pr["target_stop"],
                "expires_at": pr["expires_at"],
                "remaining_sec": int(max(0, (exp_dt - now_utc).total_seconds())) if exp_dt else 0,
            })

    visible_locations = []
    catcher_sees_runners = my_role == "fänger" and phase in ("pre_game", "game", "post_game")

    for tid, loc in all_locs.items():
        td = teams.get(tid)
        if not td or td["deactivated"]:
            continue
        t_role = td["role"]
        is_self = tid == my_id
        if is_self or (catcher_sees_runners and t_role == "läufer") or (alliance_active and t_role == "fänger"):
            dt = parse_iso_utc(loc["updated_at"])
            visible_locations.append({
                "id": tid,
                "name": td["display_name"],
                "role": t_role,
                "lat": loc["lat"],
                "lon": loc["lon"],
                "updated_at": dt.timestamp() if dt else time.time(),
                "accuracy": loc["accuracy"],
                "is_self": is_self,
            })

    telemetry_scans = {}
    if my_role == "fänger" and telemetry_targets:
        since_iso = (now_utc - timedelta(minutes=route_hist_min)).isoformat()
        for t_tid in telemetry_targets:
            t_loc = all_locs.get(t_tid)
            pts = [
                {"lat": r["lat"], "lon": r["lon"], "ts": r["timestamp"]}
                for r in conn.execute(
                    "SELECT lat, lon, timestamp FROM location_history WHERE team_id = ? AND timestamp >= ? ORDER BY timestamp ASC",
                    (t_tid, since_iso),
                ).fetchall()
            ]
            spd_ms = t_loc["speed"] if (t_loc and t_loc["speed"] is not None) else None
            telemetry_scans[t_tid] = {
                "team_id": t_tid,
                "team_name": teams.get(t_tid, {}).get("display_name", t_tid),
                "route": pts,
                "speed_kmh": round(float(spd_ms) * 3.6, 1) if spd_ms is not None else None,
                "course": round(float(t_loc["course"]), 0) if (t_loc and t_loc["course"] is not None) else None,
                "updated_at": t_loc["updated_at"] if t_loc else None,
            }

    admin_location = None
    if my_role == "fänger" and catch_admin_active and config.get("share_admin_location"):
        adm = all_locs.get("__admin__")
        if adm and adm["lat"] is not None and adm["lon"] is not None:
            dt_adm = parse_iso_utc(adm["updated_at"])
            admin_location = {
                "id": "__admin__",
                "name": "Admin",
                "role": "admin",
                "lat": adm["lat"],
                "lon": adm["lon"],
                "updated_at": dt_adm.timestamp() if dt_adm else time.time(),
                "accuracy": adm["accuracy"],
            }

    gv_active = conn.execute(
        "SELECT 1 FROM geofence_violations WHERE team_id = ? AND violation_until IS NULL LIMIT 1",
        (my_id,),
    ).fetchone() is not None

    gps_warning = False
    missing_minutes = 0
    if phase in ("pre_game", "game") and my_role in ("läufer", "fänger") and not team["deactivated"]:
        my_loc = all_locs.get(my_id)
        if my_loc and my_loc["updated_at"]:
            last_dt = parse_iso_utc(my_loc["updated_at"])
            if last_dt:
                diff_sec = (now_utc - last_dt).total_seconds()
                if diff_sec >= 120:
                    gps_warning = True
                    missing_minutes = max(2, int(diff_sec // 60))
        else:
            start_dt = parse_iso_utc(phase_info.get("start_iso"))
            pre_dt = (start_dt - timedelta(minutes=5)) if start_dt else None
            if pre_dt:
                diff_sec = (now_utc - pre_dt).total_seconds()
                if diff_sec >= 120:
                    gps_warning = True
                    missing_minutes = max(2, int(diff_sec // 60))

    enable_gf = bool(config.get("enable_geofences", False))
    return {
        "success": True,
        "role": my_role,
        "phase": phase,
        "locations": visible_locations,
        "admin_location": admin_location,
        "telemetry_scans": telemetry_scans,
        "blocked_stops": blocked_stops if my_role == "läufer" else [],
        "active_alarms": get_active_alarms_for_team(conn, my_id, now_utc) if my_role == "läufer" else [],
        "active_own_powerups": active_own,
        "gps_warning": gps_warning,
        "missing_minutes": missing_minutes,
        "geofence_violation_active": gv_active,
        "geofence_outer": snap["geofence_outer"] if enable_gf else [],
        "geofence_exclusion": snap["geofence_exclusion"] if enable_gf else [],
    }


@team_bp.route("/team/<slug>")
def team_dashboard(slug: str):
    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
        team = get_team_by_slug(conn, slug)
        if not team:
            return "Team nicht gefunden", 404

        config = get_config(conn)
        teams = get_all_teams(conn, include_deactivated=False)
        leaderboard = build_public_leaderboard(conn)
        all_logs = get_action_logs(conn, include_admin_only=False, limit=150)
        pending = get_pending_requests(conn)

        prow = conn.execute(
            "SELECT preferences_json FROM push_subscriptions WHERE team_id = ? ORDER BY updated_at DESC LIMIT 1",
            (team["id"],),
        ).fetchone()
        push_prefs = normalize_push_preferences(prow["preferences_json"] if prow else DEFAULT_PUSH_PREFERENCES)

    dispatch_queued_pushes(phase_info["pushes"])

    tid = team["id"]
    laeufer_teams = [{"id": k, "name": v["display_name"]} for k, v in teams.items() if v["role"] == "läufer" and k != tid]
    faenger_teams = [{"id": k, "name": v["display_name"]} for k, v in teams.items() if v["role"] == "fänger" and k != tid]
    team_log = [e for e in all_logs if e["team"] == tid or e["hunter"] == tid or e["prey"] == tid or e["type"] == "system"]
    my_pending = [r for r in pending if (r["type"] == "stop" and r["team"] == tid) or (r["type"] == "catch" and r["reporter"] == tid)]
    open_opp = [r for r in pending if r["type"] == "catch" and (r["prey"] == tid or r["hunter"] == tid) and r["reporter"] != tid]
    shop_cfg = merge_shop_config(config.get("powerup_shop"))

    return render_template(
        "team.html",
        team_id=tid,
        team_name=team["display_name"],
        role=team["role"],
        next_role=team["next_role"],
        slug=slug,
        laeufer_teams=laeufer_teams,
        faenger_teams=faenger_teams,
        leaderboard=leaderboard,
        log=team_log,
        phase=phase_info["phase"],
        start_time=phase_info["start_iso"],
        end_time=phase_info["end_iso"],
        mid_time=phase_info["mid_iso"],
        now_time=phase_info["now_iso"],
        enable_swap=bool(config.get("enable_mid_game_swap", True)),
        roles_swapped=phase_info["roles_swapped"],
        is_deactivated=team["deactivated"],
        points_stop_reached=config.get("points_stop_reached", 2),
        my_pending_requests=my_pending,
        open_opponent_catches=open_opp,
        nextbike_enabled=bool(config.get("nextbike_cities")),
        push_preferences=push_prefs,
        powerup_shop_enabled=bool(shop_cfg.get("enabled", True)),
    )


@team_bp.route("/api/team/<slug>/sync")
def api_team_sync(slug: str):
    """Konsolidierter Live-Sync-Endpunkt: bündelt Standorte, Haltestellen, Ticker, Anfragen & Powerups in 1 Request."""
    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
        team = get_team_by_slug(conn, slug)
        if not team:
            return jsonify({"success": False, "error": "Team nicht gefunden"}), 404

        config = get_config(conn)
        snap = get_stops_snapshot()
        stops_map = snap["stops_data"]
        loc_data = _build_team_locations_payload(conn, team, phase_info)
        leaderboard = build_public_leaderboard(conn)
        public_log = get_action_logs(conn, include_admin_only=False, limit=150)
        pending = get_pending_requests(conn)
        powerup_status = get_powerup_status_for_team(conn, team, phase_info)

        tid = team["id"]
        pts_base = config.get("points_stop_reached", 2)
        active_stops_out = []
        if team["role"] == "läufer" and phase_info["phase"] in ("pre_game", "game", "post_game"):
            for name in get_active_stops(conn):
                if name in stops_map:
                    f = stops_map[name]["factor"]
                    active_stops_out.append({
                        "name": name,
                        "lat": stops_map[name]["lat"],
                        "lon": stops_map[name]["lon"],
                        "factor": f,
                        "points": round(f * pts_base, 2),
                    })

        my_pending = [r for r in pending if (r["type"] == "stop" and r["team"] == tid) or (r["type"] == "catch" and r["reporter"] == tid)]
        open_opp = [r for r in pending if r["type"] == "catch" and (r["prey"] == tid or r["hunter"] == tid) and r["reporter"] != tid]
        bonus_stops = get_bonus_stops(conn)

    dispatch_queued_pushes(phase_info["pushes"])

    return jsonify({
        "success": True,
        "now_time": phase_info["now_iso"],
        "phase": phase_info["phase"],
        "role": team["role"],
        "next_role": team["next_role"],
        "roles_swapped": phase_info["roles_swapped"],
        "deactivated": team["deactivated"],
        "locations_state": loc_data,
        "active_stops": active_stops_out,
        "bonus_stops": bonus_stops,
        "leaderboard": leaderboard,
        "action_log": public_log,
        "my_pending_requests": my_pending,
        "open_opponent_catches": open_opp,
        "powerups": powerup_status,
    })


@team_bp.route("/api/team_locations")
def api_team_locations():
    slug = request.args.get("slug")
    if not slug:
        return jsonify({"success": False, "error": "Slug fehlt"}), 400
    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
        team = get_team_by_slug(conn, slug)
        if not team:
            return jsonify({"success": False, "error": "Team nicht gefunden"}), 404
        payload = _build_team_locations_payload(conn, team, phase_info)
    dispatch_queued_pushes(phase_info["pushes"])
    return jsonify(payload)


@team_bp.route("/api/request_stop", methods=["POST"])
def request_stop():
    data = request.get_json(silent=True) or {}
    slug = data.get("slug")
    stop_name = data.get("stop")
    if not slug or not stop_name:
        return jsonify({"success": False, "error": "Daten unvollständig."}), 400

    msg_telegram = None
    pushes: list[dict] = []
    response_msg = f'Anfrage für "{stop_name}" erfolgreich gesendet.'

    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
        pushes.extend(phase_info["pushes"])
        phase = phase_info["phase"]
        if phase not in ("game", "post_game"):
            return jsonify({"success": False, "error": "Einträge sind nur während des aktiven Spiels oder kurz danach möglich!"}), 403

        team = get_team_by_slug(conn, slug)
        if not team:
            return jsonify({"success": False, "error": "Team ungültig."}), 400
        if team["deactivated"]:
            return jsonify({"success": False, "error": "Dein Team ist deaktiviert."}), 403

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        expire_outdated_powerups(conn, now_utc)
        is_late = phase == "post_game"
        team_id = team["id"]
        is_cm = False
        pu_id = None
        mission_created_dt = None

        if team["role"] == "läufer":
            if stop_name not in set(get_active_stops(conn)):
                return jsonify({"success": False, "error": "Haltestelle nicht mehr aktiv oder ungültig."}), 400
            blk = conn.execute(
                "SELECT expires_at FROM powerup_purchases WHERE powerup_type = 'stop_construction' AND target_stop = ? AND status = 'active' AND (expires_at IS NULL OR expires_at > ?) LIMIT 1",
                (stop_name, now_iso),
            ).fetchone()
            if blk:
                exp_dt = parse_iso_utc(blk["expires_at"]) if blk["expires_at"] else None
                rem_sec = int(max(0, (exp_dt - now_utc).total_seconds())) if exp_dt else 0
                rem_m, rem_s = divmod(rem_sec, 60)
                return jsonify({
                    "success": False,
                    "error": f"Haltestelle '{stop_name}' ist durch eine Baustelle blockiert (noch {rem_m}:{rem_s:02d} Min.)!",
                }), 403
        elif team["role"] == "fänger":
            cm = conn.execute(
                "SELECT id, created_at FROM powerup_purchases WHERE buyer_team_id = ? AND powerup_type = 'catcher_stop' AND target_stop = ? AND status = 'active' AND (expires_at IS NULL OR expires_at > ?) ORDER BY created_at DESC LIMIT 1",
                (team_id, stop_name, now_iso),
            ).fetchone()
            if not cm:
                return jsonify({"success": False, "error": "Nur Läufer (oder Fänger mit aktiver Mission) können diese Haltestelle melden!"}), 403
            is_cm = True
            pu_id = cm["id"]
            mission_created_dt = parse_iso_utc(cm["created_at"])
        else:
            return jsonify({"success": False, "error": "Nur Läufer können Haltestellen eintragen!"}), 403

        config = get_config(conn)
        stops_map = get_stops_snapshot()["stops_data"]
        display_name = team["display_name"]

        if config.get("auto_approve_stops", False):
            radius_m = float(config.get("stop_radius_meters", 75))
            eff_since = (mission_created_dt or (now_utc - timedelta(minutes=30))) if is_cm else (get_stop_active_since(conn, stop_name, team_id) or (now_utc - timedelta(hours=3)))
            w_start_5m = max(now_utc - timedelta(minutes=5), eff_since)

            min_dist, closest_iso = find_closest_stop_approach(conn, stops_map, team_id, stop_name, w_start_5m, now_utc)
            if min_dist is not None and min_dist <= radius_m:
                conn.execute("DELETE FROM pending_requests WHERE type = 'stop' AND team_id = ? AND stop_name = ?", (team_id, stop_name))
                _, stop_pushes = execute_stop_catch(
                    conn,
                    stop_name=stop_name,
                    team_id=team_id,
                    is_late=is_late,
                    submitted_ts=now_iso,
                    actual_ts=closest_iso,
                    auto_approved=True,
                    is_catcher_mission=is_cm,
                    powerup_purchase_id=pu_id,
                )
                pushes.extend(stop_pushes)
                msg_telegram = f"AUTO-GPS-FREIGABE: Team '{display_name}' hat '{stop_name}' ({int(min_dist)} m) automatisch gutgeschrieben bekommen."
                response_msg = f"Haltestelle '{stop_name}' wurde per GPS automatisch bestätigt und gutgeschrieben!"
            else:
                hist_end = now_utc - timedelta(minutes=5)
                hist_dist, hist_iso = (None, None)
                if eff_since < hist_end:
                    hist_dist, hist_iso = find_last_historical_visit(conn, stops_map, team_id, stop_name, eff_since, hist_end, radius_m)

                existing = conn.execute(
                    "SELECT id FROM pending_requests WHERE type = 'stop' AND team_id = ? AND stop_name = ?",
                    (team_id, stop_name),
                ).fetchone()

                if hist_dist is not None and hist_iso:
                    if existing:
                        conn.execute(
                            "UPDATE pending_requests SET detected_actual_timestamp = ?, detected_distance = ?, gps_check_until = NULL, notified_admin = 1, is_catcher_mission = ?, powerup_purchase_id = ? WHERE id = ?",
                            (hist_iso, round(hist_dist, 1), 1 if is_cm else 0, pu_id, existing["id"]),
                        )
                    else:
                        conn.execute(
                            """
                            INSERT INTO pending_requests (
                                id, type, team_id, stop_name, created_at, is_late, gps_check_until,
                                notified_admin, detected_actual_timestamp, detected_distance,
                                is_catcher_mission, powerup_purchase_id
                            ) VALUES (?, 'stop', ?, ?, ?, ?, NULL, 1, ?, ?, ?, ?)
                            """,
                            (str(uuid.uuid4()), team_id, stop_name, now_iso, 1 if is_late else 0, hist_iso, round(hist_dist, 1), 1 if is_cm else 0, pu_id),
                        )
                    msg_telegram = f"VERZÖGERTE ANFRAGE: Team '{display_name}' war an '{stop_name}' ({int(hist_dist)} m) – liegt Spielleiter vor."
                    response_msg = f"Anfrage für '{stop_name}' eingereicht. Ein früherer Besuch vor Ort wurde erkannt und liegt dem Spielleiter vor."
                else:
                    until_iso = (now_utc + timedelta(minutes=1)).isoformat()
                    if existing:
                        conn.execute(
                            "UPDATE pending_requests SET gps_check_until = ?, created_at = ?, is_late = ?, is_catcher_mission = ?, powerup_purchase_id = ? WHERE id = ?",
                            (until_iso, now_iso, 1 if is_late else 0, 1 if is_cm else 0, pu_id, existing["id"]),
                        )
                    else:
                        conn.execute(
                            """
                            INSERT INTO pending_requests (
                                id, type, team_id, stop_name, created_at, is_late, gps_check_until,
                                notified_admin, is_catcher_mission, powerup_purchase_id
                            ) VALUES (?, 'stop', ?, ?, ?, ?, ?, 0, ?, ?)
                            """,
                            (str(uuid.uuid4()), team_id, stop_name, now_iso, 1 if is_late else 0, until_iso, 1 if is_cm else 0, pu_id),
                        )
                    response_msg = f"Anfrage für '{stop_name}' eingereicht. Noch kein GPS-Punkt im {int(radius_m)}m-Radius – wird 1 Minute automatisch weitergeprüft."
        else:
            existing = conn.execute(
                "SELECT id FROM pending_requests WHERE type = 'stop' AND team_id = ? AND stop_name = ?",
                (team_id, stop_name),
            ).fetchone()
            if not existing:
                conn.execute(
                    """
                    INSERT INTO pending_requests (
                        id, type, team_id, stop_name, created_at, is_late, notified_admin,
                        is_catcher_mission, powerup_purchase_id
                    ) VALUES (?, 'stop', ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (str(uuid.uuid4()), team_id, stop_name, now_iso, 1 if is_late else 0, 1 if is_cm else 0, pu_id),
                )
                msg_telegram = f"NEUE ANFRAGE: Team '{display_name}' möchte Haltestelle '{stop_name}' eintragen lassen."
            else:
                response_msg = f'Anfrage für "{stop_name}" liegt bereits zur Prüfung vor.'

    dispatch_queued_pushes(pushes)
    if msg_telegram:
        send_telegram_msg(msg_telegram)
    return jsonify({"success": True, "message": response_msg})


@team_bp.route("/api/report_catch", methods=["POST"])
def report_catch():
    data = request.get_json(silent=True) or {}
    reporter_slug = data.get("reporter_slug")
    hunter_id = data.get("hunter")
    prey_id = data.get("prey")

    pushes: list[dict] = []
    msg_telegram = None

    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
        pushes.extend(phase_info["pushes"])
        phase = phase_info["phase"]
        if phase not in ("game", "post_game"):
            return jsonify({"success": False, "error": "Fänge können nur während des aktiven Spiels oder kurz danach gemeldet werden!"}), 403

        reporter = get_team_by_slug(conn, reporter_slug or "")
        teams = get_all_teams(conn, include_deactivated=True)
        if not reporter or not hunter_id or not prey_id or hunter_id not in teams or prey_id not in teams:
            return jsonify({"success": False, "error": "Ungültige Team-Daten übermittelt."}), 400
        if hunter_id == prey_id:
            return jsonify({"success": False, "error": "Ein Team kann sich nicht selbst fangen."}), 400
        if reporter["deactivated"]:
            return jsonify({"success": False, "error": "Dein Team ist deaktiviert."}), 403

        rep_id = reporter["id"]
        is_late = phase == "post_game"
        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        mid_dt = parse_iso_utc(phase_info.get("mid_iso"))

        matching = conn.execute(
            "SELECT * FROM pending_requests WHERE type = 'catch' AND hunter_id = ? AND prey_id = ? AND reporter_id != ? LIMIT 1",
            (hunter_id, prey_id, rep_id),
        ).fetchone()

        if matching:
            conn.execute("DELETE FROM pending_requests WHERE id = ?", (matching["id"],))
            actual_ts = find_closest_teams_approach(conn, hunter_id, prey_id, ref_dt=now_utc)
            _, catch_pushes = execute_team_catch(
                conn,
                hunter_id=hunter_id,
                prey_id=prey_id,
                is_late=is_late,
                submitted_ts=matching["created_at"] or now_iso,
                actual_ts=actual_ts,
            )
            pushes.extend(catch_pushes)
            msg_telegram = f"BEIDSEITIG BESTÄTIGT: '{teams[hunter_id]['display_name']}' hat '{teams[prey_id]['display_name']}' gefangen."
            result = {"success": True, "message": "Beidseitig bestätigt! Der Fang wurde sofort eingetragen."}
        else:
            valid_roles = teams[hunter_id]["role"] == "fänger" and teams[prey_id]["role"] == "läufer"
            if not valid_roles and phase_info["roles_swapped"] and mid_dt and (now_utc - mid_dt).total_seconds() <= 300:
                if teams[hunter_id]["role"] == "läufer" and teams[prey_id]["role"] == "fänger":
                    valid_roles = True
            if not valid_roles:
                return jsonify({"success": False, "error": "Ungültige Rollen! Bitte App neu laden (ggf. gab es einen Rollentausch)."}), 400

            recent = conn.execute(
                "SELECT timestamp FROM action_logs WHERE type = 'catch' AND hunter_id = ? AND prey_id = ? AND undone_at IS NULL ORDER BY timestamp DESC LIMIT 1",
                (hunter_id, prey_id),
            ).fetchone()
            if recent:
                last_dt = parse_iso_utc(recent["timestamp"])
                if last_dt and (now_utc - last_dt).total_seconds() < 300:
                    return jsonify({"success": True, "message": "Fang wurde bereits vor kurzem registriert!"})

            dup = conn.execute(
                "SELECT id FROM pending_requests WHERE type = 'catch' AND hunter_id = ? AND prey_id = ? AND reporter_id = ?",
                (hunter_id, prey_id, rep_id),
            ).fetchone()
            if not dup:
                conn.execute(
                    """
                    INSERT INTO pending_requests (
                        id, type, reporter_id, hunter_id, prey_id, created_at, is_late, notified_admin
                    ) VALUES (?, 'catch', ?, ?, ?, ?, ?, 1)
                    """,
                    (str(uuid.uuid4()), rep_id, hunter_id, prey_id, now_iso, 1 if is_late else 0),
                )
                other_id = prey_id if rep_id == hunter_id else hunter_id
                pushes.append({
                    "targets": [other_id],
                    "event_type": "catch_events",
                    "title": "Fang-Bestätigung angefragt",
                    "body": f"{reporter['display_name']} meldet: {teams[hunter_id]['display_name']} hat {teams[prey_id]['display_name']} gefangen. Bitte bestätigen!",
                })
                msg_telegram = f"NEUE FANG-ANFRAGE: '{reporter['display_name']}' meldet Fang '{teams[hunter_id]['display_name']}' -> '{teams[prey_id]['display_name']}'."
            result = {"success": True, "message": "Anfrage gesendet. Warte auf Bestätigung der Gegenseite oder der Spielleitung."}

    dispatch_queued_pushes(pushes)
    if msg_telegram:
        send_telegram_msg(msg_telegram)
    return jsonify(result)


@team_bp.route("/api/undo_request", methods=["POST"])
def api_undo_request():
    data = request.get_json(silent=True) or {}
    slug = data.get("slug")
    req_id = data.get("request_id")
    if not slug or not req_id:
        return jsonify({"success": False, "error": "Slug oder Request-ID fehlt."}), 400

    with get_db(write=True) as conn:
        team = get_team_by_slug(conn, slug)
        if not team:
            return jsonify({"success": False, "error": "Team nicht gefunden."}), 404
        req = conn.execute("SELECT * FROM pending_requests WHERE id = ?", (req_id,)).fetchone()
        if not req:
            return jsonify({"success": False, "error": "Anfrage nicht gefunden oder bereits bearbeitet."}), 404
        tid = team["id"]
        allowed = (req["type"] == "stop" and req["team_id"] == tid) or (req["type"] == "catch" and req["reporter_id"] == tid)
        if not allowed:
            return jsonify({"success": False, "error": "Nicht berechtigt."}), 403
        conn.execute("DELETE FROM pending_requests WHERE id = ?", (req_id,))

    return jsonify({"success": True})


@team_bp.route("/api/update_team_profile", methods=["POST"])
def api_update_team_profile():
    data = request.get_json(silent=True) or {}
    slug = data.get("slug")
    new_name = sanitize_display_text(data.get("new_name"), max_len=40)
    new_pin_raw = data.get("new_pin")

    if not slug:
        return jsonify({"success": False, "error": "Slug fehlt."}), 400
    if not new_name:
        return jsonify({"success": False, "error": "Teamname darf nicht leer sein."}), 400

    with get_db(write=True) as conn:
        team = get_team_by_slug(conn, slug)
        if not team:
            return jsonify({"success": False, "error": "Team nicht gefunden."}), 404
        old_pin = team["pin"]
        new_pin = sanitize_display_text(new_pin_raw, max_len=20) if (new_pin_raw is not None and str(new_pin_raw).strip()) else old_pin
        new_slug = generate_team_slug(team["id"], new_pin)

        conn.execute(
            "UPDATE teams SET display_name = ?, pin = ?, slug = ? WHERE id = ?",
            (new_name, new_pin, new_slug, team["id"]),
        )

    trigger_traccar_sync_async()
    return jsonify({"success": True, "new_slug": new_slug, "pin_changed": old_pin != new_pin})

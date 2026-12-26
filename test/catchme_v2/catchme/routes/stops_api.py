"""Haltestellen-, Datensatz- und GTFS-Such-APIs."""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from flask import Blueprint, jsonify, request

from catchme.db.connection import get_db
from catchme.db.repository import (
    get_active_stops,
    get_bonus_stops,
    get_config,
    get_setting,
    get_team_by_slug,
)
from catchme.security import extract_admin_slug_from_request, is_valid_admin_slug
from catchme.services.game_engine import evaluate_and_advance_game_phase
from catchme.services.geo import parse_iso_utc
from catchme.services.powerup_service import expire_outdated_powerups
from catchme.services.stops_service import (
    get_available_datasets,
    get_stops_snapshot,
    load_active_stops_data,
    read_dataset_raw,
    save_dataset_raw,
    search_gtfs,
)
from catchme.workers.background import check_game_gps_rules

stops_bp = Blueprint("stops_api", __name__)


@stops_bp.route("/api/stops")
def api_stops():
    slug = request.args.get("slug")
    if not slug:
        return jsonify({"error": "Slug fehlt"}), 400

    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=False)
        team = get_team_by_slug(conn, slug)
        if not team:
            return jsonify({"error": "Team nicht gefunden"}), 404
        if team["role"] != "läufer":
            return jsonify({"error": "Nicht berechtigt"}), 403
        if phase_info["phase"] not in ("pre_game", "game", "post_game"):
            return jsonify({"error": "Haltestellen sind noch nicht freigeschaltet"}), 403

        config = get_config(conn)
        snap = get_stops_snapshot()
        stops_map = snap["stops_data"]
        base_pts = config.get("points_stop_reached", 2)

        stops_out = []
        for name in get_active_stops(conn):
            if name in stops_map:
                f = stops_map[name]["factor"]
                stops_out.append({
                    "name": name,
                    "lat": stops_map[name]["lat"],
                    "lon": stops_map[name]["lon"],
                    "factor": f,
                    "points": round(f * base_pts, 2),
                    "points_stop_reached": base_pts,
                    "reached": False,
                })

        now_utc = datetime.now(timezone.utc)
        expire_outdated_powerups(conn, now_utc)
        blocked = []
        for r in conn.execute(
            "SELECT target_stop, expires_at FROM powerup_purchases WHERE powerup_type = 'stop_construction' AND status = 'active' AND (expires_at IS NULL OR expires_at > ?)",
            (now_utc.isoformat(),),
        ).fetchall():
            exp_dt = parse_iso_utc(r["expires_at"]) if r["expires_at"] else None
            blocked.append({
                "stop": r["target_stop"],
                "expires_at": r["expires_at"],
                "remaining_sec": int(max(0, (exp_dt - now_utc).total_seconds())) if exp_dt else 0,
            })

        bonus_stops = get_bonus_stops(conn)

    enable_gf = bool(config.get("enable_geofences", False))
    return jsonify({
        "stops": stops_out,
        "bonus_stops": bonus_stops,
        "blocked_stops": blocked,
        "points_stop_reached": base_pts,
        "geofence_outer": snap["geofence_outer"] if enable_gf else [],
        "geofence_exclusion": snap["geofence_exclusion"] if enable_gf else [],
    })


@stops_bp.route("/api/all_stops")
def api_all_stops():
    admin_slug = request.args.get("admin_slug")
    slug = request.args.get("slug")
    replay_param = request.args.get("replay")

    with get_db(write=False) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=False)
        config = get_config(conn)
        allowed = False
        if is_valid_admin_slug(admin_slug):
            allowed = True
        elif slug:
            team = get_team_by_slug(conn, slug)
            if team and (team["role"] == "fänger" or (team["role"] == "läufer" and phase_info["phase"] in ("pre_game", "game", "post_game"))):
                allowed = True
        elif replay_param == "1":
            now_dt = parse_iso_utc(phase_info["now_iso"])
            mid_dt = parse_iso_utc(phase_info["mid_iso"]) if phase_info["mid_iso"] else None
            is_second_half = bool(mid_dt and now_dt and now_dt >= mid_dt)
            if phase_info["phase"] in ("post_game", "finished") or (phase_info["phase"] == "game" and is_second_half):
                allowed = True

    if not allowed:
        return jsonify({"error": "Zugriff verweigert"}), 403

    base_pts = config.get("points_stop_reached", 2)
    stops_map = get_stops_snapshot()["stops_data"]
    return jsonify([
        {
            "name": name,
            "lat": info["lat"],
            "lon": info["lon"],
            "factor": info["factor"],
            "points": round(info["factor"] * base_pts, 2),
            "points_stop_reached": base_pts,
        }
        for name, info in stops_map.items()
    ])


@stops_bp.route("/api/stop_datasets")
def api_stop_datasets():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"error": "Zugriff verweigert"}), 403
    return jsonify(get_available_datasets())


@stops_bp.route("/api/stop_dataset/<path:filename>")
def api_stop_dataset(filename: str):
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"error": "Zugriff verweigert"}), 403
    data = read_dataset_raw(filename)
    if data is None:
        return jsonify({"error": "Datensatz nicht gefunden oder ungültiger Dateiname."}), 404
    return jsonify(data)


@stops_bp.route("/api/save_stop_dataset", methods=["POST"])
def api_save_stop_dataset():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

    req = request.get_json(silent=True) or {}
    filename = str(req.get("filename") or "").strip()
    payload = req.get("data") or req.get("stops") or req.get("dataset")
    ok, safe_or_err, count = save_dataset_raw(filename, payload)
    if not ok:
        return jsonify({"success": False, "error": safe_or_err}), 400

    with get_db(write=False) as conn:
        active_ds = get_setting(conn, "active_stops_dataset", "Braunschweig.json")
    if safe_or_err == active_ds:
        load_active_stops_data(safe_or_err)
        threading.Thread(target=check_game_gps_rules, daemon=True).start()

    return jsonify({"success": True, "filename": safe_or_err, "count": count})


@stops_bp.route("/api/search_gtfs", methods=["POST"])
def api_search_gtfs():
    if not is_valid_admin_slug(extract_admin_slug_from_request()):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    req = request.get_json(silent=True) or {}
    results, err = search_gtfs(
        stadt=str(req.get("stadt") or ""),
        stadtteil=str(req.get("stadtteil") or ""),
        name=str(req.get("name") or ""),
    )
    if err:
        return jsonify({"error": err, "results": []}), 404
    return jsonify(results)

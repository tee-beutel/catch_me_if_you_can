"""Admin console, settings, branding/logos, team management, manual actions, and cascading undo."""
from __future__ import annotations

import hashlib
import json
import time

from flask import Blueprint, jsonify, make_response, render_template, request, url_for

from catchme import config
from catchme.db.repositories import game_repo, geo_repo, powerup_repo, settings_repo, team_repo
from catchme.security import require_admin_slug
from catchme.services import (
    game_service,
    logo_service,
    nextbike_service,
    powerup_service,
    push_service,
    scoring_service,
    stops_service,
    telegram_service,
    traccar_service,
)

bp = Blueprint("admin", __name__)
admin_only = require_admin_slug(settings_repo.get_admin_slug)


@bp.route("/adminconsole-<admin_slug>")
@admin_only
def admin_console(admin_slug: str):
    vapid = push_service.get_vapid_config()
    return render_template("admin.html", admin_slug=admin_slug, vapid_public_key=vapid["public_key"])


@bp.route("/adminconsole-<admin_slug>/settings")
@admin_only
def admin_settings(admin_slug: str):
    all_cfg = settings_repo.get_all_settings()
    branding = logo_service.resolve_branding_slots()
    datasets = stops_service.list_datasets()
    teams = team_repo.list_teams(include_deactivated=True)
    sizing = stops_service.get_effective_sizing()
    tg_masked = telegram_service.get_masked_telegram_config()
    return render_template(
        "settings.html",
        admin_slug=admin_slug,
        game_cfg=all_cfg["game_config"],
        pu_cfg=all_cfg["powerup_config"],
        branding=branding,
        notif_cfg=all_cfg["notification_config"],
        tg_masked=tg_masked,
        powerup_catalog=config.POWERUP_CATALOG,
        datasets=datasets,
        teams=teams,
        sizing=sizing,
    )


@bp.route("/adminconsole-<admin_slug>/replay")
@admin_only
def admin_replay(admin_slug: str):
    return render_template("replay.html", is_admin=True, admin_slug=admin_slug)


@bp.route("/api/admin/<admin_slug>/sync")
@admin_only
def api_admin_sync(admin_slug: str):
    now = time.time()
    page = max(1, int(request.args.get("page", 1)))
    per_page = 20

    phase = game_service.get_phase_info(now=now)
    game_cfg = settings_repo.get_setting("game_config")
    parsed = stops_service.parse_dataset(game_cfg.get("active_dataset"))
    teams = team_repo.list_teams(include_deactivated=True)
    team_map = {t["id"]: t for t in teams}
    locs = geo_repo.get_all_locations()
    scores = scoring_service.get_leaderboard(now)
    score_map = {s["team_id"]: s["score"] for s in scores}
    active_powerups = powerup_repo.list_purchases(statuses=["active"])
    powerup_repo.expire_due_purchases(now=now)

    # Pending requests
    pending = game_repo.list_pending_requests(status="pending")
    pending_out = []
    for req in pending:
        pending_out.append(
            {
                **req,
                "team_name": team_map[req["team_id"]]["display_name"] if req["team_id"] in team_map else req["team_id"],
                "target_team_name": team_map[req["target_team_id"]]["display_name"] if req["target_team_id"] in team_map else req["target_team_id"],
            }
        )

    # Team details with telemetry, outages, geofence violations, tokens & active powerups
    outages = geo_repo.list_gps_outages()
    violations = geo_repo.list_geofence_violations()
    all_logs_for_stops, _ = game_repo.list_action_logs(include_undone=False, limit=300, offset=0)

    teams_out = []
    for t in teams:
        tid = t["id"]
        loc = locs.get(tid)
        t_outages = [o for o in outages if o["team_id"] == tid]
        t_viol = [v for v in violations if v["team_id"] == tid]
        t_stops = [
            (lg.get("metadata") or {}).get("stop_name")
            for lg in all_logs_for_stops
            if lg["team_id"] == tid and lg["action_type"] == "stop_reached"
        ]
        tok = powerup_service.compute_team_tokens(tid, now=now) if not t["deactivated"] else {"available": 0}
        t_pu = [
            {
                "id": p["id"],
                "name": config.POWERUP_CATALOG[p["powerup_type"]]["name"],
                "remaining_sec": max(0, int((p["expires_at"] or now) - now)) if p["expires_at"] else None,
            }
            for p in active_powerups
            if p["buyer_team_id"] == tid
        ]
        teams_out.append(
            {
                "id": tid,
                "display_name": t["display_name"],
                "pin": t["pin"],
                "slug": t["slug"],
                "team_url": url_for("team.team_dashboard", slug=t["slug"]),
                "role": t["role"],
                "deactivated": t["deactivated"],
                "score": score_map.get(tid, 0.0),
                "tokens": tok,
                "active_powerups": t_pu,
                "reached_stops": [s for s in t_stops if s],
                "outages": t_outages[:10],
                "geofence_violations": t_viol[:10],
                "has_open_outage": any(o["ended_at"] is None for o in t_outages),
                "has_open_violation": any(v["ended_at"] is None for v in t_viol),
                "location": {
                    "lat": loc["lat"],
                    "lon": loc["lon"],
                    "timestamp": loc["timestamp"],
                    "age_sec": round(now - float(loc["timestamp"]), 1),
                    "speed_kmh": round(float(loc["speed"]) * 3.6, 1),
                    "course": loc["course"],
                    "altitude": loc["altitude"],
                    "accuracy": loc["accuracy"],
                    "battery_level": loc["battery_level"],
                    "charge": loc["charge"],
                    "motion": loc["motion"],
                }
                if loc
                else None,
            }
        )

    active_stops = []
    for r in game_repo.get_active_stops():
        s = parsed["stops"].get(r["stop_name"])
        if s:
            active_stops.append({**s, "is_bonus": False})
    for r in game_repo.get_bonus_stops():
        s = parsed["stops"].get(r["stop_name"])
        if s:
            active_stops.append({**s, "is_bonus": True})

    logs_page, total_logs = game_repo.list_action_logs(
        visibility=None,
        include_undone=True,
        limit=per_page,
        offset=(page - 1) * per_page,
    )

    admin_loc = locs.get(config.ADMIN_LOCATION_ID)
    payload = {
        "phase": phase,
        "teams": teams_out,
        "pending_requests": pending_out,
        "active_stops": active_stops,
        "all_stops": list(parsed["stops"].values()),
        "geofence": parsed["geofence"],
        "admin_location": admin_loc,
        "history": {
            "items": logs_page,
            "page": page,
            "per_page": per_page,
            "total": total_logs,
            "total_pages": max(1, (total_logs + per_page - 1) // per_page),
        },
        "links": {
            "admin_console": url_for("admin.admin_console", admin_slug=admin_slug),
            "settings": url_for("admin.admin_settings", admin_slug=admin_slug),
            "stop_config": url_for("stops.stop_config_page", admin_slug=admin_slug),
            "replay": url_for("admin.admin_replay", admin_slug=admin_slug),
            "debug": url_for("debug.debug_console", admin_slug=admin_slug),
        },
    }

    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    etag = '"' + hashlib.sha256(encoded).hexdigest()[:20] + '"'
    if request.headers.get("If-None-Match") == etag:
        resp = make_response("", 304)
        resp.headers["ETag"] = etag
        return resp
    payload["state_hash"] = etag.strip('"')
    resp = make_response(jsonify(payload), 200)
    resp.headers["ETag"] = etag
    return resp


@bp.route("/api/admin/<admin_slug>/requests/<int:req_id>", methods=["POST"])
@admin_only
def api_admin_handle_request(admin_slug: str, req_id: int):
    data = request.get_json(silent=True) or {}
    decision = str(data.get("decision") or "").strip()
    res = game_service.process_pending_request_action(req_id, decision, actor="admin")
    return jsonify({"ok": True, **res})


@bp.route("/api/admin/<admin_slug>/manual_stop", methods=["POST"])
@admin_only
def api_admin_manual_stop(admin_slug: str):
    data = request.get_json(silent=True) or {}
    res = game_service.admin_manual_stop(str(data.get("team_id") or ""), str(data.get("stop_name") or ""))
    return jsonify({"ok": True, **res})


@bp.route("/api/admin/<admin_slug>/manual_catch", methods=["POST"])
@admin_only
def api_admin_manual_catch(admin_slug: str):
    data = request.get_json(silent=True) or {}
    res = game_service.admin_manual_catch(str(data.get("hunter_id") or ""), str(data.get("prey_id") or ""))
    return jsonify({"ok": True, **res})


@bp.route("/api/admin/<admin_slug>/manual_points", methods=["POST"])
@admin_only
def api_admin_manual_points(admin_slug: str):
    data = request.get_json(silent=True) or {}
    res = game_service.admin_manual_points(
        str(data.get("team_id") or ""),
        float(data.get("points") or 0),
        str(data.get("reason") or ""),
    )
    return jsonify({"ok": True, **res})


@bp.route("/api/admin/<admin_slug>/manual_tokens", methods=["POST"])
@admin_only
def api_admin_manual_tokens(admin_slug: str):
    data = request.get_json(silent=True) or {}
    adj_id = game_service.admin_manual_tokens(
        str(data.get("team_id") or ""),
        int(data.get("amount") or 0),
        str(data.get("reason") or ""),
    )
    return jsonify({"ok": True, "adjustment_id": adj_id})


@bp.route("/api/admin/<admin_slug>/undo/<int:action_id>", methods=["POST"])
@admin_only
def api_admin_undo(admin_slug: str, action_id: int):
    res = game_service.undo_action_cascading(action_id)
    return jsonify({"ok": True, **res})


@bp.route("/api/admin/<admin_slug>/draw_stops", methods=["POST"])
@admin_only
def api_admin_draw_stops(admin_slug: str):
    data = request.get_json(silent=True) or {}
    clear_history = bool(data.get("clear_history", False))
    drawn = stops_service.draw_initial_stops(clear_history=clear_history, reason="admin_draw")
    return jsonify({"ok": True, **drawn})


@bp.route("/api/admin/<admin_slug>/halftime_swap", methods=["POST"])
@admin_only
def api_admin_halftime_swap(admin_slug: str):
    res = game_service.perform_halftime_swap(force=True)
    return jsonify({"ok": True, **res})


@bp.route("/api/admin/<admin_slug>/reset_game", methods=["POST"])
@admin_only
def api_admin_reset_game(admin_slug: str):
    data = request.get_json(silent=True) or {}
    keep = bool(data.get("keep_teams_and_settings", True))
    game_service.reset_game_data(keep_teams_and_settings=keep)
    return jsonify({"ok": True})


@bp.route("/api/admin/<admin_slug>/settings", methods=["GET", "POST"])
@admin_only
def api_admin_settings(admin_slug: str):
    if request.method == "GET":
        all_cfg = settings_repo.get_all_settings()
        all_cfg["notification_config"].pop("telegram_bot_token", None)
        all_cfg["notification_config"].pop("telegram_recipients", None)
        all_cfg["notification_config"]["telegram_masked"] = telegram_service.get_masked_telegram_config()
        all_cfg["branding_resolved"] = logo_service.resolve_branding_slots()
        all_cfg["sizing"] = stops_service.get_effective_sizing()
        return jsonify(all_cfg)

    data = request.get_json(silent=True) or {}
    if "game_config" in data and isinstance(data["game_config"], dict):
        settings_repo.update_setting("game_config", data["game_config"])
    if "powerup_config" in data and isinstance(data["powerup_config"], dict):
        settings_repo.update_setting("powerup_config", data["powerup_config"])
    if "branding_config" in data and isinstance(data["branding_config"], dict):
        settings_repo.update_setting("branding_config", data["branding_config"])
    if "notification_config" in data and isinstance(data["notification_config"], dict):
        nc = dict(data["notification_config"])
        # Never overwrite secret token with blank or masked placeholder
        tok = str(nc.get("telegram_bot_token") or "")
        if not tok or "•" in tok or tok.startswith("*"):
            nc.pop("telegram_bot_token", None)
        nc.pop("telegram_recipients", None)
        settings_repo.update_setting("notification_config", nc)

    return jsonify({"ok": True, "sizing": stops_service.get_effective_sizing()})


@bp.route("/api/admin/<admin_slug>/teams", methods=["GET", "POST"])
@admin_only
def api_admin_teams(admin_slug: str):
    if request.method == "GET":
        return jsonify({"teams": team_repo.list_teams(include_deactivated=True)})

    data = request.get_json(silent=True) or {}
    name = str(data.get("display_name") or "").strip()
    pin = str(data.get("pin") or "").strip()
    role = str(data.get("role") or "").strip()
    if not name or not pin:
        return jsonify({"error": "Teamname und PIN erforderlich."}), 400
    if role not in ("", "runner", "catcher"):
        return jsonify({"error": "Ungültige Rolle."}), 400
    team = team_repo.create_team(display_name=name, pin=pin, role=role)
    traccar_service.sync_devices()
    return jsonify({"ok": True, "team": team})


@bp.route("/api/admin/<admin_slug>/teams/<team_id>", methods=["PATCH", "DELETE"])
@admin_only
def api_admin_team_item(admin_slug: str, team_id: str):
    if request.method == "DELETE":
        ok = team_repo.delete_team(team_id)
        traccar_service.sync_devices()
        return jsonify({"ok": ok})

    data = request.get_json(silent=True) or {}
    if "role" in data and data["role"] in ("", "runner", "catcher"):
        team_repo.set_team_role(team_id, data["role"])
    updated = team_repo.update_team(
        team_id,
        display_name=data.get("display_name"),
        pin=data.get("pin"),
        deactivated=data.get("deactivated"),
    )
    if not updated:
        return jsonify({"error": "Team nicht gefunden."}), 404
    traccar_service.sync_devices()
    return jsonify({"ok": True, "team": updated})


@bp.route("/api/admin/<admin_slug>/teams/<team_id>/regenerate_slug", methods=["POST"])
@admin_only
def api_admin_regenerate_slug(admin_slug: str, team_id: str):
    updated = team_repo.regenerate_team_slug(team_id)
    if not updated:
        return jsonify({"error": "Team nicht gefunden."}), 404
    return jsonify({"ok": True, "team": updated})


@bp.route("/api/admin/<admin_slug>/logos", methods=["GET", "POST"])
@admin_only
def api_admin_logos(admin_slug: str):
    if request.method == "GET":
        return jsonify(logo_service.resolve_branding_slots())
    file_obj = request.files.get("file")
    saved = logo_service.save_uploaded_logo(file_obj)
    return jsonify({"ok": True, "uploaded": saved, "branding": logo_service.resolve_branding_slots()})


@bp.route("/api/admin/<admin_slug>/telegram/recipients", methods=["POST", "PATCH", "DELETE"])
@admin_only
def api_admin_telegram_recipients(admin_slug: str):
    data = request.get_json(silent=True) or {}
    if request.method == "POST":
        name = str(data.get("name") or "").strip()
        chat_id = str(data.get("chat_id") or "").strip()
        if not chat_id:
            return jsonify({"error": "Chat-ID erforderlich."}), 400
        recs = telegram_service.add_recipient(name, chat_id)
        return jsonify({"ok": True, "recipients": recs})
    if request.method == "PATCH":
        recs = telegram_service.rename_recipient(str(data.get("uid") or ""), str(data.get("name") or ""))
        return jsonify({"ok": True, "recipients": recs})
    recs = telegram_service.delete_recipient(str(data.get("uid") or ""))
    return jsonify({"ok": True, "recipients": recs})

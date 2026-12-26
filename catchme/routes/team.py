"""Team dashboard view, PWA manifest, consolidated team sync, and team actions."""
from __future__ import annotations

import hashlib
import json
import time

from flask import Blueprint, abort, jsonify, make_response, render_template, request, url_for

from catchme.config import PUSH_CATEGORIES
from catchme.db.repositories import game_repo, geo_repo, settings_repo, team_repo
from catchme.services import (
    game_service,
    geo_service,
    logo_service,
    nextbike_service,
    powerup_service,
    push_service,
    scoring_service,
    stops_service,
    traccar_service,
)

bp = Blueprint("team", __name__)


def _require_team(slug: str) -> dict:
    team = team_repo.get_team_by_slug(slug)
    if not team or team["deactivated"]:
        abort(404)
    return team


def _build_traccar_connect_url(team_id: str) -> str:
    routing = settings_repo.get_setting("url_routing_config")
    mode = routing.get("traccar_url_mode", "auto")
    if mode == "manual" and routing.get("manual_traccar_url"):
        return str(routing["manual_traccar_url"]).strip()
    scheme = request.headers.get("X-Forwarded-Proto", request.scheme)
    host = request.headers.get("X-Forwarded-Host", request.host).split(":")[0]
    return f"{scheme}://{host}:5055"


@bp.route("/team/<slug>")
def team_dashboard(slug: str):
    team = _require_team(slug)
    vapid = push_service.get_vapid_config()
    return render_template(
        "team.html",
        team=team,
        push_categories=PUSH_CATEGORIES,
        vapid_public_key=vapid["public_key"],
        traccar_server_url=_build_traccar_connect_url(team["id"]),
    )


@bp.route("/team/<slug>/manifest.json")
def team_manifest(slug: str):
    team = _require_team(slug)
    branding = logo_service.resolve_branding_slots()
    icon_src = url_for("static", filename=branding["logo_app_icon"]) if branding.get("logo_app_icon") else ""
    icons = [{"src": icon_src, "sizes": "192x192", "type": "image/png"}] if icon_src else []
    manifest = {
        "name": f"Catch Me — {team['display_name']}",
        "short_name": team["display_name"][:16],
        "start_url": url_for("team.team_dashboard", slug=slug),
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#049EAB",
        "icons": icons,
    }
    resp = make_response(jsonify(manifest), 200)
    resp.headers["Content-Type"] = "application/manifest+json; charset=utf-8"
    return resp


@bp.route("/api/team/<slug>/sync")
def api_team_sync(slug: str):
    team = _require_team(slug)
    now = time.time()
    tid = team["id"]

    phase = game_service.get_phase_info(now=now)
    game_cfg = settings_repo.get_setting("game_config")
    parsed = stops_service.parse_dataset(game_cfg.get("active_dataset"))
    teams = team_repo.list_teams(include_deactivated=False)
    team_names = {t["id"]: t["display_name"] for t in teams}
    locs = geo_repo.get_all_locations()

    my_loc = locs.get(tid)
    gps_age_sec = round(now - float(my_loc["timestamp"]), 1) if my_loc else None
    gps_warning = None
    if phase["phase"] == "game":
        if gps_age_sec is None or gps_age_sec >= 300:
            gps_warning = {"level": "danger", "age_sec": gps_age_sec, "message": "Kein GPS-Signal seit ≥ 5 Minuten!"}
        elif gps_age_sec >= 120:
            gps_warning = {"level": "warning", "age_sec": gps_age_sec, "message": "GPS-Signal älter als 2 Minuten!"}

    open_geo = geo_repo.list_geofence_violations(team_id=tid, only_open=True)

    # Stops visible to runner (active + bonus) vs catcher (hidden unless radar)
    effects = powerup_service.get_team_active_effects(tid, team["role"], now=now)
    blocked_names = {b["stop_name"]: b for b in effects["map_overlays"]["blocked_stops"]}

    visible_stops = []
    if team["role"] == "runner":
        for r in game_repo.get_active_stops():
            s = parsed["stops"].get(r["stop_name"])
            if s:
                blk = blocked_names.get(r["stop_name"])
                visible_stops.append(
                    {
                        **s,
                        "is_bonus": False,
                        "blocked": bool(blk),
                        "blocked_remaining_sec": blk["remaining_sec"] if blk else 0,
                    }
                )
        for r in game_repo.get_bonus_stops():
            s = parsed["stops"].get(r["stop_name"])
            if s:
                blk = blocked_names.get(r["stop_name"])
                visible_stops.append(
                    {
                        **s,
                        "is_bonus": True,
                        "blocked": bool(blk),
                        "blocked_remaining_sec": blk["remaining_sec"] if blk else 0,
                    }
                )

    # Pending requests relevant to this team
    all_pending = game_repo.list_pending_requests(status="pending")
    my_outgoing_requests = []
    incoming_confirmations = []
    for req in all_pending:
        item = {
            "id": req["id"],
            "request_type": req["request_type"],
            "team_id": req["team_id"],
            "team_name": team_names.get(req["team_id"], req["team_id"]),
            "target_team_id": req["target_team_id"],
            "target_team_name": team_names.get(req["target_team_id"], req["target_team_id"]) if req["target_team_id"] else None,
            "stop_name": req["stop_name"],
            "submitted_at": req["submitted_at"],
            "gps_note": req["gps_note"],
            "gps_verified": req["gps_verified"],
        }
        is_requester = (
            (req["request_type"] == "catch" and ((req["team_id"] == tid and req["confirmed_by_requester"]) or (req["target_team_id"] == tid and req["confirmed_by_target"])))
            or (req["request_type"] != "catch" and req["team_id"] == tid)
        )
        is_counterpart = req["request_type"] == "catch" and (
            (req["team_id"] == tid and not req["confirmed_by_requester"])
            or (req["target_team_id"] == tid and not req["confirmed_by_target"])
        )
        if is_counterpart:
            incoming_confirmations.append(item)
        elif is_requester:
            my_outgoing_requests.append(item)

    # Catchable/selectable opponent teams (respect 5m post-halftime grace window too)
    opponents = []
    for other in teams:
        if other["id"] == tid:
            continue
        if other["role"] != team["role"] and other["role"]:
            opponents.append({"id": other["id"], "display_name": other["display_name"], "role": other["role"]})

    shop = powerup_service.get_shop_state_for_team(tid, now=now) if team["role"] == "catcher" else None
    leaderboard = scoring_service.get_leaderboard()
    logs, _ = game_repo.list_action_logs(visibility="public", include_undone=False, limit=40, offset=0)

    all_catalog_stops = [
        {"name": s["name"], "lat": s["lat"], "lon": s["lon"], "factor": s["factor"]}
        for s in parsed["stops"].values()
    ]

    payload = {
        "team": {
            "id": team["id"],
            "display_name": team["display_name"],
            "role": team["role"],
            "slug": team["slug"],
        },
        "phase": phase,
        "gps": {
            "own": {
                "lat": my_loc["lat"],
                "lon": my_loc["lon"],
                "timestamp": my_loc["timestamp"],
                "speed_kmh": round(float(my_loc["speed"]) * 3.6, 1),
                "accuracy": my_loc["accuracy"],
                "battery_level": my_loc["battery_level"],
                "age_sec": gps_age_sec,
            }
            if my_loc
            else None,
            "warning": gps_warning,
            "geofence_violations": open_geo,
        },
        "geofence": parsed["geofence"],
        "stop_radius_meters": float(game_cfg.get("stop_radius_meters", 100)),
        "visible_stops": visible_stops,
        "all_catalog_stops": all_catalog_stops if team["role"] == "runner" else [],
        "opponents": opponents,
        "outgoing_requests": my_outgoing_requests,
        "incoming_confirmations": incoming_confirmations,
        "effects": effects,
        "shop": shop,
        "leaderboard": leaderboard,
        "logs": [
            {
                "id": lg["id"],
                "team_id": lg["team_id"],
                "action_type": lg["action_type"],
                "description": lg["description"],
                "actual_at": lg["actual_at"],
                "is_late": lg["is_late"],
            }
            for lg in logs
        ],
        "nextbike_configured": len(nextbike_service.get_configured_cities()) > 0,
        "traccar_url": _build_traccar_connect_url(tid),
    }

    # Quantize timers softly or hash exact state; keep ETag deterministic on stable fields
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


@bp.route("/api/team/<slug>/claim_stop", methods=["POST"])
def api_claim_stop(slug: str):
    team = _require_team(slug)
    data = request.get_json(silent=True) or {}
    stop_name = str(data.get("stop_name") or "").strip()
    if not stop_name:
        return jsonify({"error": "Bitte eine Haltestelle auswählen."}), 400
    res = game_service.submit_stop_claim(team["id"], stop_name)
    return jsonify({"ok": True, **res})


@bp.route("/api/team/<slug>/claim_catch", methods=["POST"])
def api_claim_catch(slug: str):
    team = _require_team(slug)
    data = request.get_json(silent=True) or {}
    other_id = str(data.get("other_team_id") or "").strip()
    if not other_id:
        return jsonify({"error": "Bitte ein anderes Team auswählen."}), 400
    res = game_service.submit_catch_claim(team["id"], other_id)
    return jsonify({"ok": True, **res})


@bp.route("/api/team/<slug>/request/<int:req_id>/action", methods=["POST"])
def api_team_request_action(slug: str, req_id: int):
    team = _require_team(slug)
    data = request.get_json(silent=True) or {}
    decision = str(data.get("decision") or "").strip()
    req = game_repo.get_pending_request(req_id)
    if not req:
        return jsonify({"error": "Anfrage nicht gefunden."}), 404
    if team["id"] not in (req["team_id"], req["target_team_id"]):
        return jsonify({"error": "Keine Berechtigung für diese Anfrage."}), 403
    if decision == "cancel" and req["team_id"] != team["id"] and req["target_team_id"] != team["id"]:
        return jsonify({"error": "Nur Beteiligte können abbrechen."}), 403
    res = game_service.process_pending_request_action(req_id, decision, actor=team["id"])
    return jsonify({"ok": True, **res})


@bp.route("/api/team/<slug>/profile", methods=["POST"])
def api_team_profile(slug: str):
    team = _require_team(slug)
    data = request.get_json(silent=True) or {}
    new_name = data.get("display_name")
    new_pin = data.get("pin")
    if new_name is not None and not str(new_name).strip():
        return jsonify({"error": "Teamname darf nicht leer sein."}), 400
    if new_pin is not None and len(str(new_pin).strip()) < 3:
        return jsonify({"error": "PIN muss mindestens 3 Zeichen haben."}), 400
    updated = team_repo.update_team(team["id"], display_name=new_name, pin=new_pin)
    traccar_service.sync_devices()
    return jsonify({"ok": True, "team": updated})

"""Powerup shop endpoints for catcher buying, runner acknowledgements, mission & admin-catch claims."""
from __future__ import annotations

from flask import Blueprint, abort, jsonify, request

from catchme.db.repositories import team_repo
from catchme.services import game_service, powerup_service

bp = Blueprint("powerups", __name__)


def _require_team(slug: str) -> dict:
    team = team_repo.get_team_by_slug(slug)
    if not team or team["deactivated"]:
        abort(404)
    return team


@bp.route("/api/team/<slug>/powerups/buy", methods=["POST"])
def api_buy_powerup(slug: str):
    team = _require_team(slug)
    data = request.get_json(silent=True) or {}
    ptype = str(data.get("powerup_type") or "").strip()
    target_team_id = data.get("target_team_id") or None
    target_stop = data.get("target_stop") or None
    lat = data.get("lat")
    lon = data.get("lon")
    label = data.get("label")
    token_amount = data.get("token_amount")

    purchase = powerup_service.buy_powerup(
        buyer_team_id=team["id"],
        powerup_type=ptype,
        target_team_id=target_team_id,
        target_stop=target_stop,
        lat=float(lat) if lat is not None else None,
        lon=float(lon) if lon is not None else None,
        label=label,
        token_amount=int(token_amount) if token_amount is not None else None,
    )
    return jsonify({"ok": True, "purchase": purchase})


@bp.route("/api/team/<slug>/powerups/<int:purchase_id>/ack", methods=["POST"])
def api_ack_powerup(slug: str, purchase_id: int):
    team = _require_team(slug)
    data = request.get_json(silent=True) or {}
    bike_resp = data.get("bike_response")
    if bike_resp is not None:
        bike_resp = bool(bike_resp)
    updated = powerup_service.acknowledge_powerup_alert(purchase_id, team["id"], bike_response=bike_resp)
    return jsonify({"ok": True, "purchase": updated})


@bp.route("/api/team/<slug>/powerups/<int:purchase_id>/claim_mission", methods=["POST"])
def api_claim_mission(slug: str, purchase_id: int):
    team = _require_team(slug)
    res = game_service.submit_catcher_mission_claim(team["id"], purchase_id)
    return jsonify({"ok": True, **res})


@bp.route("/api/team/<slug>/powerups/claim_admin_catch", methods=["POST"])
def api_claim_admin_catch(slug: str):
    team = _require_team(slug)
    res = game_service.submit_admin_catch_claim(team["id"])
    return jsonify({"ok": True, **res})

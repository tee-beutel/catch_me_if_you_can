"""Powerup-Shop API-Routen für Fänger-Teams und Läufer-Quittierungen."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from flask import Blueprint, jsonify, request

from catchme.db.connection import get_db
from catchme.db.repository import get_team_by_slug
from catchme.services.game_engine import dispatch_queued_pushes, evaluate_and_advance_game_phase
from catchme.services.powerup_service import (
    acknowledge_powerup,
    buy_powerup,
    expire_outdated_powerups,
    get_powerup_status_for_team,
)
from catchme.services.telegram_service import send_telegram_msg

powerups_bp = Blueprint("powerups", __name__)


@powerups_bp.route("/api/powerups/status")
def api_powerups_status():
    slug = request.args.get("slug")
    if not slug:
        return jsonify({"success": False, "error": "Slug fehlt"}), 400
    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
        team = get_team_by_slug(conn, slug)
        if not team:
            return jsonify({"success": False, "error": "Team nicht gefunden"}), 404
        res = get_powerup_status_for_team(conn, team, phase_info)
    dispatch_queued_pushes(phase_info["pushes"])
    return jsonify(res)


@powerups_bp.route("/api/powerups/buy", methods=["POST"])
def api_powerups_buy():
    data = request.get_json(silent=True) or {}
    slug = data.get("slug")
    p_type = data.get("powerup_type")
    if not slug or not p_type:
        return jsonify({"success": False, "error": "Slug oder powerup_type fehlt."}), 400

    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
        team = get_team_by_slug(conn, slug)
        if not team:
            return jsonify({"success": False, "error": "Team nicht gefunden."}), 404
        resp, status_code, pushes = buy_powerup(
            conn,
            team_data=team,
            phase_info=phase_info,
            p_type=p_type,
            target_team_id=data.get("target_team_id"),
            target_stop=data.get("target_stop"),
            custom_cost=data.get("cost"),
        )
        pushes = phase_info["pushes"] + pushes
    dispatch_queued_pushes(pushes)
    return jsonify(resp), status_code


@powerups_bp.route("/api/powerups/acknowledge", methods=["POST"])
def api_powerups_acknowledge():
    data = request.get_json(silent=True) or {}
    slug = data.get("slug")
    purchase_id = data.get("purchase_id")
    if not slug or not purchase_id:
        return jsonify({"success": False, "error": "Slug oder purchase_id fehlt."}), 400

    with get_db(write=True) as conn:
        team = get_team_by_slug(conn, slug)
        if not team:
            return jsonify({"success": False, "error": "Team nicht gefunden."}), 404
        resp, status_code, pushes = acknowledge_powerup(conn, team, purchase_id, data.get("response"))

    dispatch_queued_pushes(pushes)
    return jsonify(resp), status_code


@powerups_bp.route("/api/powerups/report_admin_catch", methods=["POST"])
def api_powerups_report_admin_catch():
    data = request.get_json(silent=True) or {}
    slug = data.get("slug")
    if not slug:
        return jsonify({"success": False, "error": "Slug fehlt."}), 400

    pushes: list[dict] = []
    team_name = ""
    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
        pushes.extend(phase_info["pushes"])
        if phase_info["phase"] not in ("game", "post_game"):
            return jsonify({"success": False, "error": "Admin-Fang nur während des Spiels möglich."}), 403

        team = get_team_by_slug(conn, slug)
        if not team:
            return jsonify({"success": False, "error": "Team nicht gefunden."}), 404

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        expire_outdated_powerups(conn, now_utc)

        pr = conn.execute(
            "SELECT id FROM powerup_purchases WHERE buyer_team_id = ? AND powerup_type = 'catch_admin' AND status = 'active' AND (expires_at IS NULL OR expires_at > ?) ORDER BY created_at DESC LIMIT 1",
            (team["id"], now_iso),
        ).fetchone()
        if not pr:
            return jsonify({"success": False, "error": "Kein aktives Catch-the-Admin-Powerup vorhanden."}), 403

        dup = conn.execute(
            "SELECT id FROM pending_requests WHERE type = 'admin_catch' AND hunter_id = ?",
            (team["id"],),
        ).fetchone()
        if dup:
            return jsonify({"success": True, "message": "Admin-Fang-Anfrage liegt bereits zur Bestätigung vor."})

        team_name = team["display_name"]
        conn.execute(
            """
            INSERT INTO pending_requests (
                id, type, team_id, reporter_id, hunter_id, created_at, is_late,
                notified_admin, powerup_purchase_id
            ) VALUES (?, 'admin_catch', ?, ?, ?, ?, ?, 1, ?)
            """,
            (str(uuid.uuid4()), team["id"], team["id"], team["id"], now_iso, 1 if phase_info["phase"] == "post_game" else 0, pr["id"]),
        )
        pushes.append({
            "targets": ["__admin__"],
            "event_type": "catch_events",
            "title": "Admin-Fang gemeldet!",
            "body": f"{team_name} meldet: Admin gefangen! Bitte in der Admin-Konsole bestätigen.",
        })

    dispatch_queued_pushes(pushes)
    send_telegram_msg(f"ADMIN-FANG GEMELDET: Team '{team_name}' möchte den Admin-Fang bestätigen lassen!")
    return jsonify({"success": True, "message": "Admin-Fang gemeldet! Warte auf Bestätigung durch die Spielleitung."})

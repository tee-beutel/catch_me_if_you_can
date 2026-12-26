"""Login-Endpunkte für Teams und Spielleitung mit Rate-Limiting."""
from __future__ import annotations

from flask import Blueprint, jsonify, request

from catchme.config import ADMIN_SLUG
from catchme.db.connection import get_db
from catchme.db.repository import get_team_by_id
from catchme.middleware import get_effective_base_path
from catchme.security import is_valid_admin_password, login_rate_limiter

auth_bp = Blueprint("auth", __name__)


@auth_bp.route("/api/login_team", methods=["POST"])
def login_team():
    data = request.get_json(silent=True) or {}
    team_id = str(data.get("team_id") or "").strip()
    pin = str(data.get("pin") or "").strip()
    ip = request.remote_addr or "127.0.0.1"
    target = team_id or "unknown"

    if login_rate_limiter.is_blocked(ip, target):
        return jsonify({"success": False, "error": "Zu viele Fehlversuche. Bitte warte 5 Minuten."}), 429

    with get_db(write=False) as conn:
        team = get_team_by_id(conn, team_id)

    if team and str(team["pin"]) == pin:
        login_rate_limiter.record_success(ip, target)
        return jsonify({"success": True, "slug": team["slug"]})

    login_rate_limiter.record_failure(ip, target)
    return jsonify({"success": False, "error": "Falscher PIN oder Team nicht gefunden!"})


@auth_bp.route("/api/login_admin", methods=["POST"])
def login_admin():
    data = request.get_json(silent=True) or {}
    pw = str(data.get("password") or "").strip()
    ip = request.remote_addr or "127.0.0.1"

    if login_rate_limiter.is_blocked(ip, "admin"):
        return jsonify({"success": False, "error": "Zu viele Fehlversuche. Bitte warte 5 Minuten."}), 429

    if is_valid_admin_password(pw):
        login_rate_limiter.record_success(ip, "admin")
        return jsonify({
            "success": True,
            "redirect_url": f"{get_effective_base_path()}/adminconsole-{ADMIN_SLUG}",
        })

    login_rate_limiter.record_failure(ip, "admin")
    return jsonify({"success": False, "error": "Falsches Admin-Passwort!"})

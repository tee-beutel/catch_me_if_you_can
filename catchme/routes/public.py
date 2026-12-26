"""Public views, login APIs with rate limiting, public sync, replay, rules, and Service Worker."""
from __future__ import annotations

import hashlib
import json
import time

from flask import Blueprint, Response, jsonify, make_response, render_template, request, session, url_for

from catchme.config import POWERUP_CATALOG
from catchme.db.repositories import game_repo, settings_repo, team_repo
from catchme.security import client_ip, login_rate_limiter, verify_admin_password
from catchme.services import game_service, logo_service, push_service, scoring_service, stops_service

bp = Blueprint("public", __name__)


def _etag_response(payload: dict) -> Response:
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


@bp.route("/")
def index():
    phase = game_service.get_phase_info()
    leaderboard = scoring_service.get_leaderboard()
    logs, _ = game_repo.list_action_logs(visibility="public", include_undone=False, limit=25, offset=0)
    replay_public = not (
        phase["phase"] in ("inactive", "pre_game")
        or (phase["phase"] == "game" and not phase["is_second_half"])
    )
    return render_template(
        "index.html",
        leaderboard=leaderboard,
        ticker=logs,
        replay_public=replay_public,
    )


@bp.route("/rules")
@bp.route("/rules.html")
def rules():
    game_cfg = settings_repo.get_setting("game_config")
    pu_cfg = settings_repo.get_setting("powerup_config")
    notif_cfg = settings_repo.get_setting("notification_config")
    branding = logo_service.resolve_branding_slots()
    return render_template(
        "rules.html",
        game_cfg=game_cfg,
        pu_cfg=pu_cfg,
        notif_cfg=notif_cfg,
        branding=branding,
        powerup_catalog=POWERUP_CATALOG,
    )


@bp.route("/replay")
def public_replay():
    return render_template("replay.html", is_admin=False)


@bp.route("/api/replay/data")
def api_replay_data():
    is_admin = bool(session.get("is_admin"))
    provided_slug = request.args.get("admin_slug", "")
    if provided_slug and provided_slug == settings_repo.get_admin_slug():
        is_admin = True
    payload = game_service.get_replay_payload(is_admin=is_admin)
    return jsonify(payload)


@bp.route("/api/public/sync")
def api_public_sync():
    phase = game_service.get_phase_info()
    leaderboard = scoring_service.get_leaderboard()
    logs, _ = game_repo.list_action_logs(visibility="public", include_undone=False, limit=25, offset=0)
    replay_public = not (
        phase["phase"] in ("inactive", "pre_game")
        or (phase["phase"] == "game" and not phase["is_second_half"])
    )
    payload = {
        "server_time": round(time.time(), 1),
        "phase": phase,
        "leaderboard": leaderboard,
        "ticker": [
            {
                "id": lg["id"],
                "description": lg["description"],
                "action_type": lg["action_type"],
                "actual_at": lg["actual_at"],
                "is_late": lg["is_late"],
            }
            for lg in logs
        ],
        "replay_public": replay_public,
    }
    return _etag_response(payload)


@bp.route("/api/login_team", methods=["POST"])
def api_login_team():
    ip = client_ip()
    key = f"team:{ip}"
    blocked, retry_after = login_rate_limiter.check_blocked(key)
    if blocked:
        return jsonify({"error": f"Zu viele Fehlversuche. Bitte {retry_after}s warten."}), 429

    data = request.get_json(silent=True) or {}
    team_name = str(data.get("team_name") or "").strip()
    pin = str(data.get("pin") or "").strip()
    team = team_repo.get_team_by_name_and_pin(team_name, pin) if team_name and pin else None
    if not team:
        now_blocked, lock_sec = login_rate_limiter.record_failure(key)
        if now_blocked:
            return jsonify({"error": f"Zu viele Fehlversuche. Konto für {lock_sec}s gesperrt."}), 429
        return jsonify({"error": "Teamname oder PIN ungültig."}), 401

    login_rate_limiter.record_success(key)
    return jsonify({"ok": True, "redirect_url": url_for("team.team_dashboard", slug=team["slug"])})


@bp.route("/api/login_admin", methods=["POST"])
def api_login_admin():
    ip = client_ip()
    key = f"admin:{ip}"
    blocked, retry_after = login_rate_limiter.check_blocked(key)
    if blocked:
        return jsonify({"error": f"Zu viele Fehlversuche. Bitte {retry_after}s warten."}), 429

    data = request.get_json(silent=True) or {}
    pw = str(data.get("password") or "")
    if not verify_admin_password(pw):
        now_blocked, lock_sec = login_rate_limiter.record_failure(key)
        if now_blocked:
            return jsonify({"error": f"Zu viele Fehlversuche. Login für {lock_sec}s gesperrt."}), 429
        return jsonify({"error": "Spielleiter-Passwort ungültig."}), 401

    login_rate_limiter.record_success(key)
    session["is_admin"] = True
    admin_slug = settings_repo.get_admin_slug()
    return jsonify({"ok": True, "redirect_url": url_for("admin.admin_console", admin_slug=admin_slug)})


@bp.route("/sw.js")
def service_worker():
    root = request.script_root or ""
    js = f"""
self.addEventListener('install', (event) => {{
    self.skipWaiting();
}});
self.addEventListener('activate', (event) => {{
    event.waitUntil(self.clients.claim());
}});
self.addEventListener('push', (event) => {{
    let data = {{ title: 'Catch Me If You Can', body: 'Neues Ereignis!', url: '{root}/' }};
    try {{
        if (event.data) data = Object.assign(data, event.data.json());
    }} catch (e) {{}}
    event.waitUntil(
        self.registration.showNotification(data.title, {{
            body: data.body,
            icon: data.icon ? ('{root}' + data.icon) : undefined,
            badge: data.badge ? ('{root}' + data.badge) : undefined,
            tag: data.tag || 'catchme-push',
            data: {{ url: data.url ? ('{root}' + data.url) : '{root}/' }}
        }})
    );
}});
self.addEventListener('notificationclick', (event) => {{
    event.notification.close();
    const targetUrl = (event.notification.data && event.notification.data.url) || '{root}/';
    event.waitUntil(
        clients.matchAll({{ type: 'window', includeUncontrolled: true }}).then((clientList) => {{
            for (const client of clientList) {{
                if ('focus' in client) return client.focus();
            }}
            if (clients.openWindow) return clients.openWindow(targetUrl);
        }})
    );
}});
"""
    resp = make_response(js, 200)
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Service-Worker-Allowed"] = (root + "/") if root else "/"
    return resp

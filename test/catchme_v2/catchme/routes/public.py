"""Öffentliche Seiten, PWA-Dateien, Ticker & Replay."""
from __future__ import annotations

import json
from flask import Blueprint, Response, jsonify, render_template, request

from catchme.db.connection import get_db
from catchme.db.repository import (
    get_action_logs,
    get_all_teams,
    get_bonus_stops,
    get_config,
    get_pending_requests,
    get_team_by_slug,
)
from catchme.middleware import get_effective_base_path
from catchme.security import is_valid_admin_slug
from catchme.services.game_engine import (
    build_public_leaderboard,
    build_replay_payload,
    dispatch_queued_pushes,
    evaluate_and_advance_game_phase,
)
from catchme.services.logo_service import resolve_logos_for_templates

public_bp = Blueprint("public", __name__)


@public_bp.route("/")
def index():
    with get_db(write=True) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
        config = get_config(conn)
        leaderboard = build_public_leaderboard(conn)
        teams = get_all_teams(conn, include_deactivated=False)
        public_log = get_action_logs(conn, include_admin_only=False, limit=150)

    dispatch_queued_pushes(phase_info["pushes"])
    teams_list = sorted(
        [{"id": tid, "name": td["display_name"]} for tid, td in teams.items()],
        key=lambda x: x["name"].lower(),
    )

    return render_template(
        "index.html",
        teams=teams_list,
        leaderboard=leaderboard,
        phase=phase_info["phase"],
        start_time=phase_info["start_iso"],
        end_time=phase_info["end_iso"],
        mid_time=phase_info["mid_iso"],
        now_time=phase_info["now_iso"],
        enable_swap=bool(config.get("enable_mid_game_swap", True)),
        roles_swapped=phase_info["roles_swapped"],
        action_log=public_log,
    )


@public_bp.route("/rules.html")
def rules():
    with get_db(write=False) as conn:
        config = get_config(conn)
    return render_template("rules.html", config=config)


@public_bp.route("/replay")
def replay():
    with get_db(write=False) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=False)
        config = get_config(conn)
    return render_template(
        "replay.html",
        phase=phase_info["phase"],
        start_time=phase_info["start_iso"],
        end_time=phase_info["end_iso"],
        is_admin=False,
        admin_url="",
        points_stop_reached=config.get("points_stop_reached", 2),
    )


@public_bp.route("/api/ticker_data")
def api_ticker_data():
    slug = request.args.get("slug")
    with get_db(write=False) as conn:
        leaderboard = build_public_leaderboard(conn)
        public_log = get_action_logs(conn, include_admin_only=False, limit=150)
        bonus_stops = get_bonus_stops(conn)
        resp = {
            "success": True,
            "action_log": public_log,
            "leaderboard": leaderboard,
            "bonus_stops": bonus_stops,
        }
        if slug:
            team = get_team_by_slug(conn, slug)
            if team:
                tid = team["id"]
                pending = get_pending_requests(conn)
                resp["my_pending_requests"] = [
                    r for r in pending
                    if (r["type"] == "stop" and r["team"] == tid) or (r["type"] == "catch" and r["reporter"] == tid)
                ]
                resp["open_opponent_catches"] = [
                    r for r in pending
                    if r["type"] == "catch" and (r["hunter"] == tid or r["prey"] == tid) and r["reporter"] != tid
                ]
    return jsonify(resp)


@public_bp.route("/api/replay_data")
def api_replay_data():
    admin_param = request.args.get("admin", "")
    is_admin = False
    if admin_param:
        if is_valid_admin_slug(admin_param):
            is_admin = True
        else:
            return jsonify({"error": "Zugriff verweigert"}), 403

    with get_db(write=False) as conn:
        payload = build_replay_payload(conn, is_admin=is_admin)
    return jsonify(payload)


@public_bp.route("/sw.js")
def service_worker_js():
    with get_db(write=False) as conn:
        cfg = get_config(conn)
    logos = resolve_logos_for_templates(cfg, prefix="")
    pwa_icon_rel = logos.get("pwa_icon") or "/static/logos/Logo_RGB_ohne_UZ_NI01.png"

    sw_code = f"""
self.addEventListener('install', function() {{
    self.skipWaiting();
}});

self.addEventListener('activate', function(event) {{
    event.waitUntil(self.clients.claim());
}});

self.addEventListener('push', function(event) {{
    let payload = {{ title: 'Catch Me', body: 'Neue Spielbenachrichtigung', url: '/' }};
    if (event.data) {{
        try {{
            payload = Object.assign(payload, event.data.json());
        }} catch (e) {{
            payload.body = event.data.text() || payload.body;
        }}
    }}
    const scopePath = new URL(self.registration.scope).pathname.replace(/\/+$/, '');
    const iconUrl = scopePath + {json.dumps(pwa_icon_rel)};
    const options = {{
        body: payload.body,
        icon: iconUrl,
        badge: iconUrl,
        tag: payload.event_type || 'catchme-push',
        renotify: true,
        vibrate: [200, 100, 200],
        data: {{ url: payload.url || '/' }}
    }};
    event.waitUntil(self.registration.showNotification(payload.title || 'Catch Me', options));
}});

self.addEventListener('notificationclick', function(event) {{
    event.notification.close();
    const scopePath = new URL(self.registration.scope).pathname.replace(/\/+$/, '');
    let target = (event.notification.data && event.notification.data.url) || '';
    if (!target) {{
        target = scopePath + '/';
    }} else if (target.startsWith('/') && scopePath && !target.startsWith(scopePath + '/') && target !== scopePath) {{
        target = scopePath + target;
    }}
    const fullUrl = new URL(target, self.location.origin).href;
    event.waitUntil(
        self.clients.matchAll({{ type: 'window', includeUncontrolled: true }}).then(function(clientList) {{
            for (const client of clientList) {{
                if (client.url === fullUrl && 'focus' in client) return client.focus();
            }}
            for (const client of clientList) {{
                if ('focus' in client && client.url.indexOf(self.location.origin + scopePath) === 0) {{
                    client.focus();
                    if ('navigate' in client) return client.navigate(fullUrl);
                    return client;
                }}
            }}
            if (self.clients.openWindow) return self.clients.openWindow(fullUrl);
        }})
    );
}});
""".lstrip()
    return Response(
        sw_code,
        mimetype="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@public_bp.route("/team/<slug>/manifest.json")
def team_manifest(slug: str):
    with get_db(write=False) as conn:
        team = get_team_by_slug(conn, slug)
        cfg = get_config(conn)
    if not team:
        return jsonify({"error": "Team nicht gefunden"}), 404

    prefix = get_effective_base_path()
    logos = resolve_logos_for_templates(cfg, prefix=prefix)
    icon_src = logos.get("pwa_icon") or f"{prefix}/static/logos/Logo_RGB_ohne_UZ_NI01.png"

    manifest = {
        "name": f"Catch Me - {team['display_name']}",
        "short_name": team["display_name"][:20],
        "start_url": f"{prefix}/team/{slug}",
        "scope": f"{prefix}/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#049EAB",
        "icons": [
            {"src": icon_src, "sizes": "192x192", "type": "image/png"},
            {"src": icon_src, "sizes": "512x512", "type": "image/png"},
        ],
    }
    return Response(json.dumps(manifest, ensure_ascii=False), mimetype="application/manifest+json")

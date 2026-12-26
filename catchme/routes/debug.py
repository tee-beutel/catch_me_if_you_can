"""Comprehensive Debug & Subsystem Monitoring routes."""
from __future__ import annotations

import json
import os
import signal
import threading
import time

from flask import Blueprint, jsonify, make_response, render_template, request

from catchme import config
from catchme.db.repositories import powerup_repo, settings_repo, team_repo
from catchme.security import require_admin_slug
from catchme.services import (
    diagnostics_service,
    nextbike_service,
    powerup_service,
    push_service,
    stops_service,
    telegram_service,
    traccar_service,
)

bp = Blueprint("debug", __name__)
admin_only = require_admin_slug(settings_repo.get_admin_slug)


@bp.route("/traccar_debug-<admin_slug>")
@admin_only
def debug_console(admin_slug: str):
    return render_template("traccar_debug.html", admin_slug=admin_slug)


@bp.route("/api/debug/<admin_slug>/status")
@admin_only
def api_debug_status(admin_slug: str):
    sort_by = request.args.get("sort", "cpu")
    game_cfg = settings_repo.get_setting("game_config")
    pu_cfg = settings_repo.get_setting("powerup_config")
    flags = settings_repo.get_setting("runtime_flags")
    routing = settings_repo.get_setting("url_routing_config")
    parsed = stops_service.parse_dataset(game_cfg.get("active_dataset"))

    teams = {t["id"]: t["display_name"] for t in team_repo.list_teams(include_deactivated=True)}
    active_pu = powerup_repo.list_purchases(statuses=["active"])
    now = time.time()
    pu_list = []
    for p in active_pu:
        pl = p.get("payload") or {}
        pu_list.append(
            {
                "id": p["id"],
                "type": p["powerup_type"],
                "name": config.POWERUP_CATALOG.get(p["powerup_type"], {}).get("name", p["powerup_type"]),
                "buyer": teams.get(p["buyer_team_id"], p["buyer_team_id"]),
                "target": teams.get(p["target_team_id"], p["target_team_id"]) if p["target_team_id"] else p["target_stop"],
                "remaining_sec": max(0, int((p["expires_at"] or now) - now)) if p["expires_at"] else None,
                "unacknowledged": bool(pl.get("requires_ack") and p["acknowledged_at"] is None),
                "status": p["status"],
            }
        )

    proxy_headers = {
        "Host": request.headers.get("Host", ""),
        "X-Forwarded-Host": request.headers.get("X-Forwarded-Host", ""),
        "X-Forwarded-Proto": request.headers.get("X-Forwarded-Proto", ""),
        "X-Forwarded-Prefix": request.headers.get("X-Forwarded-Prefix", ""),
        "X-Forwarded-For": request.headers.get("X-Forwarded-For", ""),
        "script_root": request.script_root,
    }

    return jsonify(
        {
            "traccar": traccar_service.get_runtime_checks(),
            "webhooks": traccar_service.get_recent_webhooks(),
            "nextbike": nextbike_service.get_monitor_status(force_refresh=False),
            "push": push_service.get_push_metrics(),
            "telegram": telegram_service.get_masked_telegram_config(),
            "powerups": {
                "shop_enabled": bool(pu_cfg.get("enabled", True)),
                "active_items": pu_list,
                "unacknowledged_count": sum(1 for item in pu_list if item["unacknowledged"]),
            },
            "dataset": {
                "active_dataset": game_cfg.get("active_dataset"),
                "stops_count": len(parsed["stops"]),
                "outer_points": len(parsed["geofence"]["outer"]),
                "exclusion_zones": len(parsed["geofence"]["exclusions"]),
            },
            "gtfs": stops_service.get_gtfs_cache_status(),
            "system": diagnostics_service.get_system_snapshot(process_sort=sort_by),
            "routing": routing,
            "proxy_headers": proxy_headers,
            "logging_toggles": flags.get("logging", {}),
            "logs": diagnostics_service.get_logs(limit=60),
        }
    )


@bp.route("/api/debug/<admin_slug>/traccar/sync", methods=["POST"])
@admin_only
def api_debug_traccar_sync(admin_slug: str):
    return jsonify(traccar_service.sync_devices())


@bp.route("/api/debug/<admin_slug>/traccar/hard_reset", methods=["POST"])
@admin_only
def api_debug_traccar_reset(admin_slug: str):
    return jsonify(traccar_service.hard_reset_traccar())


@bp.route("/api/debug/<admin_slug>/nextbike/refresh", methods=["POST"])
@admin_only
def api_debug_nextbike_refresh(admin_slug: str):
    return jsonify(nextbike_service.get_monitor_status(force_refresh=True))


@bp.route("/api/debug/<admin_slug>/push/test", methods=["POST"])
@admin_only
def api_debug_push_test(admin_slug: str):
    return jsonify(push_service.send_test_push(is_admin=True))


@bp.route("/api/debug/<admin_slug>/telegram/test", methods=["POST"])
@admin_only
def api_debug_telegram_test(admin_slug: str):
    res = telegram_service.send_telegram_message("🔧 Testnachricht aus der Catch-Me Diagnose-Konsole.", async_send=False, force=True)
    return jsonify(res)


@bp.route("/api/debug/<admin_slug>/powerups/expire/<int:purchase_id>", methods=["POST"])
@admin_only
def api_debug_expire_powerup(admin_slug: str, purchase_id: int):
    now = time.time()
    updated = powerup_repo.update_purchase(purchase_id, status="expired", expires_at=now, completed_at=now)
    if not updated:
        return jsonify({"error": "Powerup-Eintrag nicht gefunden."}), 404
    return jsonify({"ok": True, "purchase": updated})


@bp.route("/api/debug/<admin_slug>/logs", methods=["POST"])
@admin_only
def api_debug_toggle_logs(admin_slug: str):
    data = request.get_json(silent=True) or {}
    toggles = data.get("logging") or {}
    flags = settings_repo.get_setting("runtime_flags")
    current = flags.get("logging", {})
    for k, v in toggles.items():
        current[k] = bool(v)
    flags["logging"] = current
    settings_repo.save_setting("runtime_flags", flags)
    return jsonify({"ok": True, "logging": current})


@bp.route("/api/debug/<admin_slug>/logs/download")
@admin_only
def api_debug_logs_download(admin_slug: str):
    diagnostics_service.flush_logs()
    payload = diagnostics_service.get_logs(limit=300)
    resp = make_response(json.dumps(payload, ensure_ascii=False, indent=2), 200)
    resp.headers["Content-Type"] = "application/json; charset=utf-8"
    resp.headers["Content-Disposition"] = "attachment; filename=log.json"
    return resp


@bp.route("/api/debug/<admin_slug>/logs/clear", methods=["POST"])
@admin_only
def api_debug_logs_clear(admin_slug: str):
    data = request.get_json(silent=True) or {}
    diagnostics_service.clear_logs(category=data.get("category"))
    return jsonify({"ok": True})


@bp.route("/api/debug/<admin_slug>/routing", methods=["POST"])
@admin_only
def api_debug_routing(admin_slug: str):
    data = request.get_json(silent=True) or {}
    updated = settings_repo.update_setting("url_routing_config", data)
    return jsonify({"ok": True, "routing": updated})


@bp.route("/api/debug/<admin_slug>/update", methods=["POST"])
@admin_only
def api_debug_update(admin_slug: str):
    return jsonify(diagnostics_service.run_update_script())


@bp.route("/api/debug/<admin_slug>/restart", methods=["POST"])
@admin_only
def api_debug_restart(admin_slug: str):
    diagnostics_service.flush_logs()

    def _delayed_restart():
        time.sleep(0.6)
        traccar_service.stop_traccar()
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=_delayed_restart, daemon=True).start()
    return jsonify({"ok": True, "message": "Neustart von Flask & Traccar eingeleitet."})

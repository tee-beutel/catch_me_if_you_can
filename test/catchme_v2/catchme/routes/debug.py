"""Umfassendes Diagnose-, Monitoring- & Debug-Dashboard für alle Subsysteme."""
from __future__ import annotations

import os
import sys
import threading
import time
from flask import Blueprint, jsonify, render_template, request, send_file

from catchme.config import ADMIN_SLUG, DEBUG_LOG_FILE
from catchme.db.connection import get_db, get_db_path
from catchme.db.repository import get_all_teams, get_config
from catchme.middleware import (
    get_effective_base_path,
    get_public_base_url,
    get_traccar_position_url,
    get_url_routing_config,
    save_url_routing_config,
)
from catchme.security import is_valid_admin_slug
from catchme.services.game_engine import evaluate_and_advance_game_phase
from catchme.services.logo_service import list_available_logos
from catchme.services.nextbike_service import (
    clear_nextbike_caches,
    fetch_nextbike_cities,
    fetch_nextbike_live_for_cities,
    get_nextbike_diagnostics,
)
from catchme.services.powerup_service import get_powerup_diagnostics
from catchme.services.push_service import get_push_diagnostics
from catchme.services.stops_service import get_stops_snapshot
from catchme.services.system_service import (
    LOG_SETTINGS,
    clear_debug_logs,
    collect_system_metrics,
    flush_debug_logs,
    get_debug_log_counts,
    get_worker_health,
    run_update_script,
)
from catchme.services.telegram_service import get_telegram_diagnostics
from catchme.services.traccar_service import (
    ensure_traccar_credentials,
    get_traccar_diagnostics,
    get_traccar_last_error,
    reset_traccar_process_and_db,
    start_traccar_server,
    stop_traccar_process,
    sync_traccar_devices,
)

debug_bp = Blueprint("debug", __name__)


@debug_bp.route("/traccar_debug-<admin_slug>")
@debug_bp.route("/traccar_debug_<admin_slug>")
def debug_page(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403
    return render_template("traccar_debug.html", admin_url=ADMIN_SLUG)


@debug_bp.route("/api/traccar_debug/<admin_slug>/status")
def debug_status(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

    traccar_diag = get_traccar_diagnostics()
    db_path = get_db_path()
    game_db_kb = round(db_path.stat().st_size / 1024.0, 2) if db_path.exists() else 0.0

    with get_db(write=False) as conn:
        phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=False)
        config = get_config(conn)
        num_teams = len(get_all_teams(conn, include_deactivated=True))
        score_events_cnt = conn.execute("SELECT COUNT(*) FROM score_events WHERE undone_at IS NULL").fetchone()[0]
        loc_history_cnt = conn.execute("SELECT COUNT(*) FROM location_history").fetchone()[0]
        powerup_diag = get_powerup_diagnostics(conn)

    nextbike_diag = get_nextbike_diagnostics(config.get("nextbike_cities") or [])
    push_diag = get_push_diagnostics()
    telegram_diag = get_telegram_diagnostics()
    stops_snap = get_stops_snapshot()

    return jsonify({
        **traccar_diag,
        "game_db_size_kb": game_db_kb,
        "score_events_count": score_events_cnt,
        "location_history_count": loc_history_cnt,
        "active_threads": threading.active_count(),
        "python_version": sys.version.split()[0],
        "game_phase": phase_info["phase"],
        "num_teams": num_teams,
        "active_dataset": stops_snap["dataset"],
        "stops_loaded_count": len(stops_snap["all_main_stops"]),
        "logos_count": len(list_available_logos()),
        "nextbike": nextbike_diag,
        "web_push": push_diag,
        "telegram": telegram_diag,
        "powerups": powerup_diag,
        "workers": get_worker_health(),
        "log_counts": get_debug_log_counts(),
        "sys_info": collect_system_metrics(),
    })


@debug_bp.route("/api/traccar_debug/<admin_slug>/test_nextbike", methods=["POST"])
def debug_test_nextbike(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

    with get_db(write=False) as conn:
        cfg = get_config(conn)
    configured = cfg.get("nextbike_cities") or []
    t0 = time.perf_counter()
    cities = fetch_nextbike_cities(force_refresh=True)
    uids = [c.get("uid") for c in configured if isinstance(c, dict) and c.get("uid") is not None]
    live_places = fetch_nextbike_live_for_cities(uids, force_refresh=True) if uids else []
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    return jsonify({
        "success": len(cities) > 0,
        "cities_total": len(cities),
        "live_places_total": len(live_places),
        "latency_ms": latency_ms,
        "nextbike": get_nextbike_diagnostics(configured),
    })


@debug_bp.route("/api/traccar_debug/<admin_slug>/clear_nextbike_cache", methods=["POST"])
def debug_clear_nextbike_cache(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    clear_nextbike_caches()
    return jsonify({"success": True})


@debug_bp.route("/api/traccar_debug/<admin_slug>/log_settings", methods=["GET", "POST"])
def debug_log_settings(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        if isinstance(data.get("settings"), dict):
            for k in LOG_SETTINGS:
                if k in data["settings"]:
                    LOG_SETTINGS[k] = bool(data["settings"][k])
        elif "category" in data and "enabled" in data and data["category"] in LOG_SETTINGS:
            LOG_SETTINGS[data["category"]] = bool(data["enabled"])

    return jsonify({
        "success": True,
        "settings": dict(LOG_SETTINGS),
        "counts": get_debug_log_counts(),
        "file_exists": DEBUG_LOG_FILE.exists(),
    })


@debug_bp.route("/api/traccar_debug/<admin_slug>/clear_log", methods=["POST"])
def debug_clear_log(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    clear_debug_logs()
    return jsonify({"success": True})


@debug_bp.route("/api/traccar_debug/<admin_slug>/download_log")
def debug_download_log(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return "Zugriff verweigert", 403
    flush_debug_logs()
    if DEBUG_LOG_FILE.exists():
        return send_file(str(DEBUG_LOG_FILE), as_attachment=True, download_name="log.json")
    return jsonify({}), 200


@debug_bp.route("/api/traccar_debug/<admin_slug>/url_config", methods=["GET", "POST"])
def debug_url_config(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403

    cfg = save_url_routing_config(request.get_json(silent=True) or {}) if request.method == "POST" else get_url_routing_config()
    return jsonify({
        "success": True,
        "config": cfg,
        "detected": {
            "host": request.headers.get("X-Forwarded-Host") or request.host,
            "proto": request.headers.get("X-Forwarded-Proto") or request.scheme,
            "forwarded_prefix": request.headers.get("X-Forwarded-Prefix", ""),
            "effective_base_path": get_effective_base_path(),
            "public_base_url": get_public_base_url(),
            "traccar_position_url": get_traccar_position_url(),
        },
    })


@debug_bp.route("/api/traccar_debug/<admin_slug>/sync", methods=["POST"])
def debug_sync(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    ok = sync_traccar_devices()
    return jsonify({"success": ok, "error": get_traccar_last_error()})


@debug_bp.route("/api/traccar_debug/<admin_slug>/hard_reset", methods=["POST"])
def debug_hard_reset(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Zugriff verweigert"}), 403
    if not reset_traccar_process_and_db():
        return jsonify({"success": False, "error": get_traccar_last_error()})
    for _ in range(15):
        time.sleep(2)
        if ensure_traccar_credentials():
            sync_traccar_devices()
            return jsonify({"success": True})
    return jsonify({"success": False, "error": f"Server startet noch ({get_traccar_last_error()})."})


@debug_bp.route("/adminconsole-<admin_slug>/api/restart_traccar", methods=["POST"])
def api_restart_traccar(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Verboten"}), 403
    try:
        stop_traccar_process()
        ok = start_traccar_server()
        return jsonify({"success": ok})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


@debug_bp.route("/adminconsole-<admin_slug>/api/restart_flask", methods=["POST"])
def api_restart_flask(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Verboten"}), 403

    def _delayed():
        time.sleep(1)
        stop_traccar_process()
        os.execl(sys.executable, sys.executable, *sys.argv)

    threading.Thread(target=_delayed, daemon=True).start()
    return jsonify({"success": True, "message": "Flask startet neu..."})


@debug_bp.route("/api/traccar_debug/<admin_slug>/run_update", methods=["POST"])
def api_run_update(admin_slug: str):
    if not is_valid_admin_slug(admin_slug):
        return jsonify({"success": False, "error": "Verboten"}), 403
    return jsonify(run_update_script())

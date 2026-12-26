"""Hintergrund-Worker mit Heartbeat-Reporting für das Diagnose-Dashboard."""
from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import psutil

from catchme.config import TRACCAR_LOGS_DIR
from catchme.db.connection import get_db
from catchme.db.repository import (
    get_active_stops,
    get_all_teams,
    get_config,
    insert_action_log,
)
from catchme.services.game_engine import (
    dispatch_queued_pushes,
    evaluate_and_advance_game_phase,
    execute_stop_catch,
)
from catchme.services.geo import (
    find_closest_stop_approach,
    get_stop_active_since,
    parse_iso_utc,
    point_in_polygon,
)
from catchme.services.powerup_service import expire_outdated_powerups
from catchme.services.stops_service import get_stops_snapshot
from catchme.services.system_service import (
    LOG_SETTINGS,
    record_worker_heartbeat,
    write_debug_log,
)
from catchme.services.telegram_service import send_telegram_msg
from catchme.services.traccar_service import (
    ensure_traccar_credentials,
    get_traccar_last_error,
    get_traccar_process,
    reset_traccar_process_and_db,
    start_traccar_server,
    sync_traccar_devices,
)

_gps_rules_lock = threading.Lock()
_workers_started = False


def check_game_gps_rules() -> None:
    """
    Prüft alle 5 Sekunden:
    1. Abgelaufene Powerups auf 'expired' setzen.
    2. 1-Minuten-Nachprüfungsfenster für offene Haltestellen-Anfragen.
    3. 5-Minuten-GPS-Ausfälle & Python-Geofencing (Außenpolygon & Sperrzonen).
    """
    if not _gps_rules_lock.acquire(blocking=False):
        return

    t0 = time.perf_counter()
    now_utc = datetime.now(timezone.utc)
    telegram_msgs: list[str] = []
    pushes: list[dict] = []
    summary = {"auto_approvals": [], "new_gps_warnings": [], "resolved_gps_warnings": [], "geofence_violations": []}

    try:
        with get_db(write=True) as conn:
            phase_info = evaluate_and_advance_game_phase(conn, allow_mutations=True)
            pushes.extend(phase_info.get("pushes", []))
            phase = phase_info["phase"]
            config = get_config(conn)
            teams = get_all_teams(conn, include_deactivated=True)
            snap = get_stops_snapshot()
            stops_map = snap["stops_data"]

            expire_outdated_powerups(conn, now_utc)

            # 1. 1-Minuten-Nachprüfung für offene Stop-Requests
            if config.get("auto_approve_stops", False):
                radius_m = float(config.get("stop_radius_meters", 75))
                active_set = set(get_active_stops(conn))
                pending_stops = conn.execute(
                    "SELECT * FROM pending_requests WHERE type = 'stop' AND gps_check_until IS NOT NULL"
                ).fetchall()

                for req in pending_stops:
                    is_cm = bool(req["is_catcher_mission"])
                    if is_cm:
                        p_row = conn.execute(
                            "SELECT status FROM powerup_purchases WHERE id = ?",
                            (req["powerup_purchase_id"],),
                        ).fetchone()
                        if not p_row or p_row["status"] != "active":
                            conn.execute("DELETE FROM pending_requests WHERE id = ?", (req["id"],))
                            continue
                    elif req["stop_name"] not in active_set:
                        conn.execute("DELETE FROM pending_requests WHERE id = ?", (req["id"],))
                        continue

                    req_dt = parse_iso_utc(req["created_at"]) or now_utc
                    until_dt = parse_iso_utc(req["gps_check_until"])
                    w_start = req_dt - timedelta(minutes=5)
                    if not is_cm:
                        eff_since = get_stop_active_since(conn, req["stop_name"], req["team_id"])
                        if eff_since:
                            w_start = max(w_start, eff_since)
                    w_end = min(now_utc, until_dt) if until_dt else now_utc

                    min_dist, closest_iso = find_closest_stop_approach(
                        conn, stops_map, req["team_id"], req["stop_name"], w_start, w_end
                    )
                    t_name = teams[req["team_id"]]["display_name"] if req["team_id"] in teams else req["team_id"]

                    if min_dist is not None and min_dist <= radius_m:
                        conn.execute("DELETE FROM pending_requests WHERE id = ?", (req["id"],))
                        _, stop_pushes = execute_stop_catch(
                            conn,
                            stop_name=req["stop_name"],
                            team_id=req["team_id"],
                            is_late=bool(req["is_late"]),
                            submitted_ts=req["created_at"],
                            actual_ts=closest_iso,
                            auto_approved=True,
                            is_catcher_mission=is_cm,
                            powerup_purchase_id=req["powerup_purchase_id"],
                        )
                        pushes.extend(stop_pushes)
                        summary["auto_approvals"].append({"team": t_name, "stop": req["stop_name"], "distance": round(min_dist, 1)})
                        telegram_msgs.append(
                            f"AUTO-GPS-FREIGABE (Nachprüfung): Team '{t_name}' hat '{req['stop_name']}' ({int(min_dist)} m) erreicht."
                        )
                    elif until_dt and now_utc >= until_dt:
                        conn.execute(
                            "UPDATE pending_requests SET gps_check_until = NULL, notified_admin = 1 WHERE id = ?",
                            (req["id"],),
                        )
                        if not req["notified_admin"]:
                            telegram_msgs.append(
                                f"MANUELLE FREIGABE NÖTIG: Team '{t_name}' möchte '{req['stop_name']}' eintragen (kein GPS im {int(radius_m)}m-Radius)."
                            )

            # 2. GPS-Offline- & Geofence-Überwachung
            if phase in ("pre_game", "game", "post_game", "finished"):
                loc_rows = {
                    r["team_id"]: dict(r)
                    for r in conn.execute("SELECT team_id, lat, lon, updated_at FROM team_locations").fetchall()
                }
                start_dt = parse_iso_utc(phase_info.get("start_iso"))
                pre_start_dt = (start_dt - timedelta(minutes=5)) if start_dt else None
                end_dt = parse_iso_utc(phase_info.get("end_iso"))
                enable_gf = bool(config.get("enable_geofences", False))
                outer_poly = snap["geofence_outer"]
                excl_polys = snap["geofence_exclusion"]

                for tid, td in teams.items():
                    is_active_player = (not td["deactivated"]) and td["role"] in ("läufer", "fänger")
                    open_outage = conn.execute(
                        "SELECT id FROM gps_outages WHERE team_id = ? AND offline_until IS NULL", (tid,)
                    ).fetchone()
                    open_gv = conn.execute(
                        "SELECT id FROM geofence_violations WHERE team_id = ? AND violation_until IS NULL", (tid,)
                    ).fetchone()

                    if not is_active_player:
                        if open_gv:
                            conn.execute("UPDATE geofence_violations SET violation_until = ? WHERE id = ?", (now_utc.isoformat(), open_gv["id"]))
                        continue

                    if phase in ("post_game", "finished"):
                        close_iso = end_dt.isoformat() if end_dt else now_utc.isoformat()
                        if open_outage:
                            conn.execute("UPDATE gps_outages SET offline_until = ? WHERE id = ?", (close_iso, open_outage["id"]))
                        if open_gv:
                            conn.execute("UPDATE geofence_violations SET violation_until = ? WHERE id = ?", (close_iso, open_gv["id"]))
                        continue

                    loc = loc_rows.get(tid)
                    last_dt = parse_iso_utc(loc["updated_at"]) if loc else None
                    ref_dt = pre_start_dt if (last_dt and pre_start_dt and last_dt < pre_start_dt) else (last_dt or pre_start_dt)

                    if ref_dt:
                        missing_sec = (now_utc - ref_dt).total_seconds()
                        if missing_sec >= 300:
                            if not open_outage:
                                conn.execute("INSERT INTO gps_outages (team_id, offline_from) VALUES (?, ?)", (tid, ref_dt.isoformat()))
                                summary["new_gps_warnings"].append(td["display_name"])
                                insert_action_log(
                                    conn,
                                    log_id=str(uuid.uuid4()),
                                    log_type="gps_warning",
                                    team_id=tid,
                                    timestamp=ref_dt.isoformat(),
                                    description=f"GPS-Offline-Phase ({td['display_name']})",
                                    admin_only=True,
                                )
                                pushes.append({
                                    "targets": [tid],
                                    "event_type": "gps_geofence_warnings",
                                    "title": "GPS-Signal fehlt",
                                    "body": "Seit über 5 Minuten wurde kein GPS-Standort empfangen. Bitte prüft eure Traccar-App!",
                                })
                        elif open_outage:
                            conn.execute("UPDATE gps_outages SET offline_until = ? WHERE id = ?", (now_utc.isoformat(), open_outage["id"]))
                            summary["resolved_gps_warnings"].append(tid)

                    if enable_gf and loc and loc.get("lat") is not None and loc.get("lon") is not None:
                        t_lat, t_lon = float(loc["lat"]), float(loc["lon"])
                        t_upd = loc["updated_at"] or now_utc.isoformat()
                        viol_ts = pre_start_dt.isoformat() if (pre_start_dt and last_dt and last_dt < pre_start_dt) else t_upd

                        is_viol = False
                        if outer_poly and len(outer_poly) >= 3 and not point_in_polygon(t_lat, t_lon, outer_poly):
                            is_viol = True
                        if not is_viol and excl_polys:
                            for zone in excl_polys:
                                if zone and len(zone) >= 3 and point_in_polygon(t_lat, t_lon, zone):
                                    is_viol = True
                                    break

                        if is_viol:
                            if not open_gv:
                                conn.execute("INSERT INTO geofence_violations (team_id, violation_from) VALUES (?, ?)", (tid, viol_ts))
                                summary["geofence_violations"].append(tid)
                                pushes.append({
                                    "targets": [tid],
                                    "event_type": "gps_geofence_warnings",
                                    "title": "Geofence-Warnung",
                                    "body": "Ihr habt das Spielfeld verlassen oder eine Sperrzone betreten! Kehrt sofort zurück.",
                                })
                        elif open_gv:
                            conn.execute("UPDATE geofence_violations SET violation_until = ? WHERE id = ?", (t_upd, open_gv["id"]))
                    elif open_gv:
                        conn.execute("UPDATE geofence_violations SET violation_until = ? WHERE id = ?", (now_utc.isoformat(), open_gv["id"]))
            elif phase == "inactive":
                conn.execute("UPDATE geofence_violations SET violation_until = ? WHERE violation_until IS NULL", (now_utc.isoformat(),))

        dur_ms = (time.perf_counter() - t0) * 1000.0
        record_worker_heartbeat("game_rules_worker", duration_ms=dur_ms, ok=True, note=f"Phase: {phase}")
    except Exception as e:
        dur_ms = (time.perf_counter() - t0) * 1000.0
        record_worker_heartbeat("game_rules_worker", duration_ms=dur_ms, ok=False, error=str(e))
    finally:
        _gps_rules_lock.release()

    dispatch_queued_pushes(pushes)
    for msg in telegram_msgs:
        send_telegram_msg(msg)

    if LOG_SETTINGS.get("gps_background_worker", False):
        write_debug_log("gps_background_worker", summary)


def _game_rules_loop() -> None:
    while True:
        time.sleep(5)
        check_game_gps_rules()


def _server_status_loop() -> None:
    while True:
        time.sleep(2)
        t0 = time.perf_counter()
        try:
            if LOG_SETTINGS.get("server_status", False):
                ram = psutil.virtual_memory()
                write_debug_log("server_status", {
                    "cpu_percent": psutil.cpu_percent(interval=None),
                    "ram_percent": ram.percent,
                    "ram_used_mb": round((ram.total - ram.available) / (1024 ** 2), 1),
                    "ram_total_gb": round(ram.total / (1024 ** 3), 2),
                })
            record_worker_heartbeat("server_status_logger", duration_ms=(time.perf_counter() - t0) * 1000.0, ok=True)
        except Exception as e:
            record_worker_heartbeat("server_status_logger", duration_ms=(time.perf_counter() - t0) * 1000.0, ok=False, error=str(e))


def _traccar_watchdog_loop() -> None:
    if not start_traccar_server():
        record_worker_heartbeat("traccar_watchdog", ok=False, error=get_traccar_last_error() or "Start fehlgeschlagen")
        return

    auth_401 = 0
    auto_reset_done = False

    while True:
        t0 = time.perf_counter()
        try:
            proc = get_traccar_process()
            if proc and proc.poll() is not None:
                time.sleep(3)
                start_traccar_server()

            if ensure_traccar_credentials():
                sync_traccar_devices()
                record_worker_heartbeat("traccar_watchdog", duration_ms=(time.perf_counter() - t0) * 1000.0, ok=True, note="Online & synchronisiert")
                break

            err = get_traccar_last_error() or ""
            record_worker_heartbeat("traccar_watchdog", duration_ms=(time.perf_counter() - t0) * 1000.0, ok=False, error=err)
            if ("HTTP 401" in err or "HTTP 400" in err) and not auto_reset_done:
                auth_401 += 1
                if auth_401 >= 3:
                    auto_reset_done = True
                    reset_traccar_process_and_db()
                    auth_401 = 0
                    time.sleep(4)
                    continue
        except Exception as e:
            record_worker_heartbeat("traccar_watchdog", duration_ms=(time.perf_counter() - t0) * 1000.0, ok=False, error=str(e))
        time.sleep(2)

    while True:
        time.sleep(20)
        t0 = time.perf_counter()
        try:
            proc = get_traccar_process()
            if proc and proc.poll() is not None:
                start_traccar_server()
                time.sleep(5)
            ok = sync_traccar_devices()
            record_worker_heartbeat(
                "traccar_watchdog",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                ok=ok,
                error=None if ok else get_traccar_last_error(),
                note="Periodischer Sync",
            )
        except Exception as e:
            record_worker_heartbeat("traccar_watchdog", duration_ms=(time.perf_counter() - t0) * 1000.0, ok=False, error=str(e))


def start_background_workers() -> None:
    global _workers_started
    if _workers_started:
        return
    _workers_started = True
    threading.Thread(target=_traccar_watchdog_loop, daemon=True, name="traccar-watchdog").start()
    threading.Thread(target=_game_rules_loop, daemon=True, name="game-rules-worker").start()
    threading.Thread(target=_server_status_loop, daemon=True, name="server-status-logger").start()

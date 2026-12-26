"""Background threads: Traccar watchdog, 5s GPS/game-rules worker, metrics logger, and log flusher."""
from __future__ import annotations

import atexit
import os
import threading
import time

from catchme.db.connection import db_session
from catchme.db.repositories import game_repo, geo_repo, powerup_repo, settings_repo, team_repo
from catchme.services import (
    diagnostics_service,
    game_service,
    geo_service,
    powerup_service,
    push_service,
    stops_service,
    traccar_service,
)

_start_lock = threading.Lock()
_workers_started = False
_stop_event = threading.Event()


def run_gps_rules_tick(now: float | None = None) -> None:
    """Single deterministic pass of the 5s GPS & game-rules background worker (also directly unit-testable)."""
    ts = now if now is not None else time.time()
    t0 = time.time()
    err_msg = None
    try:
        # 1. Auto role assignment (-30m) & halftime swap
        game_service.check_auto_role_assignment(now=ts)
        game_service.perform_halftime_swap(at_ts=ts)

        # 2. Expire due powerups
        powerup_repo.expire_due_purchases(now=ts)

        # 3. Recheck pending stop & catcher_mission requests during 1-minute window
        with db_session(write=True) as conn:
            game_cfg = settings_repo.get_setting("game_config", conn=conn)
            parsed = stops_service.parse_dataset(game_cfg.get("active_dataset"))
            radius = float(game_cfg.get("stop_radius_meters", 100))
            active_map = {r["stop_name"]: r["activated_at"] for r in game_repo.get_active_stops(conn=conn)}
            bonus_map = {r["stop_name"]: r["activated_at"] for r in game_repo.get_bonus_stops(conn=conn)}
            pending = game_repo.list_pending_requests(status="pending", conn=conn)

        escalations = []
        auto_approvals = []

        for req in pending:
            if req["request_type"] not in ("stop", "catcher_mission"):
                continue

            if req["request_type"] == "stop":
                stop_data = parsed["stops"].get(req["stop_name"])
                activated_at = active_map.get(req["stop_name"]) or bonus_map.get(req["stop_name"]) or req["submitted_at"]
                if stop_data:
                    analysis = geo_service.analyze_stop_gps(
                        team_id=req["team_id"],
                        stop_lat=stop_data["lat"],
                        stop_lon=stop_data["lon"],
                        radius_m=radius,
                        activated_at=activated_at,
                        submitted_at=ts,
                    )
                    if analysis["status"] == "auto_approved":
                        res = game_service.process_pending_request_action(req["id"], "approve", actor="gps_worker", now=ts)
                        auto_approvals.append((req, res))
                        continue

            elif req["request_type"] == "catcher_mission" and req["powerup_purchase_id"]:
                p = powerup_repo.get_purchase(req["powerup_purchase_id"])
                if p and p["status"] == "active":
                    pl = p.get("payload") or {}
                    analysis = geo_service.analyze_stop_gps(
                        team_id=req["team_id"],
                        stop_lat=float(pl["lat"]),
                        stop_lon=float(pl["lon"]),
                        radius_m=radius,
                        activated_at=float(p["active_from"]),
                        submitted_at=ts,
                    )
                    if analysis["status"] == "auto_approved":
                        res = game_service.process_pending_request_action(req["id"], "approve", actor="gps_worker", now=ts)
                        auto_approvals.append((req, res))
                        continue

            check_until = req.get("gps_check_until")
            if check_until is not None and ts > float(check_until) and not req["notified_admin"]:
                game_repo.update_pending_request(
                    req["id"],
                    notified_admin=True,
                    gps_note="1-Min.-Nachprüfung ohne GPS-Treffer abgelaufen – Admin-Prüfung erforderlich",
                )
                escalations.append(req)

        for req, _ in auto_approvals:
            push_service.send_push_notification(
                title="Haltestelle per GPS bestätigt!",
                body=f"Eure Meldung für '{req.get('stop_name')}' wurde automatisch gutgeschrieben.",
                category="stop_updates",
                team_ids=[req["team_id"]],
                include_admin=True,
            )

        for req in escalations:
            push_service.send_push_notification(
                title="Manuelle Admin-Freigabe nötig",
                body=f"Team {req['team_id']} wartet auf Freigabe für '{req.get('stop_name')}' (kein GPS-Treffer).",
                category="stop_updates",
                include_admin=True,
            )

        # 4. GPS outage monitoring (>= 5 min without fix during active game)
        phase = game_service.get_phase_info(now=ts)
        if phase["phase"] == "game":
            teams = team_repo.list_teams(include_deactivated=False)
            locs = geo_repo.get_all_locations()
            newly_offline = []
            for t in teams:
                tid = t["id"]
                loc = locs.get(tid)
                age = (ts - float(loc["timestamp"])) if loc else (ts - float(phase["start_ts"] or ts))
                if age >= 300.0:
                    if geo_repo.open_gps_outage(tid, started_at=ts - age if loc else ts):
                        newly_offline.append(t)
                else:
                    geo_repo.close_gps_outage(tid, ended_at=ts)

            for t in newly_offline:
                push_service.send_push_notification(
                    title="GPS-Signal ausgefallen!",
                    body=f"{t['display_name']} sendet seit über 5 Minuten keine GPS-Position mehr.",
                    category="gps_alerts",
                    team_ids=[t["id"]],
                    include_admin=True,
                )

    except Exception as exc:
        err_msg = str(exc)
        diagnostics_service.log_event("gps_background_worker", f"Fehler im GPS-Worker: {exc}", level="ERROR")
    finally:
        diagnostics_service.record_worker_heartbeat("gps_rules_worker", (time.time() - t0) * 1000.0, err_msg)


def _loop_gps_worker() -> None:
    while not _stop_event.is_set():
        run_gps_rules_tick()
        _stop_event.wait(5.0)


def _loop_traccar_watchdog() -> None:
    while not _stop_event.is_set():
        t0 = time.time()
        err = None
        try:
            traccar_service.start_traccar()
            traccar_service.sync_devices()
        except Exception as exc:
            err = str(exc)
        diagnostics_service.record_worker_heartbeat("traccar_watchdog", (time.time() - t0) * 1000.0, err)
        _stop_event.wait(15.0)


def _loop_status_logger() -> None:
    while not _stop_event.is_set():
        t0 = time.time()
        err = None
        try:
            diagnostics_service.sample_server_metrics()
        except Exception as exc:
            err = str(exc)
        diagnostics_service.record_worker_heartbeat("status_logger", (time.time() - t0) * 1000.0, err)
        _stop_event.wait(10.0)


def _loop_log_flusher() -> None:
    while not _stop_event.is_set():
        t0 = time.time()
        err = None
        try:
            diagnostics_service.flush_logs()
        except Exception as exc:
            err = str(exc)
        diagnostics_service.record_worker_heartbeat("log_flusher", (time.time() - t0) * 1000.0, err)
        _stop_event.wait(30.0)


def start_workers() -> None:
    if os.environ.get("CATCHME_DISABLE_WORKERS") == "1":
        return
    with _start_lock:
        global _workers_started
        if _workers_started:
            return
        _workers_started = True
        for name, target in (
            ("traccar_watchdog", _loop_traccar_watchdog),
            ("gps_rules_worker", _loop_gps_worker),
            ("status_logger", _loop_status_logger),
            ("log_flusher", _loop_log_flusher),
        ):
            threading.Thread(target=target, name=name, daemon=True).start()


def stop_workers() -> None:
    _stop_event.set()
    diagnostics_service.flush_logs()


atexit.register(stop_workers)

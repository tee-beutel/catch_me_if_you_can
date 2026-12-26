"""Core game lifecycle service: phases, auto roles (-30m), halftime swap, stops, catches, cascading undo, replay."""
from __future__ import annotations

import json
import math
import random
import time

from catchme import config
from catchme.db.connection import db_session
from catchme.db.repositories import (
    game_repo,
    geo_repo,
    ledger_repo,
    powerup_repo,
    settings_repo,
    team_repo,
)
from catchme.services import (
    diagnostics_service,
    geo_service,
    powerup_service,
    push_service,
    scoring_service,
    stops_service,
    telegram_service,
)


def get_phase_info(now: float | None = None, conn=None) -> dict:
    ts = now if now is not None else time.time()
    game_cfg = settings_repo.get_setting("game_config", conn=conn)
    start_ts, end_ts, halftime_ts = powerup_service.parse_game_bounds(game_cfg)
    pre_sec = max(1, int(game_cfg.get("pre_game_min", 5))) * 60
    post_sec = max(1, int(game_cfg.get("post_game_min", 5))) * 60

    if start_ts is None or end_ts is None or end_ts <= start_ts:
        return {
            "phase": "inactive",
            "label": "Kein aktives Zeitfenster",
            "start_ts": start_ts,
            "end_ts": end_ts,
            "halftime_ts": halftime_ts,
            "countdown_sec": None,
            "is_second_half": False,
        }

    if ts < start_ts - pre_sec:
        phase = "inactive"
        label = "Vorbereitung"
        countdown = int(start_ts - ts)
    elif ts < start_ts:
        phase = "pre_game"
        label = "Start-Countdown"
        countdown = int(start_ts - ts)
    elif ts < end_ts:
        phase = "game"
        label = "Spiel läuft"
        countdown = int(end_ts - ts)
    elif ts < end_ts + post_sec:
        phase = "post_game"
        label = "Nachmeldephase"
        countdown = int((end_ts + post_sec) - ts)
    else:
        phase = "finished"
        label = "Spiel beendet"
        countdown = 0

    is_second_half = bool(halftime_ts is not None and ts >= halftime_ts)
    return {
        "phase": phase,
        "label": label,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "halftime_ts": halftime_ts,
        "countdown_sec": max(0, countdown),
        "is_second_half": is_second_half,
    }


def check_auto_role_assignment(now: float | None = None) -> bool:
    """30 min before start_time, assign balanced random roles to active teams lacking a role."""
    ts = now if now is not None else time.time()
    with db_session(write=True) as conn:
        game_cfg = settings_repo.get_setting("game_config", conn=conn)
        start_ts, _, _ = powerup_service.parse_game_bounds(game_cfg)
        if start_ts is None:
            return False
        offset_sec = max(1, int(game_cfg.get("auto_role_assign_min", 30))) * 60
        if ts < (start_ts - offset_sec):
            return False

        teams = team_repo.list_teams(include_deactivated=False, conn=conn)
        unassigned = [t for t in teams if not t["role"]]
        if not unassigned:
            return False

        catchers = sum(1 for t in teams if t["role"] == "catcher")
        runners = sum(1 for t in teams if t["role"] == "runner")
        shuffled = list(unassigned)
        random.shuffle(shuffled)
        for t in shuffled:
            if runners <= catchers:
                role = "runner"
                runners += 1
            else:
                role = "catcher"
                catchers += 1
            team_repo.set_team_role(t["id"], role, at_ts=ts, conn=conn)

        # Ensure initial stops exist once roles are assigned
        if not game_repo.get_active_stops(conn=conn):
            stops_service.draw_initial_stops(conn=conn, clear_history=False, reason="auto_role_init")

    diagnostics_service.log_event("game_actions", f"Automatische Rollenzuweisung für {len(unassigned)} Team(s) durchgeführt.")
    return True


def perform_halftime_swap(at_ts: float | None = None, force: bool = False) -> dict:
    """Mirror team roles at halftime, end running powerups, clean old runner stop requests, optionally reroll stops."""
    ts = at_ts if at_ts is not None else time.time()
    with db_session(write=True) as conn:
        game_cfg = settings_repo.get_setting("game_config", conn=conn)
        flags = settings_repo.get_setting("runtime_flags", conn=conn)
        start_ts, end_ts, halftime_ts = powerup_service.parse_game_bounds(game_cfg)

        if not force:
            if not game_cfg.get("halftime_swap", True) or halftime_ts is None or ts < halftime_ts:
                return {"swapped": False}
            if float(flags.get("halftime_swapped_at") or 0) >= float(start_ts or 0):
                return {"swapped": False}

        teams = team_repo.list_teams(include_deactivated=False, conn=conn)
        swapped_teams = []
        former_runners = set()
        for t in teams:
            if t["role"] == "runner":
                former_runners.add(t["id"])
                team_repo.set_team_role(t["id"], "catcher", at_ts=ts, conn=conn)
                swapped_teams.append((t["display_name"], "Fänger"))
            elif t["role"] == "catcher":
                team_repo.set_team_role(t["id"], "runner", at_ts=ts, conn=conn)
                swapped_teams.append((t["display_name"], "Läufer"))

        # End active powerups
        expired_pu = powerup_service.expire_all_active_for_halftime(now=ts, conn=conn)

        # Clean open stop requests of former runners (catch requests get 5-min grace window)
        pending = game_repo.list_pending_requests(status="pending", conn=conn)
        cleaned_reqs = 0
        for req in pending:
            if req["request_type"] == "stop" and req["team_id"] in former_runners:
                game_repo.update_pending_request(
                    req["id"],
                    status="rejected",
                    resolved_at=ts,
                    gps_note="Halbzeit-Rollentausch: Läufer-Anfrage beendet",
                    conn=conn,
                )
                cleaned_reqs += 1

        rerolled = None
        if game_cfg.get("halftime_reroll_stops", True):
            rerolled = stops_service.draw_initial_stops(conn=conn, clear_history=True, reason="halftime_reroll")

        flags["halftime_swapped_at"] = ts
        settings_repo.save_setting("runtime_flags", flags, conn=conn)

        if teams:
            game_repo.create_action_log(
                team_id=teams[0]["id"],
                action_type="halftime_swap",
                visibility="public",
                description="Halbzeit-Rollentausch durchgeführt! Läufer und Fänger haben die Rollen getauscht.",
                submitted_at=ts,
                actual_at=ts,
                metadata={"expired_powerups": expired_pu, "cleaned_requests": cleaned_reqs},
                conn=conn,
            )

    diagnostics_service.log_event("game_actions", "Halbzeit-Rollentausch ausgeführt", {"swapped": len(swapped_teams)})
    push_service.send_push_notification(
        title="Halbzeit — Rollentausch!",
        body="Die Rollen wurden getauscht. Prüft euer Dashboard für eure neue Rolle!",
        category="phase_changes",
        include_admin=True,
    )
    telegram_service.send_telegram_message("🔄 Halbzeit-Rollentausch durchgeführt!")
    return {"swapped": True, "count": len(swapped_teams), "rerolled": rerolled}


def _complete_stop_award(
    conn,
    team_id: str,
    stop_name: str,
    submitted_at: float,
    actual_at: float,
    gps_distance: float | None = None,
    is_late: bool = False,
    manual: bool = False,
) -> dict:
    game_cfg = settings_repo.get_setting("game_config", conn=conn)
    parsed = stops_service.parse_dataset(game_cfg.get("active_dataset"))
    active_names = {r["stop_name"] for r in game_repo.get_active_stops(conn=conn)}
    bonus_names = {r["stop_name"] for r in game_repo.get_bonus_stops(conn=conn)}

    if stop_name not in active_names and stop_name not in bonus_names:
        raise ValueError(f"Haltestelle '{stop_name}' ist aktuell nicht aktiv.")

    is_bonus = stop_name in bonus_names
    stop_meta = parsed["stops"].get(stop_name, {"factor": 1.0})
    factor = float(stop_meta.get("factor", 1.0))
    base_pts = float(game_cfg.get("base_stop_points", 10))
    bonus_pts = float(game_cfg.get("bonus_stop_points", 2))

    sizing = stops_service.get_effective_sizing(conn=conn, filename=game_cfg.get("active_dataset"))
    team = team_repo.get_team_by_id(team_id, conn=conn)
    team_name = team["display_name"] if team else team_id

    # Swap stop out & draw replacement
    if is_bonus:
        game_repo.remove_bonus_stop(stop_name, at_ts=actual_at, reason="reached", conn=conn)
        replacement = stops_service.draw_replacement_stop(parsed, extra_exclude={stop_name}, conn=conn)
        if replacement:
            game_repo.add_bonus_stop(replacement, at_ts=actual_at, reason="replacement", conn=conn)
    else:
        game_repo.remove_active_stop(stop_name, at_ts=actual_at, reason="reached", conn=conn)
        replacement = stops_service.draw_replacement_stop(parsed, extra_exclude={stop_name}, conn=conn)
        if replacement:
            game_repo.add_active_stop(replacement, at_ts=actual_at, reason="replacement", conn=conn)

    game_repo.append_stop_history(stop_name, at_ts=actual_at, max_history=sizing["max_history"], conn=conn)

    total_pts = round(base_pts * factor + (bonus_pts if is_bonus else 0.0), 2)
    desc = f"{team_name} erreicht {'Bonushaltestelle ' if is_bonus else ''}'{stop_name}' (+{total_pts:g} Pkt.)"
    action_id = game_repo.create_action_log(
        team_id=team_id,
        action_type="stop_reached",
        visibility="public",
        description=desc,
        submitted_at=submitted_at,
        actual_at=actual_at,
        is_late=is_late,
        metadata={
            "stop_name": stop_name,
            "is_bonus": is_bonus,
            "factor": factor,
            "replacement_stop": replacement,
            "gps_distance": gps_distance,
            "manual": manual,
        },
        conn=conn,
    )

    ledger = scoring_service.record_stop_points(
        team_id=team_id,
        stop_name=stop_name,
        base_points=base_pts,
        factor=factor,
        is_bonus=is_bonus,
        bonus_points=bonus_pts,
        parent_action_id=action_id,
        submitted_at=submitted_at,
        actual_at=actual_at,
        is_late=is_late,
        conn=conn,
    )

    return {
        "action_id": action_id,
        "stop_name": stop_name,
        "is_bonus": is_bonus,
        "replacement": replacement,
        "points": total_pts,
        "ledger": ledger,
    }


def submit_stop_claim(team_id: str, stop_name: str, now: float | None = None) -> dict:
    """Runner submits reaching a stop: runs GPS check (5m auto-approve, historical match, or 1m recheck)."""
    ts = now if now is not None else time.time()
    push_jobs = []
    with db_session(write=True) as conn:
        team = team_repo.get_team_by_id(team_id, conn=conn)
        if not team or team["deactivated"]:
            raise ValueError("Team nicht gefunden.")
        if team["role"] != "runner":
            raise ValueError("Nur Läufer können Haltestellen melden.")

        phase = get_phase_info(now=ts, conn=conn)
        if phase["phase"] not in ("game", "post_game"):
            raise ValueError("Haltestellen können nur während des laufenden Spiels gemeldet werden.")

        # Check stop construction block
        for blocked in powerup_service.get_blocked_stops_for_runners(now=ts, conn=conn):
            if blocked["stop_name"] == stop_name:
                raise ValueError(f"'{stop_name}' ist aktuell als Baustelle blockiert (noch {blocked['remaining_sec']}s).")

        active_map = {r["stop_name"]: r["activated_at"] for r in game_repo.get_active_stops(conn=conn)}
        bonus_map = {r["stop_name"]: r["activated_at"] for r in game_repo.get_bonus_stops(conn=conn)}
        if stop_name in active_map:
            activated_at = active_map[stop_name]
        elif stop_name in bonus_map:
            activated_at = bonus_map[stop_name]
        else:
            raise ValueError(f"'{stop_name}' ist keine aktive Haltestelle.")

        # Prevent duplicate pending stop request
        existing = game_repo.list_pending_requests(status="pending", team_id=team_id, request_type="stop", conn=conn)
        if any(r["stop_name"] == stop_name for r in existing):
            raise ValueError(f"Für '{stop_name}' läuft bereits eine Anfrage.")

        game_cfg = settings_repo.get_setting("game_config", conn=conn)
        parsed = stops_service.parse_dataset(game_cfg.get("active_dataset"))
        stop_data = parsed["stops"].get(stop_name)
        radius = float(game_cfg.get("stop_radius_meters", 100))

        analysis = {"status": "pending_recheck", "actual_timestamp": None, "distance": None, "note": "Kein GPS"}
        if stop_data:
            analysis = geo_service.analyze_stop_gps(
                team_id=team_id,
                stop_lat=stop_data["lat"],
                stop_lon=stop_data["lon"],
                radius_m=radius,
                activated_at=activated_at,
                submitted_at=ts,
                conn=conn,
            )

        if analysis["status"] == "auto_approved":
            actual_at = float(analysis["actual_timestamp"] or ts)
            res = _complete_stop_award(
                conn=conn,
                team_id=team_id,
                stop_name=stop_name,
                submitted_at=ts,
                actual_at=actual_at,
                gps_distance=analysis["distance"],
                is_late=False,
            )
            push_jobs.append(
                {
                    "title": "Haltestelle erreicht!",
                    "body": f"{team['display_name']}: '{stop_name}' (+{res['points']:g} Pkt.)",
                    "category": "stop_updates",
                    "include_admin": True,
                }
            )
            result = {"status": "approved", "auto": True, **res, "gps_note": analysis["note"]}
        elif analysis["status"] == "historical_match":
            req_id = game_repo.create_pending_request(
                request_type="stop",
                team_id=team_id,
                stop_name=stop_name,
                submitted_at=ts,
                gps_check_until=None,
                detected_actual_timestamp=analysis["actual_timestamp"],
                detected_distance=analysis["distance"],
                gps_verified=True,
                gps_note=analysis["note"],
                notified_admin=True,
                conn=conn,
            )
            push_jobs.append(
                {
                    "title": "Haltestellen-Anfrage (GPS historisch bestätigt)",
                    "body": f"{team['display_name']} meldet '{stop_name}'. {analysis['note']}",
                    "category": "stop_updates",
                    "include_admin": True,
                }
            )
            result = {"status": "pending_admin", "request_id": req_id, "gps_verified": True, "gps_note": analysis["note"]}
        else:
            req_id = game_repo.create_pending_request(
                request_type="stop",
                team_id=team_id,
                stop_name=stop_name,
                submitted_at=ts,
                gps_check_until=ts + 60.0,
                detected_distance=analysis["distance"],
                gps_verified=False,
                gps_note=analysis["note"],
                notified_admin=False,
                conn=conn,
            )
            result = {"status": "pending_recheck", "request_id": req_id, "gps_verified": False, "gps_note": analysis["note"]}

    for job in push_jobs:
        push_service.send_push_notification(**job)
    return result


def submit_catcher_mission_claim(team_id: str, purchase_id: int, now: float | None = None) -> dict:
    """Catcher claims completion of their custom catcher_stop mission."""
    ts = now if now is not None else time.time()
    with db_session(write=True) as conn:
        powerup_repo.expire_due_purchases(now=ts, conn=conn)
        p = powerup_repo.get_purchase(purchase_id, conn=conn)
        if not p or p["buyer_team_id"] != team_id or p["powerup_type"] != "catcher_stop":
            raise ValueError("Fänger-Mission nicht gefunden.")
        if p["status"] != "active":
            raise ValueError("Diese Fänger-Mission ist nicht mehr aktiv.")

        payload = p.get("payload") or {}
        game_cfg = settings_repo.get_setting("game_config", conn=conn)
        radius = float(game_cfg.get("stop_radius_meters", 100))
        analysis = geo_service.analyze_stop_gps(
            team_id=team_id,
            stop_lat=float(payload["lat"]),
            stop_lon=float(payload["lon"]),
            radius_m=radius,
            activated_at=float(p["active_from"]),
            submitted_at=ts,
            conn=conn,
        )
        team = team_repo.get_team_by_id(team_id, conn=conn)
        label = payload.get("label") or "Fänger-Ziel"
        pts = float(payload.get("reward_points", 10))

        if analysis["status"] == "auto_approved":
            actual_at = float(analysis["actual_timestamp"] or ts)
            powerup_repo.update_purchase(purchase_id, status="completed", completed_at=actual_at, conn=conn)
            action_id = game_repo.create_action_log(
                team_id=team_id,
                action_type="catcher_mission",
                visibility="public",
                description=f"{team['display_name']} schließt Fänger-Mission '{label}' ab (+{pts:g} Pkt.)",
                submitted_at=ts,
                actual_at=actual_at,
                metadata={"purchase_id": purchase_id, "gps_distance": analysis["distance"]},
                conn=conn,
            )
            scoring_service.record_catcher_mission_points(
                team_id=team_id,
                stop_label=label,
                points=pts,
                parent_action_id=action_id,
                purchase_id=purchase_id,
                submitted_at=ts,
                actual_at=actual_at,
                conn=conn,
            )
            return {"status": "approved", "points": pts, "action_id": action_id}

        req_id = game_repo.create_pending_request(
            request_type="catcher_mission",
            team_id=team_id,
            stop_name=label,
            submitted_at=ts,
            gps_check_until=ts + 60.0 if analysis["status"] == "pending_recheck" else None,
            detected_actual_timestamp=analysis["actual_timestamp"],
            detected_distance=analysis["distance"],
            gps_verified=(analysis["status"] == "historical_match"),
            gps_note=analysis["note"],
            powerup_purchase_id=purchase_id,
            notified_admin=(analysis["status"] == "historical_match"),
            conn=conn,
        )
        return {"status": "pending", "request_id": req_id, "gps_note": analysis["note"]}


def _execute_catch(
    conn,
    hunter_id: str,
    prey_id: str,
    submitted_at: float,
    actual_at: float,
    gps_distance: float | None = None,
    manual: bool = False,
) -> dict:
    game_cfg = settings_repo.get_setting("game_config", conn=conn)
    hunter = team_repo.get_team_by_id(hunter_id, conn=conn)
    prey = team_repo.get_team_by_id(prey_id, conn=conn)
    hunter_pts = float(game_cfg.get("catch_hunter_points", 15))
    prey_penalty = float(game_cfg.get("catch_prey_penalty", -10))

    bounty = powerup_service.get_active_bounty(hunter_id, prey_id, actual_at, conn=conn)
    bounty_pts = float((bounty.get("payload") or {}).get("reward_points", 10)) if bounty else 0.0
    bounty_id = bounty["id"] if bounty else None
    if bounty:
        powerup_repo.update_purchase(bounty["id"], status="completed", completed_at=actual_at, conn=conn)

    bounty_txt = f" (+{bounty_pts:g} Kopfgeld!)" if bounty else ""
    desc = f"{hunter['display_name']} fängt {prey['display_name']}! (+{hunter_pts:g} / {prey_penalty:g} Pkt.){bounty_txt}"
    action_id = game_repo.create_action_log(
        team_id=hunter_id,
        action_type="catch",
        visibility="public",
        description=desc,
        submitted_at=submitted_at,
        actual_at=actual_at,
        metadata={
            "hunter_id": hunter_id,
            "prey_id": prey_id,
            "bounty_purchase_id": bounty_id,
            "gps_distance": gps_distance,
            "manual": manual,
        },
        conn=conn,
    )
    ledger = scoring_service.record_catch_points(
        hunter_id=hunter_id,
        prey_id=prey_id,
        hunter_points=hunter_pts,
        prey_penalty=prey_penalty,
        bounty_points=bounty_pts,
        bounty_purchase_id=bounty_id,
        parent_action_id=action_id,
        submitted_at=submitted_at,
        actual_at=actual_at,
        conn=conn,
    )
    return {"action_id": action_id, "bounty_awarded": bool(bounty), "bounty_points": bounty_pts, "ledger": ledger}


def _can_report_catch_pair(hunter_id: str, prey_id: str, ts: float, conn) -> tuple[bool, str]:
    """Allow normal catch during game/post_game, plus 5-min grace window after halftime swap."""
    hunter = team_repo.get_team_by_id(hunter_id, conn=conn)
    prey = team_repo.get_team_by_id(prey_id, conn=conn)
    if not hunter or not prey or hunter["deactivated"] or prey["deactivated"]:
        return False, "Team nicht gefunden oder deaktiviert."
    if hunter_id == prey_id:
        return False, "Ein Team kann sich nicht selbst fangen."

    if hunter["role"] == "catcher" and prey["role"] == "runner":
        return True, ""

    # 5-min grace window after halftime swap (roles mirrored recently)
    flags = settings_repo.get_setting("runtime_flags", conn=conn)
    swap_ts = float(flags.get("halftime_swapped_at") or 0.0)
    if swap_ts > 0 and (ts - swap_ts) <= 300.0 and hunter["role"] == "runner" and prey["role"] == "catcher":
        return True, ""

    return False, "Ungültige Rollenkombination für Fangmeldung."


def submit_catch_claim(requester_id: str, other_team_id: str, now: float | None = None) -> dict:
    """Catcher reports catching a runner, or runner reports being caught; mutual confirmation triggers immediate award."""
    ts = now if now is not None else time.time()
    push_jobs = []
    with db_session(write=True) as conn:
        req_team = team_repo.get_team_by_id(requester_id, conn=conn)
        other = team_repo.get_team_by_id(other_team_id, conn=conn)
        if not req_team or not other:
            raise ValueError("Team nicht gefunden.")

        phase = get_phase_info(now=ts, conn=conn)
        if phase["phase"] not in ("game", "post_game"):
            raise ValueError("Fänge können nur im laufenden Spiel oder in der Nachmeldephase gemeldet werden.")

        # Determine hunter & prey (handle 5-min post-halftime grace window too)
        ok_normal, _ = _can_report_catch_pair(requester_id, other_team_id, ts, conn)
        ok_rev, _ = _can_report_catch_pair(other_team_id, requester_id, ts, conn)
        if ok_normal and req_team["role"] == "catcher":
            hunter_id, prey_id = requester_id, other_team_id
        elif ok_rev and other["role"] == "catcher":
            hunter_id, prey_id = other_team_id, requester_id
        elif ok_normal:
            hunter_id, prey_id = requester_id, other_team_id
        elif ok_rev:
            hunter_id, prey_id = other_team_id, requester_id
        else:
            raise ValueError("Nur Fänger- und Läufer-Teams können einen Fang gegeneinander melden.")

        # 5-min duplicate protection against already completed catches
        recent_logs, _ = game_repo.list_action_logs(include_undone=False, limit=30, conn=conn)
        for lg in recent_logs:
            if lg["action_type"] == "catch":
                meta = lg.get("metadata") or {}
                if meta.get("hunter_id") == hunter_id and meta.get("prey_id") == prey_id and (ts - lg["actual_at"]) <= 300.0:
                    raise ValueError("Dieser Fang wurde in den letzten 5 Minuten bereits gewertet (Duplikatschutz).")

        # Check if matching pending request from the other side already exists!
        pending_catches = game_repo.list_pending_requests(status="pending", request_type="catch", conn=conn)
        matching = None
        for pc in pending_catches:
            if pc["team_id"] == hunter_id and pc["target_team_id"] == prey_id:
                matching = pc
                break

        if matching:
            already_confirmed_by_this = (
                (requester_id == hunter_id and matching["confirmed_by_requester"])
                or (requester_id == prey_id and matching["confirmed_by_target"])
            )
            if already_confirmed_by_this:
                raise ValueError("Ihr habt diesen Fang bereits gemeldet.")

            prox = geo_service.analyze_catch_gps(hunter_id, prey_id, ts, conn=conn)
            actual_at = float(prox["actual_timestamp"] or ts)
            res = _execute_catch(
                conn=conn,
                hunter_id=hunter_id,
                prey_id=prey_id,
                submitted_at=ts,
                actual_at=actual_at,
                gps_distance=prox["distance"],
            )
            game_repo.update_pending_request(
                matching["id"],
                confirmed_by_requester=True,
                confirmed_by_target=True,
                detected_actual_timestamp=actual_at,
                detected_distance=prox["distance"],
                status="approved",
                resolved_at=ts,
                conn=conn,
            )
            push_jobs.append(
                {
                    "title": "Fang bestätigt!",
                    "body": f"{team_repo.get_team_by_id(hunter_id, conn=conn)['display_name']} hat {team_repo.get_team_by_id(prey_id, conn=conn)['display_name']} gefangen!",
                    "category": "catches",
                    "include_admin": True,
                }
            )
            return {"status": "approved", **res}

        # Create pending mutual-confirmation catch request
        by_hunter = requester_id == hunter_id
        prox = geo_service.analyze_catch_gps(hunter_id, prey_id, ts, conn=conn)
        req_id = game_repo.create_pending_request(
            request_type="catch",
            team_id=hunter_id,
            target_team_id=prey_id,
            submitted_at=ts,
            detected_actual_timestamp=prox["actual_timestamp"],
            detected_distance=prox["distance"],
            gps_verified=prox["matched"],
            gps_note=f"GPS-Annäherung ({prox['distance']} m)" if prox["matched"] else "Wartet auf Gegenbestätigung",
            notified_admin=True,
            confirmed_by_requester=by_hunter,
            confirmed_by_target=(not by_hunter),
            conn=conn,
        )
        counterpart_id = prey_id if by_hunter else hunter_id
        push_jobs.append(
            {
                "title": "Fang-Bestätigung erforderlich",
                "body": f"{req_team['display_name']} hat einen Fang gemeldet – bitte im Dashboard bestätigen oder ablehnen.",
                "category": "catches",
                "team_ids": [counterpart_id],
                "include_admin": True,
            }
        )
        result = {"status": "pending_confirmation", "request_id": req_id}

    for job in push_jobs:
        push_service.send_push_notification(**job)
    return result


def submit_admin_catch_claim(hunter_id: str, now: float | None = None) -> dict:
    """Catcher with active catch_admin powerup claims catching the Admin."""
    ts = now if now is not None else time.time()
    with db_session(write=True) as conn:
        powerup_repo.expire_due_purchases(now=ts, conn=conn)
        active = powerup_repo.list_purchases(
            buyer_team_id=hunter_id,
            powerup_type="catch_admin",
            statuses=["active"],
            conn=conn,
        )
        if not active:
            raise ValueError("Kein aktives 'Catch the Admin'-Powerup vorhanden.")
        purchase = active[0]
        existing = game_repo.list_pending_requests(status="pending", team_id=hunter_id, request_type="admin_catch", conn=conn)
        if existing:
            raise ValueError("Es läuft bereits eine Catch-the-Admin-Anfrage.")

        prox = geo_service.analyze_catch_gps(hunter_id, config.ADMIN_LOCATION_ID, ts, conn=conn)
        req_id = game_repo.create_pending_request(
            request_type="admin_catch",
            team_id=hunter_id,
            submitted_at=ts,
            detected_actual_timestamp=prox["actual_timestamp"],
            detected_distance=prox["distance"],
            gps_verified=prox["matched"],
            gps_note=f"GPS-Annäherung an Admin ({prox['distance']} m)" if prox["matched"] else "Keine GPS-Annäherung erkannt",
            powerup_purchase_id=purchase["id"],
            notified_admin=True,
            conn=conn,
        )
    push_service.send_push_notification(
        title="Catch the Admin!",
        body=f"Team {hunter_id} meldet einen Admin-Fang zur Bestätigung!",
        category="catches",
        include_admin=True,
    )
    return {"status": "pending_admin", "request_id": req_id}


def process_pending_request_action(req_id: int, decision: str, actor: str = "admin", now: float | None = None) -> dict:
    """Approve, reject, or cancel a pending request (used by Admin, counterparty, or requester undo)."""
    ts = now if now is not None else time.time()
    with db_session(write=True) as conn:
        req = game_repo.get_pending_request(req_id, conn=conn)
        if not req:
            raise ValueError("Anfrage nicht gefunden.")
        if req["status"] != "pending":
            raise ValueError("Diese Anfrage wurde bereits bearbeitet.")

        if decision in ("reject", "cancel"):
            new_status = "cancelled" if decision == "cancel" else "rejected"
            updated = game_repo.update_pending_request(req_id, status=new_status, resolved_at=ts, conn=conn)
            return {"status": new_status, "request": updated}

        if decision != "approve":
            raise ValueError("Ungültige Entscheidung.")

        rtype = req["request_type"]
        if rtype == "stop":
            actual_at = float(req["detected_actual_timestamp"] or req["submitted_at"] or ts)
            res = _complete_stop_award(
                conn=conn,
                team_id=req["team_id"],
                stop_name=req["stop_name"],
                submitted_at=float(req["submitted_at"]),
                actual_at=actual_at,
                gps_distance=req.get("detected_distance"),
                is_late=bool(req.get("detected_actual_timestamp")),
            )
            game_repo.update_pending_request(req_id, status="approved", resolved_at=ts, conn=conn)
            return {"status": "approved", **res}

        if rtype == "catcher_mission":
            p = powerup_repo.get_purchase(req["powerup_purchase_id"], conn=conn)
            payload = (p or {}).get("payload") or {}
            pts = float(payload.get("reward_points", 10))
            label = req.get("stop_name") or payload.get("label") or "Fänger-Ziel"
            actual_at = float(req["detected_actual_timestamp"] or req["submitted_at"] or ts)
            if p:
                powerup_repo.update_purchase(p["id"], status="completed", completed_at=actual_at, conn=conn)
            team = team_repo.get_team_by_id(req["team_id"], conn=conn)
            action_id = game_repo.create_action_log(
                team_id=req["team_id"],
                action_type="catcher_mission",
                visibility="public",
                description=f"{team['display_name']} schließt Fänger-Mission '{label}' ab (+{pts:g} Pkt.)",
                submitted_at=float(req["submitted_at"]),
                actual_at=actual_at,
                metadata={"purchase_id": req["powerup_purchase_id"], "approved_by": actor},
                conn=conn,
            )
            scoring_service.record_catcher_mission_points(
                team_id=req["team_id"],
                stop_label=label,
                points=pts,
                parent_action_id=action_id,
                purchase_id=int(req["powerup_purchase_id"] or 0),
                submitted_at=float(req["submitted_at"]),
                actual_at=actual_at,
                conn=conn,
            )
            game_repo.update_pending_request(req_id, status="approved", resolved_at=ts, conn=conn)
            return {"status": "approved", "action_id": action_id, "points": pts}

        if rtype == "catch":
            prox = geo_service.analyze_catch_gps(req["team_id"], req["target_team_id"], float(req["submitted_at"]), conn=conn)
            actual_at = float(req.get("detected_actual_timestamp") or prox["actual_timestamp"] or req["submitted_at"])
            res = _execute_catch(
                conn=conn,
                hunter_id=req["team_id"],
                prey_id=req["target_team_id"],
                submitted_at=float(req["submitted_at"]),
                actual_at=actual_at,
                gps_distance=prox["distance"],
            )
            game_repo.update_pending_request(
                req_id,
                confirmed_by_requester=True,
                confirmed_by_target=True,
                status="approved",
                resolved_at=ts,
                conn=conn,
            )
            return {"status": "approved", **res}

        if rtype == "admin_catch":
            p = powerup_repo.get_purchase(req["powerup_purchase_id"], conn=conn)
            payload = (p or {}).get("payload") or {}
            pts = float(payload.get("reward_points", 15))
            actual_at = float(req["detected_actual_timestamp"] or req["submitted_at"] or ts)
            if p:
                powerup_repo.update_purchase(p["id"], status="completed", completed_at=actual_at, conn=conn)
            team = team_repo.get_team_by_id(req["team_id"], conn=conn)
            action_id = game_repo.create_action_log(
                team_id=req["team_id"],
                action_type="admin_catch",
                visibility="public",
                description=f"{team['display_name']} fängt die Spielleitung (Catch the Admin: +{pts:g} Pkt.)!",
                submitted_at=float(req["submitted_at"]),
                actual_at=actual_at,
                metadata={"purchase_id": req["powerup_purchase_id"]},
                conn=conn,
            )
            scoring_service.record_admin_catch_points(
                hunter_id=req["team_id"],
                points=pts,
                purchase_id=int(req["powerup_purchase_id"] or 0),
                parent_action_id=action_id,
                submitted_at=float(req["submitted_at"]),
                actual_at=actual_at,
                conn=conn,
            )
            game_repo.update_pending_request(req_id, status="approved", resolved_at=ts, conn=conn)
            return {"status": "approved", "action_id": action_id, "points": pts}

        raise ValueError(f"Unbekannter Anfrage-Typ: {rtype}")


def admin_manual_stop(team_id: str, stop_name: str, now: float | None = None) -> dict:
    ts = now if now is not None else time.time()
    with db_session(write=True) as conn:
        return _complete_stop_award(
            conn=conn,
            team_id=team_id,
            stop_name=stop_name,
            submitted_at=ts,
            actual_at=ts,
            manual=True,
        )


def admin_manual_catch(hunter_id: str, prey_id: str, now: float | None = None) -> dict:
    ts = now if now is not None else time.time()
    with db_session(write=True) as conn:
        return _execute_catch(
            conn=conn,
            hunter_id=hunter_id,
            prey_id=prey_id,
            submitted_at=ts,
            actual_at=ts,
            manual=True,
        )


def admin_manual_points(team_id: str, points: float, reason: str, now: float | None = None) -> dict:
    ts = now if now is not None else time.time()
    with db_session(write=True) as conn:
        team = team_repo.get_team_by_id(team_id, conn=conn)
        if not team:
            raise ValueError("Team nicht gefunden.")
        sign = "+" if float(points) >= 0 else ""
        action_id = game_repo.create_action_log(
            team_id=team_id,
            action_type="manual_points",
            visibility="public",
            description=f"Manuelle Punktekorrektur für {team['display_name']}: {sign}{float(points):g} Pkt. ({reason.strip() or 'ohne Grund'})",
            submitted_at=ts,
            actual_at=ts,
            metadata={"reason": reason},
            conn=conn,
        )
        ev_id = scoring_service.record_manual_adjustment(
            team_id=team_id,
            points=points,
            reason=reason,
            parent_action_id=action_id,
            at_ts=ts,
            conn=conn,
        )
        return {"action_id": action_id, "score_event_id": ev_id}


def admin_manual_tokens(team_id: str, amount: int, reason: str = "", now: float | None = None) -> int:
    ts = now if now is not None else time.time()
    with db_session(write=True) as conn:
        team = team_repo.get_team_by_id(team_id, conn=conn)
        if not team:
            raise ValueError("Team nicht gefunden.")
        adj_id = ledger_repo.add_token_adjustment(team_id, int(amount), reason=reason, created_at=ts, conn=conn)
        sign = "+" if int(amount) >= 0 else ""
        game_repo.create_action_log(
            team_id=team_id,
            action_type="manual_tokens",
            visibility="admin_only",
            description=f"Manuelle Token-Korrektur für {team['display_name']}: {sign}{int(amount)} Tokens ({reason.strip() or 'ohne Grund'})",
            submitted_at=ts,
            actual_at=ts,
            metadata={"token_adjustment_id": adj_id, "amount": int(amount)},
            conn=conn,
        )
        return adj_id


def undo_action_cascading(action_id: int, now: float | None = None) -> dict:
    """Atomically undo an action, all linked score_events via parent_action_id, stop states, and powerup purchases."""
    ts = now if now is not None else time.time()
    with db_session(write=True) as conn:
        action = game_repo.get_action_log(action_id, conn=conn)
        if not action:
            raise ValueError("Aktion nicht gefunden.")
        if action["is_undone"]:
            raise ValueError("Diese Aktion wurde bereits rückgängig gemacht.")

        # 1) Mark action undone
        conn.execute("UPDATE action_logs SET is_undone = 1, undone_at = ? WHERE id = ?", (ts, action_id))

        # 2) Cascading undo of all linked score_events via parent_action_id!
        undone_score_count = ledger_repo.undo_score_events_by_action(action_id, undone_at=ts, conn=conn)

        meta = action.get("metadata") or {}
        atype = action["action_type"]

        # 3) Restore affected stops or powerup states
        if atype == "stop_reached":
            stop_name = meta.get("stop_name")
            replacement = meta.get("replacement_stop")
            is_bonus = bool(meta.get("is_bonus"))
            if replacement:
                if is_bonus:
                    game_repo.remove_bonus_stop(replacement, at_ts=ts, reason="undo", conn=conn)
                else:
                    game_repo.remove_active_stop(replacement, at_ts=ts, reason="undo", conn=conn)
            if stop_name:
                if is_bonus:
                    game_repo.add_bonus_stop(stop_name, at_ts=ts, reason="undo_restore", conn=conn)
                else:
                    game_repo.add_active_stop(stop_name, at_ts=ts, reason="undo_restore", conn=conn)
                conn.execute(
                    "DELETE FROM stop_history WHERE id = (SELECT id FROM stop_history WHERE stop_name = ? ORDER BY id DESC LIMIT 1)",
                    (stop_name,),
                )

        elif atype == "catch":
            bounty_id = meta.get("bounty_purchase_id")
            if bounty_id:
                powerup_repo.update_purchase(int(bounty_id), status="active", completed_at=None, conn=conn)

        elif atype in ("catcher_mission", "admin_catch"):
            pid = meta.get("purchase_id")
            if pid:
                powerup_repo.update_purchase(int(pid), status="active", completed_at=None, conn=conn)

        elif atype == "powerup_purchase":
            pid = meta.get("purchase_id")
            if pid:
                powerup_repo.update_purchase(int(pid), status="undone", completed_at=ts, conn=conn)

        elif atype == "manual_tokens":
            tid = meta.get("token_adjustment_id")
            if tid:
                conn.execute("UPDATE token_adjustments SET is_undone = 1 WHERE id = ?", (int(tid),))

    diagnostics_service.log_event("game_actions", f"Cascading Undo für Aktion #{action_id} ({atype})", {"undone_scores": undone_score_count})
    return {"action_id": action_id, "undone_score_events": undone_score_count}


def reset_game_data(keep_teams_and_settings: bool = True) -> None:
    """Reset runtime game state cleanly and optionally keep teams & settings."""
    now = time.time()
    with db_session(write=True) as conn:
        for tbl in (
            "score_events",
            "token_adjustments",
            "action_logs",
            "pending_requests",
            "powerup_purchases",
            "active_stops",
            "bonus_stops",
            "stop_history",
            "stop_lifecycle",
            "gps_outages",
            "geofence_violations",
            "team_locations",
            "location_history",
        ):
            conn.execute(f"DELETE FROM {tbl}")
        conn.execute("DELETE FROM role_lifecycle")
        if keep_teams_and_settings:
            conn.execute("UPDATE teams SET role = '', next_role = ''")
        else:
            conn.execute("DELETE FROM teams")
            conn.execute("DELETE FROM push_subscriptions")
        flags = settings_repo.get_setting("runtime_flags", conn=conn)
        flags["last_reset_ts"] = now
        flags.pop("halftime_swapped_at", None)
        settings_repo.save_setting("runtime_flags", flags, conn=conn)


def get_replay_payload(is_admin: bool = False, now: float | None = None) -> dict:
    """Build complete replay dataset honoring public visibility & halftime lock rules."""
    ts = now if now is not None else time.time()
    with db_session(write=False) as conn:
        phase = get_phase_info(now=ts, conn=conn)
        game_cfg = settings_repo.get_setting("game_config", conn=conn)
        start_ts = phase["start_ts"]
        end_ts = phase["end_ts"]
        halftime_ts = phase["halftime_ts"]

        if not is_admin:
            if phase["phase"] in ("inactive", "pre_game") or (phase["phase"] == "game" and not phase["is_second_half"]):
                return {"locked": True, "reason": "Das öffentliche Replay wird ab der Halbzeit für die 1. Halbzeit freigeschaltet.", "phase": phase}
            max_public_ts = halftime_ts if phase["phase"] == "game" else (end_ts or ts)
        else:
            # Admin gets live mode with 30s delay during running game
            max_public_ts = (ts - 30.0) if phase["phase"] == "game" else ts

        teams = team_repo.list_teams(include_deactivated=True, conn=conn)
        team_map = {t["id"]: {"id": t["id"], "display_name": t["display_name"], "deactivated": t["deactivated"]} for t in teams}
        parsed = stops_service.parse_dataset(game_cfg.get("active_dataset"))

        locs = geo_repo.get_all_location_history(since_ts=start_ts, until_ts=max_public_ts, conn=conn)
        tracks: dict[str, list[dict]] = {}
        for pt in locs:
            tracks.setdefault(pt["team_id"], []).append(
                {
                    "lat": pt["lat"],
                    "lon": pt["lon"],
                    "ts": pt["timestamp"],
                    "speed": pt["speed"],
                }
            )

        events, _ = game_repo.list_action_logs(visibility="public", include_undone=False, limit=1000, offset=0, conn=conn)
        events = [e for e in events if (start_ts is None or e["actual_at"] >= start_ts - 60) and e["actual_at"] <= max_public_ts]
        events.sort(key=lambda e: e["actual_at"])

        score_events = [
            ev for ev in ledger_repo.list_score_events(include_undone=False, conn=conn)
            if ev["actual_at"] <= max_public_ts
        ]

        stop_life = [
            sl for sl in game_repo.get_stop_lifecycle(conn=conn)
            if sl["activated_at"] <= max_public_ts
        ]
        role_life = [
            rl for rl in team_repo.get_role_history(conn=conn)
            if rl["started_at"] <= max_public_ts
        ]

        t_min = start_ts or (min((pt["timestamp"] for pt in locs), default=ts - 60))
        t_max = max_public_ts

        return {
            "locked": False,
            "is_admin": is_admin,
            "live_mode": is_admin and phase["phase"] == "game",
            "phase": phase,
            "t_min": t_min,
            "t_max": t_max,
            "teams": team_map,
            "tracks": tracks,
            "stops_catalog": parsed["stops"],
            "geofence": parsed["geofence"],
            "stop_lifecycle": stop_life,
            "role_lifecycle": role_life,
            "score_events": score_events,
            "events": events,
        }

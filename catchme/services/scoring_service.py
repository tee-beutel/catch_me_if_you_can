"""First-Class Score Ledger service: single source of truth for live and replay scoring."""
from __future__ import annotations

import sqlite3
import time

from catchme.db.repositories import ledger_repo, team_repo


def record_stop_points(
    team_id: str,
    stop_name: str,
    base_points: float,
    factor: float,
    is_bonus: bool,
    bonus_points: float,
    parent_action_id: int,
    submitted_at: float,
    actual_at: float,
    is_late: bool = False,
    conn: sqlite3.Connection | None = None,
) -> dict:
    earned_base = round(float(base_points) * float(factor), 2)
    base_event_id = ledger_repo.add_score_event(
        team_id=team_id,
        event_type="stop_reached",
        points=earned_base,
        parent_action_id=parent_action_id,
        reference_id=stop_name,
        description=f"Haltestelle '{stop_name}' (Faktor {factor:g}×)",
        submitted_at=submitted_at,
        actual_at=actual_at,
        is_late=is_late,
        conn=conn,
    )
    bonus_event_id = None
    if is_bonus and float(bonus_points) != 0.0:
        bonus_event_id = ledger_repo.add_score_event(
            team_id=team_id,
            event_type="bonus_stop_award",
            points=round(float(bonus_points), 2),
            parent_action_id=parent_action_id,
            reference_id=stop_name,
            description=f"Bonushaltestellen-Extra '{stop_name}'",
            submitted_at=submitted_at,
            actual_at=actual_at,
            is_late=is_late,
            conn=conn,
        )
    return {
        "base_points": earned_base,
        "bonus_points": round(float(bonus_points), 2) if bonus_event_id else 0.0,
        "base_event_id": base_event_id,
        "bonus_event_id": bonus_event_id,
    }


def record_catcher_mission_points(
    team_id: str,
    stop_label: str,
    points: float,
    parent_action_id: int,
    purchase_id: int,
    submitted_at: float,
    actual_at: float,
    conn: sqlite3.Connection | None = None,
) -> int:
    return ledger_repo.add_score_event(
        team_id=team_id,
        event_type="catcher_mission_completed",
        points=round(float(points), 2),
        parent_action_id=parent_action_id,
        reference_id=str(purchase_id),
        description=f"Fänger-Mission abgeschlossen ({stop_label})",
        submitted_at=submitted_at,
        actual_at=actual_at,
        is_late=False,
        conn=conn,
    )


def record_catch_points(
    hunter_id: str,
    prey_id: str,
    hunter_points: float,
    prey_penalty: float,
    bounty_points: float,
    bounty_purchase_id: int | None,
    parent_action_id: int,
    submitted_at: float,
    actual_at: float,
    is_late: bool = False,
    conn: sqlite3.Connection | None = None,
) -> dict:
    hunter_ev = ledger_repo.add_score_event(
        team_id=hunter_id,
        event_type="catch_hunter_reward",
        points=round(float(hunter_points), 2),
        parent_action_id=parent_action_id,
        reference_id=prey_id,
        description=f"Fangprämie für Fang von {prey_id}",
        submitted_at=submitted_at,
        actual_at=actual_at,
        is_late=is_late,
        conn=conn,
    )
    prey_ev = ledger_repo.add_score_event(
        team_id=prey_id,
        event_type="catch_prey_penalty",
        points=round(float(prey_penalty), 2),
        parent_action_id=parent_action_id,
        reference_id=hunter_id,
        description=f"Gefangen von {hunter_id}",
        submitted_at=submitted_at,
        actual_at=actual_at,
        is_late=is_late,
        conn=conn,
    )
    bounty_ev = None
    if bounty_purchase_id is not None and float(bounty_points) != 0.0:
        bounty_ev = ledger_repo.add_score_event(
            team_id=hunter_id,
            event_type="bounty_reward",
            points=round(float(bounty_points), 2),
            parent_action_id=parent_action_id,
            reference_id=str(bounty_purchase_id),
            description=f"Kopfgeld-Extrapunkte für {prey_id}",
            submitted_at=submitted_at,
            actual_at=actual_at,
            is_late=is_late,
            conn=conn,
        )
    return {
        "hunter_event_id": hunter_ev,
        "prey_event_id": prey_ev,
        "bounty_event_id": bounty_ev,
    }


def record_admin_catch_points(
    hunter_id: str,
    points: float,
    purchase_id: int,
    parent_action_id: int,
    submitted_at: float,
    actual_at: float,
    conn: sqlite3.Connection | None = None,
) -> int:
    return ledger_repo.add_score_event(
        team_id=hunter_id,
        event_type="admin_catch_reward",
        points=round(float(points), 2),
        parent_action_id=parent_action_id,
        reference_id=str(purchase_id),
        description="Extrapunkte für Catch the Admin",
        submitted_at=submitted_at,
        actual_at=actual_at,
        is_late=False,
        conn=conn,
    )


def record_manual_adjustment(
    team_id: str,
    points: float,
    reason: str,
    parent_action_id: int,
    at_ts: float | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    ts = at_ts if at_ts is not None else time.time()
    return ledger_repo.add_score_event(
        team_id=team_id,
        event_type="manual_adjustment",
        points=round(float(points), 2),
        parent_action_id=parent_action_id,
        reference_id="admin_manual",
        description=reason.strip() or "Manuelle Korrektur durch Spielleitung",
        submitted_at=ts,
        actual_at=ts,
        is_late=False,
        conn=conn,
    )


def get_leaderboard(up_to_ts: float | None = None, conn: sqlite3.Connection | None = None) -> list[dict]:
    teams = team_repo.list_teams(include_deactivated=False, conn=conn)
    scores = ledger_repo.get_all_team_scores(up_to_ts=up_to_ts, conn=conn)
    board = []
    for t in teams:
        board.append(
            {
                "team_id": t["id"],
                "display_name": t["display_name"],
                "role": t["role"],
                "score": scores.get(t["id"], 0.0),
            }
        )
    board.sort(key=lambda item: (-item["score"], item["display_name"].lower()))
    return board

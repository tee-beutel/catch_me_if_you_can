"""Sauberes Punkte-Ledger (score_events) ohne Vermischung von Bonus- & manuellen Punkten."""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone

SCORE_CATEGORIES = {
    "stop",                 # Regulär erreichte Haltestelle (Faktor * Basispunkte)
    "stop_bonus",           # Extrapunkte für Bonushaltestelle (getrennt von manuellen Punkten!)
    "catcher_mission",      # Eigene Haltestelle (Fänger-Mission, feste Basispunkte)
    "catch_hunter",         # Fang-Punkte für das Fänger-Team
    "catch_prey",           # Punktabzug für das gefangene Läufer-Team
    "bounty_reward",        # Kopfgeld-Extrapunkte (getrennt von manuellen Punkten!)
    "admin_catch_reward",   # Catch-the-Admin-Extrapunkte (getrennt von manuellen Punkten!)
    "manual_adjustment",    # Ausschließlich echte manuelle Admin-Punktekorrekturen
}


def format_score_number(val: float) -> int | float:
    rounded = round(float(val), 2)
    return int(rounded) if rounded == int(rounded) else rounded


def add_score_event(
    conn: sqlite3.Connection,
    *,
    team_id: str,
    category: str,
    points: float,
    reference_id: str | None = None,
    stop_name: str | None = None,
    other_team_id: str | None = None,
    description: str = "",
    submitted_at: str | None = None,
    actual_timestamp: str | None = None,
    is_late: bool = False,
) -> str:
    if category not in SCORE_CATEGORIES:
        raise ValueError(f"Unbekannte Score-Kategorie: {category}")
    ev_id = str(uuid.uuid4())
    sub_iso = submitted_at or datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO score_events (
            id, team_id, category, points, reference_id, stop_name, other_team_id,
            description, submitted_at, actual_timestamp, is_late, undone_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
        """,
        (
            ev_id,
            team_id,
            category,
            float(points),
            reference_id,
            stop_name,
            other_team_id,
            description,
            sub_iso,
            actual_timestamp,
            1 if is_late else 0,
        ),
    )
    return ev_id


def undo_score_events_by_reference(conn: sqlite3.Connection, reference_id: str) -> int:
    """Macht alle zu einer Aktion gehörenden Punkte-Buchungen (z. B. Stop + Bonus oder Catch + Kopfgeld) sauber rückgängig."""
    now_iso = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "UPDATE score_events SET undone_at = ? WHERE reference_id = ? AND undone_at IS NULL",
        (now_iso, reference_id),
    )
    return cur.rowcount


def get_team_score_summaries(conn: sqlite3.Connection) -> dict[str, dict]:
    """
    Liefert pro Team Gesamtpunktzahl, saubere Aufschlüsselung nach Kategorie sowie
    erreichte Haltestellen, Fänge und Gefangen-worden-Listen direkt aus score_events.
    """
    rows = conn.execute(
        """
        SELECT team_id, category, points, stop_name, other_team_id
        FROM score_events
        WHERE undone_at IS NULL
        ORDER BY COALESCE(actual_timestamp, submitted_at) ASC
        """
    ).fetchall()

    summaries: dict[str, dict] = {}

    def _ensure(tid: str) -> dict:
        if tid not in summaries:
            summaries[tid] = {
                "total": 0.0,
                "breakdown": {
                    "stops": 0.0,
                    "stop_bonus": 0.0,
                    "catcher_mission": 0.0,
                    "catch_hunter": 0.0,
                    "catch_prey": 0.0,
                    "bounty_reward": 0.0,
                    "admin_catch_reward": 0.0,
                    "manual_adjustment": 0.0,
                },
                "stops": [],
                "caught": [],
                "caught_by": [],
            }
        return summaries[tid]

    for r in rows:
        s = _ensure(r["team_id"])
        cat = r["category"]
        pts = float(r["points"])
        s["total"] += pts

        if cat == "stop":
            s["breakdown"]["stops"] += pts
            if r["stop_name"]:
                s["stops"].append(r["stop_name"])
        elif cat == "stop_bonus":
            s["breakdown"]["stop_bonus"] += pts
        elif cat == "catcher_mission":
            s["breakdown"]["catcher_mission"] += pts
            if r["stop_name"]:
                s["stops"].append(f"{r['stop_name']} (Mission)")
        elif cat == "catch_hunter":
            s["breakdown"]["catch_hunter"] += pts
            if r["other_team_id"]:
                s["caught"].append(r["other_team_id"])
        elif cat == "catch_prey":
            s["breakdown"]["catch_prey"] += pts
            if r["other_team_id"]:
                s["caught_by"].append(r["other_team_id"])
        elif cat == "bounty_reward":
            s["breakdown"]["bounty_reward"] += pts
        elif cat == "admin_catch_reward":
            s["breakdown"]["admin_catch_reward"] += pts
        elif cat == "manual_adjustment":
            s["breakdown"]["manual_adjustment"] += pts

    for s in summaries.values():
        s["total"] = format_score_number(s["total"])
        for k, v in s["breakdown"].items():
            s["breakdown"][k] = format_score_number(v)

    return summaries

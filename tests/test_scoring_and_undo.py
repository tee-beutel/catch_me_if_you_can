"""Tests for First-Class Score Ledger, replay point calculation, and Cascading Undo."""
from __future__ import annotations

import time

from catchme.db.repositories import game_repo, geo_repo, ledger_repo, powerup_repo
from catchme.services import game_service, powerup_service


def test_stop_and_bonus_ledger_and_cascading_undo(app, sample_game):
    runner = sample_game["runner"]
    now = sample_game["now"]

    # Place deterministic active & bonus stop
    game_repo.set_active_and_bonus_stops(
        ["Broitzem, Turmstraße "],
        ["Heidberg, Erfurtplatz"],
        at_ts=now - 600,
    )
    # Give runner GPS at bonus stop
    geo_repo.upsert_location(runner["id"], 52.230148, 10.536415, timestamp=now - 10)

    res = game_service.submit_stop_claim(runner["id"], "Heidberg, Erfurtplatz", now=now)
    assert res["status"] == "approved"
    assert res["auto"] is True
    assert res["is_bonus"] is True
    assert res["points"] == 12.0  # 10 * 1 + 2 bonus

    events = ledger_repo.list_score_events(team_id=runner["id"])
    assert [e["event_type"] for e in events] == ["stop_reached", "bonus_stop_award"]
    assert ledger_repo.get_team_score(runner["id"]) == 12.0

    # Cascading undo removes both base & bonus events and restores bonus stop
    game_service.undo_action_cascading(res["action_id"], now=now + 5)
    assert ledger_repo.get_team_score(runner["id"]) == 0.0
    assert ledger_repo.list_score_events(team_id=runner["id"]) == []
    bonus_names = {r["stop_name"] for r in game_repo.get_bonus_stops()}
    assert "Heidberg, Erfurtplatz" in bonus_names


def test_catch_with_bounty_and_cascading_undo(app, sample_game):
    runner = sample_game["runner"]
    catcher = sample_game["catcher"]
    now = sample_game["now"]

    # Buy bounty 400s ago -> delay 300s already elapsed, 900s window active now
    p = powerup_service.buy_powerup(catcher["id"], "bounty", target_team_id=runner["id"], now=now - 400)
    assert p["powerup_type"] == "bounty"

    res = game_service.admin_manual_catch(catcher["id"], runner["id"], now=now)
    assert res["bounty_awarded"] is True
    assert ledger_repo.get_team_score(catcher["id"]) == 25.0  # 15 catch + 10 bounty
    assert ledger_repo.get_team_score(runner["id"]) == -10.0

    # Replay point-in-time check before catch vs after catch
    assert ledger_repo.get_team_score(catcher["id"], up_to_ts=now - 5) == 0.0
    assert ledger_repo.get_team_score(catcher["id"], up_to_ts=now) == 25.0

    # Cascading undo reverts catch_hunter_reward, catch_prey_penalty, and bounty_reward
    game_service.undo_action_cascading(res["action_id"], now=now + 2)
    assert ledger_repo.get_team_score(catcher["id"]) == 0.0
    assert ledger_repo.get_team_score(runner["id"]) == 0.0
    assert powerup_repo.get_purchase(p["id"])["status"] == "active"


def test_manual_adjustment_separated_and_undoable(app, sample_game):
    runner = sample_game["runner"]
    now = sample_game["now"]

    res = game_service.admin_manual_points(runner["id"], 7.5, "Fairplay-Bonus", now=now)
    events = ledger_repo.list_score_events(team_id=runner["id"])
    assert len(events) == 1
    assert events[0]["event_type"] == "manual_adjustment"
    assert events[0]["description"] == "Fairplay-Bonus"
    assert ledger_repo.get_team_score(runner["id"]) == 7.5

    game_service.undo_action_cascading(res["action_id"], now=now + 1)
    assert ledger_repo.get_team_score(runner["id"]) == 0.0


def test_catcher_mission_and_admin_catch_ledger_and_undo(app, sample_game):
    catcher = sample_game["catcher"]
    now = sample_game["now"]

    # Catcher GPS & mission >= 3km away
    geo_repo.upsert_location(catcher["id"], 52.230, 10.500, timestamp=now - 5)
    mission = powerup_service.buy_powerup(
        catcher["id"], "catcher_stop", lat=52.300, lon=10.500, label="Nordziel", now=now
    )
    geo_repo.upsert_location(catcher["id"], 52.300, 10.500, timestamp=now + 10)
    m_res = game_service.submit_catcher_mission_claim(catcher["id"], mission["id"], now=now + 12)
    assert m_res["status"] == "approved"
    assert ledger_repo.get_team_score(catcher["id"]) == 10.0

    # Admin catch
    geo_repo.upsert_location("__admin__", 52.26, 10.52, timestamp=now)
    ca = powerup_service.buy_powerup(catcher["id"], "catch_admin", token_amount=5, now=now + 20)
    req = game_service.submit_admin_catch_claim(catcher["id"], now=now + 25)
    acc = game_service.process_pending_request_action(req["request_id"], "approve", now=now + 30)
    assert ledger_repo.get_team_score(catcher["id"]) == 25.0

    # Undo both
    game_service.undo_action_cascading(acc["action_id"], now=now + 35)
    assert ledger_repo.get_team_score(catcher["id"]) == 10.0
    game_service.undo_action_cascading(m_res["action_id"], now=now + 36)
    assert ledger_repo.get_team_score(catcher["id"]) == 0.0

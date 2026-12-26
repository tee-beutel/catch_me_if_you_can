"""Tests for token engine, limits, cooldowns, endgame lock, and all 11 catcher powerups."""
from __future__ import annotations

import pytest

from catchme.db.repositories import game_repo, geo_repo, powerup_repo, settings_repo
from catchme.services import game_service, nextbike_service, powerup_service


def test_token_calculation_and_halftime_freeze_vs_reset(app, sample_game):
    catcher = sample_game["catcher"]
    now = sample_game["now"]

    # Give lots of tokens via manual adjustment and verify deterministic calculation
    tok = powerup_service.compute_team_tokens(catcher["id"], now=now + 1)
    # 1801s elapsed / 60s = 30 earned + 5 starting = 35
    assert tok["available"] == 35

    game_service.admin_manual_tokens(catcher["id"], 10, "Bonus", now=now + 1)
    assert powerup_service.compute_team_tokens(catcher["id"], now=now + 1)["available"] == 45

    # Test halftime freeze vs reset when swap occurs at halftime
    game_service.perform_halftime_swap(at_ts=now + 2, force=True)
    # Runner became catcher at now+2; catcher became runner at now+2
    settings_repo.update_setting("powerup_config", {"halftime_behavior": "freeze"})
    assert powerup_service.compute_team_tokens(catcher["id"], now=now + 10)["available"] == 45
    settings_repo.update_setting("powerup_config", {"halftime_behavior": "reset"})
    assert powerup_service.compute_team_tokens(catcher["id"], now=now + 10)["available"] == 0


def test_endgame_lock_and_cooldown_and_limits(app, sample_game):
    catcher = sample_game["catcher"]
    runner = sample_game["runner"]
    now = sample_game["now"]

    # force_exit cooldown on target
    powerup_service.buy_powerup(catcher["id"], "force_exit", target_team_id=runner["id"], now=now)
    with pytest.raises(ValueError, match="Cooldown"):
        powerup_service.buy_powerup(catcher["id"], "force_exit", target_team_id=runner["id"], now=now + 10)

    # Endgame lock (within last 5 min before end_ts = now + 1800)
    with pytest.raises(ValueError, match="Endspiel-Sperrzeit"):
        powerup_service.buy_powerup(catcher["id"], "force_exit", target_team_id=runner["id"], now=now + 1700)


def test_all_11_powerups_core_mechanics(app, sample_game, monkeypatch):
    catcher = sample_game["catcher"]
    runner = sample_game["runner"]
    now = sample_game["now"]

    # Give sufficient tokens for testing all 11
    game_service.admin_manual_tokens(catcher["id"], 200, "Testguthaben", now=now)

    game_repo.set_active_and_bonus_stops(["Broitzem, Turmstraße ", "Gliesmarode, Bahnhof "], ["Heidberg, Erfurtplatz"], at_ts=now - 100)
    geo_repo.upsert_location(catcher["id"], 52.230, 10.500, timestamp=now - 10, speed=1.0)
    geo_repo.upsert_location(runner["id"], 52.275, 10.545, timestamp=now - 10, speed=5.0)
    geo_repo.upsert_location("__admin__", 52.265, 10.525, timestamp=now - 10)

    # 1. reveal_stops
    p1 = powerup_service.buy_powerup(catcher["id"], "reveal_stops", now=now)
    assert len(p1["payload"]["snapshot"]["active"]) == 2

    # 2. stop_construction (requires active reveal_stops radar!)
    with pytest.raises(ValueError, match="Radar"):
        powerup_service.buy_powerup(catcher["id"], "stop_construction", target_stop="Unbekannt", now=now + 1)
    p2 = powerup_service.buy_powerup(catcher["id"], "stop_construction", target_stop="Broitzem, Turmstraße ", now=now + 1)
    assert p2["target_stop"] == "Broitzem, Turmstraße "
    with pytest.raises(ValueError, match="Baustelle blockiert"):
        game_service.submit_stop_claim(runner["id"], "Broitzem, Turmstraße ", now=now + 2)

    # 3. catcher_stop (reject inside 3km red circle, accept >= 3km)
    with pytest.raises(ValueError, match="Sperrkreis"):
        powerup_service.buy_powerup(catcher["id"], "catcher_stop", lat=52.231, lon=10.501, now=now + 2)
    p3 = powerup_service.buy_powerup(catcher["id"], "catcher_stop", lat=52.310, lon=10.500, label="Weit", now=now + 2)
    assert p3["status"] == "active"

    # 4. force_exit + ack
    p4 = powerup_service.buy_powerup(catcher["id"], "force_exit", target_team_id=runner["id"], now=now + 3)
    ack4 = powerup_service.acknowledge_powerup_alert(p4["id"], runner["id"], now=now + 4)
    assert ack4["status"] == "completed"

    # 5. nextbike_flat_tire (secret station until runner responds Yes!)
    settings_repo.update_setting("notification_config", {"nextbike_cities": [{"uid": "23", "name": "Braunschweig"}]})
    monkeypatch.setattr(
        nextbike_service,
        "get_all_live_data",
        lambda force=False: {
            "cities": [{"uid": "23", "name": "Braunschweig"}],
            "stations": [{"uid": "st1", "name": "Rathaus", "lat": 52.271, "lon": 10.540, "bikes": 5, "bike_racks": 10, "free_racks": 5, "is_station": True}],
            "free_bikes": [],
        },
    )
    p5 = powerup_service.buy_powerup(catcher["id"], "nextbike_flat_tire", target_team_id=runner["id"], now=now + 5)
    # Catcher view must NOT reveal station yet!
    eff_before = powerup_service.get_team_active_effects(catcher["id"], "catcher", now=now + 6)
    assert eff_before["map_overlays"]["flat_tire_station"] is None
    # Runner confirms riding bike -> station revealed + 10 min return countdown
    powerup_service.acknowledge_powerup_alert(p5["id"], runner["id"], bike_response=True, now=now + 7)
    eff_after = powerup_service.get_team_active_effects(catcher["id"], "catcher", now=now + 8)
    assert eff_after["map_overlays"]["flat_tire_station"]["name"] == "Rathaus"

    # 6. telemetry_scan
    p6 = powerup_service.buy_powerup(catcher["id"], "telemetry_scan", target_team_id=runner["id"], now=now + 9)
    eff6 = powerup_service.get_team_active_effects(catcher["id"], "catcher", now=now + 10)
    assert len(eff6["map_overlays"]["telemetry_scans"]) == 1

    # 7. catcher_alliance
    p7 = powerup_service.buy_powerup(catcher["id"], "catcher_alliance", now=now + 11)
    assert p7["status"] == "active"

    # 8. bonus_sabotage
    p8 = powerup_service.buy_powerup(catcher["id"], "bonus_sabotage", now=now + 12)
    assert len(p8["payload"]["new_bonus_stops"]) == 1

    # 9. stop_veto
    p9 = powerup_service.buy_powerup(catcher["id"], "stop_veto", target_team_id=runner["id"], now=now + 13)
    assert p9["payload"]["removed_stop"] != p9["payload"]["added_stop"]

    # 10. bounty
    p10 = powerup_service.buy_powerup(catcher["id"], "bounty", target_team_id=runner["id"], now=now + 14)
    assert p10["active_from"] == (now + 14) + 300

    # 11. catch_admin (5-60 tokens, 1x per game)
    p11 = powerup_service.buy_powerup(catcher["id"], "catch_admin", token_amount=10, now=now + 15)
    assert p11["cost"] == 10
    with pytest.raises(ValueError, match="Kauf-Limit"):
        powerup_service.buy_powerup(catcher["id"], "catch_admin", token_amount=5, now=now + 16)

"""Tests for game phases, -30m role assignment, halftime swap, GPS auto-approval, webhook, and geofencing."""
from __future__ import annotations

from datetime import datetime
import time
import pytz

from catchme.db.repositories import game_repo, geo_repo, settings_repo, team_repo
from catchme.services import game_service, geo_service, stops_service, traccar_service
from catchme.workers.manager import run_gps_rules_tick


def test_game_phases_and_auto_role_assignment(app):
    now = time.time()
    tz = pytz.timezone("Europe/Berlin")
    start_ts = now + 20 * 60  # inside 30-min pre-start assignment window, before 5-min pre_game
    end_ts = start_ts + 3600

    settings_repo.update_setting(
        "game_config",
        {
            "start_time": datetime.fromtimestamp(start_ts, tz).isoformat(),
            "end_time": datetime.fromtimestamp(end_ts, tz).isoformat(),
            "timezone": "Europe/Berlin",
        },
    )
    assert game_service.get_phase_info(now=now)["phase"] == "inactive"
    assert game_service.get_phase_info(now=start_ts - 120)["phase"] == "pre_game"
    assert game_service.get_phase_info(now=start_ts + 60)["phase"] == "game"
    assert game_service.get_phase_info(now=end_ts + 60)["phase"] == "post_game"
    assert game_service.get_phase_info(now=end_ts + 400)["phase"] == "finished"

    t1 = team_repo.create_team("T1", "111", role="runner")
    t2 = team_repo.create_team("T2", "222", role="")
    t3 = team_repo.create_team("T3", "333", role="")

    assert game_service.check_auto_role_assignment(now=now) is True
    assert team_repo.get_team_by_id(t1["id"])["role"] == "runner"
    roles = {team_repo.get_team_by_id(t2["id"])["role"], team_repo.get_team_by_id(t3["id"])["role"]}
    assert roles == {"runner", "catcher"}


def test_halftime_swap_cleans_runner_stops_and_mirrors_roles(app, sample_game):
    runner = sample_game["runner"]
    catcher = sample_game["catcher"]
    now = sample_game["now"]

    game_repo.set_active_and_bonus_stops(["Broitzem, Turmstraße "], ["Heidberg, Erfurtplatz"], at_ts=now - 500)
    req = game_service.submit_stop_claim(runner["id"], "Broitzem, Turmstraße ", now=now)
    assert req["status"] == "pending_recheck"

    res = game_service.perform_halftime_swap(at_ts=now + 10, force=True)
    assert res["swapped"] is True
    assert team_repo.get_team_by_id(runner["id"])["role"] == "catcher"
    assert team_repo.get_team_by_id(catcher["id"])["role"] == "runner"
    assert game_repo.get_pending_request(req["request_id"])["status"] == "rejected"


def test_alternative_stops_mutual_exclusion(app, sample_game):
    parsed = stops_service.parse_dataset("Braunschweig.json")
    assert "Hondelage, Hegerdorfstraße" in parsed["alt_groups"]
    assert "Hondelage, Dammstraße" in parsed["alt_groups"]
    game_repo.set_active_and_bonus_stops(["Hondelage, Hegerdorfstraße"], [], at_ts=sample_game["now"])
    blocked = stops_service.get_blocked_stop_names(parsed)
    assert "Hondelage, Hegerdorfstraße" in blocked
    assert "Hondelage, Dammstraße" in blocked


def test_gps_recheck_and_historical_match_and_traccar_webhook(app, sample_game):
    runner = sample_game["runner"]
    t0 = sample_game["now"] - 600  # stay well inside 1st half before halftime_ts
    game_repo.set_active_and_bonus_stops(["Heidberg, Erfurtplatz"], [], at_ts=t0 - 1000)

    # 1) Historical match (>5 min ago) -> immediate admin escalation with gps_verified=True
    geo_repo.upsert_location(runner["id"], 52.230148, 10.536415, timestamp=t0 - 500)
    geo_repo.upsert_location(runner["id"], 52.270000, 10.520000, timestamp=t0 - 10)
    hist_res = game_service.submit_stop_claim(runner["id"], "Heidberg, Erfurtplatz", now=t0)
    assert hist_res["status"] == "pending_admin"
    assert hist_res["gps_verified"] is True
    game_service.process_pending_request_action(hist_res["request_id"], "reject", now=t0 + 1)

    # 2) Pending recheck (1 min window) on a fresh stop with no prior GPS, then webhook arrives -> worker auto-approves!
    game_repo.add_active_stop("Broitzem, Turmstraße ", at_ts=t0 - 1000)
    recheck_res = game_service.submit_stop_claim(runner["id"], "Broitzem, Turmstraße ", now=t0 + 2)
    assert recheck_res["status"] == "pending_recheck"

    # Zero coords ignored
    assert traccar_service.ingest_webhook({"device": {"uniqueId": runner["id"]}, "position": {"latitude": 0.0, "longitude": 0.0}})["ignored"] is True

    # Valid Traccar webhook with speed in knots (20 kn -> ~10.289 m/s)
    wh = traccar_service.ingest_webhook(
        {
            "device": {"uniqueId": runner["id"]},
            "position": {
                "latitude": 52.23432,
                "longitude": 10.482177,
                "speed": 20.0,
                "deviceTime": t0 + 10,
                "attributes": {"batteryLevel": 82},
            },
        }
    )
    assert wh["ok"] is True
    assert abs(wh["speed_ms"] - 10.289) < 0.01

    run_gps_rules_tick(now=t0 + 12)
    assert game_repo.get_pending_request(recheck_res["request_id"])["status"] == "approved"


def test_geofencing_ray_casting_and_violations(app, sample_game):
    runner = sample_game["runner"]
    now = sample_game["now"]
    parsed = stops_service.parse_dataset("Braunschweig.json")
    assert len(parsed["geofence"]["outer"]) >= 3

    # Point far outside Braunschweig -> violation opened
    wh = traccar_service.ingest_webhook(
        {
            "device": {"uniqueId": runner["id"]},
            "position": {"latitude": 51.0, "longitude": 9.0, "deviceTime": now + 5},
        }
    )
    assert wh["ok"] is True
    open_viol = geo_repo.list_geofence_violations(team_id=runner["id"], only_open=True)
    assert len(open_viol) == 1
    assert open_viol[0]["violation_type"] == "outside_outer"

    # Point back inside Braunschweig -> violation closed
    traccar_service.ingest_webhook(
        {
            "device": {"uniqueId": runner["id"]},
            "position": {"latitude": 52.2689, "longitude": 10.5268, "deviceTime": now + 15},
        }
    )
    assert geo_repo.list_geofence_violations(team_id=runner["id"], only_open=True) == []

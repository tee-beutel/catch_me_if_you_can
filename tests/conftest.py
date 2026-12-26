"""Shared pytest fixtures for greenfield Catch Me If You Can test suite."""
from __future__ import annotations

import os
import pytest

os.environ["CATCHME_DISABLE_WORKERS"] = "1"
os.environ["CATCHME_SKIP_TRACCAR_AUTOSTART"] = "1"

from catchme import config, create_app
from catchme.db.repositories import settings_repo, team_repo
from catchme.security import login_rate_limiter


@pytest.fixture()
def app(tmp_path, monkeypatch):
    db_file = str(tmp_path / "test_game.db")
    monkeypatch.setattr(config, "DB_PATH", db_file)
    monkeypatch.setattr(config, "LOG_JSON_PATH", str(tmp_path / "log.json"))
    login_rate_limiter.reset()

    flask_app = create_app({"TESTING": True, "DB_PATH": db_file})
    with flask_app.app_context():
        yield flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def sample_game(app):
    """Seed active time window (currently in 'game' phase) and two teams (runner & catcher)."""
    import time
    from datetime import datetime
    import pytz

    now = time.time()
    tz = pytz.timezone("Europe/Berlin")
    start_iso = datetime.fromtimestamp(now - 1800, tz).isoformat()
    end_iso = datetime.fromtimestamp(now + 1800, tz).isoformat()

    settings_repo.update_setting(
        "game_config",
        {
            "start_time": start_iso,
            "end_time": end_iso,
            "timezone": "Europe/Berlin",
            "active_dataset": "Braunschweig.json",
            "base_stop_points": 10,
            "bonus_stop_points": 2,
            "catch_hunter_points": 15,
            "catch_prey_penalty": -10,
            "stop_radius_meters": 100,
            "num_bonus_stops": 1,
            "halftime_swap": True,
            "share_admin_location": True,
        },
    )
    from catchme.db.connection import db_session

    runner = team_repo.create_team("Team Läufer", "1111", role="runner", team_id="team_r1")
    catcher = team_repo.create_team("Team Fänger", "2222", role="catcher", team_id="team_c1")
    with db_session(write=True) as conn:
        conn.execute("UPDATE role_lifecycle SET started_at = ?", (now - 1800,))
    return {"runner": runner, "catcher": catcher, "now": now}

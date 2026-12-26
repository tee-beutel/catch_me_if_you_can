"""Tests for routes, logo scanning, subpath routing, login rate limiter, secret masking, and debug APIs."""
from __future__ import annotations

import io
import pytest

from catchme import config
from catchme.db.repositories import settings_repo
from catchme.security import login_rate_limiter, sanitize_filename
from catchme.services import logo_service, telegram_service


def test_logo_scanning_and_path_traversal_protection(app):
    branding = logo_service.resolve_branding_slots()
    assert len(branding["available_logos"]) >= 4
    assert branding["logo_header"].startswith("logos/")
    assert branding["logo_hero"].startswith("logos/")
    assert branding["logo_dark"].startswith("logos/")
    assert branding["logo_app_icon"].startswith("logos/")

    assert sanitize_filename("../etc/passwd", config.ALLOWED_LOGO_EXTENSIONS) is None
    assert sanitize_filename("bad.exe", config.ALLOWED_LOGO_EXTENSIONS) is None
    assert sanitize_filename("vcd_neu.svg", config.ALLOWED_LOGO_EXTENSIONS) == "vcd_neu.svg"


def test_login_rate_limiter_locks_after_5_failures(client, sample_game):
    login_rate_limiter.reset()
    for _ in range(4):
        r = client.post("/api/login_team", json={"team_name": "Team Läufer", "pin": "wrong"})
        assert r.status_code == 401
    r5 = client.post("/api/login_team", json={"team_name": "Team Läufer", "pin": "wrong"})
    assert r5.status_code == 429

    # Valid admin login
    r_adm = client.post("/api/login_admin", json={"password": config.ADMIN_PASSWORD})
    assert r_adm.status_code == 200
    assert "adminconsole-" in r_adm.get_json()["redirect_url"]


def test_telegram_secret_masking(app):
    settings_repo.update_setting("notification_config", {"telegram_enabled": True, "telegram_bot_token": "123456:ABCDEF_SECRET_TOKEN"})
    telegram_service.add_recipient("Leitstelle", "987654321")
    masked = telegram_service.get_masked_telegram_config()
    assert "ABCDEF_SECRET_TOKEN" not in masked["token_masked"]
    assert masked["token_masked"].endswith("TOKEN")
    assert "987654321" not in masked["recipients"][0]["chat_id_masked"]


def test_subpath_routing_and_all_pages_return_200(client, sample_game):
    admin_slug = settings_repo.get_admin_slug()
    runner_slug = sample_game["runner"]["slug"]
    catcher_slug = sample_game["catcher"]["slug"]

    # Check all primary HTML routes return HTTP 200
    for path in [
        "/",
        "/rules.html",
        "/replay",
        f"/team/{runner_slug}",
        f"/team/{catcher_slug}",
        f"/team/{runner_slug}/manifest.json",
        "/sw.js",
        f"/adminconsole-{admin_slug}",
        f"/adminconsole-{admin_slug}/settings",
        f"/adminconsole-{admin_slug}/stop_config",
        f"/adminconsole-{admin_slug}/replay",
        f"/traccar_debug-{admin_slug}",
    ]:
        resp = client.get(path)
        assert resp.status_code == 200, f"Expected 200 for {path}, got {resp.status_code}"

    # Check forbidden on wrong admin slug
    assert client.get("/adminconsole-wrongslug").status_code == 403
    assert client.get("/traccar_debug-wrongslug").status_code == 403

    # Check consolidated sync ETag 304 support
    sync1 = client.get(f"/api/team/{runner_slug}/sync")
    assert sync1.status_code == 200
    etag = sync1.headers.get("ETag")
    assert etag
    sync2 = client.get(f"/api/team/{runner_slug}/sync", headers={"If-None-Match": etag})
    assert sync2.status_code == 304

    # Check debug status API
    dbg = client.get(f"/api/debug/{admin_slug}/status")
    assert dbg.status_code == 200
    dbg_json = dbg.get_json()
    for key in ("traccar", "nextbike", "push", "telegram", "powerups", "dataset", "gtfs", "system"):
        assert key in dbg_json

    # Check subpath routing via X-Forwarded-Prefix: /catchme
    sub_resp = client.get("/catchme/", headers={"X-Forwarded-Prefix": "/catchme"})
    assert sub_resp.status_code == 200
    assert b'content="/catchme"' in sub_resp.data
    assert b"/catchme/static/css/vcd-tokens.css" in sub_resp.data

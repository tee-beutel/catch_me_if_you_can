"""Web-Push & VAPID-Verwaltung mit granularen Team-Präferenzen und Debug-Statistiken."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
from py_vapid.utils import b64urlencode
from pywebpush import WebPushException, webpush

from catchme.config import ADMIN_SLUG, DEFAULT_PUSH_PREFERENCES, DEFAULT_VAPID_EMAIL
from catchme.db.connection import get_db
from catchme.db.repository import get_config, get_setting, set_setting
from catchme.services.system_service import write_debug_log

_vapid_lock = threading.Lock()
_push_stats_lock = threading.Lock()
_push_stats = {
    "sent": 0,
    "failed": 0,
    "expired_removed": 0,
    "last_sent_at": None,
    "last_error": None,
}


def is_invalid_vapid_subject(sub: str | None) -> bool:
    s = str(sub or "").strip().lower()
    if not s:
        return True
    if s.endswith(".local") or "@localhost" in s or "://localhost" in s:
        return True
    if not (s.startswith("mailto:") or s.startswith("https://")):
        return True
    if s.startswith("mailto:"):
        addr = s[7:]
        if "@" not in addr:
            return True
        domain = addr.split("@")[-1]
        if "." not in domain or domain.endswith(".") or domain.startswith("."):
            return True
    return False


def normalize_vapid_subject(raw_val: str | None) -> str:
    s = str(raw_val or "").strip()
    if not s:
        return ""
    if s.startswith(("mailto:", "https://")):
        return s
    if s.startswith("http://"):
        return "https://" + s[len("http://") :]
    return f"mailto:{s}"


def clean_vapid_email_display(raw_val: str | None) -> str:
    s = str(raw_val or "").strip()
    if s.lower().startswith("mailto:"):
        return s[7:].strip()
    return s


def resolve_vapid_subject(conn: sqlite3.Connection | None = None) -> str:
    cfg_email = ""
    db_sub = ""
    if conn is not None:
        cfg = get_config(conn)
        cfg_email = str(cfg.get("vapid_email") or "").strip()
        db_sub = str(get_setting(conn, "vapid_subject", "") or "").strip()
    else:
        try:
            with get_db(write=False) as c:
                cfg = get_config(c)
                cfg_email = str(cfg.get("vapid_email") or "").strip()
                db_sub = str(get_setting(c, "vapid_subject", "") or "").strip()
        except Exception:
            pass

    candidates = [
        normalize_vapid_subject(cfg_email),
        normalize_vapid_subject(os.getenv("VAPID_SUBJECT", "")),
        normalize_vapid_subject(db_sub),
        normalize_vapid_subject(DEFAULT_VAPID_EMAIL),
    ]
    for cand in candidates:
        if not is_invalid_vapid_subject(cand):
            return cand
    return f"mailto:{DEFAULT_VAPID_EMAIL}"


def get_vapid_keys() -> tuple[str, str, str]:
    env_pub = os.getenv("VAPID_PUBLIC_KEY", "").strip()
    env_priv = os.getenv("VAPID_PRIVATE_KEY", "").strip()
    if env_pub and env_priv:
        return env_pub, env_priv, resolve_vapid_subject()

    with _vapid_lock:
        with get_db(write=True) as conn:
            pub = str(get_setting(conn, "vapid_public_key", "") or "").strip()
            priv = str(get_setting(conn, "vapid_private_key", "") or "").strip()
            db_sub = str(get_setting(conn, "vapid_subject", "") or "").strip()
            sub = resolve_vapid_subject(conn)

            if pub and priv:
                if sub != db_sub:
                    set_setting(conn, "vapid_subject", sub)
                return pub, priv, sub

            vapid = Vapid()
            vapid.generate_keys()
            raw_pub = vapid.public_key.public_bytes(
                serialization.Encoding.X962,
                serialization.PublicFormat.UncompressedPoint,
            )
            pub = b64urlencode(raw_pub)
            priv_val = vapid.private_key.private_numbers().private_value.to_bytes(32, "big")
            priv = b64urlencode(priv_val)

            set_setting(conn, "vapid_public_key", pub)
            set_setting(conn, "vapid_private_key", priv)
            set_setting(conn, "vapid_subject", sub)
            return pub, priv, sub


def normalize_push_preferences(raw_prefs) -> dict[str, bool]:
    prefs = dict(DEFAULT_PUSH_PREFERENCES)
    if isinstance(raw_prefs, str):
        try:
            raw_prefs = json.loads(raw_prefs)
        except Exception:
            raw_prefs = {}
    if isinstance(raw_prefs, dict):
        for k in DEFAULT_PUSH_PREFERENCES:
            if k in raw_prefs:
                prefs[k] = bool(raw_prefs[k])
    return prefs


def dispatch_web_push(
    target_team_ids: list[str] | None,
    event_type: str,
    title: str,
    body: str,
    url: str | None = None,
    force: bool = False,
    exclude_team_ids: list[str] | None = None,
    only_endpoint: str | None = None,
) -> tuple[int, list[str]]:
    sent_count = 0
    errors: list[str] = []
    expired_endpoints: list[str] = []

    try:
        _, priv_key, subject = get_vapid_keys()
        with get_db(write=False) as conn:
            slug_map = {r["id"]: r["slug"] for r in conn.execute("SELECT id, slug FROM teams").fetchall()}
            adm_slug = get_setting(conn, "admin_slug", ADMIN_SLUG)
            subs = conn.execute(
                "SELECT team_id, is_admin, endpoint, p256dh, auth, preferences_json FROM push_subscriptions"
            ).fetchall()

        exclude_set = set(exclude_team_ids or [])
        target_set = set(target_team_ids) if target_team_ids is not None else None

        for sub in subs:
            if only_endpoint and sub["endpoint"] != only_endpoint:
                continue
            is_adm = bool(sub["is_admin"])
            t_id = "__admin__" if is_adm else sub["team_id"]
            if t_id in exclude_set:
                continue
            if target_set is not None and t_id not in target_set:
                continue

            prefs = normalize_push_preferences(sub["preferences_json"])
            if not force and event_type and event_type != "test":
                if not prefs.get(event_type, True):
                    continue

            sub_url = url
            if not sub_url:
                if is_adm:
                    sub_url = f"/adminconsole-{adm_slug}"
                elif t_id in slug_map:
                    sub_url = f"/team/{slug_map[t_id]}"
                else:
                    sub_url = "/"

            payload = json.dumps(
                {"title": title, "body": body, "url": sub_url, "event_type": event_type or "info"},
                ensure_ascii=False,
            )
            sub_info = {
                "endpoint": sub["endpoint"],
                "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
            }
            try:
                webpush(
                    subscription_info=sub_info,
                    data=payload,
                    vapid_private_key=priv_key,
                    vapid_claims={"sub": subject},
                    timeout=8,
                )
                sent_count += 1
            except WebPushException as ex:
                status_code = ex.response.status_code if ex.response is not None else None
                if status_code in (404, 410):
                    expired_endpoints.append(sub["endpoint"])
                errors.append(f"HTTP {status_code or 'Err'}: {ex}")
            except Exception as ex:
                errors.append(str(ex))

        if expired_endpoints:
            with get_db(write=True) as conn:
                for ep in expired_endpoints:
                    conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (ep,))

    except Exception as ex:
        errors.append(str(ex))

    with _push_stats_lock:
        _push_stats["sent"] += sent_count
        _push_stats["failed"] += len(errors)
        _push_stats["expired_removed"] += len(expired_endpoints)
        if sent_count > 0:
            _push_stats["last_sent_at"] = datetime.now(timezone.utc).isoformat()
        if errors:
            _push_stats["last_error"] = errors[0]

    write_debug_log("web_push", {
        "event_type": event_type,
        "title": title,
        "targets": target_team_ids,
        "sent": sent_count,
        "expired_removed": len(expired_endpoints),
        "errors": errors[:5],
    })
    return sent_count, errors


def send_push_async(
    target_team_ids: list[str] | None,
    event_type: str,
    title: str,
    body: str,
    url: str | None = None,
    force: bool = False,
    exclude_team_ids: list[str] | None = None,
) -> None:
    threading.Thread(
        target=dispatch_web_push,
        args=(target_team_ids, event_type, title, body, url, force, exclude_team_ids),
        daemon=True,
        name="web-push-send",
    ).start()


def get_push_diagnostics() -> dict:
    pub, priv, subject = get_vapid_keys()
    with get_db(write=False) as conn:
        total_subs = conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0]
        admin_subs = conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE is_admin = 1").fetchone()[0]
        team_subs = total_subs - admin_subs
    with _push_stats_lock:
        stats = dict(_push_stats)
    return {
        "vapid_ready": bool(pub and priv),
        "vapid_subject": subject,
        "subject_valid": not is_invalid_vapid_subject(subject),
        "subscriptions_total": total_subs,
        "subscriptions_teams": team_subs,
        "subscriptions_admin": admin_subs,
        **stats,
    }

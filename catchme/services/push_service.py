"""Web Push & VAPID service: key management, validation, async delivery, 404/410 cleanup, and metrics."""
from __future__ import annotations

import base64
import json
import threading
import time
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
from pywebpush import webpush, WebPushException

from catchme import config
from catchme.db.repositories import push_repo, settings_repo
from catchme.security import is_valid_contact_email
from catchme.services import diagnostics_service, logo_service

_stats_lock = threading.Lock()
_push_stats = {
    "sent": 0,
    "failed": 0,
    "cleaned_404_410": 0,
    "last_error": None,
}


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _generate_vapid_keypair() -> tuple[str, str]:
    private_key = ec.generate_private_key(ec.SECP256R1())
    priv_num = private_key.private_numbers().private_value
    priv_bytes = priv_num.to_bytes(32, "big")
    pub_bytes = private_key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    return _b64url_encode(pub_bytes), _b64url_encode(priv_bytes)


def get_vapid_config(conn=None) -> dict:
    """Resolve VAPID keys (.env overrides DB) and subject email with validation."""
    notif = settings_repo.get_setting("notification_config", conn=conn)
    branding = settings_repo.get_setting("branding_config", conn=conn)

    if config.VAPID_ENV_PUBLIC_KEY and config.VAPID_ENV_PRIVATE_KEY:
        pub = config.VAPID_ENV_PUBLIC_KEY
        priv = config.VAPID_ENV_PRIVATE_KEY
        source = ".env"
    else:
        pub = notif.get("vapid_public_key", "")
        priv = notif.get("vapid_private_key", "")
        if not pub or not priv:
            pub, priv = _generate_vapid_keypair()
            settings_repo.update_setting(
                "notification_config",
                {"vapid_public_key": pub, "vapid_private_key": priv},
                conn=conn,
            )
        source = "DB"

    subject_raw = (
        config.VAPID_ENV_SUBJECT
        or notif.get("vapid_subject")
        or branding.get("contact_email")
        or ""
    ).strip()
    email_only = subject_raw.replace("mailto:", "").strip()
    valid, reason = is_valid_contact_email(email_only)
    mailto = f"mailto:{email_only}" if valid else "mailto:noreply@catchme-game.org"

    return {
        "public_key": pub,
        "private_key": priv,
        "source": source,
        "raw_email": email_only,
        "subject": mailto,
        "subject_valid": valid,
        "subject_warning": reason if not valid else "",
    }


def get_push_metrics(conn=None) -> dict:
    subs = push_repo.list_subscriptions(conn=conn)
    vapid = get_vapid_config(conn=conn)
    team_counts: dict[str, int] = {}
    admin_count = 0
    for s in subs:
        if s["is_admin"]:
            admin_count += 1
        elif s["team_id"]:
            team_counts[s["team_id"]] = team_counts.get(s["team_id"], 0) + 1
    with _stats_lock:
        stats_copy = dict(_push_stats)
    return {
        "vapid_source": vapid["source"],
        "vapid_public_key_preview": vapid["public_key"][:18] + "..." if vapid["public_key"] else "",
        "subject": vapid["subject"],
        "subject_valid": vapid["subject_valid"],
        "subject_warning": vapid["subject_warning"],
        "total_subscriptions": len(subs),
        "admin_subscriptions": admin_count,
        "team_subscriptions": team_counts,
        **stats_copy,
    }


def _send_single(sub: dict, payload_json: str, vapid: dict) -> None:
    try:
        webpush(
            subscription_info={
                "endpoint": sub["endpoint"],
                "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
            },
            data=payload_json,
            vapid_private_key=vapid["private_key"],
            vapid_claims={"sub": vapid["subject"]},
            ttl=120,
        )
        with _stats_lock:
            _push_stats["sent"] += 1
    except WebPushException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (404, 410):
            push_repo.delete_subscription(sub["endpoint"])
            with _stats_lock:
                _push_stats["cleaned_404_410"] += 1
            diagnostics_service.log_event("web_push", f"Abgelaufenes Push-Abo entfernt (HTTP {status})", {"endpoint": sub["endpoint"][:60]})
        else:
            with _stats_lock:
                _push_stats["failed"] += 1
                _push_stats["last_error"] = {"ts": time.time(), "message": str(exc)}
            diagnostics_service.log_event("web_push", f"Push-Fehler: {exc}", level="ERROR")
    except Exception as exc:
        with _stats_lock:
            _push_stats["failed"] += 1
            _push_stats["last_error"] = {"ts": time.time(), "message": str(exc)}
        diagnostics_service.log_event("web_push", f"Push-Fehler: {exc}", level="ERROR")


def send_push_notification(
    title: str,
    body: str,
    category: str = "admin_notices",
    team_ids: list[str] | None = None,
    include_admin: bool = False,
    url: str = "/",
    tag: str | None = None,
    async_send: bool = True,
) -> int:
    """Queue Web Push delivery to matching subscriptions respecting per-team category filters."""
    try:
        vapid = get_vapid_config()
        branding = logo_service.resolve_branding_slots()
        icon_url = f"/static/{branding['logo_app_icon']}" if branding.get("logo_app_icon") else ""
    except Exception:
        return 0

    all_subs = push_repo.list_subscriptions()
    targets: list[dict] = []
    team_set = set(team_ids) if team_ids is not None else None

    for sub in all_subs:
        if sub["is_admin"]:
            if not include_admin:
                continue
        else:
            if team_set is not None and sub["team_id"] not in team_set:
                continue
            if category and not sub["preferences"].get(category, True):
                continue
        targets.append(sub)

    if not targets:
        return 0

    payload_json = json.dumps(
        {
            "title": title,
            "body": body,
            "icon": icon_url,
            "badge": icon_url,
            "url": url,
            "tag": tag or f"catchme-{category}",
            "category": category,
        }
    )

    def _worker():
        for s in targets:
            _send_single(s, payload_json, vapid)

    if async_send:
        threading.Thread(target=_worker, daemon=True).start()
    else:
        _worker()
    return len(targets)


def send_test_push(team_id: str | None = None, is_admin: bool = False) -> dict:
    subs = push_repo.list_subscriptions(team_id=team_id if not is_admin else None, is_admin=True if is_admin else None)
    if not subs:
        return {"ok": False, "sent": 0, "message": "Keine aktive Push-Subscription gefunden."}
    vapid = get_vapid_config()
    branding = logo_service.resolve_branding_slots()
    icon_url = f"/static/{branding['logo_app_icon']}" if branding.get("logo_app_icon") else ""
    payload = json.dumps(
        {
            "title": "Catch Me If You Can — Test",
            "body": "Web-Push-Benachrichtigungen funktionieren!",
            "icon": icon_url,
            "url": "/",
            "tag": "catchme-test",
        }
    )
    before_sent = _push_stats["sent"]
    for s in subs:
        _send_single(s, payload, vapid)
    delivered = _push_stats["sent"] - before_sent
    return {"ok": delivered > 0, "sent": delivered, "total_targets": len(subs)}

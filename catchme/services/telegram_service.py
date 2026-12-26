"""Telegram Bot notification service with masked secret handling and async delivery."""
from __future__ import annotations

import secrets
import threading
import time
import requests

from catchme import config
from catchme.db.repositories import settings_repo
from catchme.services import diagnostics_service

_tg_lock = threading.Lock()
_tg_status = {
    "last_sent_at": None,
    "last_error": None,
    "sent_count": 0,
    "failed_count": 0,
}


def mask_secret(value: str, visible_tail: int = 4) -> str:
    if not value:
        return ""
    if len(value) <= visible_tail + 2:
        return "*" * len(value)
    return "•" * min(12, len(value) - visible_tail) + value[-visible_tail:]


def _resolve_token_and_recipients(conn=None) -> tuple[bool, str, list[dict]]:
    cfg = settings_repo.get_setting("notification_config", conn=conn)
    enabled = bool(cfg.get("telegram_enabled", False))
    token = (cfg.get("telegram_bot_token") or config.TELEGRAM_ENV_TOKEN or "").strip()
    recipients = list(cfg.get("telegram_recipients") or [])
    if not recipients and config.TELEGRAM_ENV_CHAT_ID:
        recipients = [{"uid": "env_default", "name": "Standard (.env)", "chat_id": config.TELEGRAM_ENV_CHAT_ID}]
    return enabled, token, recipients


def get_masked_telegram_config(conn=None) -> dict:
    cfg = settings_repo.get_setting("notification_config", conn=conn)
    enabled, token, recipients = _resolve_token_and_recipients(conn=conn)
    masked_recipients = []
    for r in recipients:
        masked_recipients.append(
            {
                "uid": r.get("uid") or "",
                "name": r.get("name") or "Empfänger",
                "chat_id_masked": mask_secret(str(r.get("chat_id") or ""), 3),
                "from_env": r.get("uid") == "env_default",
            }
        )
    with _tg_lock:
        st = dict(_tg_status)
    return {
        "enabled": enabled,
        "has_token": bool(token),
        "token_source": "db" if cfg.get("telegram_bot_token") else (".env" if config.TELEGRAM_ENV_TOKEN else "none"),
        "token_masked": mask_secret(token, 5),
        "recipients": masked_recipients,
        "recipient_count": len(masked_recipients),
        "status": st,
    }


def add_recipient(name: str, chat_id: str) -> list[dict]:
    cfg = settings_repo.get_setting("notification_config")
    recipients = list(cfg.get("telegram_recipients") or [])
    recipients.append(
        {
            "uid": f"tg_{secrets.token_hex(4)}",
            "name": name.strip() or "Empfänger",
            "chat_id": str(chat_id).strip(),
        }
    )
    settings_repo.update_setting("notification_config", {"telegram_recipients": recipients})
    return get_masked_telegram_config()["recipients"]


def rename_recipient(uid: str, new_name: str) -> list[dict]:
    cfg = settings_repo.get_setting("notification_config")
    recipients = list(cfg.get("telegram_recipients") or [])
    for r in recipients:
        if r.get("uid") == uid:
            r["name"] = new_name.strip() or r.get("name")
    settings_repo.update_setting("notification_config", {"telegram_recipients": recipients})
    return get_masked_telegram_config()["recipients"]


def delete_recipient(uid: str) -> list[dict]:
    cfg = settings_repo.get_setting("notification_config")
    recipients = [r for r in (cfg.get("telegram_recipients") or []) if r.get("uid") != uid]
    settings_repo.update_setting("notification_config", {"telegram_recipients": recipients})
    return get_masked_telegram_config()["recipients"]


def send_telegram_message(text: str, async_send: bool = True, force: bool = False) -> dict:
    enabled, token, recipients = _resolve_token_and_recipients()
    if not force and not enabled:
        return {"ok": False, "reason": "Telegram deaktiviert"}
    if not token or not recipients:
        return {"ok": False, "reason": "Kein Bot-Token oder keine Empfänger konfiguriert"}

    def _deliver():
        ok_any = False
        last_err = None
        for rec in recipients:
            cid = str(rec.get("chat_id") or "").strip()
            if not cid:
                continue
            try:
                resp = requests.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": cid, "text": text},
                    timeout=8,
                )
                if resp.ok:
                    ok_any = True
                    with _tg_lock:
                        _tg_status["sent_count"] += 1
                        _tg_status["last_sent_at"] = time.time()
                else:
                    last_err = f"HTTP {resp.status_code}: {resp.text[:160]}"
                    with _tg_lock:
                        _tg_status["failed_count"] += 1
                        _tg_status["last_error"] = {"ts": time.time(), "message": last_err}
            except Exception as exc:
                last_err = str(exc)
                with _tg_lock:
                    _tg_status["failed_count"] += 1
                    _tg_status["last_error"] = {"ts": time.time(), "message": last_err}
        if last_err:
            diagnostics_service.log_event("game_actions", f"Telegram-Versandfehler: {last_err}", level="WARNING")
        return {"ok": ok_any, "error": last_err}

    if async_send:
        threading.Thread(target=_deliver, daemon=True).start()
        return {"ok": True, "queued": len(recipients)}
    return _deliver()

"""Telegram-Benachrichtigungen mit sicherer Empfängerverwaltung und Versand-Statistiken."""
from __future__ import annotations

import json
import re
import threading
import uuid
from datetime import datetime, timezone

import requests

from catchme.db.connection import get_db
from catchme.db.repository import get_config

_stats_lock = threading.Lock()
_telegram_stats = {
    "sent": 0,
    "failed": 0,
    "last_sent_at": None,
    "last_error": None,
}


def parse_telegram_chats(raw_val) -> list[dict]:
    if not raw_val:
        return []
    if isinstance(raw_val, list):
        result = []
        for idx, item in enumerate(raw_val):
            if isinstance(item, dict) and item.get("chat_id"):
                cid = str(item["chat_id"]).strip()
                if cid:
                    result.append({
                        "uid": str(item.get("uid") or uuid.uuid4().hex[:8]),
                        "name": str(item.get("name") or f"Empfänger {idx + 1}").strip(),
                        "chat_id": cid,
                    })
        return result

    raw_str = str(raw_val).strip()
    if not raw_str:
        return []
    if raw_str.startswith("["):
        try:
            parsed = json.loads(raw_str)
            if isinstance(parsed, list):
                return parse_telegram_chats(parsed)
        except Exception:
            pass

    cids = [c.strip() for c in re.split(r"[,;\s]+", raw_str) if c.strip()]
    return [
        {"uid": uuid.uuid4().hex[:8], "name": f"Empfänger {i + 1}", "chat_id": cid}
        for i, cid in enumerate(cids)
    ]


def _dispatch_telegram(text: str) -> None:
    try:
        with get_db(write=False) as conn:
            cfg = get_config(conn)
        enabled = bool(cfg.get("telegram_enabled", False))
        token = str(cfg.get("telegram_bot_token") or "").strip()
        chats = parse_telegram_chats(cfg.get("telegram_chat_ids", []))
        if not enabled or not token or not chats:
            return

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        for entry in chats:
            chat_id = entry.get("chat_id")
            if not chat_id:
                continue
            try:
                resp = requests.post(url, data={"chat_id": chat_id, "text": text}, timeout=6)
                with _stats_lock:
                    if resp.status_code == 200:
                        _telegram_stats["sent"] += 1
                        _telegram_stats["last_sent_at"] = datetime.now(timezone.utc).isoformat()
                        _telegram_stats["last_error"] = None
                    else:
                        _telegram_stats["failed"] += 1
                        _telegram_stats["last_error"] = f"HTTP {resp.status_code}: {resp.text[:160]}"
            except Exception as ex:
                with _stats_lock:
                    _telegram_stats["failed"] += 1
                    _telegram_stats["last_error"] = str(ex)
    except Exception as ex:
        with _stats_lock:
            _telegram_stats["failed"] += 1
            _telegram_stats["last_error"] = str(ex)


def send_telegram_msg(text: str) -> None:
    threading.Thread(target=_dispatch_telegram, args=(text,), daemon=True, name="telegram-send").start()


def get_telegram_diagnostics() -> dict:
    with get_db(write=False) as conn:
        cfg = get_config(conn)
    chats = parse_telegram_chats(cfg.get("telegram_chat_ids", []))
    token_set = bool(str(cfg.get("telegram_bot_token") or "").strip())
    with _stats_lock:
        stats = dict(_telegram_stats)
    return {
        "enabled": bool(cfg.get("telegram_enabled", False)),
        "token_configured": token_set,
        "recipient_count": len(chats),
        **stats,
    }

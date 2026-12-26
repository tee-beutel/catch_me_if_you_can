"""Sicherheits-Helfer: Admin-Auth, Rate-Limiting, Sanitizing und Secret-Maskierung."""
from __future__ import annotations

import hmac
import os
import re
import threading
import time
from flask import request

from catchme.config import ADMIN_PASSWORD, ADMIN_SLUG, ALLOWED_LOGO_EXTENSIONS


def is_valid_admin_slug(slug: str | None) -> bool:
    if not slug:
        return False
    return hmac.compare_digest(str(slug).strip(), ADMIN_SLUG)


def is_valid_admin_password(password: str | None) -> bool:
    if not password:
        return False
    return hmac.compare_digest(str(password).strip(), ADMIN_PASSWORD)


def extract_admin_slug_from_request(explicit_slug: str | None = None) -> str | None:
    if explicit_slug:
        return explicit_slug
    if request.args.get("admin_slug"):
        return request.args.get("admin_slug")
    if request.headers.get("X-Admin-Slug"):
        return request.headers.get("X-Admin-Slug")
    data = request.get_json(silent=True)
    if isinstance(data, dict) and data.get("admin_slug"):
        return str(data["admin_slug"])
    if request.form.get("admin_slug"):
        return request.form.get("admin_slug")
    return None


def sanitize_display_text(value: str | None, max_len: int = 80) -> str:
    clean = str(value or "").replace("<", "").replace(">", "").strip()
    return clean[:max_len]


def generate_team_slug(team_id: str, pin: str) -> str:
    clean_name = re.sub(r"[^a-z0-9]+", "-", team_id.lower()).strip("-")
    clean_pin = re.sub(r"[^a-zA-Z0-9_-]+", "", str(pin).strip())
    return f"{clean_name}_{clean_pin}"


def sanitize_json_filename(filename: str) -> str | None:
    base = os.path.basename(str(filename or "").strip())
    if not base:
        return None
    if not base.endswith(".json"):
        base += ".json"
    if not re.match(r"^[A-Za-z0-9äöüÄÖÜß._+\- ]+\.json$", base):
        return None
    return base


def sanitize_logo_filename(filename: str) -> str | None:
    base = os.path.basename(str(filename or "").strip())
    if not base:
        return None
    stem, ext = os.path.splitext(base)
    ext_lower = ext.lower()
    if ext_lower not in ALLOWED_LOGO_EXTENSIONS:
        return None
    safe_stem = re.sub(r"[^A-Za-z0-9._\-]+", "_", stem).strip("._-")
    if not safe_stem:
        return None
    return f"{safe_stem}{ext_lower}"


def mask_secret_string(val: str | None, visible_start: int = 3, visible_end: int = 3) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if len(s) <= (visible_start + visible_end):
        return "•" * max(4, len(s))
    return f"{s[:visible_start]}••••{s[-visible_end:]}"


class LoginRateLimiter:
    """In-Memory Rate-Limiter: Sperrt IP+Ziel nach 5 Fehlversuchen in 5 Minuten für 5 Minuten."""

    def __init__(self, max_attempts: int = 5, window_sec: int = 300, lockout_sec: int = 300):
        self.max_attempts = max_attempts
        self.window_sec = window_sec
        self.lockout_sec = lockout_sec
        self._lock = threading.Lock()
        self._failures: dict[tuple[str, str], list[float]] = {}
        self._lockouts: dict[tuple[str, str], float] = {}

    def is_blocked(self, ip: str, target: str) -> bool:
        now = time.time()
        key = (ip, target)
        with self._lock:
            until = self._lockouts.get(key, 0.0)
            if now < until:
                return True
            self._lockouts.pop(key, None)
            recent = [t for t in self._failures.get(key, []) if now - t <= self.window_sec]
            if recent:
                self._failures[key] = recent
            else:
                self._failures.pop(key, None)
            return False

    def record_failure(self, ip: str, target: str) -> bool:
        now = time.time()
        key = (ip, target)
        with self._lock:
            recent = [t for t in self._failures.get(key, []) if now - t <= self.window_sec]
            recent.append(now)
            self._failures[key] = recent
            if len(recent) >= self.max_attempts:
                self._lockouts[key] = now + self.lockout_sec
                return True
            return False

    def record_success(self, ip: str, target: str) -> None:
        key = (ip, target)
        with self._lock:
            self._failures.pop(key, None)
            self._lockouts.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()
            self._lockouts.clear()


login_rate_limiter = LoginRateLimiter()

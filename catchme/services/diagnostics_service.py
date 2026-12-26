"""Diagnostics, categorized logging, worker heartbeats, system metrics, and update runner."""
from __future__ import annotations

import json
import os
import platform
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque

import psutil

from catchme import config
from catchme.db.connection import resolve_db_path
from catchme.db.repositories import settings_repo
from catchme.middleware import traffic_tracker

_log_lock = threading.Lock()
_log_buffer: dict[str, deque] = {}
_LOG_CATEGORIES = [
    "traccar_api",
    "gps_background_worker",
    "requests",
    "game_actions",
    "powerups",
    "nextbike_api",
    "web_push",
    "server_status",
]

_metrics_lock = threading.Lock()
_metrics_history: deque = deque(maxlen=120)

_worker_lock = threading.Lock()
_worker_heartbeats: dict[str, dict] = {}


def record_worker_heartbeat(name: str, duration_ms: float = 0.0, error: str | None = None) -> None:
    now = time.time()
    with _worker_lock:
        entry = _worker_heartbeats.setdefault(
            name,
            {
                "name": name,
                "last_heartbeat": 0.0,
                "run_count": 0,
                "error_count": 0,
                "last_duration_ms": 0.0,
                "last_error": None,
            },
        )
        entry["last_heartbeat"] = now
        entry["run_count"] += 1
        entry["last_duration_ms"] = round(float(duration_ms), 2)
        if error:
            entry["error_count"] += 1
            entry["last_error"] = {"ts": now, "message": str(error)}


def get_worker_heartbeats() -> list[dict]:
    now = time.time()
    with _worker_lock:
        out = []
        for name, item in _worker_heartbeats.items():
            copy_item = dict(item)
            copy_item["age_sec"] = round(now - item["last_heartbeat"], 1) if item["last_heartbeat"] else None
            out.append(copy_item)
        return sorted(out, key=lambda x: x["name"])


def _ensure_log_loaded() -> None:
    if _log_buffer:
        return
    for cat in _LOG_CATEGORIES:
        _log_buffer[cat] = deque(maxlen=300)
    if os.path.exists(config.LOG_JSON_PATH):
        try:
            with open(config.LOG_JSON_PATH, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                for cat in _LOG_CATEGORIES:
                    entries = raw.get(cat, [])
                    if isinstance(entries, list):
                        _log_buffer[cat].extend(entries[-300:])
        except Exception:
            pass


def log_event(category: str, message: str, details: dict | None = None, level: str = "INFO") -> None:
    if category not in _LOG_CATEGORIES:
        category = "game_actions"
    try:
        flags = settings_repo.get_setting("runtime_flags")
        toggles = flags.get("logging", {})
        if not toggles.get(category, True):
            return
    except Exception:
        pass

    entry = {
        "ts": time.time(),
        "level": level,
        "message": str(message),
        "details": details or {},
    }
    with _log_lock:
        _ensure_log_loaded()
        _log_buffer[category].append(entry)


def flush_logs() -> None:
    with _log_lock:
        _ensure_log_loaded()
        payload = {cat: list(_log_buffer[cat]) for cat in _LOG_CATEGORIES}
    try:
        tmp = config.LOG_JSON_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, config.LOG_JSON_PATH)
    except Exception:
        pass


def get_logs(category: str | None = None, limit: int = 100) -> dict[str, list[dict]]:
    with _log_lock:
        _ensure_log_loaded()
        if category and category in _log_buffer:
            return {category: list(_log_buffer[category])[-limit:]}
        return {cat: list(_log_buffer[cat])[-limit:] for cat in _LOG_CATEGORIES}


def clear_logs(category: str | None = None) -> None:
    with _log_lock:
        _ensure_log_loaded()
        if category and category in _log_buffer:
            _log_buffer[category].clear()
        else:
            for cat in _LOG_CATEGORIES:
                _log_buffer[cat].clear()
    flush_logs()


def sample_server_metrics() -> dict:
    cpu = psutil.cpu_percent(interval=None)
    vm = psutil.virtual_memory()
    disk = psutil.disk_usage(config.BASE_DIR)
    net = psutil.net_io_counters()
    sample = {
        "ts": time.time(),
        "cpu_percent": round(float(cpu), 1),
        "ram_percent": round(float(vm.percent), 1),
        "ram_used_mb": round(vm.used / (1024 * 1024), 1),
        "ram_total_mb": round(vm.total / (1024 * 1024), 1),
        "disk_percent": round(float(disk.percent), 1),
        "disk_free_gb": round(disk.free / (1024 * 1024 * 1024), 2),
        "net_bytes_sent": int(net.bytes_sent) if net else 0,
        "net_bytes_recv": int(net.bytes_recv) if net else 0,
    }
    with _metrics_lock:
        _metrics_history.append(sample)
    log_event("server_status", f"CPU {sample['cpu_percent']}% | RAM {sample['ram_percent']}%", sample)
    return sample


def get_system_snapshot(process_sort: str = "cpu") -> dict:
    with _metrics_lock:
        history = list(_metrics_history)
    if not history:
        history = [sample_server_metrics()]
    latest = history[-1]

    battery_info = None
    try:
        bat = psutil.sensors_battery()
        if bat is not None:
            battery_info = {
                "percent": round(float(bat.percent), 1),
                "power_plugged": bool(bat.power_plugged),
                "secsleft": int(bat.secsleft) if bat.secsleft not in (None, psutil.POWER_TIME_UNLIMITED, psutil.POWER_TIME_UNKNOWN) else None,
            }
    except Exception:
        pass

    temps = {}
    try:
        raw_temps = psutil.sensors_temperatures() or {}
        for chip, entries in raw_temps.items():
            temps[chip] = [{"label": e.label or chip, "current": round(e.current, 1)} for e in entries]
    except Exception:
        pass

    fans = {}
    try:
        raw_fans = psutil.sensors_fans() or {}
        for chip, entries in raw_fans.items():
            fans[chip] = [{"label": e.label or chip, "current": int(e.current)} for e in entries]
    except Exception:
        pass

    procs = []
    for proc in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent", "status"]):
        try:
            info = proc.info
            procs.append(
                {
                    "pid": info["pid"],
                    "name": info["name"] or "?",
                    "cpu_percent": round(float(info.get("cpu_percent") or 0.0), 1),
                    "memory_percent": round(float(info.get("memory_percent") or 0.0), 2),
                    "status": info.get("status") or "",
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    sort_key = "memory_percent" if process_sort == "ram" else "cpu_percent"
    procs.sort(key=lambda p: p[sort_key], reverse=True)

    db_path = resolve_db_path()
    db_size_kb = round(os.path.getsize(db_path) / 1024, 1) if os.path.exists(db_path) else 0.0
    wal_mode = "unknown"
    try:
        c = sqlite3.connect(db_path, timeout=2.0)
        wal_mode = c.execute("PRAGMA journal_mode;").fetchone()[0]
        c.close()
    except Exception:
        pass

    net_ifs = {}
    try:
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
        for ifname, st in stats.items():
            if ifname == "lo":
                continue
            ips = [a.address for a in addrs.get(ifname, []) if "." in a.address]
            net_ifs[ifname] = {"isup": bool(st.isup), "speed_mbps": int(st.speed), "ips": ips}
    except Exception:
        pass

    return {
        "hostname": platform.node(),
        "os": f"{platform.system()} {platform.release()}",
        "python": platform.python_version(),
        "latest": latest,
        "history": history,
        "battery": battery_info,
        "temperatures": temps,
        "fans": fans,
        "top_processes": procs[:10],
        "network_interfaces": net_ifs,
        "app_traffic": traffic_tracker.snapshot(),
        "db": {"path": db_path, "size_kb": db_size_kb, "journal_mode": wal_mode},
        "workers": get_worker_heartbeats(),
    }


def run_update_script() -> dict:
    script_path = os.path.join(config.BASE_DIR, "update.py")
    if not os.path.exists(script_path):
        return {"ok": False, "returncode": -1, "output": "update.py nicht gefunden."}
    try:
        res = subprocess.run(
            [sys.executable, script_path],
            cwd=config.BASE_DIR,
            capture_output=True,
            text=True,
            timeout=180,
        )
        return {
            "ok": res.returncode == 0,
            "returncode": res.returncode,
            "output": (res.stdout or "") + ("\n" + res.stderr if res.stderr else ""),
        }
    except Exception as exc:
        return {"ok": False, "returncode": -1, "output": f"Fehler beim Ausführen: {exc}"}

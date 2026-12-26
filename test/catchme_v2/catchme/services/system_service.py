"""Debug-Logging (log.json), Worker-Health-Monitoring, psutil-Metriken & Update-Runner."""
from __future__ import annotations

import atexit
import json
import os
import platform
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone

import psutil

from catchme.config import BASE_DIR, DEBUG_LOG_FILE, DEFAULT_LOG_SETTINGS
from catchme.middleware import get_app_traffic_bytes

LOG_SETTINGS: dict[str, bool] = dict(DEFAULT_LOG_SETTINGS)
_log_lock = threading.Lock()
_log_buffer: dict[str, deque] = {}
_log_dirty = False
_flush_started = False

_worker_lock = threading.Lock()
_worker_health: dict[str, dict] = {}


def init_debug_logs() -> None:
    global _log_buffer, _flush_started
    with _log_lock:
        _log_buffer = {}
        if DEBUG_LOG_FILE.exists():
            try:
                loaded = json.loads(DEBUG_LOG_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for cat, entries in loaded.items():
                        if isinstance(entries, list):
                            _log_buffer[cat] = deque(entries[-1000:], maxlen=1000)
            except Exception:
                pass
        if not _flush_started:
            _flush_started = True
            threading.Thread(target=_flush_worker, daemon=True, name="debug-log-flusher").start()
            atexit.register(flush_debug_logs)


def flush_debug_logs() -> None:
    global _log_dirty
    with _log_lock:
        if not _log_dirty:
            return
        try:
            dump = {cat: list(entries) for cat, entries in _log_buffer.items()}
            tmp = DEBUG_LOG_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(dump, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, DEBUG_LOG_FILE)
            _log_dirty = False
        except Exception:
            pass


def clear_debug_logs() -> None:
    global _log_dirty
    with _log_lock:
        _log_buffer.clear()
        _log_dirty = False
        if DEBUG_LOG_FILE.exists():
            try:
                DEBUG_LOG_FILE.unlink()
            except Exception:
                pass


def write_debug_log(category: str, payload: dict) -> None:
    global _log_dirty
    if not LOG_SETTINGS.get(category, False):
        return
    with _log_lock:
        if category not in _log_buffer:
            _log_buffer[category] = deque(maxlen=1000)
        _log_buffer[category].append({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": payload,
        })
        _log_dirty = True


def get_debug_log_counts() -> dict[str, int]:
    with _log_lock:
        return {cat: len(entries) for cat, entries in _log_buffer.items()}


def _flush_worker() -> None:
    while True:
        time.sleep(5)
        flush_debug_logs()


def record_worker_heartbeat(worker_name: str, duration_ms: float | None = None, ok: bool = True, error: str | None = None, note: str | None = None) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with _worker_lock:
        entry = _worker_health.setdefault(
            worker_name,
            {
                "name": worker_name,
                "runs": 0,
                "errors": 0,
                "last_run": None,
                "last_ok": None,
                "last_duration_ms": None,
                "last_error": None,
                "note": None,
                "status": "starting",
            },
        )
        entry["runs"] += 1
        entry["last_run"] = now_iso
        if duration_ms is not None:
            entry["last_duration_ms"] = round(duration_ms, 1)
        if note is not None:
            entry["note"] = note
        if ok:
            entry["last_ok"] = now_iso
            entry["status"] = "healthy"
        else:
            entry["errors"] += 1
            entry["last_error"] = error
            entry["status"] = "error"


def get_worker_health() -> list[dict]:
    with _worker_lock:
        return [dict(v) for v in _worker_health.values()]


def collect_system_metrics() -> dict:
    rx_bytes, tx_bytes = get_app_traffic_bytes()
    sys_info = {
        "node": "Unbekannt",
        "os": "Unbekannt",
        "cpu_percent": 0.0,
        "cpu_cores": 0,
        "ram_percent": 0.0,
        "ram_used_gb": 0.0,
        "ram_total_gb": 0.0,
        "disk_percent": 0.0,
        "disk_total_gb": 0.0,
        "battery_percent": None,
        "battery_plugged": None,
        "wifi_ssid": "Nicht verfügbar",
        "wifi_signal": "",
        "temperatures": [],
        "fans": [],
        "net_io": {
            "sys_sent_mb": 0.0,
            "sys_recv_mb": 0.0,
            "app_sent_mb": round(tx_bytes / (1024 ** 2), 3),
            "app_recv_mb": round(rx_bytes / (1024 ** 2), 3),
        },
        "top_processes_ram": [],
        "top_processes_cpu": [],
    }

    try:
        sys_info["node"] = platform.node() or "Unbekannt"
        sys_info["os"] = f"{platform.system()} {platform.release()}"
    except Exception:
        pass

    try:
        sys_info["cpu_percent"] = psutil.cpu_percent(interval=None)
        sys_info["cpu_cores"] = psutil.cpu_count(logical=True)
    except Exception:
        pass

    try:
        ram = psutil.virtual_memory()
        sys_info["ram_percent"] = ram.percent
        sys_info["ram_used_gb"] = round((ram.total - ram.available) / (1024 ** 3), 2)
        sys_info["ram_total_gb"] = round(ram.total / (1024 ** 3), 2)
    except Exception:
        pass

    try:
        disk = psutil.disk_usage("/")
        sys_info["disk_percent"] = disk.percent
        sys_info["disk_total_gb"] = round(disk.total / (1024 ** 3), 2)
    except Exception:
        pass

    try:
        batt = psutil.sensors_battery()
        if batt:
            sys_info["battery_percent"] = round(batt.percent, 1)
            sys_info["battery_plugged"] = batt.power_plugged
    except Exception:
        pass

    try:
        if hasattr(psutil, "sensors_temperatures"):
            for name, entries in (psutil.sensors_temperatures() or {}).items():
                for entry in entries:
                    sys_info["temperatures"].append({
                        "label": entry.label or name,
                        "current": entry.current,
                        "high": entry.high,
                    })
    except Exception:
        pass

    try:
        if hasattr(psutil, "sensors_fans"):
            for name, entries in (psutil.sensors_fans() or {}).items():
                for entry in entries:
                    sys_info["fans"].append({"label": entry.label or name, "current": entry.current})
    except Exception:
        pass

    try:
        net = psutil.net_io_counters()
        sys_info["net_io"]["sys_sent_mb"] = round(net.bytes_sent / (1024 ** 2), 1)
        sys_info["net_io"]["sys_recv_mb"] = round(net.bytes_recv / (1024 ** 2), 1)
    except Exception:
        pass

    try:
        procs = []
        for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent"]):
            try:
                pinfo = dict(p.info)
                pinfo["cpu_percent"] = round(p.cpu_percent(interval=None) or 0.0, 1)
                pinfo["memory_percent"] = round(p.memory_percent() or 0.0, 1)
                procs.append(pinfo)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
        sys_info["top_processes_ram"] = sorted(procs, key=lambda x: x["memory_percent"], reverse=True)[:10]
        sys_info["top_processes_cpu"] = sorted(procs, key=lambda x: x["cpu_percent"], reverse=True)[:10]
    except Exception:
        pass

    try:
        if platform.system() == "Linux":
            env = os.environ.copy()
            env["LC_ALL"] = "C"
            try:
                out = subprocess.check_output(
                    ["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    timeout=2,
                )
                for line in out.splitlines():
                    if line.lower().startswith(("yes:", "ja:")):
                        parts = line.rsplit(":", 2)
                        if len(parts) == 3 and parts[1]:
                            sys_info["wifi_ssid"] = parts[1].replace("\:", ":")
                            sys_info["wifi_signal"] = f"{parts[2]}%"
                            break
            except Exception:
                pass

            if sys_info["wifi_ssid"] == "Nicht verfügbar":
                stats = psutil.net_if_stats()
                for iface, st in stats.items():
                    if st.isup and not iface.startswith(("lo", "docker", "veth", "br-", "virbr", "tun", "tap", "wg")):
                        sys_info["wifi_ssid"] = f"LAN ({iface})"
                        sys_info["wifi_signal"] = f"{st.speed} Mbit/s" if st.speed > 0 else "Verbunden"
                        break
    except Exception:
        pass

    return sys_info


def run_update_script() -> dict:
    script = BASE_DIR / "update.py"
    if not script.exists():
        return {"success": False, "error": f"Datei {script} nicht gefunden."}
    try:
        res = subprocess.run(
            [sys.executable, str(script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=str(BASE_DIR),
            timeout=300,
        )
        return {"success": True, "output": res.stdout, "returncode": res.returncode}
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "Update-Skript Timeout nach 5 Minuten."}
    except Exception as e:
        return {"success": False, "error": str(e)}

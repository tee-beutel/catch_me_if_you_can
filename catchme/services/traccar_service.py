"""Local Java-Traccar v5.12 lifecycle manager, H2 reset, device sync, and webhook ingestion."""
from __future__ import annotations

import atexit
import os
import shutil
import socket
import subprocess
import threading
import time
import zipfile
from collections import deque
from datetime import datetime

import requests

from catchme import config
from catchme.db.connection import db_session
from catchme.db.repositories import geo_repo, settings_repo, team_repo
from catchme.services import diagnostics_service, geo_service, push_service, stops_service

_proc_lock = threading.Lock()
_traccar_proc: subprocess.Popen | None = None
_webhook_lock = threading.Lock()
_recent_webhooks: deque = deque(maxlen=40)
_device_sync_state = {"last_sync": 0.0, "devices": [], "last_error": None}


def _port_open(host: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_runtime_checks() -> dict:
    jar_path = os.path.join(config.TRACCAR_DIR, "tracker-server.jar")
    xml_root = config.TRACCAR_XML_PATH
    xml_runtime = os.path.join(config.TRACCAR_DIR, "traccar.xml")
    data_dir = os.path.join(config.TRACCAR_DIR, "data")
    h2_files = [f for f in os.listdir(data_dir)] if os.path.isdir(data_dir) else []
    jre_path = shutil.which("java")
    with _proc_lock:
        pid = _traccar_proc.pid if (_traccar_proc and _traccar_proc.poll() is None) else None
    return {
        "pid": pid,
        "jre_available": bool(jre_path),
        "jre_path": jre_path or "",
        "jar_exists": os.path.exists(jar_path),
        "xml_exists": os.path.exists(xml_root) or os.path.exists(xml_runtime),
        "h2_exists": len(h2_files) > 0,
        "h2_files": h2_files,
        "api_port_8082": _port_open("127.0.0.1", 8082),
        "osmand_port_5055": _port_open("127.0.0.1", config.TRACCAR_OSMAND_PORT),
        "synced_devices": list(_device_sync_state["devices"]),
        "last_sync": _device_sync_state["last_sync"],
        "last_error": _device_sync_state["last_error"],
    }


def ensure_traccar_installed() -> bool:
    jar_path = os.path.join(config.TRACCAR_DIR, "tracker-server.jar")
    if os.path.exists(jar_path):
        return True
    if os.environ.get("CATCHME_SKIP_TRACCAR_AUTOSTART") == "1":
        return False
    url = f"https://github.com/traccar/traccar/releases/download/v{config.TRACCAR_VERSION}/traccar-other-{config.TRACCAR_VERSION}.zip"
    os.makedirs(config.TRACCAR_DIR, exist_ok=True)
    tmp_zip = os.path.join(config.TRACCAR_DIR, "traccar-other.zip")
    try:
        diagnostics_service.log_event("traccar_api", f"Lade Traccar v{config.TRACCAR_VERSION} herunter...")
        resp = requests.get(url, stream=True, timeout=60)
        resp.raise_for_status()
        with open(tmp_zip, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    fh.write(chunk)
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            zf.extractall(config.TRACCAR_DIR)
        os.makedirs(os.path.join(config.TRACCAR_DIR, "data"), exist_ok=True)
        os.makedirs(os.path.join(config.TRACCAR_DIR, "logs"), exist_ok=True)
        return os.path.exists(jar_path)
    except Exception as exc:
        diagnostics_service.log_event("traccar_api", f"Traccar-Download fehlgeschlagen: {exc}", level="ERROR")
        return False
    finally:
        if os.path.exists(tmp_zip):
            os.remove(tmp_zip)


def ensure_traccar_xml() -> str:
    os.makedirs(config.TRACCAR_DIR, exist_ok=True)
    os.makedirs(os.path.join(config.TRACCAR_DIR, "data"), exist_ok=True)
    os.makedirs(os.path.join(config.TRACCAR_DIR, "logs"), exist_ok=True)
    dest = os.path.join(config.TRACCAR_DIR, "traccar.xml")
    if os.path.exists(config.TRACCAR_XML_PATH):
        shutil.copyfile(config.TRACCAR_XML_PATH, dest)
    elif not os.path.exists(dest):
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(
                """<?xml version='1.0' encoding='UTF-8'?>
<!DOCTYPE properties SYSTEM 'http://java.sun.com/dtd/properties.dtd'>
<properties>
    <entry key='config.default'>./conf/default.xml</entry>
    <entry key='database.driver'>org.h2.Driver</entry>
    <entry key='database.url'>jdbc:h2:./data/database</entry>
    <entry key='database.user'>sa</entry>
    <entry key='database.password'></entry>
    <entry key='web.port'>8082</entry>
    <entry key='osmand.port'>5055</entry>
    <entry key='forward.enable'>true</entry>
    <entry key='forward.type'>json</entry>
    <entry key='forward.url'>http://127.0.0.1:5000/api/traccar</entry>
    <entry key='forward.retry.enable'>true</entry>
</properties>
"""
            )
    return dest


def start_traccar() -> bool:
    if os.environ.get("CATCHME_SKIP_TRACCAR_AUTOSTART") == "1":
        return False
    with _proc_lock:
        global _traccar_proc
        if _traccar_proc and _traccar_proc.poll() is None:
            return True
        if _port_open("127.0.0.1", 8082):
            return True
        if not shutil.which("java"):
            return False
        if not ensure_traccar_installed():
            return False
        xml_path = ensure_traccar_xml()
        log_out = open(os.path.join(config.TRACCAR_DIR, "logs", "stdout.log"), "a", encoding="utf-8")
        try:
            _traccar_proc = subprocess.Popen(
                ["java", "-jar", "tracker-server.jar", xml_path],
                cwd=config.TRACCAR_DIR,
                stdout=log_out,
                stderr=subprocess.STDOUT,
            )
            diagnostics_service.log_event("traccar_api", f"Java-Traccar gestartet (PID {_traccar_proc.pid})")
            return True
        except Exception as exc:
            diagnostics_service.log_event("traccar_api", f"Konnte Java-Traccar nicht starten: {exc}", level="ERROR")
            return False


def stop_traccar() -> None:
    with _proc_lock:
        global _traccar_proc
        if _traccar_proc and _traccar_proc.poll() is None:
            try:
                _traccar_proc.terminate()
                _traccar_proc.wait(timeout=8)
            except Exception:
                try:
                    _traccar_proc.kill()
                except Exception:
                    pass
            _traccar_proc = None


atexit.register(stop_traccar)


def _api_auth() -> tuple[str, str]:
    return (config.TRACCAR_API_USER, config.TRACCAR_API_PASSWORD)


def ensure_admin_credentials() -> bool:
    """Register initial Traccar admin user or ensure .env credentials work."""
    if not _port_open("127.0.0.1", 8082):
        return False
    base = config.TRACCAR_API_URL.rstrip("/")
    try:
        r = requests.get(f"{base}/api/server", auth=_api_auth(), timeout=3)
        if r.status_code == 200:
            return True
        # Try default admin/admin and update to .env credentials
        r_def = requests.get(f"{base}/api/users", auth=("admin", "admin"), timeout=3)
        if r_def.status_code == 200:
            users = r_def.json()
            if users:
                u = users[0]
                u["email"] = config.TRACCAR_API_USER if "@" in config.TRACCAR_API_USER else u.get("email", "admin@local")
                u["name"] = config.TRACCAR_API_USER
                u["password"] = config.TRACCAR_API_PASSWORD
                requests.put(f"{base}/api/users/{u['id']}", json=u, auth=("admin", "admin"), timeout=3)
                return True
        # Fresh registration on empty DB
        reg = requests.post(
            f"{base}/api/users",
            json={
                "name": config.TRACCAR_API_USER,
                "email": config.TRACCAR_API_USER if "@" in config.TRACCAR_API_USER else f"{config.TRACCAR_API_USER}@catchme.local",
                "password": config.TRACCAR_API_PASSWORD,
                "administrator": True,
            },
            timeout=3,
        )
        return reg.ok
    except Exception as exc:
        _device_sync_state["last_error"] = str(exc)
        return False


def sync_devices() -> dict:
    """Sync all active teams (+ optional __admin__) with local Traccar server."""
    if not _port_open("127.0.0.1", 8082):
        return {"ok": False, "reason": "Traccar API (8082) nicht erreichbar"}
    ensure_admin_credentials()
    base = config.TRACCAR_API_URL.rstrip("/")
    try:
        resp = requests.get(f"{base}/api/devices", auth=_api_auth(), timeout=4)
        resp.raise_for_status()
        existing = {d.get("uniqueId"): d for d in resp.json()}

        desired = []
        teams = team_repo.list_teams(include_deactivated=False)
        for t in teams:
            desired.append({"uniqueId": t["id"], "name": t["display_name"]})
        game_cfg = settings_repo.get_setting("game_config")
        if game_cfg.get("share_admin_location", True):
            desired.append({"uniqueId": config.ADMIN_LOCATION_ID, "name": "Spielleitung (Admin)"})

        created = 0
        for dev in desired:
            uid = dev["uniqueId"]
            if uid not in existing:
                r = requests.post(f"{base}/api/devices", json=dev, auth=_api_auth(), timeout=4)
                if r.ok:
                    created += 1
            elif existing[uid].get("name") != dev["name"]:
                upd = dict(existing[uid])
                upd["name"] = dev["name"]
                requests.put(f"{base}/api/devices/{upd['id']}", json=upd, auth=_api_auth(), timeout=4)

        refreshed = requests.get(f"{base}/api/devices", auth=_api_auth(), timeout=4).json()
        _device_sync_state["devices"] = [{"id": d.get("id"), "uniqueId": d.get("uniqueId"), "name": d.get("name")} for d in refreshed]
        _device_sync_state["last_sync"] = time.time()
        _device_sync_state["last_error"] = None
        diagnostics_service.log_event("traccar_api", f"Geräte synchronisiert ({len(refreshed)} gesamt, {created} neu)")
        return {"ok": True, "count": len(refreshed), "created": created}
    except Exception as exc:
        _device_sync_state["last_error"] = str(exc)
        diagnostics_service.log_event("traccar_api", f"Geräte-Sync fehlgeschlagen: {exc}", level="ERROR")
        return {"ok": False, "reason": str(exc)}


def hard_reset_traccar() -> dict:
    """Stop Java-Traccar, wipe H2 DB files, restart, re-register admin and re-sync devices."""
    stop_traccar()
    data_dir = os.path.join(config.TRACCAR_DIR, "data")
    removed = []
    if os.path.isdir(data_dir):
        for fname in os.listdir(data_dir):
            fpath = os.path.join(data_dir, fname)
            if os.path.isfile(fpath):
                os.remove(fpath)
                removed.append(fname)
    started = start_traccar()
    time.sleep(1.5)
    synced = sync_devices() if started else {"ok": False}
    diagnostics_service.log_event("traccar_api", "Traccar Hard-Reset durchgeführt", {"removed": removed, "started": started})
    return {"ok": True, "removed_files": removed, "started": started, "sync": synced}


def _parse_timestamp(raw_ts) -> float:
    now = time.time()
    if raw_ts is None or raw_ts == "":
        return now
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if val > 1e12:
            val /= 1000.0
    else:
        s = str(raw_ts).strip()
        try:
            val = float(s)
            if val > 1e12:
                val /= 1000.0
        except ValueError:
            try:
                val = datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
            except ValueError:
                val = now
    return min(val, now + 5.0)


def ingest_webhook(payload: dict, query_args: dict | None = None, form_args: dict | None = None) -> dict:
    """Parse Traccar JSON / OsmAnd query / form webhook and persist telemetry + geofence state."""
    raw_record = {"ts": time.time(), "payload": payload or {}, "query": query_args or {}}
    with _webhook_lock:
        _recent_webhooks.appendleft(raw_record)

    pos = payload.get("position") if isinstance(payload, dict) else None
    dev = payload.get("device") if isinstance(payload, dict) else None
    src = pos if isinstance(pos, dict) else (payload if isinstance(payload, dict) and ("lat" in payload or "latitude" in payload) else {})

    merged = {}
    if query_args:
        merged.update(query_args)
    if form_args:
        merged.update(form_args)
    if isinstance(src, dict):
        merged.update(src)

    device_id = (
        (dev.get("uniqueId") if isinstance(dev, dict) else None)
        or merged.get("id")
        or merged.get("deviceid")
        or merged.get("uniqueId")
        or (payload.get("deviceId") if isinstance(payload, dict) else None)
    )
    if not device_id:
        return {"ignored": True, "reason": "no_device_id"}
    device_id = str(device_id).strip()

    try:
        lat = float(merged.get("latitude", merged.get("lat")))
        lon = float(merged.get("longitude", merged.get("lon")))
    except (TypeError, ValueError):
        return {"ignored": True, "reason": "invalid_coords"}

    if abs(lat) < 1e-6 and abs(lon) < 1e-6:
        return {"ignored": True, "reason": "zero_coords"}

    ts = _parse_timestamp(merged.get("fixTime") or merged.get("deviceTime") or merged.get("timestamp"))
    flags = settings_repo.get_setting("runtime_flags")
    last_reset = float(flags.get("last_reset_ts") or 0.0)
    if last_reset > 0 and ts < last_reset:
        return {"ignored": True, "reason": "before_reset"}

    # Convert speed from knots to m/s (* 0.51444)
    try:
        raw_speed = float(merged.get("speed") or 0.0)
    except (TypeError, ValueError):
        raw_speed = 0.0
    speed_ms = round(raw_speed * 0.51444, 3)

    def _opt_float(key, default=0.0):
        try:
            v = merged.get(key)
            return float(v) if v is not None and v != "" else default
        except (TypeError, ValueError):
            return default

    attrs = merged.get("attributes") if isinstance(merged.get("attributes"), dict) else {}
    batt = attrs.get("batteryLevel", merged.get("batteryLevel", merged.get("batt")))
    try:
        battery_level = float(batt) if batt is not None and batt != "" else None
    except (TypeError, ValueError):
        battery_level = None

    charge_raw = attrs.get("charge", merged.get("charge"))
    charge = bool(charge_raw) if charge_raw is not None else None
    motion_raw = attrs.get("motion", merged.get("motion"))
    motion = bool(motion_raw) if motion_raw is not None else None

    with db_session(write=True) as conn:
        if device_id != config.ADMIN_LOCATION_ID:
            team = team_repo.get_team_by_id(device_id, conn=conn)
            if not team or team["deactivated"]:
                return {"ignored": True, "reason": "unknown_team"}

        updated_live = geo_repo.upsert_location(
            team_id=device_id,
            lat=lat,
            lon=lon,
            timestamp=ts,
            speed=speed_ms,
            course=_opt_float("course", 0.0),
            altitude=_opt_float("altitude", 0.0),
            accuracy=_opt_float("accuracy", 0.0),
            battery_level=battery_level,
            charge=charge,
            motion=motion,
            conn=conn,
        )
        geo_repo.close_gps_outage(device_id, ended_at=ts, conn=conn)

        # Evaluate Geofencing immediately for real teams
        new_violations = []
        if device_id != config.ADMIN_LOCATION_ID:
            game_cfg = settings_repo.get_setting("game_config", conn=conn)
            parsed = stops_service.parse_dataset(game_cfg.get("active_dataset"))
            violations = geo_service.check_geofence(lat, lon, parsed["geofence"])
            keep = set(violations)
            geo_repo.close_geofence_violations(device_id, ended_at=ts, keep_keys=keep, conn=conn)
            for vtype, zname in violations:
                if geo_repo.open_geofence_violation(device_id, vtype, zname, started_at=ts, conn=conn):
                    new_violations.append((vtype, zname))

    for _, zname in new_violations:
        push_service.send_push_notification(
            title="Geofence-Warnung!",
            body=f"Ihr habt das zulässige Spielfeld verlassen ({zname}). Bitte sofort umkehren!",
            category="gps_alerts",
            team_ids=[device_id],
            include_admin=True,
        )

    diagnostics_service.log_event(
        "traccar_api",
        f"GPS {device_id}: ({lat:.5f}, {lon:.5f}) {round(speed_ms * 3.6, 1)} km/h",
        {"updated_live": updated_live, "speed_ms": speed_ms},
    )
    return {"ok": True, "team_id": device_id, "timestamp": ts, "speed_ms": speed_ms}


def get_recent_webhooks() -> list[dict]:
    with _webhook_lock:
        return list(_recent_webhooks)

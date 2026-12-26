"""Stop dataset loader, alternative-pair resolution, auto-sizing, and GTFS stops.txt search with 120s cache."""
from __future__ import annotations

import csv
import json
import os
import random
import threading
import time

from catchme import config
from catchme.db.repositories import game_repo, settings_repo, team_repo
from catchme.security import sanitize_filename
from catchme.services.geo_service import haversine_m

_gtfs_lock = threading.Lock()
_gtfs_cache: dict = {"loaded_at": 0.0, "stops": []}
GTFS_TTL_SEC = 120.0


def list_datasets() -> list[str]:
    if not os.path.isdir(config.STOPS_DATA_DIR):
        return []
    files = [
        f for f in os.listdir(config.STOPS_DATA_DIR)
        if f.endswith(".json") and os.path.isfile(os.path.join(config.STOPS_DATA_DIR, f))
    ]
    return sorted(files)


def _dataset_path(filename: str) -> str:
    safe = sanitize_filename(filename, {".json"})
    if not safe:
        raise ValueError("Ungültiger Datensatz-Dateiname")
    return os.path.join(config.STOPS_DATA_DIR, safe)


def load_raw_dataset(filename: str | None = None) -> dict:
    if not filename:
        game_cfg = settings_repo.get_setting("game_config")
        filename = game_cfg.get("active_dataset") or "Braunschweig.json"
    path = _dataset_path(filename)
    if not os.path.exists(path):
        available = list_datasets()
        if not available:
            return {}
        path = _dataset_path(available[0])
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def save_raw_dataset(filename: str, data: dict) -> str:
    path = _dataset_path(filename)
    os.makedirs(config.STOPS_DATA_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=4)
    os.replace(tmp, path)
    return os.path.basename(path)


def parse_dataset(filename: str | None = None) -> dict:
    """Parse dataset into stops dict, alternative pairs, and geofence polygons."""
    raw = load_raw_dataset(filename)
    stops: dict[str, dict] = {}
    alt_group_map: dict[str, set[str]] = {}
    geofence_outer = raw.get("_geofence_outer") or []
    geofence_exclusions = raw.get("_geofence_exclusion") or []

    for key, val in raw.items():
        if key.startswith("_"):
            continue
        if not isinstance(val, dict) or "lat" not in val or "lon" not in val:
            continue
        factor = float(val.get("factor", 1.0))
        alt = val.get("alternative") if isinstance(val.get("alternative"), dict) else None
        stops[key] = {
            "name": key,
            "lat": float(val["lat"]),
            "lon": float(val["lon"]),
            "factor": factor,
            "is_alternative": False,
            "primary_name": key,
            "alternative_name": alt.get("name") if alt else None,
        }
        if alt and alt.get("name") and "lat" in alt and "lon" in alt:
            alt_name = str(alt["name"])
            stops[alt_name] = {
                "name": alt_name,
                "lat": float(alt["lat"]),
                "lon": float(alt["lon"]),
                "factor": float(alt.get("factor", factor)),
                "is_alternative": True,
                "primary_name": key,
                "alternative_name": key,
            }
            group = {key, alt_name}
            alt_group_map[key] = group
            alt_group_map[alt_name] = group

    return {
        "stops": stops,
        "raw_keys": [k for k in raw if not k.startswith("_")],
        "alt_groups": alt_group_map,
        "geofence": {
            "outer": geofence_outer,
            "exclusions": geofence_exclusions,
        },
        "raw": raw,
    }


def get_dataset_centroid(filename: str | None = None) -> tuple[float, float] | None:
    parsed = parse_dataset(filename)
    stops = parsed["stops"]
    if not stops:
        return None
    lat_avg = sum(s["lat"] for s in stops.values()) / len(stops)
    lon_avg = sum(s["lon"] for s in stops.values()) / len(stops)
    return round(lat_avg, 6), round(lon_avg, 6)


def compute_recommended_sizing(total_primary_stops: int, num_teams: int, game_cfg: dict) -> dict:
    """Auto-calculate target_stops and max_history and compute >75% utilization warning."""
    teams_count = max(1, int(num_teams))
    if total_primary_stops <= 0:
        return {
            "target_stops": int(game_cfg.get("target_stops", 3)),
            "max_history": int(game_cfg.get("max_history", 12)),
            "utilization_pct": 0.0,
            "utilization_warning": False,
        }

    if game_cfg.get("auto_target_stops", True):
        # Sensible scaling: ~3 stops for small teams, up to 6 for larger games without exhausting pool
        target_stops = max(2, min(6, max(3, (teams_count + 1) // 2 + 1)))
        if target_stops > max(1, total_primary_stops // 3):
            target_stops = max(1, total_primary_stops // 3)
    else:
        target_stops = max(1, int(game_cfg.get("target_stops", 3)))

    if game_cfg.get("auto_max_history", True):
        max_history = max(4, min(int(total_primary_stops * 0.45), target_stops * 3))
    else:
        max_history = max(0, int(game_cfg.get("max_history", 12)))

    num_bonus = max(0, int(game_cfg.get("num_bonus_stops", 1)))
    blocked_slots = target_stops + num_bonus + max_history
    utilization_pct = round((blocked_slots / total_primary_stops) * 100.0, 1)
    return {
        "target_stops": target_stops,
        "max_history": max_history,
        "utilization_pct": utilization_pct,
        "utilization_warning": utilization_pct > 75.0,
    }


def get_effective_sizing(conn=None, filename: str | None = None) -> dict:
    cfg = settings_repo.get_setting("game_config", conn=conn)
    parsed = parse_dataset(filename or cfg.get("active_dataset"))
    active_teams = team_repo.list_teams(include_deactivated=False, conn=conn)
    return compute_recommended_sizing(len(parsed["raw_keys"]), len(active_teams), cfg)


def get_blocked_stop_names(parsed: dict, extra_exclude: set[str] | None = None, conn=None) -> set[str]:
    """Return all stop names currently blocked (active, bonus, history, plus their alternative siblings)."""
    active = {r["stop_name"] for r in game_repo.get_active_stops(conn=conn)}
    bonus = {r["stop_name"] for r in game_repo.get_bonus_stops(conn=conn)}
    history = {r["stop_name"] for r in game_repo.get_stop_history(conn=conn)}
    used = active | bonus | history | (extra_exclude or set())
    blocked = set(used)
    for name in list(used):
        siblings = parsed["alt_groups"].get(name)
        if siblings:
            blocked.update(siblings)
    return blocked


def pick_random_primary_slot_name(primary_name: str, parsed: dict) -> str:
    """50/50 random choice when an alternative stop exists."""
    siblings = parsed["alt_groups"].get(primary_name)
    if siblings and len(siblings) > 1:
        return random.choice(sorted(siblings))
    return primary_name


def draw_replacement_stop(parsed: dict, extra_exclude: set[str] | None = None, conn=None) -> str | None:
    """Pick a fresh available stop respecting alternative pairs & history."""
    blocked = get_blocked_stop_names(parsed, extra_exclude=extra_exclude, conn=conn)
    candidates = []
    for raw_key in parsed["raw_keys"]:
        siblings = parsed["alt_groups"].get(raw_key) or {raw_key}
        if not (siblings & blocked):
            candidates.append(raw_key)

    if not candidates:
        # Relax history if pool is exhausted while keeping active & bonus exclusive
        active = {r["stop_name"] for r in game_repo.get_active_stops(conn=conn)}
        bonus = {r["stop_name"] for r in game_repo.get_bonus_stops(conn=conn)}
        hard_blocked = set(active | bonus | (extra_exclude or set()))
        for name in list(hard_blocked):
            hard_blocked.update(parsed["alt_groups"].get(name) or set())
        for raw_key in parsed["raw_keys"]:
            siblings = parsed["alt_groups"].get(raw_key) or {raw_key}
            if not (siblings & hard_blocked):
                candidates.append(raw_key)

    if not candidates:
        return None
    chosen_primary = random.choice(candidates)
    return pick_random_primary_slot_name(chosen_primary, parsed)


def draw_initial_stops(conn=None, clear_history: bool = False, reason: str = "draw") -> dict:
    """Draw target_stops active stops and num_bonus_stops bonus stops."""
    cfg = settings_repo.get_setting("game_config", conn=conn)
    parsed = parse_dataset(cfg.get("active_dataset"))
    if clear_history:
        game_repo.clear_stop_history(conn=conn)
        game_repo.set_active_and_bonus_stops([], [], reason=reason, conn=conn)

    sizing = get_effective_sizing(conn=conn, filename=cfg.get("active_dataset"))
    target_stops = sizing["target_stops"]
    num_bonus = max(0, int(cfg.get("num_bonus_stops", 1)))

    drawn_active: list[str] = []
    drawn_bonus: list[str] = []
    extra: set[str] = set()

    for _ in range(target_stops):
        pick = draw_replacement_stop(parsed, extra_exclude=extra, conn=conn)
        if pick:
            drawn_active.append(pick)
            extra.add(pick)
            extra.update(parsed["alt_groups"].get(pick) or set())

    for _ in range(num_bonus):
        pick = draw_replacement_stop(parsed, extra_exclude=extra, conn=conn)
        if pick:
            drawn_bonus.append(pick)
            extra.add(pick)
            extra.update(parsed["alt_groups"].get(pick) or set())

    game_repo.set_active_and_bonus_stops(drawn_active, drawn_bonus, reason=reason, conn=conn)
    return {"active": drawn_active, "bonus": drawn_bonus}


def reroll_bonus_stops(conn=None, reason: str = "bonus_sabotage") -> list[str]:
    cfg = settings_repo.get_setting("game_config", conn=conn)
    parsed = parse_dataset(cfg.get("active_dataset"))
    num_bonus = max(0, int(cfg.get("num_bonus_stops", 1)))
    if num_bonus <= 0:
        return []

    current_active = [r["stop_name"] for r in game_repo.get_active_stops(conn=conn)]
    old_bonus = [r["stop_name"] for r in game_repo.get_bonus_stops(conn=conn)]
    extra = set(current_active) | set(old_bonus)
    for n in list(extra):
        extra.update(parsed["alt_groups"].get(n) or set())

    new_bonus: list[str] = []
    for _ in range(num_bonus):
        pick = draw_replacement_stop(parsed, extra_exclude=extra, conn=conn)
        if pick:
            new_bonus.append(pick)
            extra.add(pick)
            extra.update(parsed["alt_groups"].get(pick) or set())

    if not new_bonus and old_bonus:
        # Fallback if pool too small: exclude only active
        extra_fallback = set(current_active)
        for _ in range(num_bonus):
            pick = draw_replacement_stop(parsed, extra_exclude=extra_fallback, conn=conn)
            if pick:
                new_bonus.append(pick)
                extra_fallback.add(pick)

    game_repo.set_active_and_bonus_stops(current_active, new_bonus, reason=reason, conn=conn)
    return new_bonus


def load_gtfs_stops(force: bool = False) -> list[dict]:
    """Load GTFS stops.txt into a 120s in-memory cache."""
    now = time.time()
    with _gtfs_lock:
        if not force and _gtfs_cache["stops"] and (now - _gtfs_cache["loaded_at"]) < GTFS_TTL_SEC:
            return _gtfs_cache["stops"]

        stops: list[dict] = []
        if os.path.exists(config.GTFS_STOPS_FILE):
            with open(config.GTFS_STOPS_FILE, "r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                seen = set()
                for row in reader:
                    name = (row.get("stop_name") or "").strip()
                    if not name:
                        continue
                    try:
                        lat = float(row.get("stop_lat") or 0)
                        lon = float(row.get("stop_lon") or 0)
                    except ValueError:
                        continue
                    if lat == 0.0 and lon == 0.0:
                        continue
                    # Deduplicate by (name, rounded coords) to keep search crisp
                    key = (name, round(lat, 4), round(lon, 4))
                    if key in seen:
                        continue
                    seen.add(key)
                    stops.append(
                        {
                            "stop_id": row.get("stop_id") or "",
                            "name": name,
                            "lat": lat,
                            "lon": lon,
                        }
                    )
        _gtfs_cache["stops"] = stops
        _gtfs_cache["loaded_at"] = now
        return stops


def get_gtfs_cache_status() -> dict:
    with _gtfs_lock:
        age = round(time.time() - _gtfs_cache["loaded_at"], 1) if _gtfs_cache["loaded_at"] else None
        return {
            "count": len(_gtfs_cache["stops"]),
            "age_sec": age,
            "ttl_sec": GTFS_TTL_SEC,
            "file_exists": os.path.exists(config.GTFS_STOPS_FILE),
        }


def search_gtfs_stops(query: str = "", lat: float | None = None, lon: float | None = None, limit: int = 25) -> list[dict]:
    stops = load_gtfs_stops()
    q = (query or "").strip().lower()
    results = []
    for s in stops:
        if q and q not in s["name"].lower():
            continue
        item = dict(s)
        if lat is not None and lon is not None:
            dist = haversine_m(float(lat), float(lon), s["lat"], s["lon"])
            item["distance_m"] = round(dist, 1)
        results.append(item)
        if not q and lat is None and len(results) >= limit:
            break
    if lat is not None and lon is not None:
        results.sort(key=lambda r: r.get("distance_m", 1e12))
    return results[:limit]

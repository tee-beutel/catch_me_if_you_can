"""Nextbike Live-API Proxy mit Caching (12h Städte / 35s Live) & Debug-Telemetrie."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import requests

from catchme.services.system_service import write_debug_log

NEXTBIKE_CITIES_TTL = 12 * 3600
NEXTBIKE_LIVE_TTL = 35

_cities_lock = threading.Lock()
_cities_cache: dict = {"data": None, "timestamp": 0.0}

_live_lock = threading.Lock()
_live_cache: dict[int, dict] = {}

_metrics_lock = threading.Lock()
_nextbike_metrics = {
    "cities_fetches": 0,
    "cities_errors": 0,
    "cities_last_latency_ms": None,
    "cities_last_ok_at": None,
    "cities_last_error": None,
    "live_fetches": 0,
    "live_cache_hits": 0,
    "live_errors": 0,
    "live_last_latency_ms": None,
    "live_last_ok_at": None,
    "live_last_error": None,
}


def fetch_nextbike_cities(force_refresh: bool = False) -> list[dict]:
    now_ts = time.time()
    with _cities_lock:
        if (
            not force_refresh
            and _cities_cache["data"] is not None
            and (now_ts - _cities_cache["timestamp"]) < NEXTBIKE_CITIES_TTL
        ):
            return _cities_cache["data"]

        t0 = time.perf_counter()
        try:
            resp = requests.get(
                "https://maps.nextbike.net/maps/nextbike-live.json?list_cities=1",
                timeout=15,
            )
            resp.raise_for_status()
            raw = resp.json()
            cities = []
            for country in raw.get("countries", []):
                system_name = country.get("name", "")
                domain = country.get("domain", "")
                country_code = country.get("country", "")
                for city in country.get("cities", []):
                    num_places = int(city.get("num_places") or 0)
                    uid = city.get("uid")
                    if num_places == 0 or uid is None:
                        continue
                    cities.append({
                        "uid": int(uid),
                        "name": city.get("name", ""),
                        "system_name": system_name,
                        "domain": domain,
                        "country_code": country_code,
                        "lat": float(city.get("lat") or 0.0),
                        "lng": float(city.get("lng") or 0.0),
                        "num_places": num_places,
                        "available_bikes": int(city.get("available_bikes") or 0),
                    })
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            _cities_cache["data"] = cities
            _cities_cache["timestamp"] = now_ts
            with _metrics_lock:
                _nextbike_metrics["cities_fetches"] += 1
                _nextbike_metrics["cities_last_latency_ms"] = latency_ms
                _nextbike_metrics["cities_last_ok_at"] = datetime.now(timezone.utc).isoformat()
                _nextbike_metrics["cities_last_error"] = None
            write_debug_log("nextbike_api", {
                "endpoint": "list_cities",
                "status": "ok",
                "count": len(cities),
                "latency_ms": latency_ms,
            })
            return cities
        except Exception as e:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            with _metrics_lock:
                _nextbike_metrics["cities_errors"] += 1
                _nextbike_metrics["cities_last_latency_ms"] = latency_ms
                _nextbike_metrics["cities_last_error"] = str(e)
            write_debug_log("nextbike_api", {
                "endpoint": "list_cities",
                "status": "error",
                "error": str(e),
                "latency_ms": latency_ms,
            })
            return _cities_cache["data"] or []


def fetch_nextbike_live_for_cities(city_uids: list, force_refresh: bool = False) -> list[dict]:
    unique_uids: list[int] = []
    seen_arg: set[int] = set()
    for u in city_uids or []:
        try:
            iu = int(u)
            if iu not in seen_arg:
                seen_arg.add(iu)
                unique_uids.append(iu)
        except (ValueError, TypeError):
            continue

    if not unique_uids:
        return []

    now_ts = time.time()
    merged: list[dict] = []
    seen_places: set = set()

    with _live_lock:
        for uid in unique_uids:
            cached = _live_cache.get(uid)
            if (
                not force_refresh
                and cached is not None
                and (now_ts - cached["timestamp"]) < NEXTBIKE_LIVE_TTL
            ):
                city_places = cached["places"]
                with _metrics_lock:
                    _nextbike_metrics["live_cache_hits"] += 1
            else:
                t0 = time.perf_counter()
                try:
                    resp = requests.get(
                        f"https://maps.nextbike.net/maps/nextbike-live.json?city={uid}&bikes=0",
                        timeout=12,
                    )
                    resp.raise_for_status()
                    raw = resp.json()
                    parsed = []
                    for country in raw.get("countries", []):
                        for city in country.get("cities", []):
                            for place in city.get("places", []):
                                p_uid = place.get("uid")
                                lat = place.get("lat")
                                lng = place.get("lng")
                                if p_uid is None or lat is None or lng is None:
                                    continue
                                bikes_avail = place.get("bikes_available_to_rent")
                                if bikes_avail is None:
                                    bikes_avail = place.get("bikes", 0)
                                spot = bool(place.get("spot"))
                                bike_flag = bool(place.get("bike"))
                                parsed.append({
                                    "uid": p_uid,
                                    "name": place.get("name", ""),
                                    "lat": float(lat),
                                    "lon": float(lng),
                                    "bikes": int(bikes_avail or 0),
                                    "racks": int(place.get("bike_racks") or 0),
                                    "free_racks": int(place.get("free_racks") or 0),
                                    "is_station": spot,
                                    "is_free_bike": bool(bike_flag and not spot),
                                })
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    _live_cache[uid] = {
                        "places": parsed,
                        "timestamp": now_ts,
                        "latency_ms": latency_ms,
                    }
                    city_places = parsed
                    with _metrics_lock:
                        _nextbike_metrics["live_fetches"] += 1
                        _nextbike_metrics["live_last_latency_ms"] = latency_ms
                        _nextbike_metrics["live_last_ok_at"] = datetime.now(timezone.utc).isoformat()
                        _nextbike_metrics["live_last_error"] = None
                    write_debug_log("nextbike_api", {
                        "endpoint": f"live_city_{uid}",
                        "status": "ok",
                        "places": len(parsed),
                        "latency_ms": latency_ms,
                    })
                except Exception as e:
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    with _metrics_lock:
                        _nextbike_metrics["live_errors"] += 1
                        _nextbike_metrics["live_last_latency_ms"] = latency_ms
                        _nextbike_metrics["live_last_error"] = f"City {uid}: {e}"
                    write_debug_log("nextbike_api", {
                        "endpoint": f"live_city_{uid}",
                        "status": "error",
                        "error": str(e),
                        "latency_ms": latency_ms,
                    })
                    city_places = cached["places"] if cached is not None else []

            for p in city_places:
                p_uid = p.get("uid")
                if p_uid in seen_places:
                    continue
                seen_places.add(p_uid)
                merged.append(p)

    return merged


def clear_nextbike_caches() -> None:
    with _cities_lock:
        _cities_cache["data"] = None
        _cities_cache["timestamp"] = 0.0
    with _live_lock:
        _live_cache.clear()


def get_nextbike_diagnostics(configured_cities: list[dict]) -> dict:
    now_ts = time.time()
    with _cities_lock:
        cities_cached = _cities_cache["data"] is not None
        cities_count = len(_cities_cache["data"]) if cities_cached else 0
        cities_age_sec = int(max(0, now_ts - _cities_cache["timestamp"])) if cities_cached else None

    with _live_lock:
        live_entries = []
        for c in configured_cities or []:
            uid = c.get("uid")
            if uid is None:
                continue
            iu = int(uid)
            entry = _live_cache.get(iu)
            if entry:
                places = entry["places"]
                stations_cnt = sum(1 for p in places if p.get("is_station"))
                bikes_total = sum(int(p.get("bikes") or 0) for p in places)
                live_entries.append({
                    "uid": iu,
                    "name": c.get("name", str(iu)),
                    "cached": True,
                    "age_sec": int(max(0, now_ts - entry["timestamp"])),
                    "ttl_sec": NEXTBIKE_LIVE_TTL,
                    "places_count": len(places),
                    "stations_count": stations_cnt,
                    "free_bikes_count": len(places) - stations_cnt,
                    "available_bikes_sum": bikes_total,
                    "last_latency_ms": entry.get("latency_ms"),
                })
            else:
                live_entries.append({
                    "uid": iu,
                    "name": c.get("name", str(iu)),
                    "cached": False,
                    "age_sec": None,
                    "ttl_sec": NEXTBIKE_LIVE_TTL,
                    "places_count": 0,
                    "stations_count": 0,
                    "free_bikes_count": 0,
                    "available_bikes_sum": 0,
                    "last_latency_ms": None,
                })

    with _metrics_lock:
        metrics = dict(_nextbike_metrics)

    return {
        "enabled": bool(configured_cities),
        "configured_cities_count": len(configured_cities or []),
        "cities_cache": {
            "loaded": cities_cached,
            "count": cities_count,
            "age_sec": cities_age_sec,
            "ttl_sec": NEXTBIKE_CITIES_TTL,
        },
        "live_cities": live_entries,
        "metrics": metrics,
    }

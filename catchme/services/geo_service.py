"""Geospatial service: Haversine distance, ray-casting geofencing, stop GPS & catch proximity analysis."""
from __future__ import annotations

import math
import time

from catchme.db.repositories import geo_repo, team_repo


EARTH_RADIUS_M = 6371000.0


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def point_in_polygon(lat: float, lon: float, polygon: list[list[float]]) -> bool:
    """Ray-casting algorithm for [lat, lon] polygons."""
    if not polygon or len(polygon) < 3:
        return True
    inside = False
    n = len(polygon)
    j = n - 1
    for i in range(n):
        yi, xi = float(polygon[i][0]), float(polygon[i][1])
        yj, xj = float(polygon[j][0]), float(polygon[j][1])
        intersects = ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / ((yj - yi) if (yj - yi) != 0 else 1e-12) + xi
        )
        if intersects:
            inside = not inside
        j = i
    return inside


def check_geofence(lat: float, lon: float, geofence: dict) -> list[tuple[str, str]]:
    """Return list of active violations as (violation_type, zone_name)."""
    violations: list[tuple[str, str]] = []
    outer = geofence.get("outer") or []
    if len(outer) >= 3 and not point_in_polygon(lat, lon, outer):
        violations.append(("outside_outer", "Spielfeldgrenze"))
    for idx, poly in enumerate(geofence.get("exclusions") or []):
        coords = poly.get("coords") if isinstance(poly, dict) else poly
        zname = poly.get("name", f"Sperrzone {idx + 1}") if isinstance(poly, dict) else f"Sperrzone {idx + 1}"
        if coords and len(coords) >= 3 and point_in_polygon(lat, lon, coords):
            violations.append(("inside_exclusion", zname))
    return violations


def analyze_stop_gps(
    team_id: str,
    stop_lat: float,
    stop_lon: float,
    radius_m: float,
    activated_at: float,
    submitted_at: float,
    recent_window_sec: float = 300.0,
    conn=None,
) -> dict:
    """Analyze location history for stop reach.

    1) Check recent window [max(activated_at, role_started_at, submitted_at - 300), submitted_at]
       against radius_m. If matched, return status='auto_approved' with actual_ts of closest/first match.
    2) Otherwise inspect older history since max(activated_at, role_started_at) for historical visit
       (distance <= radius_m). If found, return status='historical_match' for admin review with green badge.
    3) Otherwise return status='pending_recheck'.
    """
    role_start = team_repo.get_current_role_started_at(team_id, conn=conn) or 0.0
    valid_from = max(float(activated_at or 0.0), float(role_start))
    recent_from = max(valid_from, float(submitted_at) - recent_window_sec)

    history = geo_repo.get_location_history(team_id, since_ts=valid_from, until_ts=submitted_at + 5.0, conn=conn)
    recent_matches: list[tuple[float, float]] = []
    older_matches: list[tuple[float, float]] = []
    best_dist: float | None = None

    for pt in history:
        dist = haversine_m(float(pt["lat"]), float(pt["lon"]), float(stop_lat), float(pt["lon"] if False else stop_lon))
        ts = float(pt["timestamp"])
        if best_dist is None or dist < best_dist:
            best_dist = dist
        if dist <= radius_m:
            if ts >= recent_from:
                recent_matches.append((ts, dist))
            else:
                older_matches.append((ts, dist))

    # Also check current live location if newer than valid_from
    live = geo_repo.get_location(team_id, conn=conn)
    if live and float(live["timestamp"]) >= valid_from and float(live["timestamp"]) <= submitted_at + 5.0:
        dist = haversine_m(float(live["lat"]), float(live["lon"]), float(stop_lat), float(stop_lon))
        if best_dist is None or dist < best_dist:
            best_dist = dist
        if dist <= radius_m:
            ts = float(live["timestamp"])
            if ts >= recent_from:
                recent_matches.append((ts, dist))
            else:
                older_matches.append((ts, dist))

    if recent_matches:
        # Use earliest hit inside the recent arrival window (or closest if simultaneous)
        recent_matches.sort(key=lambda item: (item[0], item[1]))
        ts, dist = recent_matches[0]
        return {
            "status": "auto_approved",
            "actual_timestamp": ts,
            "distance": round(dist, 1),
            "note": f"GPS bestätigt ({round(dist, 1)} m ≤ {int(radius_m)} m)",
        }

    if older_matches:
        older_matches.sort(key=lambda item: item[0], reverse=True)
        ts, dist = older_matches[0]
        age_min = max(1, int(round((submitted_at - ts) / 60.0)))
        return {
            "status": "historical_match",
            "actual_timestamp": ts,
            "distance": round(dist, 1),
            "note": f"Historischer GPS-Treffer vor {age_min} Min. ({round(dist, 1)} m) – Admin-Freigabe empfohlen",
        }

    return {
        "status": "pending_recheck",
        "actual_timestamp": None,
        "distance": round(best_dist, 1) if best_dist is not None else None,
        "note": "Noch kein GPS-Treffer im Radius – Nachprüfung aktiv",
    }


def analyze_catch_gps(
    hunter_id: str,
    prey_id: str,
    reference_ts: float,
    window_sec: float = 900.0,
    max_distance_m: float = 250.0,
    max_time_offset_sec: float = 120.0,
    conn=None,
) -> dict:
    """Analyze proximity between hunter and prey in the last 15 minutes (< 250m, max 120s offset)."""
    since = float(reference_ts) - window_sec
    until = float(reference_ts) + 10.0
    hunter_pts = geo_repo.get_location_history(hunter_id, since_ts=since, until_ts=until, conn=conn)
    prey_pts = geo_repo.get_location_history(prey_id, since_ts=since, until_ts=until, conn=conn)

    live_h = geo_repo.get_location(hunter_id, conn=conn)
    if live_h and since <= float(live_h["timestamp"]) <= until:
        hunter_pts = list(hunter_pts) + [live_h]
    live_p = geo_repo.get_location(prey_id, conn=conn)
    if live_p and since <= float(live_p["timestamp"]) <= until:
        prey_pts = list(prey_pts) + [live_p]

    best_match = None
    for hp in hunter_pts:
        ht = float(hp["timestamp"])
        for pp in prey_pts:
            pt = float(pp["timestamp"])
            if abs(ht - pt) > max_time_offset_sec:
                continue
            dist = haversine_m(float(hp["lat"]), float(hp["lon"]), float(pp["lat"]), float(pp["lon"]))
            if dist <= max_distance_m:
                avg_ts = (ht + pt) / 2.0
                if best_match is None or dist < best_match["distance"]:
                    best_match = {
                        "matched": True,
                        "actual_timestamp": avg_ts,
                        "distance": round(dist, 1),
                    }

    if best_match:
        return best_match
    return {"matched": False, "actual_timestamp": float(reference_ts), "distance": None}

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from .storage import (
    INPUTS_DIR,
    TIMELINE_DIR,
    load_config,
    load_geocode_cache,
    load_timeline_cache,
    save_geocode_cache,
    save_timeline_cache,
)

MODE_LABELS_CS = {
    "IN_PASSENGER_VEHICLE": "Auto",
    "IN_BUS": "Autobus",
    "IN_TRAIN": "Vlak",
    "IN_SUBWAY": "Metro",
    "IN_TRAM": "Tramvaj",
    "WALKING": "Chůze",
    "ON_BICYCLE": "Kolo",
    "CYCLING": "Kolo",
}


def parse_lat_lng(raw: str | None) -> tuple[float, float] | None:
    if not raw:
        return None
    nums = re.findall(r"-?\d+(?:\.\d+)?", str(raw))
    if len(nums) < 2:
        return None
    return float(nums[0]), float(nums[1])


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).replace(tzinfo=None)
    except ValueError:
        return None


def _format_address_label(address: dict[str, Any], lat: float, lon: float) -> dict[str, Any]:
    city = (address.get("city") or "").strip()
    town = (address.get("town") or "").strip()
    village = (address.get("village") or "").strip()
    municipality = (address.get("municipality") or "").strip()
    hamlet = (address.get("hamlet") or "").strip()
    administrative = (address.get("administrative") or "").strip()
    suburb = (address.get("suburb") or address.get("quarter") or address.get("city_district") or "").strip()

    is_prague = city.lower() in ("praha", "prague")
    if is_prague:
        clean_sub = suburb.replace("obvod ", "").strip()
        label = f"Praha ({clean_sub})" if clean_sub and clean_sub.lower() != "praha" else "Praha"
        locality = "Praha"
    else:
        locality = town or village or city or municipality or hamlet or administrative or suburb
        label = locality or f"GPS ({lat:.3f}, {lon:.3f})"

    return {
        "label": label,
        "locality": locality,
        "suburb": suburb,
        "is_prague": is_prague,
    }


def _lookup_geocode_cached(
    lat: float,
    lon: float,
    geo_cache: dict[str, Any],
    network_budget: list[int],
) -> dict[str, Any]:
    key = f"{lat:.3f},{lon:.3f}"
    if key in geo_cache:
        return geo_cache[key]

    if network_budget[0] <= 0:
        return {"label": f"GPS ({lat:.3f}, {lon:.3f})", "locality": "", "suburb": "", "is_prague": False}

    network_budget[0] -= 1
    try:
        if network_budget[1] > 0:
            time.sleep(1.05)
        network_budget[1] += 1
        with httpx.Client(
            timeout=8.0,
            headers={"User-Agent": "KnihaJizdApp/1.0 (local travel book helper)"},
        ) as client:
            resp = client.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={"lat": lat, "lon": lon, "format": "jsonv2", "accept-language": "cs"},
            )
            if resp.status_code == 200:
                info = _format_address_label(resp.json().get("address") or {}, lat, lon)
                if info.get("locality"):
                    geo_cache[key] = info
                return info
    except Exception:
        pass

    return {"label": f"GPS ({lat:.3f}, {lon:.3f})", "locality": "", "suburb": "", "is_prague": False}


def parse_timeline_json_bytes(raw_bytes: bytes, source_name: str) -> dict[str, Any]:
    data = json.loads(raw_bytes.decode("utf-8-sig"))
    home: dict[str, Any] | None = None
    work: dict[str, Any] | None = None
    activities: list[dict[str, Any]] = []
    visits: list[dict[str, Any]] = []
    raw_path_points: list[dict[str, Any]] = []

    if isinstance(data, dict) and "semanticSegments" in data:
        profile = data.get("userLocationProfile") or {}
        for fp in profile.get("frequentPlaces") or []:
            lbl = (fp.get("label") or "").upper()
            coords = parse_lat_lng(fp.get("placeLocation"))
            if not coords:
                continue
            item = {"lat": coords[0], "lon": coords[1], "place_id": fp.get("placeId", "")}
            if lbl == "HOME":
                home = item
            elif lbl == "WORK":
                work = item

        for seg in data.get("semanticSegments") or []:
            st_raw = seg.get("startTime") or ""
            et_raw = seg.get("endTime") or ""
            st_dt = _parse_iso_dt(st_raw)
            et_dt = _parse_iso_dt(et_raw)
            if not st_dt or not et_dt:
                continue

            if "activity" in seg:
                act = seg["activity"] or {}
                top = act.get("topCandidate") or {}
                mode = (top.get("type") or "UNKNOWN").upper()
                start_ll = parse_lat_lng((act.get("start") or {}).get("latLng"))
                end_ll = parse_lat_lng((act.get("end") or {}).get("latLng"))
                dist_km = round(float(act.get("distanceMeters") or 0.0) / 1000.0, 2)
                activities.append(
                    {
                        "date": st_dt.strftime("%Y-%m-%d"),
                        "end_date": et_dt.strftime("%Y-%m-%d"),
                        "start_time": st_dt.isoformat(timespec="minutes"),
                        "end_time": et_dt.isoformat(timespec="minutes"),
                        "start_hhmm": st_dt.strftime("%H:%M"),
                        "end_hhmm": et_dt.strftime("%H:%M"),
                        "mode": mode,
                        "distance_km": dist_km,
                        "start_lat": start_ll[0] if start_ll else None,
                        "start_lon": start_ll[1] if start_ll else None,
                        "end_lat": end_ll[0] if end_ll else None,
                        "end_lon": end_ll[1] if end_ll else None,
                        "source_file": source_name,
                    }
                )
            elif "visit" in seg:
                vis = seg["visit"] or {}
                top = vis.get("topCandidate") or {}
                loc_ll = parse_lat_lng((top.get("placeLocation") or {}).get("latLng"))
                if not loc_ll:
                    continue
                visits.append(
                    {
                        "date": st_dt.strftime("%Y-%m-%d"),
                        "end_date": et_dt.strftime("%Y-%m-%d"),
                        "start_time": st_dt.isoformat(timespec="minutes"),
                        "end_time": et_dt.isoformat(timespec="minutes"),
                        "semantic_type": (top.get("semanticType") or "UNKNOWN").upper(),
                        "place_id": top.get("placeId") or "",
                        "lat": loc_ll[0],
                        "lon": loc_ll[1],
                        "source_file": source_name,
                    }
                )
            elif "timelinePath" in seg:
                for pt in seg.get("timelinePath") or []:
                    ll = parse_lat_lng(pt.get("point"))
                    p_dt = _parse_iso_dt(pt.get("time"))
                    if not ll or not p_dt:
                        continue
                    raw_path_points.append(
                        {
                            "date": p_dt.strftime("%Y-%m-%d"),
                            "time": p_dt.isoformat(timespec="seconds"),
                            "lat": round(ll[0], 6),
                            "lon": round(ll[1], 6),
                        }
                    )
    elif isinstance(data, list):
        # Fallback for flat iOS / array-based Timeline exports
        for seg in data:
            st_raw = seg.get("startTime") or ""
            et_raw = seg.get("endTime") or ""
            st_dt = _parse_iso_dt(st_raw)
            et_dt = _parse_iso_dt(et_raw)
            if not st_dt or not et_dt:
                continue
            if "activity" in seg:
                act = seg["activity"] or {}
                top = act.get("topCandidate") or {}
                start_ll = parse_lat_lng(act.get("start") if isinstance(act.get("start"), str) else (act.get("start") or {}).get("latLng"))
                end_ll = parse_lat_lng(act.get("end") if isinstance(act.get("end"), str) else (act.get("end") or {}).get("latLng"))
                activities.append(
                    {
                        "date": st_dt.strftime("%Y-%m-%d"),
                        "end_date": et_dt.strftime("%Y-%m-%d"),
                        "start_time": st_dt.isoformat(timespec="minutes"),
                        "end_time": et_dt.isoformat(timespec="minutes"),
                        "start_hhmm": st_dt.strftime("%H:%M"),
                        "end_hhmm": et_dt.strftime("%H:%M"),
                        "mode": (top.get("type") or "UNKNOWN").upper(),
                        "distance_km": round(float(act.get("distanceMeters") or 0.0) / 1000.0, 2),
                        "start_lat": start_ll[0] if start_ll else None,
                        "start_lon": start_ll[1] if start_ll else None,
                        "end_lat": end_ll[0] if end_ll else None,
                        "end_lon": end_ll[1] if end_ll else None,
                        "source_file": source_name,
                    }
                )
            elif "visit" in seg:
                vis = seg["visit"] or {}
                top = vis.get("topCandidate") or {}
                loc_raw = top.get("placeLocation")
                loc_ll = parse_lat_lng(loc_raw if isinstance(loc_raw, str) else (loc_raw or {}).get("latLng"))
                if not loc_ll:
                    continue
                visits.append(
                    {
                        "date": st_dt.strftime("%Y-%m-%d"),
                        "end_date": et_dt.strftime("%Y-%m-%d"),
                        "start_time": st_dt.isoformat(timespec="minutes"),
                        "end_time": et_dt.isoformat(timespec="minutes"),
                        "semantic_type": (top.get("semanticType") or "UNKNOWN").upper(),
                        "place_id": top.get("placeId") or "",
                        "lat": loc_ll[0],
                        "lon": loc_ll[1],
                        "source_file": source_name,
                    }
                )
            elif "timelinePath" in seg:
                for pt in seg.get("timelinePath") or []:
                    ll = parse_lat_lng(pt.get("point"))
                    p_dt = _parse_iso_dt(pt.get("time"))
                    if not ll or not p_dt:
                        continue
                    raw_path_points.append(
                        {
                            "date": p_dt.strftime("%Y-%m-%d"),
                            "time": p_dt.isoformat(timespec="seconds"),
                            "lat": round(ll[0], 6),
                            "lon": round(ll[1], 6),
                        }
                    )
    else:
        raise ValueError("Nepodporovaný formát souboru Google Timeline JSON.")

    # Sort and deduplicate consecutive path points closer than 25 meters
    raw_path_points.sort(key=lambda x: x["time"])
    path_points: list[dict[str, Any]] = []
    for pt in raw_path_points:
        if path_points and path_points[-1]["date"] == pt["date"]:
            if haversine_m(path_points[-1]["lat"], path_points[-1]["lon"], pt["lat"], pt["lon"]) < 25.0:
                continue
        path_points.append(pt)

    return {
        "home": home,
        "work": work,
        "activities": activities,
        "visits": visits,
        "path_points": path_points,
    }


def _collect_timeline_source_files() -> list[Path]:
    files: list[Path] = []
    seen_names: set[str] = set()
    for folder in (TIMELINE_DIR, INPUTS_DIR):
        if not folder.exists():
            continue
        for p in sorted(folder.glob("*.json")):
            if p.name not in seen_names:
                seen_names.add(p.name)
                files.append(p)
    return files


def _warm_geocode_cache_for_activities(
    activities: list[dict[str, Any]],
    home: dict[str, Any] | None,
    work: dict[str, Any] | None,
    config: dict[str, Any],
) -> None:
    geo_cache = load_geocode_cache()
    budget = [25, 0]  # [remaining_requests, requests_sent_so_far]
    before_len = len(geo_cache)

    for act in activities:
        if act.get("mode") != "IN_PASSENGER_VEHICLE":
            continue
        for lat_k, lon_k in (("start_lat", "start_lon"), ("end_lat", "end_lon")):
            lat, lon = act.get(lat_k), act.get(lon_k)
            if lat is None or lon is None:
                continue
            if home and haversine_m(lat, lon, home["lat"], home["lon"]) <= 500:
                _lookup_geocode_cached(lat, lon, geo_cache, budget)
                continue
            if work and haversine_m(lat, lon, work["lat"], work["lon"]) <= 500:
                _lookup_geocode_cached(lat, lon, geo_cache, budget)
                continue
            _lookup_geocode_cached(lat, lon, geo_cache, budget)

    if len(geo_cache) > before_len:
        save_geocode_cache(geo_cache)


def load_or_refresh_timeline(force: bool = False) -> dict[str, Any]:
    files = _collect_timeline_source_files()
    cache = load_timeline_cache()
    sig_now = {
        p.name: {"size": p.stat().st_size, "mtime": p.stat().st_mtime_ns}
        for p in files
    }

    if not force and cache.get("schema_version") == 2 and cache.get("sources") == sig_now and "activities" in cache:
        return cache

    home: dict[str, Any] | None = None
    work: dict[str, Any] | None = None
    all_activities: list[dict[str, Any]] = []
    all_visits: list[dict[str, Any]] = []
    all_path_points: list[dict[str, Any]] = []
    loaded_files: list[str] = []

    seen_act: set[tuple[str, str, str]] = set()
    seen_vis: set[tuple[str, str, str]] = set()
    seen_pts: set[tuple[str, float, float]] = set()

    for p in files:
        try:
            parsed = parse_timeline_json_bytes(p.read_bytes(), p.name)
        except Exception:
            continue
        loaded_files.append(p.name)
        if parsed.get("home") and not home:
            home = parsed["home"]
        if parsed.get("work") and not work:
            work = parsed["work"]
        for a in parsed.get("activities", []):
            key = (a["start_time"], a["end_time"], a["mode"])
            if key not in seen_act:
                seen_act.add(key)
                all_activities.append(a)
        for v in parsed.get("visits", []):
            key = (v["start_time"], v["end_time"], v["place_id"])
            if key not in seen_vis:
                seen_vis.add(key)
                all_visits.append(v)
        for pt in parsed.get("path_points", []):
            key = (pt["time"], pt["lat"], pt["lon"])
            if key not in seen_pts:
                seen_pts.add(key)
                all_path_points.append(pt)

    all_activities.sort(key=lambda x: x["start_time"])
    all_visits.sort(key=lambda x: x["start_time"])
    all_path_points.sort(key=lambda x: x["time"])

    config = load_config()
    if not home:
        h_lat = (config.get("profile") or {}).get("home_lat")
        h_lon = (config.get("profile") or {}).get("home_lon")
        if h_lat is not None and h_lon is not None:
            home = {"lat": float(h_lat), "lon": float(h_lon)}
    if not work:
        w_lat = (config.get("profile") or {}).get("work_lat")
        w_lon = (config.get("profile") or {}).get("work_lon")
        if w_lat is not None and w_lon is not None:
            work = {"lat": float(w_lat), "lon": float(w_lon)}

    _warm_geocode_cache_for_activities(all_activities, home, work, config)

    # Index by date for O(1) day lookups
    days_index: dict[str, dict[str, Any]] = {}
    for a in all_activities:
        d = a["date"]
        days_index.setdefault(d, {"activities": [], "visits": [], "path_points": []})["activities"].append(a)
    for v in all_visits:
        d = v["date"]
        days_index.setdefault(d, {"activities": [], "visits": [], "path_points": []})["visits"].append(v)
    for pt in all_path_points:
        d = pt["date"]
        days_index.setdefault(d, {"activities": [], "visits": [], "path_points": []})["path_points"].append(pt)

    new_cache = {
        "schema_version": 2,
        "sources": sig_now,
        "loaded_files": loaded_files,
        "home": home,
        "work": work,
        "activities": all_activities,
        "visits": all_visits,
        "days": days_index,
    }
    save_timeline_cache(new_cache)
    return new_cache


def get_timeline_overview(timeline_data: dict[str, Any] | None) -> dict[str, Any]:
    if not timeline_data or not timeline_data.get("days"):
        return {
            "loaded": False,
            "files": [],
            "date_from": None,
            "date_to": None,
            "days_count": 0,
            "home": None,
            "work": None,
        }
    dates = sorted(timeline_data["days"].keys())
    return {
        "loaded": True,
        "files": timeline_data.get("loaded_files", []),
        "date_from": dates[0],
        "date_to": dates[-1],
        "days_count": len(dates),
        "home": timeline_data.get("home"),
        "work": timeline_data.get("work"),
    }


def _classify_point(
    lat: float | None,
    lon: float | None,
    home: dict[str, Any] | None,
    work: dict[str, Any] | None,
    config: dict[str, Any],
    geo_cache: dict[str, Any],
) -> dict[str, Any]:
    if lat is None or lon is None:
        return {"kind": "unknown", "label": "Neznámé místo", "is_prague": False}

    home_geo = _lookup_geocode_cached(home["lat"], home["lon"], geo_cache, [0, 0]) if home else None
    home_locality = (home_geo or {}).get("locality") or "Středokluky"

    if home and haversine_m(lat, lon, home["lat"], home["lon"]) <= 500:
        return {"kind": "home", "label": home_locality, "locality": home_locality, "is_prague": False}

    if work and haversine_m(lat, lon, work["lat"], work["lon"]) <= 500:
        return {"kind": "work", "label": "Praha (Práce)", "locality": "Praha", "is_prague": True}

    # Check configured business routes with GPS
    for br in config.get("business_routes", []):
        blat, blon = br.get("lat"), br.get("lon")
        rad = float(br.get("radius_m") or 600)
        if blat is not None and blon is not None:
            if haversine_m(lat, lon, float(blat), float(blon)) <= rad:
                return {
                    "kind": "business",
                    "label": br["name"],
                    "business_route": br,
                    "is_prague": int(br.get("km_city", 0) or 0) > 0,
                }

    # Check configured private routes with GPS (skip generic commute/praha without specific coords)
    for pr in config.get("private_routes", []):
        plat, plon = pr.get("lat"), pr.get("lon")
        rad = float(pr.get("radius_m") or 2000)
        if plat is not None and plon is not None:
            if haversine_m(lat, lon, float(plat), float(plon)) <= rad:
                return {
                    "kind": "private_catalog",
                    "label": pr["name"],
                    "private_route": pr,
                    "is_prague": False,
                }

    geo = _lookup_geocode_cached(lat, lon, geo_cache, [0, 0])
    loc = geo.get("locality") or ""
    if home_locality and loc and loc.lower() == home_locality.lower():
        return {"kind": "home_village", "label": geo["label"], "locality": loc, "is_prague": False}
    if geo.get("is_prague"):
        return {"kind": "prague", "label": geo["label"], "locality": "Praha", "is_prague": True}
    return {"kind": "other", "label": geo["label"], "locality": loc, "is_prague": False}


def _car_activity_matches_csv(
    act: dict[str, Any],
    csv_trips: list[dict[str, Any]],
) -> bool:
    act_start = _parse_iso_dt(act["start_time"])
    act_end = _parse_iso_dt(act["end_time"])
    if not act_start or not act_end:
        return False

    for ct in csv_trips:
        ct_end = _parse_iso_dt(ct["end_dt"])
        if not ct_end:
            continue
        dur = max(1, int(ct.get("duration_min") or 1))
        ct_start = datetime.fromtimestamp(ct_end.timestamp() - dur * 60)
        # Match end time within [-25 min, +30 min] or time overlap
        diff_end_min = (act_end - ct_end).total_seconds() / 60.0
        if -25 <= diff_end_min <= 30:
            return True
        if act_start <= ct_end and act_end >= ct_start:
            return True
    return False


def _split_day_activities(
    activities: list[dict[str, Any]],
    csv_trips: list[dict[str, Any]],
    csv_km: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a day's activities into (matched_car, other_car, non_car) segments."""
    car_acts = [a for a in activities if a.get("mode") == "IN_PASSENGER_VEHICLE" and (a.get("distance_km") or 0) >= 0.3]
    non_car_acts = [a for a in activities if a.get("mode") not in ("IN_PASSENGER_VEHICLE", "WALKING") and (a.get("distance_km") or 0) >= 0.5]

    if csv_km <= 0:
        return [], car_acts, non_car_acts

    total_car_km = sum(float(a.get("distance_km") or 0.0) for a in car_acts)
    # Keep all car trips if total Timeline car distance aligns with CSV odometer,
    # otherwise filter to trips matching Skoda CSV timestamps.
    all_align = total_car_km <= (csv_km * 1.35 + 8.0)
    matched_car: list[dict[str, Any]] = []
    other_car: list[dict[str, Any]] = []
    for a in car_acts:
        if all_align or _car_activity_matches_csv(a, csv_trips):
            matched_car.append(a)
        else:
            other_car.append(a)
    return matched_car, other_car, non_car_acts


def summarize_timeline_for_day(
    date_str: str,
    csv_trips: list[dict[str, Any]],
    csv_km: int,
    timeline_data: dict[str, Any] | None,
    config: dict[str, Any],
) -> dict[str, Any] | None:
    if not timeline_data:
        return None
    day_bucket = (timeline_data.get("days") or {}).get(date_str)
    if not day_bucket:
        return None

    activities = day_bucket.get("activities") or []
    home = timeline_data.get("home")
    if not activities:
        pts = day_bucket.get("path_points") or []
        visits = day_bucket.get("visits") or []
        if csv_km > 0 and (pts or visits):
            coords = [
                (p.get("lat"), p.get("lon"))
                for p in (pts or visits)
                if p.get("lat") is not None and p.get("lon") is not None
            ]
            is_at_home = bool(
                home
                and coords
                and all(
                    haversine_m(home["lat"], home["lon"], float(lat), float(lon)) <= 250.0
                    for lat, lon in coords
                )
            )
            return {
                "has_data": False,
                "phone_stationary": True,
                "stationary_at_home": is_at_home,
                "stationary_label": "Telefon doma (bez pohybu)" if is_at_home else "Bez pohybu v Timeline",
                "matched_car_trips": [],
                "ignored_segments": [],
                "route_summary": "",
                "detected_business_route": None,
                "detected_private_dest": None,
                "suggested_status": None,
            }
        return None

    work = timeline_data.get("work")
    geo_cache = load_geocode_cache()

    matched_car_raw, other_car_raw, non_car_raw = _split_day_activities(activities, csv_trips, csv_km)
    matched_car: list[dict[str, Any]] = []
    ignored_segments: list[dict[str, Any]] = []

    for a in matched_car_raw:
        s_cls = _classify_point(a.get("start_lat"), a.get("start_lon"), home, work, config, geo_cache)
        e_cls = _classify_point(a.get("end_lat"), a.get("end_lon"), home, work, config, geo_cache)
        matched_car.append({
            "start_hhmm": a["start_hhmm"],
            "end_hhmm": a["end_hhmm"],
            "distance_km": a["distance_km"],
            "start": s_cls,
            "end": e_cls,
        })

    other_label = "Jiné auto (není ve Škoda CSV)" if csv_km <= 0 else "Pravděpodobně jiné auto"
    for a in other_car_raw:
        ignored_segments.append({
            "time": f"{a['start_hhmm']}–{a['end_hhmm']}",
            "mode": other_label,
            "distance_km": a["distance_km"],
        })

    for a in non_car_raw:
        ignored_segments.append({
            "time": f"{a['start_hhmm']}–{a['end_hhmm']}",
            "mode": MODE_LABELS_CS.get(a["mode"], a["mode"]),
            "distance_km": a["distance_km"],
        })

    if not matched_car:
        return {
            "has_data": True,
            "matched_car_trips": [],
            "ignored_segments": ignored_segments,
            "route_summary": "",
            "detected_business_route": None,
            "detected_private_dest": None,
            "suggested_status": None,
        }

    # Build human-readable route chain without consecutive duplicates
    chain: list[str] = []
    places: list[dict[str, Any]] = []
    for mc in matched_car:
        for pt in (mc["start"], mc["end"]):
            places.append(pt)
            if not chain or chain[-1] != pt["label"]:
                chain.append(pt["label"])

    route_summary = " → ".join(chain)

    # Determine business / private suggestion from matched GPS points
    detected_biz = next((p["business_route"] for p in places if p["kind"] == "business"), None)
    detected_priv_cat = next((p["private_route"] for p in places if p["kind"] == "private_catalog"), None)
    has_home_or_village = any(p["kind"] in ("home", "home_village") for p in places)
    has_prague_or_work = any(p["kind"] in ("work", "prague") for p in places)
    other_towns: list[str] = []
    for p in places:
        if p["kind"] == "other":
            lbl = p.get("locality") or p["label"]
            if lbl and lbl not in other_towns:
                other_towns.append(lbl)

    commute_route = next((r for r in config.get("private_routes", []) if r.get("is_default_commute")), None)
    commute_dest = (commute_route or {}).get("destination", "soukr. Středokluky - Praha")
    home_geo = _lookup_geocode_cached(home["lat"], home["lon"], geo_cache, [0, 0]) if home else None
    home_name = (home_geo or {}).get("locality") or "Středokluky"

    detected_private_dest: str | None = None
    suggested_status = "review"

    if detected_biz:
        suggested_status = "review"
    elif detected_priv_cat:
        detected_private_dest = detected_priv_cat["destination"]
        suggested_status = "review"
    elif other_towns:
        detected_private_dest = f"soukr. {' - '.join(other_towns)}"
        suggested_status = "review"
    elif has_prague_or_work:
        if has_home_or_village or csv_km <= 65:
            detected_private_dest = commute_dest
            suggested_status = "auto" if csv_km <= 75 else "review"
        else:
            detected_private_dest = "soukr. Praha"
            suggested_status = "auto" if csv_km <= 90 else "review"
    elif has_home_or_village:
        detected_private_dest = f"soukr. {home_name}"
        suggested_status = "auto"

    return {
        "has_data": True,
        "matched_car_trips": matched_car,
        "ignored_segments": ignored_segments,
        "route_summary": route_summary,
        "detected_business_route": detected_biz,
        "detected_private_dest": detected_private_dest,
        "suggested_status": suggested_status,
    }


def _build_segment_points(
    act: dict[str, Any],
    timed_points: list[tuple[datetime, list[float]]],
) -> list[list[float]]:
    """Collect GPS path points within +/- 2 min of an activity, bounded by its endpoints."""
    st_dt = _parse_iso_dt(act.get("start_time"))
    et_dt = _parse_iso_dt(act.get("end_time"))
    pts: list[list[float]] = []

    if st_dt and et_dt:
        lo = st_dt - timedelta(minutes=2)
        hi = et_dt + timedelta(minutes=2)
        for p_dt, ll in timed_points:
            if lo <= p_dt <= hi:
                if not pts or haversine_m(pts[-1][0], pts[-1][1], ll[0], ll[1]) >= 15.0:
                    pts.append(ll)

    s_lat, s_lon = act.get("start_lat"), act.get("start_lon")
    if s_lat is not None and s_lon is not None:
        start_ll = [round(float(s_lat), 6), round(float(s_lon), 6)]
        if not pts or haversine_m(start_ll[0], start_ll[1], pts[0][0], pts[0][1]) >= 25.0:
            pts.insert(0, start_ll)

    e_lat, e_lon = act.get("end_lat"), act.get("end_lon")
    if e_lat is not None and e_lon is not None:
        end_ll = [round(float(e_lat), 6), round(float(e_lon), 6)]
        if not pts or haversine_m(pts[-1][0], pts[-1][1], end_ll[0], end_ll[1]) >= 25.0:
            pts.append(end_ll)

    return pts


def _append_unique_stop(
    stops: list[dict[str, Any]],
    lat: float | None,
    lon: float | None,
    label: str,
    kind: str,
    hhmm: str,
) -> None:
    if lat is None or lon is None or not label:
        return
    for existing in stops:
        if haversine_m(existing["lat"], existing["lon"], float(lat), float(lon)) < 120.0:
            if hhmm and hhmm not in existing["_times"]:
                existing["_times"].append(hhmm)
            return
    stops.append(
        {
            "lat": round(float(lat), 6),
            "lon": round(float(lon), 6),
            "label": label,
            "kind": kind,
            "_times": [hhmm] if hhmm else [],
        }
    )


def get_timeline_day_map_data(
    date_str: str,
    csv_trips: list[dict[str, Any]],
    csv_km: int,
    timeline_data: dict[str, Any] | None,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Return map-ready polyline segments and labeled stops for one calendar day."""
    days = (timeline_data or {}).get("days") or {}
    day_bucket = days.get(date_str)
    if not timeline_data or not day_bucket:
        return {
            "date": date_str,
            "has_data": False,
            "csv_km": csv_km,
            "csv_trips": csv_trips,
            "segments": [],
            "stops": [],
            "route_summary": "",
        }

    activities = day_bucket.get("activities") or []
    visits = day_bucket.get("visits") or []
    home = timeline_data.get("home")
    work = timeline_data.get("work")
    geo_cache = load_geocode_cache()

    # Gather timed path_points for date_str plus adjacent days (in case trips cross midnight)
    target_dates = [date_str]
    try:
        dt_day = datetime.strptime(date_str, "%Y-%m-%d")
        target_dates.extend(
            [
                (dt_day - timedelta(days=1)).strftime("%Y-%m-%d"),
                (dt_day + timedelta(days=1)).strftime("%Y-%m-%d"),
            ]
        )
    except ValueError:
        pass

    timed_points: list[tuple[datetime, list[float]]] = []
    for d_key in target_dates:
        for pt in (days.get(d_key) or {}).get("path_points") or []:
            p_dt = _parse_iso_dt(pt.get("time"))
            if p_dt and pt.get("lat") is not None and pt.get("lon") is not None:
                timed_points.append((p_dt, [float(pt["lat"]), float(pt["lon"])]))
    timed_points.sort(key=lambda item: item[0])

    matched_car_raw, other_car_raw, non_car_raw = _split_day_activities(activities, csv_trips, csv_km)

    tagged_acts: list[tuple[dict[str, Any], bool, str]] = []
    for a in matched_car_raw:
        tagged_acts.append((a, True, "Auto (Škoda CSV)"))
    other_car_label = "Jiné auto (není v CSV)" if csv_km <= 0 else "Pravděpodobně jiné auto"
    for a in other_car_raw:
        tagged_acts.append((a, False, other_car_label))
    for a in non_car_raw:
        tagged_acts.append((a, False, MODE_LABELS_CS.get(a.get("mode", ""), a.get("mode", ""))))

    tagged_acts.sort(key=lambda item: item[0].get("start_time") or item[0].get("start_hhmm") or "")

    segments: list[dict[str, Any]] = []
    stops: list[dict[str, Any]] = []
    matched_chain: list[str] = []

    for act, is_matched, mode_label in tagged_acts:
        s_cls = _classify_point(act.get("start_lat"), act.get("start_lon"), home, work, config, geo_cache)
        e_cls = _classify_point(act.get("end_lat"), act.get("end_lon"), home, work, config, geo_cache)
        pts = _build_segment_points(act, timed_points)

        segments.append(
            {
                "is_car_matched": is_matched,
                "start_hhmm": act.get("start_hhmm", ""),
                "end_hhmm": act.get("end_hhmm", ""),
                "mode": act.get("mode", ""),
                "mode_label": mode_label,
                "distance_km": act.get("distance_km", 0),
                "start_label": s_cls["label"],
                "end_label": e_cls["label"],
                "points": pts,
            }
        )

        if is_matched:
            for lbl in (s_cls["label"], e_cls["label"]):
                if lbl and (not matched_chain or matched_chain[-1] != lbl):
                    matched_chain.append(lbl)
            _append_unique_stop(stops, act.get("start_lat"), act.get("start_lon"), s_cls["label"], s_cls["kind"], act.get("start_hhmm", ""))
            _append_unique_stop(stops, act.get("end_lat"), act.get("end_lon"), e_cls["label"], e_cls["kind"], act.get("end_hhmm", ""))

    # Add stops from unfiltered/other segments or Timeline visits only if > 120 m from matched stops
    for act, is_matched, _ in tagged_acts:
        if is_matched:
            continue
        s_cls = _classify_point(act.get("start_lat"), act.get("start_lon"), home, work, config, geo_cache)
        e_cls = _classify_point(act.get("end_lat"), act.get("end_lon"), home, work, config, geo_cache)
        _append_unique_stop(stops, act.get("start_lat"), act.get("start_lon"), s_cls["label"], s_cls["kind"], act.get("start_hhmm", ""))
        _append_unique_stop(stops, act.get("end_lat"), act.get("end_lon"), e_cls["label"], e_cls["kind"], act.get("end_hhmm", ""))

    for vis in visits:
        v_cls = _classify_point(vis.get("lat"), vis.get("lon"), home, work, config, geo_cache)
        v_st = (vis.get("start_time") or "")[11:16]
        v_et = (vis.get("end_time") or "")[11:16]
        v_end_date = vis.get("end_date") or (vis.get("end_time") or "")[:10]
        if v_st and v_et and v_end_date == date_str and v_st != v_et:
            v_range = f"{v_st}–{v_et}"
        else:
            v_range = v_st
        _append_unique_stop(stops, vis.get("lat"), vis.get("lon"), v_cls["label"], v_cls["kind"], v_range)

    # Fallback if a day only recorded raw timelinePath points without activity segments
    day_path_pts = day_bucket.get("path_points") or []
    if not segments and len(day_path_pts) >= 2:
        pts = [[float(p["lat"]), float(p["lon"])] for p in day_path_pts if p.get("lat") is not None and p.get("lon") is not None]
        if len(pts) >= 2:
            segments.append(
                {
                    "is_car_matched": csv_km > 0,
                    "start_hhmm": (day_path_pts[0].get("time") or "")[11:16],
                    "end_hhmm": (day_path_pts[-1].get("time") or "")[11:16],
                    "mode": "TIMELINE_PATH",
                    "mode_label": "GPS stopa (bez segmentu aktivity)",
                    "distance_km": csv_km,
                    "start_label": stops[0]["label"] if stops else "",
                    "end_label": stops[-1]["label"] if stops else "",
                    "points": pts,
                }
            )

    clean_stops: list[dict[str, Any]] = []
    for st in stops:
        times = st.pop("_times", [])
        clean_times: list[str] = []
        for t in times:
            if t and t not in clean_times:
                clean_times.append(t)
        if len(clean_times) <= 2 and all("–" not in t for t in clean_times):
            time_range = "–".join(clean_times)
        else:
            time_range = ", ".join(clean_times[:4])
        st["time_range"] = time_range
        clean_stops.append(st)

    return {
        "date": date_str,
        "has_data": bool(activities or day_path_pts or visits),
        "csv_km": csv_km,
        "csv_trips": csv_trips,
        "segments": segments,
        "stops": clean_stops,
        "route_summary": " → ".join(matched_chain),
    }

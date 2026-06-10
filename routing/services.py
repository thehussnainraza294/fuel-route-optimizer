"""
Core domain logic for the fuel-route optimizer.

Design goals from the brief:
  * Exactly ONE call to the external routing API per request.
  * Fast responses (heavy lifting is offline / in-memory).

How the single API call is achieved:
  * Start and finish are geocoded OFFLINE using the same city/state table
    used to place the stations, OR accepted directly as "lat,lng".
  * Only the route geometry needs the network, so OpenRouteService is
    called once (driving-car, GeoJSON).
"""

from __future__ import annotations

import csv
import functools
import math
from dataclasses import dataclass

import requests
from django.conf import settings

EARTH_RADIUS_MILES = 3958.7613


# --------------------------------------------------------------------------- #
# Geometry helpers
# --------------------------------------------------------------------------- #
def haversine_miles(lat1, lon1, lat2, lon2):
    """Great-circle distance between two points, in miles."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return EARTH_RADIUS_MILES * 2 * math.asin(math.sqrt(a))


# --------------------------------------------------------------------------- #
# Offline geocoding for the start/finish inputs
# --------------------------------------------------------------------------- #
@functools.lru_cache(maxsize=1)
def _city_index():
    """{(CITY_UPPER, STATE_UPPER): (lat, lng)} loaded once and cached."""
    index = {}
    with open(settings.US_CITIES_CSV, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            key = (row["CITY"].strip().upper(), row["STATE_CODE"].strip().upper())
            index.setdefault(key, (float(row["LATITUDE"]), float(row["LONGITUDE"])))
    return index


class GeocodeError(ValueError):
    pass


def geocode(location: str):
    """
    Resolve a user-supplied location to (lat, lng) WITHOUT any API call.

    Accepts either:
      * a raw coordinate string  "lat,lng"  (e.g. "40.7128,-74.0060"), or
      * a "City, ST" string      (e.g. "New York, NY").
    """
    if not location or not location.strip():
        raise GeocodeError("Location is empty.")
    text = location.strip()

    # Case 1: raw coordinates "lat,lng"
    parts = [p.strip() for p in text.split(",")]
    if len(parts) == 2:
        try:
            lat, lng = float(parts[0]), float(parts[1])
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                return (lat, lng)
        except ValueError:
            pass  # not coordinates, fall through to city lookup

    # Case 2: "City, ST"
    if len(parts) == 2:
        city, state = parts[0].upper(), parts[1].upper()
        coords = _city_index().get((city, state))
        if coords:
            return coords
        raise GeocodeError(
            f"Could not find '{location}'. Use 'City, ST' (e.g. 'Dallas, TX') "
            f"or raw 'lat,lng' coordinates."
        )

    raise GeocodeError(
        f"Could not parse '{location}'. Use 'City, ST' or 'lat,lng' format."
    )


# --------------------------------------------------------------------------- #
# OpenRouteService client  --  the ONE external call
# --------------------------------------------------------------------------- #
class RoutingError(RuntimeError):
    pass


@dataclass
class Route:
    coordinates: list          # list of (lat, lng) along the route
    cumulative_miles: list     # miles-from-start for each coordinate
    total_miles: float
    duration_hours: float


def fetch_route(start_latlng, end_latlng) -> Route:
    """
    Single POST to OpenRouteService directions (driving-car, GeoJSON).

    Returns the route polyline plus a parallel array of cumulative
    distance (miles from start) for each vertex, which the optimizer uses
    to place stations along the route.
    """
    url = "https://api.openrouteservice.org/v2/directions/driving-car/geojson"
    headers = {
        "Authorization": settings.ORS_API_KEY,
        "Content-Type": "application/json",
    }
    # ORS expects [lng, lat] ordering.
    body = {
        "coordinates": [
            [start_latlng[1], start_latlng[0]],
            [end_latlng[1], end_latlng[0]],
        ],
    }

    try:
        resp = requests.post(url, json=body, headers=headers, timeout=30)
    except requests.RequestException as exc:
        raise RoutingError(f"Could not reach the routing service: {exc}") from exc

    if resp.status_code != 200:
        raise RoutingError(
            f"Routing service returned HTTP {resp.status_code}: {resp.text[:300]}"
        )

    data = resp.json()
    try:
        feature = data["features"][0]
        coords_lnglat = feature["geometry"]["coordinates"]
        summary = feature["properties"]["summary"]
        total_meters = summary["distance"]
        duration_s = summary.get("duration", 0.0)
    except (KeyError, IndexError) as exc:
        raise RoutingError("Unexpected response shape from routing service.") from exc

    total_miles = total_meters / 1609.344

    # Build (lat, lng) list and cumulative-distance array.
    coords = [(lat, lng) for lng, lat in coords_lnglat]
    cumulative = [0.0]
    raw_total = 0.0
    for i in range(1, len(coords)):
        d = haversine_miles(*coords[i - 1], *coords[i])
        raw_total += d
        cumulative.append(raw_total)

    # Scale haversine sum so the last vertex equals the ORS road distance.
    # (Haversine underestimates because it ignores road curvature.)
    if raw_total > 0:
        scale = total_miles / raw_total
        cumulative = [c * scale for c in cumulative]

    return Route(
        coordinates=coords,
        cumulative_miles=cumulative,
        total_miles=total_miles,
        duration_hours=duration_s / 3600.0,
    )


# --------------------------------------------------------------------------- #
# Match stations to the route corridor
# --------------------------------------------------------------------------- #
@dataclass
class StationOnRoute:
    station: object        # FuelStation
    position_miles: float  # distance from start along the route
    offset_miles: float    # how far the station sits off the route


def stations_along_route(route: Route, corridor_miles=None):
    """
    Find every station within ``corridor_miles`` of the route and record
    how far along the route (miles from start) each one sits.

    Efficiency: the route is down-sampled to ~one anchor every few miles,
    a bounding box pre-filters the DB, and then each candidate is compared
    only to the anchors. Returns stations sorted by position along route.
    """
    from routing.models import FuelStation  # local import avoids app-loading issues

    if corridor_miles is None:
        corridor_miles = settings.STATION_CORRIDOR_MILES

    coords = route.coordinates
    cumulative = route.cumulative_miles

    # Down-sample anchors: keep a point roughly every 3 miles to bound the work.
    anchors = []  # (lat, lng, position_miles)
    last_kept = -999.0
    for (lat, lng), pos in zip(coords, cumulative):
        if pos - last_kept >= 3.0 or pos == cumulative[-1]:
            anchors.append((lat, lng, pos))
            last_kept = pos
    if len(anchors) < 2:
        anchors = [(lat, lng, pos) for (lat, lng), pos in zip(coords, cumulative)]

    # Bounding box of the route, padded by the corridor (+ a little slack).
    pad = (corridor_miles + 2.0) / 69.0  # ~69 miles per degree latitude
    lats = [a[0] for a in anchors]
    lngs = [a[1] for a in anchors]
    qs = FuelStation.objects.filter(
        latitude__gte=min(lats) - pad,
        latitude__lte=max(lats) + pad,
        longitude__gte=min(lngs) - pad,
        longitude__lte=max(lngs) + pad,
    )

    results = []
    for st in qs.iterator():
        best_off = None
        best_pos = None
        for (alat, alng, apos) in anchors:
            # Cheap degree-space pre-check before the costlier haversine.
            if abs(alat - st.latitude) > pad or abs(alng - st.longitude) > pad:
                continue
            d = haversine_miles(st.latitude, st.longitude, alat, alng)
            if best_off is None or d < best_off:
                best_off = d
                best_pos = apos
        if best_off is not None and best_off <= corridor_miles:
            results.append(
                StationOnRoute(station=st, position_miles=best_pos, offset_miles=best_off)
            )

    results.sort(key=lambda r: r.position_miles)
    return results


# --------------------------------------------------------------------------- #
# Fuel-cost optimization
# --------------------------------------------------------------------------- #
@dataclass
class FuelStop:
    station_on_route: StationOnRoute
    gallons: float
    cost: float


@dataclass
class Plan:
    stops: list           # list[FuelStop]
    total_cost: float
    total_gallons: float


class OptimizationError(RuntimeError):
    pass


def _collapse_one_per_position(stations):
    """
    When several stations share (almost) the same position along the route,
    only the cheapest matters for the optimizer. Collapsing keeps the search
    small and the resulting stop list clean.
    """
    out = []
    for s in stations:
        if out and abs(s.position_miles - out[-1].position_miles) < 0.5:
            if s.station.retail_price < out[-1].station.retail_price:
                out[-1] = s
        else:
            out.append(s)
    return out


def optimize_fuel_stops(route: Route, stations, range_miles=None, mpg=None) -> Plan:
    """
    Choose the most cost-effective fuel stops for the whole trip.

    Model / assumptions:
      * Total fuel for the trip = total_miles / mpg gallons (vehicle arrives
        empty), so the reported cost reflects fuel for the entire journey.
      * The tank holds ``range_miles`` worth of fuel (500 mi), so consecutive
        stops, and the first stop from the start, must be within that range.

    Algorithm (classic gas-station greedy, which is optimal for this problem):
      Standing at a station, look ahead within tank range.
        - If the destination is reachable, buy only enough to finish.
        - Else if a cheaper station is reachable, buy only enough to reach it.
        - Else (current station is cheapest in range) fill up, then roll to
          the cheapest reachable station and decide again.
      This always buys cheap fuel as early and as much as the tank allows,
      and never carries surplus past the finish.
    """
    if range_miles is None:
        range_miles = settings.VEHICLE_RANGE_MILES
    if mpg is None:
        mpg = settings.VEHICLE_MPG

    total = route.total_miles
    cap_gal = range_miles / mpg

    stations = _collapse_one_per_position(
        [s for s in stations if 0.0 <= s.position_miles <= total]
    )
    if not stations:
        raise OptimizationError("No fuel stations found near this route.")

    # Trip fits in one tank: a single fill at the cheapest on-route station
    # (reachable from start and able to reach the finish) covers everything.
    if total <= range_miles:
        reachable = [
            s for s in stations
            if s.position_miles <= range_miles and (total - s.position_miles) <= range_miles
        ]
        if not reachable:
            raise OptimizationError("No reachable fuel station near this route.")
        cheapest = min(reachable, key=lambda s: s.station.retail_price)
        gallons = total / mpg
        cost = gallons * cheapest.station.retail_price
        return Plan(
            stops=[FuelStop(cheapest, round(gallons, 3), round(cost, 4))],
            total_cost=round(cost, 2),
            total_gallons=round(gallons, 3),
        )

    n = len(stations)
    pos_arr = [s.position_miles for s in stations]
    price_arr = [s.station.retail_price for s in stations]

    # Feasibility: first stop reachable, no >range gap between stops, finish reachable.
    if pos_arr[0] > range_miles:
        raise OptimizationError(
            f"First station is {pos_arr[0]:.0f} mi from start, beyond the "
            f"{range_miles:.0f} mi range."
        )
    prev = pos_arr[0]
    for p in pos_arr[1:]:
        if p - prev > range_miles:
            raise OptimizationError(
                "There is a gap longer than the vehicle range between stations."
            )
        prev = p
    if total - pos_arr[-1] > range_miles:
        raise OptimizationError(
            "The finish is beyond vehicle range from the last station."
        )

    stops = []
    idx = 0
    tank_gal = 0.0  # fuel on board when we arrive at stations[idx]

    guard = 0
    while idx < n:
        guard += 1
        if guard > 4 * n + 10:
            raise OptimizationError("Optimizer failed to converge.")

        cur_pos = pos_arr[idx]
        cur_price = price_arr[idx]

        # Can we finish from here?
        if total - cur_pos <= range_miles:
            need = max((total - cur_pos) / mpg - tank_gal, 0.0)
            if need > 0:
                stops.append(FuelStop(stations[idx], round(need, 3),
                                      round(need * cur_price, 4)))
            break

        # Stations reachable ahead within tank range.
        reach = [k for k in range(idx + 1, n) if pos_arr[k] <= cur_pos + range_miles]
        if not reach:
            raise OptimizationError("Stranded: no reachable station ahead.")

        cheaper = next((k for k in reach if price_arr[k] <= cur_price), None)
        if cheaper is not None:
            dist = pos_arr[cheaper] - cur_pos
            need = max(dist / mpg - tank_gal, 0.0)
            if need > 0:
                stops.append(FuelStop(stations[idx], round(need, 3),
                                      round(need * cur_price, 4)))
            tank_gal = max(tank_gal + need - dist / mpg, 0.0)
            idx = cheaper
        else:
            # Current station is the cheapest in range: fill up (but never more
            # than the trip still needs), then roll to the cheapest reachable.
            target = min(reach, key=lambda k: price_arr[k])
            trip_left = (total - cur_pos) / mpg - tank_gal
            buy = max(min(cap_gal - tank_gal, trip_left), 0.0)
            if buy > 0:
                stops.append(FuelStop(stations[idx], round(buy, 3),
                                      round(buy * cur_price, 4)))
            tank_gal += buy
            dist = pos_arr[target] - cur_pos
            tank_gal = max(tank_gal - dist / mpg, 0.0)
            idx = target

    # Fuel for the start -> first-station leg is bought at the first station
    # (you fill when you reach it). Add it to the first stop so the reported
    # total reflects fuel for the ENTIRE trip (total_miles / mpg gallons).
    bootstrap_gal = pos_arr[0] / mpg
    if bootstrap_gal > 0 and stops:
        first = stops[0]
        price = first.station_on_route.station.retail_price
        first.gallons = round(first.gallons + bootstrap_gal, 3)
        first.cost = round(first.cost + bootstrap_gal * price, 4)

    total_cost = round(sum(s.cost for s in stops), 2)
    total_gallons = round(sum(s.gallons for s in stops), 3)
    return Plan(stops=stops, total_cost=total_cost, total_gallons=total_gallons)

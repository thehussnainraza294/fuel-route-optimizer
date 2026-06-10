# Fuel Route Optimizer (Django REST API)

A Django REST API that, given a **start** and **finish** within the USA,
returns the driving route plus the **most cost-effective fuel stops** along
it, and the **total fuel cost** for the trip.

Vehicle assumptions from the brief: **500-mile** maximum range, **10 miles
per gallon**. Fuel prices come from the provided OPIS truckstop file.

A key design goal was met: **exactly one call to the external routing API
per request.**

---

## How the single API call is achieved

A naive design would call a routing/geocoding service several times (geocode
the start, geocode the finish, fetch the route). Instead:

* **Start and finish are geocoded offline.** They accept either `City, ST`
  (resolved against a bundled 29,738-row US city table) or raw `lat,lng`.
* **Every fuel station is geocoded offline at load time** using the same
  city table (the price file has no coordinates). Coverage is **99.8%** of
  the stations in the file.
* So the only thing that needs the network is the road geometry itself,
  which is **one** POST to OpenRouteService.

Everything else (matching stations to the route, the cost optimization) is
pure in-memory work, so responses are fast.

---

## Setup

Requires Python 3.10+.

```bash
# 1. Install dependencies
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt

# 2. (Optional) use your own OpenRouteService key.
#    A working free-tier key is wired in as a fallback so it runs out of the
#    box, but you can override it. Get a free key at https://openrouteservice.org
export ORS_API_KEY="your_key_here"   # Windows: set ORS_API_KEY=your_key_here

# 3. Set up the database and load the fuel data
python manage.py migrate
python manage.py load_fuel_data

# 4. Run
python manage.py runserver
```

* Interactive map UI: <http://127.0.0.1:8000/>
* API endpoint: <http://127.0.0.1:8000/api/fuel-route/>

> The shipped `db.sqlite3` already has the data loaded, so you can skip
> step 3 if you just want to run it immediately.

---

## API usage

`POST /api/fuel-route/`

```bash
curl -X POST http://127.0.0.1:8000/api/fuel-route/ \
  -H "Content-Type: application/json" \
  -d '{"start": "New York, NY", "finish": "Los Angeles, CA"}'
```

`GET` with query params also works (handy for a browser):

```
http://127.0.0.1:8000/api/fuel-route/?start=Chicago, IL&finish=Denver, CO
```

Inputs may be `City, ST` or `lat,lng` (e.g. `41.88,-87.63`).

### Response shape

```jsonc
{
  "start":  { "query": "New York, NY", "latitude": 40.7, "longitude": -74.0 },
  "finish": { "query": "Los Angeles, CA", "latitude": 34.0, "longitude": -118.2 },
  "total_distance_miles": 2473.5,
  "estimated_duration_hours": 41.2,
  "vehicle": { "range_miles": 500.0, "mpg": 10.0 },
  "total_fuel_cost": 751.59,
  "total_gallons": 247.35,
  "fuel_stop_count": 17,
  "fuel_stops": [
    {
      "station_name": "7-ELEVEN #40084",
      "address": "US-46/US-1/US-9",
      "city": "Palisades Park", "state": "NJ",
      "opis_id": 62790,
      "latitude": 40.846, "longitude": -73.995,
      "price_per_gallon": 3.099,
      "miles_from_start": 0.0,
      "miles_off_route": 0.42,
      "gallons_purchased": 1.18,
      "cost_at_stop": 3.66
    }
    // ... ordered along the route
  ],
  "route": { "type": "Feature", "geometry": { "type": "LineString", "coordinates": [[lng,lat], ...] } }
}
```

`route` is a GeoJSON `LineString` that the bundled map page draws directly.

---

## How the optimization works

1. **Place stations on the route.** The route is down-sampled to one anchor
   every few miles; a bounding-box query pre-filters the database; each
   candidate station's distance to the route and its position (miles from
   start) are computed. Stations within a corridor of the route are kept,
   sorted by position. The corridor starts tight (5 mi) and widens only if a
   sparse stretch would otherwise strand the vehicle, still with no extra API
   calls.

2. **Choose the cheapest stops (classic gas-station greedy).** Standing at a
   station, look ahead within tank range:
   * if the finish is reachable, buy just enough to finish;
   * else if a cheaper station is in range, buy just enough to reach it;
   * else (this station is the cheapest in range) fill up and roll to the
     cheapest reachable station, then decide again.

   This buys cheap fuel as early and as heavily as the tank allows and never
   carries surplus past the finish.

### Assumptions

* The reported cost covers **all** fuel for the trip: total gallons =
  `total_distance / 10`. The short hop from the start to the first station is
  paid for at that first station.
* A station counts as "on route" if it is within ~5 miles of it (auto-widened
  on sparse stretches). `miles_off_route` is reported per stop.
* The price file has several rows per station (different grades); the loader
  keeps the **minimum** price per station. Canadian rows are dropped.

---

## Data handling

* Source: `data/fuel_prices.csv` (the provided OPIS file).
* `data/us_cities.csv` is an offline city/state to lat/lng reference
  (public-domain US cities dataset) used for geocoding.
* `load_fuel_data` drops Canada, keeps the cheapest price per station,
  geocodes offline, and bulk-inserts. Result: ~6,614 map-ready US stations
  (12 skipped because their city was not in the reference table).

---

## Tests

```bash
python manage.py test routing
```

Covers geocoding (city/state, raw coordinates, errors), the optimizer
(all-fuel accounting, preferring cheaper stations, unreachable-gap handling),
and the API endpoint (success shape and bad-input handling). The routing call
is mocked, so the suite runs offline.

---

## Project layout

```
config/            Django project (settings, urls)
routing/
  models.py        FuelStation
  services.py      geocoding, the single ORS call, route matching, optimizer
  views.py         /api/fuel-route/ endpoint + map page
  serializers.py   request/response validation
  management/commands/load_fuel_data.py
  templates/routing/map.html   Leaflet map UI
  tests.py
data/              fuel_prices.csv, us_cities.csv
```

---

## Notes

* Latest stable Django (6.0.x) + Django REST Framework.
* Deployment is not required; this runs locally as specified.
* For production the API key would come only from the environment, not the
  settings fallback.

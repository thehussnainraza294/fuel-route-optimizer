from unittest.mock import patch

from django.test import TestCase

from routing import services
from routing.models import FuelStation


def make_route(start, end, segments=400):
    """Build a synthetic straight-line Route for tests (no network)."""
    coords = [
        (start[0] + (end[0] - start[0]) * i / segments,
         start[1] + (end[1] - start[1]) * i / segments)
        for i in range(segments + 1)
    ]
    cum = [0.0]
    for i in range(1, len(coords)):
        cum.append(cum[-1] + services.haversine_miles(*coords[i - 1], *coords[i]))
    return services.Route(coordinates=coords, cumulative_miles=cum,
                          total_miles=cum[-1], duration_hours=cum[-1] / 55.0)


class GeocodeTests(TestCase):
    def test_city_state(self):
        lat, lng = services.geocode("New York, NY")
        self.assertAlmostEqual(lat, 40.7, delta=0.5)
        self.assertAlmostEqual(lng, -74.0, delta=0.5)

    def test_raw_coordinates(self):
        self.assertEqual(services.geocode("40.7128,-74.0060"), (40.7128, -74.006))

    def test_unknown_raises(self):
        with self.assertRaises(services.GeocodeError):
            services.geocode("Nowhere, ZZ")


class OptimizerTests(TestCase):
    """Optimizer correctness on a controlled set of stations."""

    def _stations(self, specs):
        # specs: list of (position_miles, price)
        out = []
        for i, (pos, price) in enumerate(specs):
            st = FuelStation(opis_id=i, name=f"S{i}", address="", city="X",
                             state="TX", rack_id="", retail_price=price,
                             latitude=0.0, longitude=0.0)
            out.append(services.StationOnRoute(station=st, position_miles=pos, offset_miles=0.0))
        return out

    def test_counts_all_trip_fuel(self):
        route = services.Route([], [], total_miles=1000.0, duration_hours=0)
        stations = self._stations([(100, 3.0), (400, 2.5), (700, 4.0), (950, 3.5)])
        plan = services.optimize_fuel_stops(route, stations, range_miles=500, mpg=10)
        # Whole trip fuel must be accounted: 1000 / 10 = 100 gallons.
        self.assertAlmostEqual(plan.total_gallons, 100.0, places=1)

    def test_prefers_cheaper_station(self):
        route = services.Route([], [], total_miles=600.0, duration_hours=0)
        # A cheap station early should be filled heavily; expensive one minimally.
        stations = self._stations([(50, 2.0), (300, 5.0), (550, 5.0)])
        plan = services.optimize_fuel_stops(route, stations, range_miles=500, mpg=10)
        bought = {s.station_on_route.station.retail_price: s.gallons for s in plan.stops}
        self.assertGreater(bought.get(2.0, 0), bought.get(5.0, 0))

    def test_unreachable_gap_raises(self):
        route = services.Route([], [], total_miles=1200.0, duration_hours=0)
        stations = self._stations([(100, 3.0), (1100, 3.0)])  # 1000mi gap > 500
        with self.assertRaises(services.OptimizationError):
            services.optimize_fuel_stops(route, stations, range_miles=500, mpg=10)


class ApiTests(TestCase):
    START = (40.7, -74.0)
    FINISH = (34.5, -114.0)

    @classmethod
    def setUpTestData(cls):
        # Place stations exactly along the straight line between START and
        # FINISH (fractions chosen so gaps stay within the 500-mile range),
        # which mirrors how real truckstops sit on the actual road.
        s, e = cls.START, cls.FINISH
        specs = [
            (0.00, 3.10), (0.14, 2.95), (0.28, 2.90), (0.42, 2.80),
            (0.56, 3.00), (0.70, 2.85), (0.84, 3.05), (1.00, 3.20),
        ]
        for i, (f, price) in enumerate(specs):
            lat = s[0] + (e[0] - s[0]) * f
            lng = s[1] + (e[1] - s[1]) * f
            FuelStation.objects.create(
                opis_id=i, name=f"Station {i}", address="hwy", city="C",
                state="XX", rack_id="", retail_price=price,
                latitude=lat, longitude=lng,
            )

    def test_route_endpoint(self):
        route = make_route(self.START, self.FINISH, segments=400)
        with patch("routing.services.fetch_route", return_value=route):
            resp = self.client.post(
                "/api/fuel-route/",
                data={"start": f"{self.START[0]},{self.START[1]}",
                      "finish": f"{self.FINISH[0]},{self.FINISH[1]}"},
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("total_fuel_cost", body)
        self.assertIn("fuel_stops", body)
        self.assertEqual(body["route"]["geometry"]["type"], "LineString")

    def test_bad_location(self):
        resp = self.client.post(
            "/api/fuel-route/",
            data={"start": "Nowhere, ZZ", "finish": "40.0,-74.0"},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

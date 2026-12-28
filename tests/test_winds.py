"""Run with:  .venv\\Scripts\\python.exe -m unittest discover tests"""

import math
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import numpy as np

sys.path[:0] = [str(Path(__file__).resolve().parent / "reference"), str(Path(__file__).resolve().parent.parent)]

import glide
import roadmap
import winds
from flightplan import EARTH_NM, Point, distance_nm, true_course
from glide import FT_PER_NM, Aircraft, unit_vectors

START = datetime(2030, 1, 1, 12, tzinfo=timezone.utc)
PLANE = Aircraft(10, 2000, False, 20)  # 8:1
ROUTE = [Point("a", 47, 8), Point("b", 47.3, 9.2), Point("c", 47, 10)]


def field(lat, lon, elev=0):
    return {"ident": f"{lat:.3f},{lon:.3f}", "name": "X", "country": "", "lat": lat, "lon": lon, "elev_ft": elev,
            "paved_ft": 5000, "unpaved_ft": 0, "private": False}


def finish(generator):
    while True:
        try:
            next(generator)
        except StopIteration as stop:
            return stop.value


def forecast(wind, hours=6):
    """A Forecast from wind(lat, lon, hour, ft) -> (east, north) in kt, over 44-50 N, 3-15 E."""
    south, west = 88, 6
    lat, lon, hour, ft = np.meshgrid(np.arange(13) * .5 + 44, np.arange(25) * .5 + 3, np.arange(hours), winds._FINE,
                                     indexing="ij")
    return winds.Forecast(START, .5, south, west, np.stack(np.broadcast_arrays(*wind(lat, lon, hour, ft)), axis=-1).astype(float))


def changing(lat, lon, hour, ft):
    """Veers and strengthens with height, and changes over place and time."""
    speed = 8 + 45 * np.clip(ft, 0, 40000) / 20000 + 4 * (lat - 47) + 3 * (lon - 9) + hour
    angle = np.radians(200 + 70 * np.clip(ft, 0, 12000) / 12000 + 6 * (lon - 9))
    return -speed * np.sin(angle), -speed * np.cos(angle)


def flight(wind=changing, cruise=110, glide_kt=70, **more):
    return winds.Flight(forecast(wind), START + timedelta(minutes=30), cruise, glide_kt, **more)


def shoreline(trip, lat, lon, hour, high, low, ratio, wind=changing, headings=180):
    """Where glides on every heading come down, in nm (east, north), flown in 20 ft steps."""
    angle = np.linspace(0, 2 * np.pi, headings, endpoint=False)
    x, y = np.zeros(headings), np.zeros(headings)
    steps = max(1, math.ceil((high - low) / 20))
    down = (high - low) / steps
    for k in range(steps):
        ft = high - (k + .5) * down
        speed = trip.glide_kt * winds.true_airspeed_factor(ft)
        duration = down / FT_PER_NM * ratio / speed  # hours
        east, north = wind(lat + y / 60, lon + x / 60 / math.cos(math.radians(lat)), hour, ft)
        x, y = x + (speed * np.sin(angle) + east) * duration, y + (speed * np.cos(angle) + north) * duration
    return x, y


def encloses(x, y, px, py):
    x2, y2 = np.roll(x, -1), np.roll(y, -1)
    crossing = ((y > py) != (y2 > py)) & (px < x + (py - y) * (x2 - x) / np.where(y2 == y, 1, y2 - y))
    return bool(crossing.sum() % 2)


def offset(lat, lon, target):
    a, b = Point("", lat, lon), Point("", target["lat"], target["lon"])
    nm, course = distance_nm(a, b), math.radians(true_course(a, b))
    return nm * math.sin(course), nm * math.cos(course)


def needed(trip, lat, lon, hour, targets, ratio=PLANE.safe_ratio):
    tables = trip.tables([lat], [lon], [hour], ratio)
    east, north = np.array([offset(lat, lon, t) for t in targets]).T
    return winds.glide_altitudes(tables, np.zeros(len(targets), int), east, north,
                                 np.array([t["elev_ft"] for t in targets], float), ratio)


class OneGlide(unittest.TestCase):
    def test_against_a_glide_flown_step_by_step(self):
        trip, rng = flight(), np.random.default_rng(1)
        for _ in range(40):
            lat, lon, hour = rng.uniform(46.5, 47.5), rng.uniform(8, 10), rng.uniform(0, 4)
            target = field(lat + rng.uniform(-.25, .25), lon + rng.uniform(-.35, .35), int(rng.integers(0, 4000)))
            altitude = needed(trip, lat, lon, hour, [target])[0]
            height = altitude - target["elev_ft"]
            for share, reached in ((1.015, True), (.985, False)):
                shore = shoreline(trip, lat, lon, hour, target["elev_ft"] + height * share, target["elev_ft"], 8)
                self.assertEqual(encloses(*shore, *offset(lat, lon, target)), reached)

    def test_the_area_in_reach_is_shifted_downwind(self):
        west = flight(lambda lat, lon, hour, ft: (np.full_like(ft, 30.0), np.zeros_like(ft)))
        upwind, across, downwind = needed(west, 47, 9, 1, [field(47, 8.8), field(47.1364, 9), field(47, 9.2)])
        still = .2 * 60 * math.cos(math.radians(47)) * FT_PER_NM / 8
        self.assertGreater(upwind, still * 1.4)
        self.assertGreater(across, still)
        self.assertLess(downwind, still * .8)

    def test_no_wind_is_the_same_as_still_air(self):
        calm = flight(lambda lat, lon, hour, ft: (np.zeros_like(ft), np.zeros_like(ft)))
        fields = [field(47.05, 8.3, 900), field(47.2, 9.1), field(47.1, 9.7, 2500), field(47.4, 8.8, 100)]
        a, b = (finish(glide.calculate(ROUTE, fields, PLANE, 0, f)) for f in (None, calm))
        self.assertAlmostEqual(a["altitude_ft"], b["altitude_ft"], delta=1)
        self.assertEqual(a["assigned"], b["assigned"])
        np.testing.assert_allclose(a["local_ft"], b["local_ft"], atol=1)

    def test_indicated_airspeed_gains_with_height(self):
        self.assertAlmostEqual(float(winds.true_airspeed_factor(0)), 1, 3)
        self.assertAlmostEqual(float(winds.true_airspeed_factor(10000)), 1.1637, 3)
        self.assertAlmostEqual(float(winds.true_airspeed_factor(40000)), 2.015, 2)


class WholeRoute(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(6)
        self.fields = [field(rng.uniform(46.3, 48), rng.uniform(7.3, 10.7), int(rng.integers(0, 3000))) for _ in range(40)]
        # Fierce enough to outrun the glider high up.
        self.storm = lambda lat, lon, hour, ft: tuple(2.2 * v for v in changing(lat, lon, hour, ft))

    def test_calculation_matches_single_glides(self):
        for wind in (changing, self.storm):
            trip = flight(wind)
            result = finish(glide.calculate(ROUTE, self.fields, PLANE, 0, trip))
            hours = trip.hours(result["samples"])
            table = np.array([needed(trip, lat, lon, h, self.fields) for (lat, lon, _), h in zip(result["samples"], hours)])
            np.testing.assert_allclose(result["local_ft"], table.min(axis=1), atol=1)
            stretch = np.maximum(table[:-1], table[1:])
            self.assertAlmostEqual(result["altitude_ft"], stretch.min(axis=1).max(), delta=1.1)
            for ft, minutes in zip(result["wind"]["times_ft"], result["wind"]["minutes"]):
                if minutes and ft == 12000:
                    np.testing.assert_allclose(minutes, trip.minutes(result["samples"], ft), atol=.01)

    def test_planner_uses_the_same_altitudes(self):
        for wind in (changing, self.storm):
            trip, leg = flight(wind), ROUTE[:2]
            corridor = roadmap.Corridor(leg, 10)
            hours = trip.hours(corridor.samples)
            nodes = roadmap.grid_nodes(corridor)
            vectors = unit_vectors(nodes[:, 0], nodes[:, 1])
            when = np.interp(corridor.locate(vectors)[1], corridor.stations, hours)
            fields = glide.usable_fields(self.fields, PLANE)
            found = roadmap.local_altitudes_in_wind(vectors, when, corridor, hours, fields, PLANE, trip)
            for i in range(0, len(nodes), 7):
                exact = needed(trip, *nodes[i], when[i], fields).min()
                self.assertAlmostEqual(found[i], min(exact, roadmap.OUT_OF_REACH_FT), delta=1)

    def test_path_in_wind(self):
        trip = flight()
        path, _ = finish(roadmap.plan(ROUTE, self.fields, PLANE, 8, 2, .1, 0, flight=trip))
        safe, nominal = (finish(glide.calculate(p, self.fields, PLANE, 0, trip)) for p in (path, ROUTE))
        self.assertLessEqual(safe["average_ft"] * safe["length_nm"], nominal["average_ft"] * nominal["length_nm"] * 1.005)
        calm_path, _ = finish(roadmap.plan(ROUTE, self.fields, PLANE, 8, 2, .1, 0))
        self.assertNotEqual(path, calm_path)

    def test_times(self):
        headwind = flight(lambda lat, lon, hour, ft: (np.full_like(ft, -30.0), np.zeros_like(ft)), cruise=100)
        east = [Point("a", 47, 8), Point("b", 47, 9)]
        samples = glide.sample_route(east)
        hours = headwind.hours(samples)
        self.assertAlmostEqual(hours[0], .5)
        self.assertAlmostEqual(hours[-1] - hours[0], samples[-1][2] / 70, 3)
        crosswind = flight(lambda lat, lon, hour, ft: (np.zeros_like(ft), np.full_like(ft, 60.0)), cruise=100)
        self.assertAlmostEqual(np.ptp(crosswind.hours(samples)), samples[-1][2] / 80, 2)


    def test_minutes_against_a_flight_flown_step_by_step(self):
        samples = glide.sample_route(ROUTE)
        for scale, cruise in ((1, 110), (1.6, 90)):  # the second has long stretches of slow progress
            wind = lambda lat, lon, hour, ft: tuple(-scale * v for v in changing(lat, lon, hour, ft))
            trip = winds.Flight(forecast(wind, 24), START + timedelta(minutes=30), cruise, 70)
            for ft in (3000, 9000, 14500):
                hour, slowest = .5, 999
                for (lat, lon, nm), (lat2, lon2, nm2) in zip(samples, samples[1:]):
                    a, b = Point("", lat, lon), Point("", lat2, lon2)
                    course = math.radians(true_course(a, b))
                    for k in range(4):
                        t = (k + .5) / 4
                        east, north = (float(v) for v in wind(lat + t * (lat2 - lat), lon + t * (lon2 - lon), hour, ft))
                        # Find the heading whose track is the course.
                        low, high = -math.pi / 2, math.pi / 2
                        for _ in range(40):
                            turn = (low + high) / 2
                            x, y = cruise * math.sin(course + turn) + east, cruise * math.cos(course + turn) + north
                            low, high = (low, turn) if x * math.cos(course) - y * math.sin(course) > 0 else (turn, high)
                        speed = math.hypot(x, y)
                        slowest = min(slowest, speed)
                        hour += (nm2 - nm) / 4 / speed
                self.assertAlmostEqual(trip.minutes(samples, ft)[-1] / ((hour - .5) * 60), 1, 2)
            if scale > 1:
                self.assertLess(slowest, .4 * cruise)

    def test_no_minutes_if_the_wind_is_too_strong(self):
        samples = glide.sample_route([Point("a", 47, 8), Point("b", 47, 9)])
        for east, north in ((-105, 0), (0, 105), (-90, 0)):  # no progress, off course, too slow for the forecast
            trip = flight(lambda lat, lon, hour, ft: (np.full_like(ft, east), np.full_like(ft, north)), cruise=100)
            if east == -90:
                trip = winds.Flight(forecast(lambda lat, lon, hour, ft: (np.full_like(ft, -90.0), np.zeros_like(ft)), 3), START, 100, 70)
            self.assertIsNone(trip.minutes(samples, 9000))
            self.assertTrue(np.isfinite(trip.hours(samples)).all())


class Download(unittest.TestCase):
    def item(self, start, end, elevation=1000):
        hours = [start + timedelta(hours=h) for h in range(int((end - start).total_seconds() // 3600) + 1)]
        data = {"time": [h.strftime("%Y-%m-%dT%H:%M") for h in hours],
                "wind_speed_10m": [5] * len(hours), "wind_direction_10m": [270] * len(hours)}
        for i, p in enumerate(winds.PRESSURES):
            data[f"wind_speed_{p}hPa"] = [10 + i] * len(hours)
            data[f"wind_direction_{p}hPa"] = [360] * len(hours)
            data[f"geopotential_height_{p}hPa"] = [100 + 900 * i] * len(hours)
        return {"elevation": elevation, "hourly": data}

    def test_profile(self):
        wind = winds.profile(self.item(START, START), START)
        at = lambda ft: wind[np.searchsorted(winds._FINE, ft)]
        np.testing.assert_allclose(at(0), (5, 0), atol=1e-9)  # under the ground: the surface wind, from the west
        np.testing.assert_allclose(at(60000), (0, -23), atol=1e-9)  # above the top level, from the north
        self.assertAlmostEqual(at(6200)[1], -12, delta=.2)  # about 1,900 m; the level at 1,000 m is at the surface

    def test_cache_and_grid(self):
        calls = []

        def download(places, start, end):
            calls.append(len(places))
            return [self.item(start, end) for _ in places]

        with mock.patch.object(winds, "download", download), mock.patch.dict(winds._cache, clear=True):
            lat, lon = np.array([47, 47.2]), np.array([179.8, 180.6])  # across the antimeridian
            winds.Forecast.load(lat, lon, 20, START, START + timedelta(hours=3))
            first = sum(calls)
            self.assertLessEqual(first, winds.MAX_NODES)
            found = winds.Forecast.load(lat, lon, 20, START, START + timedelta(hours=4))
            self.assertEqual(sum(calls), first)  # nothing new to download
            trip = winds.Flight(found, START, 100, 70)
            self.assertTrue(np.isfinite(trip.tables(lat, lon, [0, 3], 8)).all())
            self.assertTrue(np.isfinite(trip.tables(lat + .33, lon - .4, [0, 3], 8)).all())
            long = winds.Forecast.load(np.linspace(35, 45, 300), np.linspace(-120, -75, 300), 12, START, START)
            self.assertFalse(np.isnan(winds.Flight(long, START, 100, 70).tables(
                np.linspace(35, 45, 300), np.linspace(-120, -75, 300), np.zeros(300), 8)).any())
            self.assertLessEqual(max(calls), 50)

    def test_departure(self):
        with self.assertRaisesRegex(winds.WeatherError, "passed"):
            winds.parse_departure("2020-01-01T00:00:00Z")
        with self.assertRaisesRegex(winds.WeatherError, "Enter"):
            winds.parse_departure("")
        self.assertEqual(winds.parse_departure("2100-01-01T02:00:00+02:00").hour, 0)


if __name__ == "__main__":
    unittest.main()

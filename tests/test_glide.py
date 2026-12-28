"""Run with:  .venv\\Scripts\\python.exe -m unittest discover tests"""

import json
import os
import random
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent / "reference"), str(Path(__file__).resolve().parent.parent)]

import airports
import glide
from flightplan import Point, distance_nm, project
from glide import FT_PER_NM, Aircraft, GlideError


def finish(generator):
    """Run a generator to the end; return (its yields, its return value)."""
    seen = []
    while True:
        try:
            seen.append(next(generator))
        except StopIteration as stop:
            return seen, stop.value


def field(lat, lon, elev=0, paved=5000, unpaved=0, ident="X"):
    return {"ident": ident, "name": ident, "country": "", "lat": lat, "lon": lon, "elev_ft": elev,
            "paved_ft": paved, "unpaved_ft": unpaved, "private": False}


def solve(points, fields, ratio=10, landing=2000, unpaved=False, safety=0):
    route = [Point("", *p) for p in points]
    return finish(glide.calculate(route, fields, Aircraft(ratio, landing, unpaved, safety)))[1]


class Altitude(unittest.TestCase):
    ROUTE = [(0, 0), (0, 1)]  # 60 nm along the equator

    def test_simple_case_by_hand(self):
        # One field at the start: the far end is 60.04 nm away, at 10:1.
        result = solve(self.ROUTE, [field(0, 0, elev=500)])
        far = distance_nm(Point("", 0, 0), Point("", 0, 1))
        self.assertAlmostEqual(result["altitude_ft"], 500 + far * FT_PER_NM / 10, delta=1)

    def test_safety_factor_reduces_the_glide_ratio(self):
        result = solve(self.ROUTE, [field(0, 0)], ratio=10, safety=25)
        self.assertEqual(result["safe_ratio"], 7.5)
        self.assertAlmostEqual(result["altitude_ft"], solve(self.ROUTE, [field(0, 0)], ratio=7.5)["altitude_ft"])

    def test_random_routes_against_brute_force(self):
        rng = random.Random(7)
        for _ in range(25):
            fields = [field(rng.uniform(44, 50), rng.uniform(5, 13), rng.randint(-10, 6000), ident=str(i))
                      for i in range(60)]
            points = [(rng.uniform(45, 49), rng.uniform(6, 12)) for _ in range(3)]
            result = solve(points, fields, ratio=12, safety=25)
            per_nm = FT_PER_NM / 9
            samples = [Point("", s[0], s[1]) for s in result["samples"]]
            worst = 0
            for i, (a, b) in enumerate(zip(samples, samples[1:])):
                costs = []
                for f in fields:
                    p = Point("", f["lat"], f["lon"])
                    d = max(distance_nm(a, p), distance_nm(b, p))
                    costs.append((d, f["elev_ft"] + d * per_nm, f["ident"]))
                worst = max(worst, min(c[1] for c in costs))
                # The nearest reachable field is the one selected.
                nearest = min(c for c in costs if c[1] <= result["altitude_ft"])
                self.assertEqual(result["airports"][result["assigned"][i]]["ident"], nearest[2])
            self.assertAlmostEqual(result["altitude_ft"], worst, delta=1.01)

    def test_no_gaps_between_the_marks(self):
        rng = random.Random(3)
        fields = [field(rng.uniform(46, 48), rng.uniform(7, 11), rng.randint(0, 3000)) for _ in range(12)]
        result = solve([(46.2, 7.2), (47.8, 10.8)], fields, ratio=9)
        samples = result["samples"]
        for i, airport in enumerate(result["assigned"]):
            a, b = samples[i], samples[i + 1]
            target = result["airports"][airport]
            for t in (0, .25, .5, .75, 1):
                here = Point("", a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
                nm = distance_nm(here, Point("", target["lat"], target["lon"]))
                self.assertLessEqual(target["elev_ft"] + nm * FT_PER_NM / 9, result["altitude_ft"] + 1)

    def test_high_nearby_field_is_skipped_when_out_of_reach(self):
        result = solve([(0, 0), (0, .1)], [field(0, .05, elev=9000, ident="HIGH"), field(0, .2, ident="LOW")])
        self.assertEqual({result["airports"][i]["ident"] for i in result["assigned"]}, {"LOW"})

    def test_landing_constraints(self):
        short, grass = field(0, 0, paved=1000, ident="SHORT"), field(0, .1, paved=0, unpaved=3000, ident="GRASS")
        far = field(0, 1.5, ident="FAR")
        self.assertEqual(solve(self.ROUTE, [short, grass, far])["airports"][0]["ident"], "FAR")
        allowed = solve(self.ROUTE, [short, grass, far], unpaved=True)["airports"][0]
        self.assertEqual((allowed["ident"], allowed["surface"], allowed["runway_ft"]), ("GRASS", "unpaved", 3000))
        with self.assertRaises(GlideError):
            solve(self.ROUTE, [short])

    def test_no_answer(self):
        with self.assertRaisesRegex(GlideError, "60,000"):
            solve([(0, 0), (0, 60)], [field(0, 0)])
        with self.assertRaises(GlideError):
            solve([(1, 1), (1, 1)], [field(0, 0)])

    def test_samples(self):
        points = [Point("", 47, 179.5), Point("", 47.3, -179.5), Point("", 47, -179)]
        samples = glide.sample_route(points)
        for a, b in zip(samples, samples[1:]):
            self.assertLess(abs(a[1] - b[1]), 1)
            self.assertLessEqual(b[2] - a[2], 1.0001)
            self.assertAlmostEqual(distance_nm(Point("", *a[:2]), Point("", *b[:2])), b[2] - a[2], 3)

    def test_spans_cover_the_route_in_order(self):
        result = solve(self.ROUTE, [field(0, 0), field(0, .5), field(0, 1)])
        spans = result["spans"]
        self.assertEqual(spans[0]["from_nm"], 0)
        self.assertEqual(spans[-1]["to_nm"], result["samples"][-1][2])
        self.assertTrue(all(a["to_nm"] == b["from_nm"] for a, b in zip(spans, spans[1:])))

    def test_progress(self):
        seen, _ = finish(glide.calculate([Point("", 0, 0), Point("", 0, 1)], [field(0, 0)],
                                         Aircraft(10, 2000, False, 25)))
        self.assertIn(("route", 61, 61), seen)
        self.assertEqual(seen[-1][1], seen[-1][2])


class MinimumAltitude(unittest.TestCase):
    ROUTE = [Point("a", 0, 0), Point("b", 0, 1)]
    FIELDS = [field(0, 0), field(0, 1)]
    PLANE = Aircraft(10, 2000, False, 0)

    def solve(self, *floor):
        return finish(glide.calculate(self.ROUTE, self.FIELDS, self.PLANE, *floor))[1]

    def test_low_minimum_changes_nothing_but_the_average(self):
        free, low = self.solve(), self.solve(5000)
        self.assertEqual(free["altitude_ft"], low["altitude_ft"])
        self.assertFalse(low["limit"]["by_floor"])
        self.assertGreater(low["average_ft"], free["average_ft"])

    def test_high_minimum_sets_the_altitude(self):
        free, high = self.solve(), self.solve(25000)
        self.assertEqual(high["altitude_ft"], 25000)
        self.assertTrue(high["limit"]["by_floor"])
        self.assertAlmostEqual(high["limit"]["needed_ft"], free["altitude_ft"], delta=1)
        self.assertAlmostEqual(high["average_ft"], 25000)
        self.assertEqual(self.solve(glide.MAX_ALTITUDE_FT)["altitude_ft"], glide.MAX_ALTITUDE_FT)


class Choices(unittest.TestCase):
    def test_same_answer_as_calculating_at_that_altitude(self):
        rng = random.Random(8)
        for _ in range(15):
            route = [Point("", rng.uniform(46, 48), rng.uniform(7, 11)) for _ in range(3)]
            fields = [field(rng.uniform(45.5, 48.5), rng.uniform(6.5, 11.5), rng.randint(0, 5000), ident=str(i))
                      for i in range(25)]
            plane = Aircraft(10, 2000, False, 0)
            free = finish(glide.calculate(route, fields, plane))[1]
            for altitude in (free["altitude_ft"], free["altitude_ft"] + 2500,
                             min(free["altitude_ft"] * 2, glide.MAX_ALTITUDE_FT)):
                asked = finish(glide.calculate(route, fields, plane, altitude))[1]
                for i, choices in enumerate(free["choices"]):
                    self.assertEqual([c[1] for c in choices], sorted(c[1] for c in choices))
                    index = [c[0] for c in choices if c[1] <= altitude + .06][-1]
                    self.assertEqual(free["airports"][index]["ident"],
                                     asked["airports"][asked["assigned"][i]]["ident"])
            # Just below the calculated altitude, some stretch has nothing in reach.
            self.assertTrue(any(c[0][1] > free["altitude_ft"] - 1.1 for c in free["choices"]))

    def test_local_altitude_by_hand(self):
        result = finish(glide.calculate([Point("", 0, 0), Point("", 0, 1)], [field(0, 0, 500)],
                                        Aircraft(10, 2000, False, 0)))[1]
        self.assertEqual(len(result["local_ft"]), len(result["samples"]))
        for (_, _, nm), altitude in zip(result["samples"], result["local_ft"]):
            self.assertAlmostEqual(altitude, 500 + nm * FT_PER_NM / 10, delta=.2)


def raw(kind=2, surface=0, length=1000, elevation=100, **runway):
    return {"_id": str(random.random()), "name": "N", "type": kind, "country": "US",
            "geometry": {"coordinates": [9.0, 47.0]}, "elevation": {"value": elevation, "unit": 0},
            "runways": [{"operations": 0, "takeOffOnly": False, "surface": {"mainComposite": surface},
                         "dimension": {"length": {"value": length, "unit": 0}}} | runway]}


class AirportData(unittest.TestCase):
    def test_reduce(self):
        kept = airports.reduce_airport(raw())
        self.assertEqual((kept["paved_ft"], kept["unpaved_ft"], kept["elev_ft"]), (3280, 0, 328))
        self.assertEqual(airports.reduce_airport(raw(surface=2))["unpaved_ft"], 3280)
        self.assertEqual(airports.reduce_airport(raw(surface=22))["paved_ft"], 0)  # unknown is not paved
        shortened = raw(declaredDistance={"lda": {"value": 500}})
        self.assertEqual(airports.reduce_airport(shortened)["paved_ft"], 1640)
        for bad in (raw(kind=7), raw(kind=8), raw(kind=10), raw(surface=4), raw(operations=2), raw(operations=1),
                    raw(takeOffOnly=True), raw(length=0), raw(elevation=None), raw() | {"runways": None}):
            self.assertIsNone(airports.reduce_airport(bad))

    def test_download_cache_and_fallback(self):
        calls = []

        def page(n):
            calls.append(n)
            return {"totalPages": 3, "items": [raw()]}

        def broken(n):
            raise OSError("offline")

        def write(path, data):
            path.write_bytes(data)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.json"
            with self.assertRaises(OSError):
                finish(airports.load(path, 60, broken, write))
            seen, found = finish(airports.load(path, 60, page, write))
            self.assertEqual((sorted(calls), len(found), seen[-1]), ([1, 2, 3], 3, (3, 3)))
            self.assertEqual(finish(airports.load(path, 60, broken, write)), ([], found))
            old = time.time() - 100
            os.utime(path, (old, old))
            self.assertEqual(finish(airports.load(path, 60, broken, write))[1], found)
            path.write_text(json.dumps({"version": -1, "airports": []}))
            self.assertEqual(len(finish(airports.load(path, 60, page, write))[1]), 3)


if __name__ == "__main__":
    unittest.main()

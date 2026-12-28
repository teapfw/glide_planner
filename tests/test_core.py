"""Compare the Rust core with the Python modules it was ported from.

Needs the compiled core (cargo build --release, in core/) and requirements-dev.txt.
Run with:  .venv\\Scripts\\python.exe -m unittest discover tests
"""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests" / "reference")]

import glide
import roadmap
import winds
from flightplan import Point, distance_nm
from glide import Aircraft, GlideError

try:
    import wasmtime
except ImportError:
    wasmtime = None

WASM = ROOT / "core" / "target" / "wasm32-unknown-unknown" / "release" / "glide_core.wasm"
START = datetime(2030, 1, 1, 12, tzinfo=timezone.utc)
PRESSURE_FT = [360, 1060, 1770, 2500, 3240, 4780, 6390, 9880, 13800, 18290, 23570, 30070, 33990, 38660]


class Core:
    """The compiled core, called the way web/worker.js calls it."""

    def __init__(self):
        store = wasmtime.Store()
        exports = wasmtime.Instance(store, wasmtime.Module.from_file(store.engine, str(WASM)), []).exports(store)
        self.memory = exports["memory"]
        self.store = store
        self.exports = exports

    def raw(self, name, *args):
        return self.exports[name](self.store, *args)

    def call(self, name, *args, given=None, single=False):
        """Run a function on some numbers and return its output."""
        if given is not None:
            given = np.asarray(given, np.float32 if single else float).ravel()
            at = self.raw("input32" if single else "input", len(given))
            self.memory.write(self.store, given.tobytes(), at)
        count = self.raw(name, *args)
        if count < 0:
            at = self.raw("message")
            raise GlideError(bytes(self.memory.read(self.store, at, at - count)).decode())
        kind, size = ("output32", 4) if name in ("altitudes", "edges") else ("output", 8)
        at = self.raw(kind)
        return np.frombuffer(self.memory.read(self.store, at, at + count * size), f"<f{size}")

    def begin(self, points, airports, aircraft, width=10, corrections=3, extra=.1, floor_ft=0, zones=()):
        self.call("set_airports", given=[[a[k] for a in airports] for k in
                                         ("lat", "lon", "elev_ft", "paved_ft", "unpaved_ft")])
        flat = [len(zones)]
        for z in zones:
            flat += [z["floor_ft"], z["ceiling_ft"], len(z["rings"])]
            for ring in z["rings"]:
                flat += [len(ring), *np.ravel(ring)]
        self.call("set_zones", given=flat)
        self.points = points
        self.call("begin", given=[aircraft.safe_ratio, aircraft.landing_ft, aircraft.unpaved_ok, width, corrections,
                                  extra, floor_ft, bool(zones), *np.ravel([(p.lat, p.lon) for p in points])])

    def set_wind(self, item, hours, leaves, cruise, glide_kt, altitude):
        """item(lat, lon) is an Open-Meteo forecast that starts at START."""
        step, *cells = self.call("forecast_cells")
        given = [step, hours, leaves, cruise, glide_kt, altitude]
        for row, column in np.reshape(cells, (-1, 2)):
            data = item(row * step, column * step)
            hourly = data["hourly"]
            names = ["wind_speed_10m", "wind_direction_10m"]
            names += [f"{n}_{p}hPa" for p in winds.PRESSURES for n in ("geopotential_height", "wind_speed", "wind_direction")]
            given += [row, column, data["elevation"]]
            given += [np.nan if hourly[n][h] is None else hourly[n][h] for h in range(hours) for n in names]
        self.call("set_forecast", given=given)

    def calculate(self, points, in_wind=False):
        out = iter(self.call("calculate", int(in_wind), given=[(p.lat, p.lon) for p in points]).tolist())
        take = lambda n: [next(out) for _ in range(int(n))]
        r = dict(zip(("altitude_ft", "average_ft", "length_nm"), take(3)))
        r["limit"] = dict(zip(("airport", "at_nm", "distance_nm", "needed_ft", "by_floor"), take(5)))
        count = int(next(out))
        r["samples"] = np.reshape(take(3 * count), (-1, 3))
        r["local_ft"], r["assigned"] = take(count), take(count - 1)
        r["used"] = take(next(out))
        r["choices"] = [np.reshape(take(2 * next(out)), (-1, 2)).tolist() for _ in range(count - 1)]
        if in_wind:
            r["from_kt"], r["to_kt"] = take(2)
            r["minutes"] = [take(count) if next(out) else None for _ in winds.TIMES_FT]
            r["tables"] = np.reshape(take(count * len(winds.LEVELS) * 10), (count, -1))
        self.assert_empty = next(out, None) is None
        return r

    def leg(self, index, pieces=3):
        """(node places, altitudes, lengths, costs, course corrections), with the work done in pieces."""
        count, *places = self.call("leg", index)
        cut = lambda n: list(zip(*[(at := np.linspace(0, n, pieces + 1).astype(int).tolist())[:-1], at[1:]]))
        altitudes = np.concatenate([self.call("altitudes", a, b) for a, b in cut(int(count))])
        self.call("set_altitudes", given=altitudes, single=True)
        nodes = len(places) // 2
        self.call("reset_edges")
        lengths, costs = [], []
        for a, b in cut(nodes - 1):
            rows = self.call("edges", a, b)
            self.call("put_edges", a, given=rows, single=True)
            lengths.append(rows[:len(rows) // 2].reshape(-1, nodes))
            costs.append(rows[len(rows) // 2:].reshape(-1, nodes))
        return (np.reshape(places, (-1, 2)), altitudes, np.concatenate(lengths), np.concatenate(costs),
                self.call("search").reshape(-1, 2))

    def plan(self):
        route = [self.points[0]]
        for i, (a, b) in enumerate(zip(self.points, self.points[1:])):
            if distance_nm(a, b) >= roadmap.GRID_NM:
                route += [Point("", *p, kind="turn") for p in self.leg(i)[4].tolist()]
            route.append(b)
        return route


def finish(generator):
    while True:
        try:
            next(generator)
        except StopIteration as stop:
            return stop.value


def points(*places):
    return [Point(f"waypoint {i}", *p) for i, p in enumerate(places, 1)]


def scatter(south, west, north, east, count=60, seed=1):
    """Airports in random places, some with only a grass or a short runway."""
    rng = np.random.default_rng(seed)
    return [{"ident": f"F{i}", "name": "X", "country": "", "private": False,
             "lat": rng.uniform(south, north), "lon": (rng.uniform(west, east) + 180) % 360 - 180,
             "elev_ft": int(rng.integers(0, 4000)), "paved_ft": int(rng.choice([0, 1500, 5000])),
             "unpaved_ft": int(rng.choice([0, 3000]))} for i in range(count)]


def forecast_item(lat, lon, hours=30, strength=1.0):
    """Open-Meteo's answer for one place, with a wind that changes with place, height and time."""
    hour = np.arange(hours)
    wind = lambda ft: (strength * (10 + ft / 500 + 3 * np.sin(lat + hour / 5)), (200 + ft / 300 + 8 * lon + 3 * hour) % 360)
    data = {"time": [(START + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(hours)]}
    data["wind_speed_10m"], data["wind_direction_10m"] = (v.tolist() for v in wind(0))
    for p, ft in zip(winds.PRESSURES, PRESSURE_FT):
        speed, direction = (v.tolist() for v in wind(ft))
        if p == 700:
            speed[3] = None  # gaps occur
        data[f"wind_speed_{p}hPa"], data[f"wind_direction_{p}hPa"] = speed, direction
        data[f"geopotential_height_{p}hPa"] = [ft * .3048] * hours
    return {"elevation": 300 + 100 * np.sin(5 * lat), "hourly": data}


PLANE = Aircraft(10, 2000, False, 20)
GLIDER = Aircraft(18, 1000, True, 10)
EUROPE = scatter(45, 6, 49, 13)
PACIFIC = scatter(-12, 176, -8, 184, 50)
BENT = points((47, 8), (47.5, 9.4), (46.9, 10.3))
OVER_180 = points((-10, 179.1), (-10.4, -179.2))
ZONES = [
    {"name": "low", "floor_ft": -10_000, "ceiling_ft": 100_000, "rings": [
        [[8.5, 47.0], [8.9, 47.0], [8.9, 47.5], [8.5, 47.5], [8.5, 47.0]],
        [[8.6, 47.1], [8.7, 47.1], [8.7, 47.2], [8.6, 47.2], [8.6, 47.1]]]},
    {"name": "high", "floor_ft": 4000, "ceiling_ft": 9000, "rings": [
        [[9.6, 47.0], [9.9, 46.9], [10.0, 47.4], [9.7, 47.5], [9.6, 47.0]]]},
]


@unittest.skipUnless(wasmtime and WASM.exists(), "needs wasmtime and the compiled core")
class SameAsPython(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = Core()

    def compare(self, ours, theirs, airports):
        """The result of the core with that of glide.calculate."""
        self.assertTrue(self.core.assert_empty)
        self.assertEqual(ours["altitude_ft"], theirs["altitude_ft"])
        for key in ("average_ft", "length_nm"):
            self.assertAlmostEqual(ours[key], theirs[key], 4)
        np.testing.assert_allclose(ours["samples"], theirs["samples"], atol=1e-9)
        np.testing.assert_allclose(ours["local_ft"], theirs["local_ft"], atol=.11)
        self.assertEqual([airports[int(i)]["ident"] for i in ours["used"]], [a["ident"] for a in theirs["airports"]])
        self.assertEqual(ours["assigned"], theirs["assigned"])
        self.assertEqual([[c[0] for c in s] for s in ours["choices"]], [[c[0] for c in s] for s in theirs["choices"]])
        np.testing.assert_allclose(np.concatenate(ours["choices"]), np.concatenate(theirs["choices"]), atol=.11)
        for key, value in theirs["limit"].items():
            self.assertAlmostEqual(ours["limit"][key], value, 2, key)

    def test_glide(self):
        for route, airports in ((BENT, EUROPE), (OVER_180, PACIFIC)):
            for aircraft in (PLANE, GLIDER):
                for floor in (0, 9000):
                    with self.subTest(route=route[0], aircraft=aircraft, floor=floor):
                        self.core.begin(route, airports, aircraft, floor_ft=floor)
                        self.compare(self.core.calculate(route),
                                     finish(glide.calculate(route, airports, aircraft, floor)), airports)

    def test_errors(self):
        far = points((0, 0), (0, 3))
        for route, airports, aircraft in ((BENT, EUROPE, Aircraft(10, 19000, True, 0)), (far, EUROPE, PLANE),
                                          (points((0, 0), (0, 170), (0, -20)), EUROPE, PLANE),
                                          (points((47, 8), (47, 8)), EUROPE, PLANE)):
            with self.assertRaises(GlideError) as theirs:
                finish(glide.calculate(route, airports, aircraft))
            with self.assertRaises(GlideError) as ours:
                self.core.begin(route, airports, aircraft)
                self.core.calculate(route)
            self.assertEqual(str(ours.exception), str(theirs.exception))
        long = points((47, 0), (47, 30))
        self.core.begin(long, EUROPE, PLANE, width=50)
        with self.assertRaises(GlideError) as ours:
            self.core.leg(0)
        with self.assertRaises(GlideError) as theirs:
            finish(roadmap.plan(long, EUROPE, PLANE, 50, 3, .1))
        self.assertEqual(str(ours.exception), str(theirs.exception))

    def test_corridor_shape(self):
        for route in (BENT, OVER_180, points((47, 8), (47.4, 8.6), (47, 8.2))):
            out = iter(self.core.call("corridor_shape", given=[7, *np.ravel([(p.lat, p.lon) for p in route])]).tolist())
            lines = lambda: [[[next(out), next(out)] for _ in range(int(next(out)))] for _ in range(int(next(out)))]
            theirs = roadmap.corridor_shape(route, 7)
            for ours, kind in ((lines(), "areas"), (lines(), "outline")):
                self.assertEqual([len(line) for line in ours], [len(line) for line in theirs[kind]])
                np.testing.assert_allclose(np.concatenate(ours), np.concatenate(theirs[kind]), atol=2e-6)

    def check_leg(self, route, airports, aircraft, zones, floor, clock=None, flight=None, width=8):
        """Every altitude and edge of the first leg."""
        places, altitudes, lengths, costs, _ = self.core.leg(0)
        corridor = roadmap.Corridor(route[:2], width)
        nodes = roadmap.grid_nodes(corridor)
        np.testing.assert_allclose(places[1:-1], nodes, atol=1e-9)
        fields = glide.usable_fields(airports, aircraft)
        chart = roadmap.AltitudeMap(corridor, fields, aircraft, floor, roadmap.ClassB(zones, route) if zones else None,
                                    flight, clock and clock(corridor.stations))
        theirs = chart.unrestricted[np.isfinite(chart.unrestricted)]
        self.assertEqual(len(altitudes), len(theirs))
        np.testing.assert_allclose(np.sort(altitudes), np.sort(theirs), atol=.05)
        everywhere = np.concatenate([[(route[0].lat, route[0].lon)], nodes, [(route[1].lat, route[1].lon)]])
        length, cost = finish(roadmap.build_edges(glide.unit_vectors(*everywhere.T), corridor, chart, floor))
        same = np.isfinite(lengths) == np.isfinite(length[:-1])
        self.assertLess(np.mean(~same), 1e-5)  # rounding decides about edges that only just touch the outside
        both = np.isfinite(lengths) & np.isfinite(length[:-1])
        self.assertGreater(both.sum(), 1000)
        np.testing.assert_allclose(lengths[both], length[:-1][both], rtol=1e-6)
        np.testing.assert_allclose(costs[both], cost[:-1][both], rtol=2e-5)
        return cost

    def check_plan(self, route, airports, aircraft, zones, floor, flight=None, width=8, extra=.15):
        """The path costs the same as Python's, or is the same."""
        ours = self.core.plan()
        theirs, _ = finish(roadmap.plan(route, airports, aircraft, width, 3, extra, floor, zones, flight))
        average = [finish(glide.calculate(p, airports, aircraft, floor, flight)) for p in (ours, theirs)]
        self.assertGreater(len(theirs), len(route))  # or there is nothing to compare
        if [(round(p.lat, 6), round(p.lon, 6)) for p in ours] != [(round(p.lat, 6), round(p.lon, 6)) for p in theirs]:
            area = [r["average_ft"] * r["length_nm"] for r in average]
            self.assertAlmostEqual(area[0] / area[1], 1, 3)

    def test_plan(self):
        for route, airports, zones, floor in ((BENT, EUROPE, [], 0), (BENT, EUROPE, ZONES, 3000), (OVER_180, PACIFIC, [], 2000)):
            with self.subTest(route=route[0], zones=len(zones)):
                self.core.begin(route, airports, PLANE, 8, 3, .15, floor, zones)
                self.check_leg(route, airports, PLANE, zones, floor)
                self.check_plan(route, airports, PLANE, zones, floor)

    def test_wind(self):
        for strength, route in ((1, BENT), (2.2, BENT), (1, OVER_180)):
            airports = PACIFIC if route is OVER_180 else EUROPE
            with self.subTest(strength=strength, route=route[0]):
                item = lambda lat, lon: forecast_item(lat, lon, strength=strength)
                samples = np.array(glide.sample_route(route))
                forecast = winds.Forecast.load(samples[:, 0], samples[:, 1], 8, START, START + timedelta(hours=12),
                                               lambda places, *_: [item(*p) for p in places])
                flight = winds.Flight(forecast, START + timedelta(minutes=40), 110, 70, 9000)
                self.core.begin(route, airports, PLANE, 8, 3, .15, 1000)
                self.core.set_wind(item, 13, 40 / 60, 110, 70, 9000)
                theirs = finish(glide.calculate(route, airports, PLANE, 1000, flight))
                ours = self.core.calculate(route, in_wind=True)
                self.compare(ours, theirs, airports)
                self.assertEqual((ours["from_kt"], ours["to_kt"]), (theirs["wind"]["from_kt"], theirs["wind"]["to_kt"]))
                np.testing.assert_allclose(ours["tables"], theirs["wind"]["tables"], rtol=1e-5, atol=1e-9)
                for a, b in zip(ours["minutes"], theirs["wind"]["minutes"], strict=True):
                    self.assertEqual(a is None, b is None)
                    if a:
                        np.testing.assert_allclose(a, b, atol=.011)
                times = flight.hours(samples)
                self.check_leg(route, airports, PLANE, [], 1000, lambda s: np.interp(s, samples[:, 2], times), flight)
                self.check_plan(route, airports, PLANE, [], 1000, flight)


if __name__ == "__main__":
    unittest.main()

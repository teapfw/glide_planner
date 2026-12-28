"""Run with:  .venv\\Scripts\\python.exe -m unittest discover tests"""

import itertools
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path[:0] = [str(Path(__file__).resolve().parent / "reference"), str(Path(__file__).resolve().parent.parent)]

import airspace
import glide
import roadmap
from flightplan import EARTH_NM, Point, distance_nm, project, true_course
from glide import FT_PER_NM, Aircraft, GlideError, unit_vectors
from roadmap import AltitudeMap, Corridor, NoSafePath


def finish(generator):
    while True:
        try:
            next(generator)
        except StopIteration as stop:
            return stop.value


def field(lat, lon, elev=0):
    return {"ident": "X", "name": "X", "country": "", "lat": lat, "lon": lon, "elev_ft": elev,
            "paved_ft": 5000, "unpaved_ft": 0, "private": False}


def points(*places):
    return [Point(str(i), *p) for i, p in enumerate(places)]


PLANE = Aircraft(10, 2000, False, 0)
BENT = points((47, 8), (47.4, 9), (47, 10))


class Grid(unittest.TestCase):
    def test_nodes_do_not_depend_on_the_corridor(self):
        a = roadmap.grid_nodes(Corridor(BENT, 10))
        b = roadmap.grid_nodes(Corridor(points((46.9, 8.3), (47.5, 9.4)), 14))
        everywhere = {tuple(n) for n in roadmap.grid_nodes(Corridor(points((46, 7), (48.5, 11)), 50))}
        self.assertGreater(len(set(map(tuple, a)) & set(map(tuple, b))), 100)  # exactly equal
        shared = [n for n in map(tuple, a) if n in everywhere]
        self.assertGreater(len(shared), 100)

    def test_spacing_and_extent(self):
        for route in (BENT, points((70, 20), (70.5, 24)), points((-10, 179.6), (-10.4, -179.6))):
            corridor = Corridor(route, 10)
            nodes = roadmap.grid_nodes(corridor)
            vectors = unit_vectors(nodes[:, 0], nodes[:, 1])
            gaps = np.linalg.norm(vectors[:, None] - vectors, axis=2) * EARTH_NM
            np.fill_diagonal(gaps, np.inf)
            self.assertGreater(gaps.min(), 1.9)
            self.assertLess(np.median(gaps.min(axis=1)), 2.05)
            self.assertLessEqual(corridor.locate(vectors)[0].max(), 10)
            # One node per 4 square nm, over the length plus the rounded ends.
            area = corridor.length * 20 + np.pi * 100
            self.assertAlmostEqual(len(nodes) / (area / 4), 1, delta=.08)

    def test_distance_from_route(self):
        corridor = Corridor(points((0, 0), (0, 1)), 5)
        distance, station = corridor.locate(unit_vectors([0.05, 0, 0], [0.5, 1.1, -.05]))
        np.testing.assert_allclose(distance, [3, 6, 3], atol=.01)
        np.testing.assert_allclose(station, [30, 60, 0], atol=.05)


class Shape(unittest.TestCase):
    def test_outline_is_the_edge_of_the_corridor(self):
        for route in (BENT, points((47, 8), (47.4, 9), (47, 8.2)), points((10, 179.5), (10.3, -179.5), (10, -178.6))):
            shape = roadmap.corridor_shape(route, 10)
            corridor = Corridor(route, 10)
            self.assertEqual(len(shape["areas"]), 2)
            edge = np.array([p for line in shape["outline"] for p in line])
            distance, _ = corridor.locate(unit_vectors(edge[:, 0], edge[:, 1]))
            np.testing.assert_allclose(distance, 10, atol=.01)
            for ring in map(np.array, shape["areas"]):
                self.assertLessEqual(corridor.locate(unit_vectors(ring[:, 0], ring[:, 1]))[0].max(), 10.01)
                self.assertLess(np.abs(np.diff(ring, axis=0)).max(), .5)  # continuous
            self.assertLess(np.ptp(edge[:, 1]), 3)  # all on one copy of the world

    def test_rings_are_wound_the_same_way(self):
        signs = set()
        for ring in map(np.array, roadmap.corridor_shape(points((47, 8), (47.4, 9), (47, 8.2)), 10)["areas"]):
            y, x = ring.T - ring.mean(axis=0)[:, None]
            signs.add(np.sign(np.sum(x * np.roll(y, -1) - y * np.roll(x, -1))))
        self.assertEqual(len(signs), 1)


class Edges(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(5)
        self.fields = [field(rng.uniform(46.5, 47.8), rng.uniform(7.5, 10.5), int(rng.integers(0, 3000)))
                       for _ in range(15)]
        self.corridor = Corridor(BENT, 10)
        self.places = np.array([(47, 8), (47.1, 8.2), (47.35, 8.9), (47.3, 9.1), (47.1, 9.8), (47, 10)])
        chart = AltitudeMap(self.corridor, self.fields, PLANE)
        self.length, self.cost = finish(roadmap.build_edges(
            unit_vectors(self.places[:, 0], self.places[:, 1]), self.corridor, chart))

    def test_cost_is_the_integral_of_local_altitude(self):
        checked = 0
        for i, j in zip(*np.nonzero(np.isfinite(self.length))):
            a, b = Point("", *self.places[i]), Point("", *self.places[j])
            nm, course = distance_nm(a, b), true_course(a, b)
            self.assertAlmostEqual(self.length[i, j], nm, 2)
            along = np.linspace(0, nm, 400)
            altitude = [min(f["elev_ft"] + distance_nm(Point("", *project(a.lat, a.lon, course, s)),
                                                       Point("", f["lat"], f["lon"])) * FT_PER_NM / 10
                            for f in self.fields) for s in along]
            self.assertAlmostEqual(self.cost[i, j] / np.trapezoid(altitude, along), 1, delta=.01)
            checked += 1
        self.assertGreater(checked, 5)

    def test_edges_run_forwards_and_stay_inside(self):
        self.assertTrue(np.isinf(self.length[np.tril_indices(6)]).all())  # places are listed in route order
        self.assertTrue(np.isfinite(self.length[0, 1]))
        self.assertTrue(np.isinf(self.length[0, 5]))  # the straight line leaves the bent corridor

    def test_directions_point_along_the_flight(self):
        corridor = Corridor(points((0, 2), (0, 0)), 5)  # flown westwards
        west = corridor.directions()[60]
        self.assertGreater(west @ (corridor.vectors[70] - corridor.vectors[50]), 0)


class Search(unittest.TestCase):
    def test_against_every_possible_path(self):
        rng = np.random.default_rng(11)
        solved = 0
        for trial in range(60):
            n = 8
            place = np.sort(rng.uniform(0, 10, n)), rng.uniform(0, 4, n)
            length = np.full((n, n), np.inf)
            for i, j in itertools.combinations(range(n), 2):
                if rng.random() < .75:
                    length[i, j] = np.hypot(place[0][i] - place[0][j], place[1][i] - place[1][j])
            cost = length * rng.uniform(1, 10, (n, n))
            corrections, extra = trial % 4, (0, .05, .3)[trial % 3]
            paths = [(0, *middle, n - 1) for k in range(corrections + 1)
                     for middle in itertools.combinations(range(1, n - 1), k)]
            totals = [(sum(length[a, b] for a, b in zip(p, p[1:])), sum(cost[a, b] for a, b in zip(p, p[1:])))
                      for p in paths]
            shortest = min(t[0] for t in totals)
            found = roadmap.focal_search(length, cost, corrections, extra)
            if not np.isfinite(shortest):
                self.assertIsNone(found)
                continue
            best = min(t[1] for t in totals if t[0] <= shortest * (1 + extra) + 1e-3)
            self.assertLessEqual(len(found) - 2, corrections)
            self.assertAlmostEqual(sum(cost[a, b] for a, b in zip(found, found[1:])), best, 6)
            solved += 1
        self.assertGreater(solved, 30)


class WholePlan(unittest.TestCase):
    ROUTE = points((0, 0), (0, 1))

    def test_path_bends_towards_a_landing_field(self):
        fields = [field(0, 0), field(0, 1), field(.12, .5)]
        path, nodes = finish(roadmap.plan(self.ROUTE, fields, PLANE, 10, 3, .1))
        self.assertGreater(max(p.lat for p in path), .05)
        self.assertLessEqual(len(path) - 2, 3)
        self.assertEqual((path[0].lat, path[0].lon, path[-1].lon), (0, 0, 1))
        grid = {(round(a, 6), round(b, 6)) for a, b in nodes}
        self.assertTrue(all((round(p.lat, 6), round(p.lon, 6)) in grid for p in path[1:-1]))
        length = sum(distance_nm(a, b) for a, b in zip(path, path[1:]))
        self.assertLessEqual(length, distance_nm(*self.ROUTE) * 1.1 + .01)
        straight, _ = finish(roadmap.plan(self.ROUTE, fields, PLANE, 10, 0, .1))
        self.assertEqual(len(straight), 2)

    def test_no_detour_where_the_minimum_altitude_is_enough(self):
        # From (0, .5) the nearest field on the route is 30 nm away, which takes 18,228 ft.
        fields = [field(0, 0), field(0, 1), field(.12, .5)]
        def fly(floor):
            return finish(roadmap.plan(self.ROUTE, fields, PLANE, 10, 3, .1, floor))[0]
        self.assertGreater(len(fly(0)), 2)
        self.assertEqual(len(fly(20000)), 2)  # straight, without even a harmless turn
        # In between, it only goes as near as it must: no closer to the field than without a minimum.
        def nearest(path):
            samples = glide.sample_route(path)
            return min(distance_nm(Point("", s[0], s[1]), Point("", .12, .5)) for s in samples)
        self.assertGreater(nearest(fly(4000)), nearest(fly(0)) + .5)

    def test_edges_below_the_minimum_cost_the_same_per_mile(self):
        corridor = Corridor(self.ROUTE, 10)
        chart = AltitudeMap(corridor, [field(0, 0), field(0, 1), field(.12, .5)], PLANE)
        places = np.array([(0, 0), (.1, .3), (0, .5), (.1, .6), (0, 1)])
        length, cost = finish(roadmap.build_edges(unit_vectors(places[:, 0], places[:, 1]), corridor, chart, 30000))
        joined = np.isfinite(length)
        np.testing.assert_allclose(cost[joined], length[joined] * 30000, rtol=1e-5)

    def test_across_the_antimeridian(self):
        path, _ = finish(roadmap.plan(points((10, 179.5), (10, -179.5)), [field(10.1, 180)], PLANE, 8, 2, .1))
        self.assertTrue(all(abs(p.lon) > 179 for p in path))

    def test_every_waypoint_is_kept(self):
        fields = [field(47.1, 8.3), field(47.5, 9.3), field(47.05, 9.7, 500)]
        route = points((47, 8), (47.4, 9), (47.4, 9.01), (47, 10), (47, 8))  # a sharp turn, a tiny leg, a return
        path, nodes = finish(roadmap.plan(route, fields, PLANE, 8, 2, .1))
        kept = [i for i, p in enumerate(path) if p.kind != "turn"]
        self.assertEqual([path[i] for i in kept], route)
        self.assertGreater(len(path), len(route))
        for a, b, start, end in zip(route, route[1:], kept, kept[1:]):
            leg = path[start:end + 1]
            self.assertLessEqual(len(leg) - 2, 2)
            flown = sum(distance_nm(p, q) for p, q in zip(leg, leg[1:]))
            self.assertLessEqual(flown, distance_nm(a, b) * 1.1 + .01)
        self.assertEqual(len(nodes), len(set(map(tuple, nodes))))

    def test_never_a_higher_altitude_integral_than_the_straight_legs(self):
        rng = np.random.default_rng(2)
        for _ in range(6):
            fields = [field(rng.uniform(46.5, 48), rng.uniform(7.5, 10.5), int(rng.integers(0, 4000)))
                      for _ in range(12)]
            path, _ = finish(roadmap.plan(BENT, fields, PLANE, 6, 2, .1))
            safe, nominal = (finish(glide.calculate(p, fields, PLANE)) for p in (path, BENT))
            self.assertLessEqual(safe["average_ft"] * safe["length_nm"],
                                 nominal["average_ft"] * nominal["length_nm"] * 1.002)

    def test_refusals(self):
        with self.assertRaisesRegex(NoSafePath, "from 0 to 1 is too long"):
            finish(roadmap.plan(points((0, 0), (0, 30)), [field(0, 0)], PLANE, 10, 3, .1))
        with self.assertRaises(GlideError):
            finish(roadmap.plan(self.ROUTE, [], PLANE, 10, 3, .1))


def zone(floor, ceiling, *corners):
    """A class B zone from (lat, lon) corners."""
    return {"name": "", "floor_ft": floor, "ceiling_ft": ceiling, "rings": [[(lon, lat) for lat, lon in corners]]}


def box(floor, ceiling, south, west, north, east):
    return zone(floor, ceiling, (south, west), (north, west), (north, east), (south, east))


class AvoidClassB(unittest.TestCase):
    ROUTE = points((0, 0), (0, 1))
    FIELDS = [field(0, 0), field(0, 1), field(.12, .5)]  # the last one pulls the path north

    def fly(self, *zones, route=ROUTE, extra=.1):
        return finish(roadmap.plan(route, self.FIELDS, PLANE, 10, 3, extra, 0, list(zones)))[0]

    def in_zone(self, path, z):
        """nm of the path where the minimum glide altitude is inside the zone, looked at closely."""
        total = 0
        for a, b in zip(path, path[1:]):
            nm, course = distance_nm(a, b), true_course(a, b)
            for s in np.arange(.025, nm, .05):
                here = Point("", *project(a.lat, a.lon, course, s))
                low = min(f["elev_ft"] + distance_nm(here, Point("", f["lat"], f["lon"])) * FT_PER_NM / 10
                          for f in self.FIELDS)
                if z["floor_ft"] <= low <= z["ceiling_ft"] and airspace.inside(z, np.array([here.lat]), np.array([here.lon]))[0]:
                    total += .05
        return total

    def test_goes_around(self):
        free = self.fly()
        wall = box(0, 60000, .04, .35, .3, .65)  # north of the route, which itself stays clear of it
        self.assertGreater(self.in_zone(free, wall), 5)
        self.assertLess(self.in_zone(self.fly(wall), wall), .01)

    def test_below_and_above_are_fine(self):
        free = self.fly()
        for floor, ceiling in ((20000, 60000), (-10000, -1)):
            self.assertEqual(self.fly(box(floor, ceiling, .04, .35, .3, .65)), free)

    def test_only_the_altitude_on_the_way_counts(self):
        # Next to the northern field the path is low, so a zone from 8,000 ft only blocks further out.
        z = box(8000, 60000, .02, .1, .3, .9)
        path = self.fly(z)
        self.assertLess(self.in_zone(path, z), .01)
        self.assertGreater(max(p.lat for p in path), .05)

    def test_near_the_routes_own_class_b_is_exempt(self):
        everywhere = box(-10000, 60000, -1, -1, 1, 2)
        path = self.fly(everywhere)
        self.assertGreater(len(path), 2)  # still free to move within 2 nm
        self.assertLess(max(abs(s[0]) * 60 for s in glide.sample_route(path)), 2.1)
        # Leaving a class B departure: exempt near the route, avoided elsewhere.
        around = box(-10000, 60000, -.3, -.3, .3, .3)
        path = self.fly(around)
        for lat, lon, _ in glide.sample_route(path):
            if lon < .29:
                self.assertLess(abs(lat) * 60, 2.1)
        self.assertGreater(max(p.lat for p in path), .05)

    def test_the_leg_itself_is_always_possible(self):
        # Class B on both sides, close to a route that never enters it.
        both = box(0, 60000, .003, -1, 1, 2), box(0, 60000, -1, -1, -.003, 2)
        self.assertEqual(len(self.fly(*both)), 2)


    def test_random_zones_are_not_entered(self):
        rng = np.random.default_rng(3)
        bent = 0
        for _ in range(25):
            lat, lon = rng.uniform(.05, .12), rng.uniform(.15, .85)
            angles = np.sort(rng.uniform(0, 2 * np.pi, 7))
            size = rng.uniform(.01, .045, 7)  # stays clear of the route
            z = zone(rng.uniform(0, 9000), 60000, *zip(lat + size * np.sin(angles), lon + size * np.cos(angles)))
            path = self.fly(z)
            self.assertLess(self.in_zone(path, z), .11)  # grazing by about 100 m can happen
            bent += len(path) > 2
        self.assertGreater(bent, 15)


class AirspaceData(unittest.TestCase):
    def test_reduce(self):
        ring = [[lon, 10 + .3 * np.sin(np.radians(a))] for a in range(0, 361) for lon in [20 + .3 * np.cos(np.radians(a))]]
        item = {"icaoClass": 1, "name": "B", "geometry": {"type": "Polygon", "coordinates": [ring]},
                "lowerLimit": {"value": 0, "unit": 1, "referenceDatum": 0},
                "upperLimit": {"value": 125, "unit": 6, "referenceDatum": 2}}
        reduced = airspace.reduce_airspace(item)
        self.assertLess(reduced["floor_ft"], -5000)
        self.assertEqual(reduced["ceiling_ft"], 12500)
        self.assertLess(len(reduced["rings"][0]), 150)
        rng = np.random.default_rng(1)
        lat, lon = rng.uniform(9.6, 10.4, 2000), rng.uniform(19.6, 20.4, 2000)
        off = np.hypot(lat - 10, lon - 20) - .3
        clear = np.abs(off) > .0005
        np.testing.assert_array_equal(airspace.inside(reduced, lat, lon)[clear], (off < 0)[clear])
        self.assertIsNone(airspace.reduce_airspace(item | {"icaoClass": 2}))
        self.assertAlmostEqual(airspace.limit_ft({"value": 1000, "unit": 0, "referenceDatum": 1}, True), 3280.84, 1)

    def test_across_the_antimeridian(self):
        z = zone(0, 1, (-1, 179), (1, 179), (1, -179), (-1, -179))
        found = airspace.inside(z, np.zeros(4), np.array([178.5, 179.5, -179.5, -178.5]))
        self.assertEqual(found.tolist(), [False, True, True, False])


if __name__ == "__main__":
    unittest.main()

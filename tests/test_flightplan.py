"""Run with:  .venv\\Scripts\\python.exe -m unittest discover tests"""

import sys
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent / "reference"), str(Path(__file__).resolve().parent.parent)]

import flightplan as fp
from flightplan import PlanError, Point

WORLD = [
    Point("EDNY", 47.6713, 9.5114, "airport", "FRIEDRICHSHAFEN", "DE"),
    Point("LSZH", 47.4581, 8.5481, "airport", "ZURICH", "CH"),
    Point("ZUE", 47.5922, 8.8177, "vor", "ZURICH EAST", "CH", declination=3),
    Point("KATL", 33.6367, -84.4279, "airport", "ATLANTA", "US"),
    Point("KAGS", 33.3699, -81.9645, "airport", "AUGUSTA", "US"),
    Point("ATL", 33.6367, -84.4279, "airport", "ATLANTA", "US", declination=-5),
    Point("ATL", 36.5811, 26.3756, "ndb", "ASTYPALAIA", "GR"),
    Point("MCN", 32.6912, -83.6472, "vor", "MACON", "US"),
    Point("MCN", 32.6925, -83.6498, "airport", "MIDDLE GEORGIA", "US"),
    Point("S50", 47.3277, -122.2266, "airport", "AUBURN", "US"),
    Point("KBFI", 47.53, -122.3019, "airport", "BOEING FIELD", "US"),
    Point("KTIW", 47.2679, -122.5781, "airport", "TACOMA", "US"),
]


def lookup(ident):
    return [p for p in WORLD if p.ident == ident]


def load(text):
    return fp.load_plan(text, lookup)


def idents(plan):
    return [w["ident"] for w in plan["waypoints"]]


class RouteText(unittest.TestCase):
    def test_route_and_link_agree(self):
        text = "N0055A045 EDNY ZUE 4730N00930E LSZH"
        link = ("https://skyvector.com/?ll=47.5,9.5&chart=301&zoom=3"
                "&fpl=N0055A045%20EDNY%20ZUE%204730N00930E%20LSZH")
        for source in (text, link, text.lower()):
            plan = load(source)
            self.assertEqual(plan["route"], text)
            self.assertEqual(idents(plan), ["EDNY", "ZUE", "4730N00930E", "LSZH"])
            self.assertEqual(plan["warnings"], [])

    def test_link_without_a_speed(self):
        self.assertEqual(load("EDNY DCT LSZH")["route"], "EDNY LSZH")
        self.assertEqual(load("https://skyvector.com/?chart=301&fpl=%20EDNY%20LSZH")["route"], "EDNY LSZH")

    def test_speed_change_at_waypoint(self):
        plan = load("EDNY ZUE/N0090A065 LSZH")
        self.assertEqual(idents(plan), ["EDNY", "ZUE", "LSZH"])
        self.assertIn("ZUE/N0090A065", plan["route"])

    def test_coordinates(self):
        for token, expected in {
            "4730N00930E": (47.5, 9.5), "473015N0094530E": (47.504167, 9.758333),
            "4730.5N00930.5E": (47.508333, 9.508333), "3345S/15112W": (-33.75, -151.2),
            "33S151E": (-33, 151),
        }.items():
            got = fp.parse_coordinate(token)
            self.assertAlmostEqual(got[0], expected[0], 5)
            self.assertAlmostEqual(got[1], expected[1], 5)
        self.assertIsNone(fp.parse_coordinate("EDNY"))
        for bad in ("4730N930E", "4730N093E", "473000N00930E","4760N00930E", "9130N00930E", "4730N18130E"):
            with self.assertRaises(PlanError):
                fp.parse_coordinate(bad)

    def test_coordinate_round_trip(self):
        for lat, lon in ((47.5, 9.5), (-0.5, -0.25), (47.99999, 9.99999), (12.3456, -179.9999)):
            got = fp.parse_coordinate(fp.format_coordinate(lat, lon))
            self.assertAlmostEqual(got[0], lat, delta=1 / 7000)
            self.assertAlmostEqual(got[1], lon, delta=1 / 7000)

    def test_ambiguous_identifier_takes_the_nearby_one(self):
        plan = load("KATL MCN KAGS")
        self.assertEqual(plan["waypoints"][1]["name"], "MACON")
        self.assertEqual(load("ATL KAGS")["waypoints"][0]["country"], "US")

    def test_radial_is_magnetic(self):
        plan = load("KATL ATL090020 KAGS")
        a, b = plan["waypoints"][:2]
        self.assertAlmostEqual(b["leg"]["nm"], 20, 1)
        self.assertEqual(b["leg"]["course"], 85)

    def test_airway_is_reported_and_kept(self):
        plan = load("KATL MCN V5 KAGS")
        self.assertEqual(idents(plan), ["KATL", "MCN", "KAGS"])
        self.assertEqual(plan["route"], "KATL MCN V5 KAGS")
        self.assertIn("V5", plan["warnings"][0])

    def test_airfield_that_looks_like_an_airway(self):
        self.assertEqual(idents(load("KBFI S50 KTIW")), ["KBFI", "S50", "KTIW"])
        self.assertEqual(idents(load("S50 KTIW")), ["S50", "KTIW"])
        self.assertEqual(idents(load("KATL S50 KAGS")), ["KATL", "KAGS"])

    def test_unknown_waypoint_is_never_dropped_silently(self):
        plan = load("EDNY QQXZQ LSZH")
        self.assertIn("QQXZQ", plan["warnings"][0])
        self.assertIn("QQXZQ", plan["route"])

    def test_prefetch_covers_every_lookup(self):
        announced, asked = [], []

        def spy(ident):
            asked.append(ident)
            return lookup(ident)

        fp.load_plan("KATL ATL090020 MCN/N0090A065 V5 4730N00930E KAGS", spy, announced.extend)
        self.assertLessEqual(set(asked), set(announced))
        self.assertNotIn("4730N00930E", announced)

    def test_unusable_text(self):
        for bad in ("", "EDNY", "N0055A045", "https://skyvector.com/?ll=1,2", "NOPE NADA",
                    "http://[bad", " ".join(["EDNY"] * 300)):
            with self.assertRaises(PlanError, msg=bad):
                load(bad)


FPL_NS = "http://www8.garmin.com/xmlschemas/FlightPlan/v1"


def fpl(*waypoints):
    """A Garmin file with (identifier, type, lat, lon) waypoints."""
    table = "".join(
        f"<waypoint><identifier>{i}</identifier><type>{t}</type><country-code/><lat>{la}</lat>"
        f"<lon>{lo}</lon><comment/></waypoint>" for i, t, la, lo in waypoints)
    route = "".join(
        f"<route-point><waypoint-identifier>{i}</waypoint-identifier><waypoint-type>{t}</waypoint-type>"
        f"<waypoint-country-code/></route-point>" for i, t, _, _ in waypoints)
    return (f'<?xml version="1.0" encoding="utf-8"?><flight-plan xmlns="{FPL_NS}">'
            f"<waypoint-table>{table}</waypoint-table><route>{route}</route></flight-plan>")


class FplFiles(unittest.TestCase):
    def test_known_places_and_coordinates(self):
        plan = load(fpl(("EDNY", "AIRPORT", 47.6713, 9.5114), ("ZUE", "VOR", 47.5922, 8.8177),
                        ("WPT003", "USER WAYPOINT", 47.504167, 9.758333), ("LSZH", "AIRPORT", 47.4581, 8.5481)))
        self.assertEqual(plan["route"], "EDNY ZUE 473015N0094530E LSZH")
        self.assertEqual((plan["waypoints"][2]["lat"], plan["waypoints"][2]["lon"]), (47.504167, 9.758333))

    def test_same_waypoint_twice(self):
        ends = ("EDNY", "AIRPORT", 47.6713, 9.5114)
        self.assertEqual(idents(load(fpl(ends, ("ZUE", "VOR", 47.5922, 8.8177), ends))), ["EDNY", "ZUE", "EDNY"])

    def test_file_position_wins_over_a_same_named_place(self):
        plan = load(fpl(("KATL", "AIRPORT", 47.5, 9.5), ("LSZH", "AIRPORT", 47.4581, 8.5481)))
        self.assertEqual(plan["waypoints"][0]["lat"], 47.5)
        self.assertEqual(plan["route"], "4730N00930E LSZH")

    def test_user_waypoint_keeps_its_label(self):
        plan = load(fpl(("RIDGE", "USER WAYPOINT", 47.5, 9.5), ("LSZH", "AIRPORT", 47.4581, 8.5481)))
        self.assertEqual(idents(plan), ["RIDGE", "LSZH"])
        self.assertEqual(plan["route"], "4730N00930E LSZH")

    def test_unusable_files(self):
        for bad in ("<flight-plan", "<kml/>", "<flight-plan/>", '<!DOCTYPE x [<!ENTITY a "b">]><flight-plan/>',
                    fpl(("A1", "AIRPORT", "nan", 1), ("B1", "AIRPORT", 1, 1)),
                    "<flight-plan><route><route-point><waypoint-identifier>X</waypoint-identifier>"
                    "</route-point></route></flight-plan>"):
            with self.assertRaises(PlanError, msg=bad):
                load(bad)


class Geometry(unittest.TestCase):
    def test_path_is_continuous_across_the_antimeridian(self):
        path = load("40N170E 40N170W")["path"]
        self.assertGreater(len(path), 5)
        self.assertTrue(all(abs(a[1] - b[1]) < 5 for a, b in zip(path, path[1:])))
        self.assertAlmostEqual(path[-1][1], 190)


if __name__ == "__main__":
    unittest.main()

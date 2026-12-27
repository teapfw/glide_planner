"""Read, resolve and write flight plans using SkyVector's conventions.

SkyVector's native form is a line of text, also carried in its share links:

    N0055A045 EDNY ZUE 4730N00930E ATL090020 LSZH
    https://skyvector.com/?ll=...&chart=301&zoom=3&fpl=N0055A045%20EDNY%20...

i.e. an optional speed/altitude group, the departure, the route, the destination.
SkyVector exports plans as Garmin .fpl files, which can be read and written here.
"""

import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, urlsplit

MAX_TOKENS = 200
EARTH_NM = 3440.065
FPL_NS = "http://www8.garmin.com/xmlschemas/FlightPlan/v1"
FPL_TYPES = {"airport": "AIRPORT", "vor": "VOR", "ndb": "NDB", "fix": "INT", "user": "USER WAYPOINT"}

SPEED_ALT = re.compile(r"(?:[NK]\d{4}|M\d{3})(?:F\d{3}|A\d{3}|S\d{4}|M\d{4}|VFR)?")
COORD = re.compile(
    r"(\d{2})(?:(\d{2})(?:(\d{2})|(\.\d+))?)?([NS])/?"
    r"(\d{3})(?:(\d{2})(?:(\d{2})|(\.\d+))?)?([EW])"
)
RADIAL = re.compile(r"([A-Z]{2,5})(\d{3})(\d{3})")
AIRWAY = re.compile(r"[A-Z]{1,2}\d{1,3}[A-Z]?")
IDENT = re.compile(r"[A-Z0-9]{2,12}")

# When an identifier is shared, prefer the likelier kind unless it is much further away.
OFF_KIND_PENALTY_NM = 30


class PlanError(ValueError):
    """The plan cannot be read. The message is shown to the user."""


@dataclass(frozen=True)
class Point:
    ident: str
    lat: float
    lon: float
    kind: str = "user"  # airport, vor, ndb, fix or user
    name: str = ""
    country: str = ""
    declination: float = 0.0  # degrees, east positive
    token: str = ""  # how the point is written in route text


# --- Geometry -------------------------------------------------------------

def distance_nm(a: Point, b: Point) -> float:
    la, lb = math.radians(a.lat), math.radians(b.lat)
    h = (math.sin((lb - la) / 2) ** 2
         + math.cos(la) * math.cos(lb) * math.sin(math.radians(b.lon - a.lon) / 2) ** 2)
    return 2 * EARTH_NM * math.asin(min(1.0, math.sqrt(h)))


def true_course(a: Point, b: Point) -> float:
    la, lb, dl = math.radians(a.lat), math.radians(b.lat), math.radians(b.lon - a.lon)
    y = math.sin(dl) * math.cos(lb)
    x = math.cos(la) * math.sin(lb) - math.sin(la) * math.cos(lb) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360


def project(lat: float, lon: float, course: float, nm: float) -> tuple[float, float]:
    la, lo, c, d = math.radians(lat), math.radians(lon), math.radians(course), nm / EARTH_NM
    lb = math.asin(math.sin(la) * math.cos(d) + math.cos(la) * math.sin(d) * math.cos(c))
    dl = math.atan2(math.sin(c) * math.sin(d) * math.cos(la),
                    math.cos(d) - math.sin(la) * math.sin(lb))
    return math.degrees(lb), (math.degrees(lo + dl) + 180) % 360 - 180


def great_circle_path(points: list[Point]) -> list[list[float]]:
    """Points along the route, with longitudes unwrapped across the antimeridian."""
    path: list[list[float]] = []

    def add(lat, lon):
        if path:
            lon += 360 * round((path[-1][1] - lon) / 360)
        path.append([lat, lon])

    for i, point in enumerate(points):
        add(point.lat, point.lon)
        if i + 1 < len(points):
            nm, course = distance_nm(point, points[i + 1]), true_course(point, points[i + 1])
            steps = math.ceil(nm / 50)
            for step in range(1, steps):
                add(*project(point.lat, point.lon, course, nm * step / steps))
    return path


# --- Route text -----------------------------------------------------------

def parse_coordinate(token: str) -> tuple[float, float] | None:
    match = COORD.fullmatch(token)
    if not match:
        return None
    g = match.groups()
    if bool(g[1]) != bool(g[6]) or bool(g[2]) != bool(g[7]):
        raise PlanError(f"{token} is not a valid coordinate: write latitude and longitude the same "
                        "way, with three digits for degrees of longitude, such as 4730N00930E.")

    def degrees(deg, minutes, seconds, fraction):
        m = int(minutes or 0) + float(fraction or 0)
        s = int(seconds or 0)
        if m >= 60 or s >= 60:
            raise PlanError(f"{token} is not a valid coordinate: minutes and seconds must be below 60.")
        return int(deg) + m / 60 + s / 3600

    lat, lon = degrees(*g[0:4]), degrees(*g[5:9])
    if lat > 90 or lon > 180:
        raise PlanError(f"{token} is not a valid coordinate: it is off the globe.")
    return (-lat if g[4] == "S" else lat), (-lon if g[9] == "W" else lon)


def format_coordinate(lat: float, lon: float) -> str:
    """DDMMN/DDDMMW, adding seconds only when the point needs them."""
    parts = [divmod(round(abs(v) * 3600), 3600) for v in (lat, lon)]
    seconds = any(rest % 60 for _, rest in parts)
    out = ""
    for (deg, rest), width, hemisphere in zip(
        parts, (2, 3), ("S" if lat < 0 else "N", "W" if lon < 0 else "E")
    ):
        out += f"{deg:0{width}d}{rest // 60:02d}"
        out += (f"{rest % 60:02d}" if seconds else "") + hemisphere
    return out


def split_route(text: str) -> tuple[str, list[str]]:
    """Return (speed/altitude group, route tokens) from route text or a SkyVector link."""
    text = text.strip()
    if re.match(r"(https?://|(www\.)?skyvector\.com)", text, re.I):
        if "://" not in text:
            text = "https://" + text
        try:
            text = parse_qs(urlsplit(text).query).get("fpl", [""])[0]
        except ValueError:
            text = ""
        if not text.strip():
            raise PlanError("That link has no flight plan in it (no fpl= part).")
    tokens = re.split(r"[\s,]+", text.upper().strip(" \t\r\n,"))
    tokens = [t for t in tokens if t]
    group = tokens.pop(0) if tokens and SPEED_ALT.fullmatch(tokens[0]) else ""
    tokens = [t for t in tokens if t != "DCT"]
    if len(tokens) > MAX_TOKENS:
        raise PlanError(f"That plan has too many waypoints (the limit is {MAX_TOKENS}).")
    if not tokens:
        raise PlanError("Enter at least a departure and a destination.")
    return group, tokens


def candidates(token: str, lookup) -> list[Point]:
    """Every place a route token could mean."""
    # "WPT/N0090A065" is a speed or level change at WPT.
    ident, slash, change = token.partition("/")
    if slash and SPEED_ALT.fullmatch(change):
        return [replace(p, token=token) for p in candidates(ident, lookup)]

    position = parse_coordinate(token)
    if position:
        return [Point(token, *position, token=token)]
    if not IDENT.fullmatch(token):
        return []
    found = [replace(p, token=token) for p in lookup(token)]
    radial = RADIAL.fullmatch(token)
    if not found and radial and int(radial[2]) <= 360:
        # Radials are magnetic.
        for base in lookup(radial[1]):
            lat, lon = project(base.lat, base.lon, int(radial[2]) + base.declination, int(radial[3]))
            found.append(Point(token, lat, lon, token=token, country=base.country,
                               name=f"{int(radial[3])} nm on the {radial[2]} radial of {base.name}"))
    return found


def choose(options: list[list[Point]]) -> list[Point]:
    """Pick one candidate per waypoint so that the whole route is shortest."""
    if not options:
        return []

    def penalty(i, p):
        usual = ("airport", "user") if i in (0, len(options) - 1) else ("vor", "ndb", "fix", "user")
        return 0 if p.kind in usual else OFF_KIND_PENALTY_NM

    best = [(penalty(0, p), [p]) for p in options[0]]
    for i, points in enumerate(options[1:], 1):
        best = [
            min(((cost + distance_nm(route[-1], p) + penalty(i, p), route + [p])
                 for cost, route in best), key=lambda item: item[0])
            for p in points
        ]
    return min(best, key=lambda item: item[0])[1]


def resolve(tokens: list[str], lookup) -> tuple[list[Point], list[str]]:
    """Return (points, warnings)."""
    warnings, options, airways = [], [], []
    for i, token in enumerate(tokens):
        found = candidates(token, lookup)
        if AIRWAY.fullmatch(token) and 0 < i < len(tokens) - 1:
            # Some small airfields look like airways (S50, N07). Believe the airfield
            # only if it lies roughly between its neighbours.
            before = options[-1] if options else []
            after = candidates(tokens[i + 1], lookup)
            found = [
                p for p in found
                if any(distance_nm(a, p) + distance_nm(p, b) <= 1.5 * distance_nm(a, b) + 20
                       for a in before for b in after)
            ]
            if not found:
                airways.append(token)
                continue
            warnings.append(f"{token} was read as {found[0].name}, not as an airway.")
        if found:
            options.append(found)
        else:
            warnings.append(f"{token} was not found in OpenAIP, so it is missing from the route on "
                            "the map. Use a coordinate instead, such as 4730N00930E.")
    if airways:
        warnings.append(f"OpenAIP has no airway data. {', '.join(airways)}: drawn as a direct leg.")
    return choose(options), warnings


# --- Files ----------------------------------------------------------------

def _local(element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _child_text(element, name: str) -> str:
    return next(((c.text or "").strip() for c in element if _local(c) == name), "")


def _file_point(ident: str, kind: str, lat: str, lon: str, name: str) -> Point:
    try:
        la, lo = float(lat), float(lon)
    except (TypeError, ValueError):
        raise PlanError(f"Waypoint {ident or '?'} in that file has no valid position.") from None
    if not (abs(la) <= 90 and abs(lo) <= 180):  # also rejects NaN
        raise PlanError(f"Waypoint {ident or '?'} in that file has no valid position.")
    kinds = {garmin: ours for ours, garmin in FPL_TYPES.items()}
    return Point(ident[:40], la, lo, kind=kinds.get(kind, "user"), name=name[:80])


def parse_file(text: str) -> list[Point]:
    """Waypoints from a Garmin .fpl file, in route order."""
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.I):
        raise PlanError("That file is not a plain .fpl flight plan.")
    try:
        root = ET.fromstring(text.lstrip("\ufeff \t\r\n").encode())
    except (ET.ParseError, ValueError):
        raise PlanError("That file is damaged or is not a .fpl flight plan.") from None

    if _local(root) != "flight-plan":
        raise PlanError("That file is not a .fpl flight plan.")
    points = []
    table = {}
    for w in root.iter():
        if _local(w) == "waypoint":
            ident = _child_text(w, "identifier")
            key = (ident, _child_text(w, "type"), _child_text(w, "country-code"))
            table[key] = _file_point(ident, key[1], _child_text(w, "lat"), _child_text(w, "lon"),
                                     _child_text(w, "comment"))
    for r in root.iter():
        if _local(r) == "route-point":
            key = tuple(_child_text(r, f"waypoint-{n}") for n in ("identifier", "type", "country-code"))
            match = table.get(key) or next((p for k, p in table.items() if k[0] == key[0]), None)
            if not match:
                raise PlanError(f"The route in that file uses {key[0]}, which it does not define.")
            points.append(match)

    if not points:
        raise PlanError("That file has no route in it.")
    if len(points) > MAX_TOKENS:
        raise PlanError(f"That plan has too many waypoints (the limit is {MAX_TOKENS}).")
    return points


def match_file_points(points: list[Point], lookup) -> list[Point]:
    """Keep the file's positions, but name points OpenAIP knows so they export by name."""
    matched = []
    for p in points:
        ident = p.ident.upper()
        known = [k for k in lookup(ident) if distance_nm(k, p) < 3] if p.kind != "user" else []
        if known:
            near = min(known, key=lambda k: distance_nm(k, p))
            matched.append(replace(near, lat=p.lat, lon=p.lon, token=ident))
        else:
            coordinate = format_coordinate(p.lat, p.lon)
            matched.append(replace(p, ident=p.ident or coordinate, token=coordinate))
    return matched


def garmin_names(points: list[Point]) -> list[tuple[str, str]]:
    """A unique (identifier, type) per place. Garmin allows 12 letters and digits."""
    used: dict[tuple[str, str], tuple[float, float]] = {}
    names = []
    for i, p in enumerate(points, 1):
        key = (p.ident.upper(), FPL_TYPES[p.kind])
        place = (p.lat, p.lon)
        if not IDENT.fullmatch(key[0]) or used.get(key, place) != place:
            key = (f"WPT{i:03d}", "USER WAYPOINT")
        used[key] = place
        names.append(key)
    return names


def _xml(root) -> str:
    ET.indent(root)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def _add(parent, tag: str, text: str = "", **attributes):
    child = ET.SubElement(parent, tag, attributes)
    child.text = text or None
    return child


def to_fpl(points: list[Point], title: str) -> str:
    root = ET.Element("flight-plan", xmlns=FPL_NS)
    _add(root, "created", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    table, route = _add(root, "waypoint-table"), ET.Element("route")
    # Garmin allows only capitals, digits, spaces and slashes in a route name.
    _add(route, "route-name", re.sub(r"[^A-Z0-9 /]", "", title.upper())[:25])
    _add(route, "flight-plan-index", "1")
    seen = set()
    for p, (ident, kind) in zip(points, garmin_names(points)):
        if (ident, kind) not in seen:
            seen.add((ident, kind))
            w = _add(table, "waypoint")
            for tag, value in (("identifier", ident), ("type", kind), ("country-code", ""),
                               ("lat", f"{p.lat:.6f}"), ("lon", f"{p.lon:.6f}"), ("comment", "")):
                _add(w, tag, value)
        r = _add(route, "route-point")
        for tag, value in (("identifier", ident), ("type", kind), ("country-code", "")):
            _add(r, f"waypoint-{tag}", value)
    root.append(route)
    return _xml(root)


# --- Whole plan -----------------------------------------------------------

def idents_in(tokens: list[str]) -> list[str]:
    """The identifiers that resolving these tokens may look up."""
    idents = {}
    for token in (t.partition("/")[0] for t in tokens):
        if IDENT.fullmatch(token) and not COORD.fullmatch(token):
            idents[token] = None
            if radial := RADIAL.fullmatch(token):
                idents[radial[1]] = None
    return list(idents)


def load_plan(text: str, lookup, prefetch=lambda idents: None) -> dict:
    """Read any supported form and return everything the web page needs.

    lookup(ident) returns the Points an identifier can refer to. prefetch(idents) is
    told which ones are coming, so they can be fetched together.
    """
    if text.lstrip("\ufeff \t\r\n").startswith("<"):
        group, warnings = "", []
        points = parse_file(text)
        prefetch(idents_in([p.ident.upper() for p in points if p.kind != "user"]))
        points = match_file_points(points, lookup)
        tokens = [p.token for p in points]
    else:
        group, tokens = split_route(text)
        prefetch(idents_in(tokens))
        points, warnings = resolve(tokens, lookup)
    if len(points) < 2:
        raise PlanError(" ".join(["A plan needs at least two waypoints that can be placed on the map.",
                                  *warnings]))

    legs = [None] + [
        {"nm": round(distance_nm(a, b), 1), "course": round(true_course(a, b)) % 360}
        for a, b in zip(points, points[1:])
    ]
    title = f"{points[0].ident} {points[-1].ident}"
    # As SkyVector does, leave the first field blank when no speed or altitude is set.
    route = f"{group} {' '.join(tokens)}"
    middle = great_circle_path(points)
    lat, lon = middle[len(middle) // 2]
    return {
        "route": route.strip(),
        "link": (f"https://skyvector.com/?ll={lat:.5f},{(lon + 180) % 360 - 180:.5f}"
                 f"&chart=301&zoom=5&fpl={quote(route)}"),
        "title": title,
        "waypoints": [
            {"ident": p.ident, "name": p.name, "kind": p.kind, "country": p.country,
             "lat": p.lat, "lon": p.lon, "leg": leg}
            for p, leg in zip(points, legs)
        ],
        "path": middle,
        "total_nm": round(sum(distance_nm(a, b) for a, b in zip(points, points[1:])), 1),
        "warnings": warnings,
        "fpl": to_fpl(points, title),
    }

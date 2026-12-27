"""Class B airspace from OpenAIP, reduced to what the path planner needs to avoid it."""

import numpy as np

FIELDS = "name,icaoClass,geometry,lowerLimit,upperLimit"
CLASS_B = 1  # OpenAIP's code for it
FEET_PER_UNIT = {0: 1 / 0.3048, 1: 1.0, 6: 100.0}  # metres, feet, flight levels
GROUND = 0  # reference datum
SURFACE_FT, UNLIMITED_FT = -10_000.0, 100_000.0
TOLERANCE_DEG = 0.0002  # outlines may move by this much (about 20 m) when they are simplified


def limit_ft(limit: dict, lower: bool) -> float:
    """A vertical limit in ft above sea level. Heights above ground are read the cautious way."""
    value = limit["value"] * FEET_PER_UNIT[limit["unit"]]
    if limit.get("referenceDatum") != GROUND:
        return value
    if lower:  # the ground is seldom below sea level, so the limit is at least this high
        return value if value > 0 else SURFACE_FT
    return UNLIMITED_FT


def simplify(ring: list) -> list:
    """The ring with fewer points, by the Douglas-Peucker method."""
    points = np.asarray(ring, float)[:, :2]
    keep = np.zeros(len(points), bool)
    # A closed ring starts and ends at one place, so split it at the point furthest from there.
    far = int(np.argmax(np.linalg.norm(points - points[0], axis=1)))
    keep[[0, far, -1]] = True
    work = [(0, far), (far, len(points) - 1)]
    while work:
        a, b = work.pop()
        if b - a < 2:
            continue
        line, offset = points[b] - points[a], points[a + 1:b] - points[a]
        size = line @ line
        t = np.clip(offset @ line / size, 0, 1) if size else np.zeros(len(offset))
        away = np.linalg.norm(offset - t[:, None] * line, axis=1)
        worst = int(np.argmax(away))
        if away[worst] > TOLERANCE_DEG:
            middle = a + 1 + worst
            keep[middle] = True
            work += [(a, middle), (middle, b)]
    return points[keep].round(5).tolist()


def reduce_airspace(item: dict) -> dict | None:
    """The useful parts of an OpenAIP airspace, or None if it is not class B."""
    if item.get("icaoClass") != CLASS_B:
        return None
    shape = item["geometry"]
    polygons = shape["coordinates"] if shape["type"] == "MultiPolygon" else [shape["coordinates"]]
    return {
        "name": item.get("name") or "",
        "floor_ft": limit_ft(item["lowerLimit"], lower=True),
        "ceiling_ft": limit_ft(item["upperLimit"], lower=False),
        "rings": [simplify(ring) for polygon in polygons for ring in polygon],  # (lon, lat)
    }


def inside(zone: dict, lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    """Whether each place is within the zone's outline, whatever its altitude."""
    result = np.zeros(len(lat), bool)
    for ring in zone["rings"]:
        x, y = np.asarray(ring, float).T
        x = np.unwrap(x, period=360)
        middle = (x.min() + x.max()) / 2
        at = lon - 360 * np.round((lon - middle) / 360)  # the copy of the world the ring is on
        near = np.flatnonzero((lat >= y.min()) & (lat <= y.max()) & (at >= x.min()) & (at <= x.max()))
        if not len(near):
            continue
        px, py = at[near], lat[near]
        odd = np.zeros(len(near), bool)
        for x1, y1, x2, y2 in zip(x, y, np.roll(x, -1), np.roll(y, -1)):
            if y1 != y2:
                odd ^= ((y1 > py) != (y2 > py)) & (px < x1 + (py - y1) * (x2 - x1) / (y2 - y1))
        result[near] ^= odd  # a ring inside another is a hole
    return result

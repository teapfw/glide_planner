"""Find the lowest cruise altitude that always leaves a landing field within gliding range.

The route is cut into stretches of at most 1 nm. A stretch is covered when one field can
be reached from both of its ends. In still air the area that can reach a field is a circle,
so everything between the two ends can reach it too: there are no gaps between the marks.

Assumes still air, level cruise and no terrain in the way. The field counts as reached when
the glide arrives at its elevation, so the safety factor is the only margin.
"""

import math
from dataclasses import dataclass

import numpy as np

from flightplan import EARTH_NM, Point, distance_nm, project, true_course

FT_PER_NM = 1852 / 0.3048
MAX_ALTITUDE_FT = 60_000
MAX_ROUTE_NM = 10_000
STEP_NM = 1.0
PEAK_SHARE = 0.1  # part of the distance that is marked as needing the most altitude


class GlideError(ValueError):
    """There is no answer. The message is shown to the user."""


@dataclass(frozen=True)
class Aircraft:
    glide_ratio: float
    landing_ft: float
    unpaved_ok: bool
    safety_percent: float

    @property
    def safe_ratio(self) -> float:
        return self.glide_ratio * (1 - self.safety_percent / 100)

    def runway(self, airport: dict) -> tuple[int, str]:
        """The longest runway this aircraft may use, as (feet, surface)."""
        if self.unpaved_ok and airport["unpaved_ft"] > airport["paved_ft"]:
            return airport["unpaved_ft"], "unpaved"
        return airport["paved_ft"], "paved"


def sample_route(points: list[Point]) -> list[tuple[float, float, float]]:
    """(lat, lon, nm along the route) every 1 nm along each leg, and at every waypoint."""
    total = sum(distance_nm(a, b) for a, b in zip(points, points[1:]))
    if total > MAX_ROUTE_NM:
        raise GlideError(f"That route is too long (the limit is {MAX_ROUTE_NM:,} nm).")
    samples = [(points[0].lat, points[0].lon, 0.0)]

    def add(lat, lon, along):
        lon += 360 * round((samples[-1][1] - lon) / 360)  # continuous over the antimeridian
        samples.append((lat, lon, along))

    start = 0.0
    for a, b in zip(points, points[1:]):
        nm, course = distance_nm(a, b), true_course(a, b)
        if nm < 1e-6:
            continue
        for step in range(1, math.ceil(nm / STEP_NM)):
            add(*project(a.lat, a.lon, course, step * STEP_NM), start + step * STEP_NM)
        start += nm
        add(b.lat, b.lon, start)
    if len(samples) < 2:
        raise GlideError("The route has no length.")
    return samples


def unit_vectors(lat, lon) -> np.ndarray:
    lat, lon = np.radians(lat), np.radians(lon)
    return np.stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)], axis=-1)


def usable_fields(airports: list[dict], aircraft: Aircraft) -> list[dict]:
    """The airports this aircraft can land at, from lowest to highest."""
    fields = sorted((a for a in airports if aircraft.runway(a)[0] >= aircraft.landing_ft),
                    key=lambda a: a["elev_ft"])
    if not fields:
        raise GlideError("No airport in OpenAIP meets these landing requirements.")
    return fields


def highest_parts(along, altitude, share: float = PEAK_SHARE) -> dict:
    """The `share` of the distance with the highest altitude, which runs straight between samples.

    Returns {"above_ft": the altitude all of it is above, "spans": [[from nm, to nm], ...]}.
    """
    along, altitude = np.asarray(along, float), np.asarray(altitude, float)
    start, end = altitude[:-1], altitude[1:]
    lowest, highest = np.minimum(start, end), np.maximum(start, end)
    rise = np.maximum(highest - lowest, 1e-9)

    def part_above(level):
        """How much of each stretch is above the level, from 0 to 1."""
        return np.clip((highest - level) / rise, 0, 1)

    low, high = altitude.min(), altitude.max()
    for _ in range(60):
        level = (low + high) / 2
        if part_above(level) @ np.diff(along) > share * along[-1]:
            low = level
        else:
            high = level
    spans = []
    for i, part in enumerate(part_above(high)):
        if part <= 0:
            continue
        nm = part * (along[i + 1] - along[i])
        # The part above is at the higher end of the stretch.
        span = [along[i], along[i] + nm] if start[i] > end[i] else [along[i + 1] - nm, along[i + 1]]
        if spans and span[0] - spans[-1][1] < 1e-6:
            spans[-1][1] = float(span[1])
        else:
            spans.append([float(v) for v in span])
    return {"above_ft": float(high), "spans": spans}


def calculate(points: list[Point], airports: list[dict], aircraft: Aircraft, floor_ft: float = -math.inf):
    """Generator that returns the result, yielding (stage, done, total) as it goes.

    `floor_ft` is the minimum flight plan altitude: no altitude in the result is below it.
    """
    samples = sample_route(points)
    fields = usable_fields(airports, aircraft)
    elevations = np.array([a["elev_ft"] for a in fields], float)
    where = unit_vectors([a["lat"] for a in fields], [a["lon"] for a in fields])
    route = unit_vectors([s[0] for s in samples], [s[1] for s in samples])

    # For each stretch list the fields worth considering: one that is both further away and
    # no lower than another can never be the nearest reachable field. Fields are sorted from
    # low to high, so those are the ones no closer than some field before them.
    stretches = len(samples) - 1
    options, starts, count = [], [], 0
    per_nm = FT_PER_NM / aircraft.safe_ratio

    def local_altitude(cosines):
        return float((elevations + np.arccos(np.clip(cosines, -1, 1)) * EARTH_NM * per_nm).min())

    before = where @ route[0]  # cosine of the angle to each field: larger is closer
    local = [local_altitude(before)]
    for i in range(stretches):
        after = where @ route[i + 1]
        closeness = np.minimum(before, after)  # from whichever end is further away
        closest_so_far = np.maximum.accumulate(closeness)
        keep = np.flatnonzero(np.append(True, closeness[1:] > closest_so_far[:-1]))
        options.append((keep, np.arccos(np.clip(closeness[keep], -1, 1)) * EARTH_NM))
        starts.append(count)
        count += len(keep)
        local.append(local_altitude(after))
        before = after
        if i % 25 == 0 or i == stretches - 1:
            yield "route", i + 1, stretches
    field = np.concatenate([o[0] for o in options])
    distance = np.concatenate([o[1] for o in options])
    needed = elevations[field] + distance * per_nm
    order = np.arange(count)

    def nearest_reachable(altitude: float) -> np.ndarray:
        """For each stretch, the option for its nearest reachable field, or -1."""
        # Within a stretch the options run from far to near, so the last one is nearest.
        return np.maximum.reduceat(np.where(needed <= altitude, order, -1), starts)

    chosen = nearest_reachable(MAX_ALTITUDE_FT)
    if (chosen < 0).any():
        gap = np.flatnonzero(chosen < 0)
        raise GlideError(
            f"No suitable landing field is within reach at some points, even from {MAX_ALTITUDE_FT:,} ft. "
            f"The first is {samples[gap[0]][2]:.0f} nm along the route."
        )

    # Binary search to the foot: `low` never works or is not allowed, `high` always does.
    low, high = math.ceil(max(elevations[0], floor_ft)) - 1, MAX_ALTITUDE_FT
    steps, expected = 0, math.ceil(math.log2(high - low))
    while high - low > 1:
        middle = (low + high) // 2
        attempt = nearest_reachable(middle)
        if (attempt < 0).any():
            low = middle
        else:
            high, chosen = middle, attempt
        steps += 1
        yield "search", steps, max(steps, expected)

    # The stretch that sets the altitude is the one whose cheapest option costs the most.
    cheapest = np.minimum.reduceat(needed, starts)
    limit = int(np.argmax(cheapest))
    local = np.maximum(local, floor_ft)
    used, assigned = {}, []
    for option in chosen:
        assigned.append(used.setdefault(int(field[option]), len(used)))

    landing = []
    for index in used:
        a = fields[index]
        runway, surface = aircraft.runway(a)
        landing.append({k: a[k] for k in ("ident", "name", "country", "lat", "lon", "elev_ft", "private")}
                       | {"runway_ft": runway, "surface": surface})
    spans = []
    for i, airport in enumerate(assigned):
        if spans and spans[-1]["airport"] == airport:
            spans[-1]["to_nm"] = samples[i + 1][2]
        else:
            spans.append({"airport": airport, "from_nm": samples[i][2], "to_nm": samples[i + 1][2]})
    return {
        "altitude_ft": high,
        "safe_ratio": aircraft.safe_ratio,
        "samples": samples,
        "turns": [(p.lat, p.lon) for p in points if p.kind == "turn"],
        "length_nm": samples[-1][2],
        # Mean over distance of the lowest allowed altitude at each point.
        "average_ft": float(np.trapezoid(local, [s[2] for s in samples]) / samples[-1][2]),
        "peaks": highest_parts([s[2] for s in samples], local),
        "assigned": assigned,  # index into airports for each stretch between two samples
        "airports": landing,
        "spans": spans,
        "limit": {"airport": assigned[limit], "at_nm": samples[limit][2],
                  "distance_nm": float(distance[chosen[limit]]),
                  # What the landing fields alone ask for, and whether the minimum decides instead.
                  "needed_ft": float(cheapest[limit]), "by_floor": bool(cheapest[limit] <= floor_ft)},
    }

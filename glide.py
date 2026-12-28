"""Find the lowest cruise altitude that always leaves a landing field within gliding range.

The route is cut into stretches of at most 1 nm. A stretch is covered when one field can
be reached from both of its ends. In still air the area that can reach a field is a circle,
so everything between the two ends can reach it too: there are no gaps between the marks.
With wind it is close to an ellipse, for which the same holds.

Assumes level cruise and no terrain in the way, and still air unless given a winds.Flight. The field counts as reached when
the glide arrives at its elevation, so the safety factor is the only margin.
"""

import math
from dataclasses import dataclass

import numpy as np

import winds
from flightplan import EARTH_NM, Point, distance_nm, project, true_course

FT_PER_NM = 1852 / 0.3048
MAX_ALTITUDE_FT = 60_000
MAX_ROUTE_NM = 10_000
STEP_NM = 1.0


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


def offsets(lat, lon, where: np.ndarray, cosines: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(east, north) in nm from places to unit vectors, given the cosine of the angle to each."""
    lat, lon = np.radians(lat), np.radians(lon)
    x, y, z = where.T
    east = y * np.cos(lon) - x * np.sin(lon)
    north = z * np.cos(lat) - np.sin(lat) * (x * np.cos(lon) + y * np.sin(lon))
    nm = np.arccos(np.clip(cosines, -1, 1)) * EARTH_NM
    scale = nm / np.maximum(np.hypot(east, north), 1e-12)
    return east * scale, north * scale


def calculate(points: list[Point], airports: list[dict], aircraft: Aircraft, floor_ft: float = -math.inf,
              flight: "winds.Flight | None" = None):
    """Generator that returns the result, yielding (stage, done, total) as it goes.

    `floor_ft` is the minimum flight plan altitude: no altitude in the result is below it.
    With a flight, glides drift with the wind forecast for the time each place is passed.
    """
    samples = sample_route(points)
    fields = usable_fields(airports, aircraft)
    elevations = np.array([a["elev_ft"] for a in fields], float)
    where = unit_vectors([a["lat"] for a in fields], [a["lon"] for a in fields])
    route = unit_vectors([s[0] for s in samples], [s[1] for s in samples])

    per_nm = FT_PER_NM / aircraft.safe_ratio
    if flight:
        hours = flight.hours(samples)
        tables = flight.tables([p[0] for p in samples], [p[1] for p in samples], hours, aircraft.safe_ratio)
        most = 1 + winds.strength(tables, aircraft.safe_ratio)[-1]

    def reach(i):
        """(nm to every field, altitude in ft needed to glide there) from one sample."""
        cosines = where @ route[i]
        nm = np.arccos(np.clip(cosines, -1, 1)) * EARTH_NM
        if not flight:
            return nm, elevations + nm * per_nm
        need = np.full(len(nm), np.inf)
        # Not even the strongest tailwind brings the others into reach.
        near = np.flatnonzero(elevations + nm * per_nm / most <= MAX_ALTITUDE_FT)
        east, north = offsets(samples[i][0], samples[i][1], where[near], cosines[near])
        need[near] = winds.glide_altitudes(tables[i:i + 1], np.zeros(len(near), int), east, north,
                                           elevations[near], aircraft.safe_ratio)
        return nm, need

    # For each stretch list the fields worth considering, from far to near: one that is both
    # further away and needs no less altitude than another is never the nearest in reach.
    stretches = len(samples) - 1
    options, starts, count = [], [], 0
    nm_before, before = reach(0)
    local = [float(before.min())]
    for i in range(stretches):
        nm_after, after = reach(i + 1)
        need = np.maximum(before, after)  # from whichever end needs more
        near = np.flatnonzero(need <= MAX_ALTITUDE_FT)
        if not len(near):
            raise GlideError(
                f"No suitable landing field is within reach at some points, even from {MAX_ALTITUDE_FT:,} ft. "
                f"The first is {samples[i][2]:.0f} nm along the route."
            )
        nm = np.maximum(nm_before, nm_after)
        near = near[np.lexsort((need[near], nm[near]))]
        best_so_far = np.minimum.accumulate(need[near])
        keep = near[np.append(True, need[near][1:] < best_so_far[:-1])][::-1]
        options.append((keep, nm[keep], need[keep]))
        starts.append(count)
        count += len(keep)
        local.append(float(after.min()))
        nm_before, before = nm_after, after
        if i % 25 == 0 or i == stretches - 1:
            yield "route", i + 1, stretches
    field = np.concatenate([o[0] for o in options])
    distance = np.concatenate([o[1] for o in options])
    needed = np.concatenate([o[2] for o in options])
    order = np.arange(count)

    def nearest_reachable(altitude: float) -> np.ndarray:
        """For each stretch, the option for its nearest reachable field, or -1."""
        # Within a stretch the options run from far to near, so the last one is nearest.
        return np.maximum.reduceat(np.where(needed <= altitude, order, -1), starts)

    chosen = nearest_reachable(MAX_ALTITUDE_FT)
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
    used, assigned = {}, []
    for option in chosen:
        assigned.append(used.setdefault(int(field[option]), len(used)))

    # What the map needs to do the same for any other altitude: the options of each stretch,
    # from the least altitude needed to the most.
    choices = [[[used.setdefault(int(k), len(used)), round(float(ask), 1)] for k, ask in zip(keep, asks)]
               for keep, _, asks in options]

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
    result = {
        "altitude_ft": high,
        "safe_ratio": aircraft.safe_ratio,
        "samples": samples,
        "turns": [(p.lat, p.lon) for p in points if p.kind == "turn"],
        "length_nm": samples[-1][2],
        # Mean over distance of the lowest allowed altitude at each point.
        "average_ft": float(np.trapezoid(np.maximum(local, floor_ft), [s[2] for s in samples]) / samples[-1][2]),
        "local_ft": [round(v, 1) for v in local],  # lowest altitude with a field in reach, at each sample
        "choices": choices,  # [index into airports, altitude needed] for each stretch
        "assigned": assigned,  # index into airports for each stretch between two samples
        "airports": landing,  # the assigned ones first
        "spans": spans,
        "limit": {"airport": assigned[limit], "at_nm": samples[limit][2],
                  "distance_nm": float(distance[chosen[limit]]),
                  # What the landing fields alone ask for, and whether the minimum decides instead.
                  "needed_ft": float(cheapest[limit]), "by_floor": bool(cheapest[limit] <= floor_ft)},
    }
    if flight:
        east, north = flight.forecast.wind_at([p[0] for p in samples], [p[1] for p in samples], hours, high).T
        speed = np.hypot(east, north)
        result["wind"] = {
            # Minutes since departure at each sample, for each cruise altitude; None if too windy to fly.
            "times_ft": list(winds.TIMES_FT),
            "minutes": [None if times is None else times.round(2).tolist()
                        for times in (flight.minutes(samples, ft) for ft in winds.TIMES_FT)],
            "from_kt": round(float(speed.min())), "to_kt": round(float(speed.max())),
            "levels": winds.LEVELS.tolist(),
            "tables": [[float(f"{v:.6g}") for v in table.ravel()] for table in tables],
        }
    return result

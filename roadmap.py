"""Plan a "safe" path near the nominal route that spends little distance where a high
altitude is needed to keep a landing field in gliding range.

Each leg between two waypoints is planned by itself, so the path passes every waypoint:

1. A corridor surrounds the leg.
2. Its nodes come from one fixed worldwide grid, so a node never moves between runs.
3. An edge joins two nodes if it runs forwards along the leg and stays in the corridor.
4. Focal search finds a path. The first cost is length. The second is the local minimum
   cruise altitude integrated over distance. The state counts the course corrections used.

"Local minimum altitude" is the lowest altitude at one point from which a suitable field can
be reached: the least of (field elevation + distance / glide ratio) over all fields. It counts
as no lower than the minimum flight plan altitude. Below that altitude every place costs the
same, so nothing is gained by flying closer to a field.

Class B airspace can be avoided. An edge then may not pass a place where that altitude lies
inside class B; passing below or above it is fine. Places near a part of the nominal route
that is itself inside class B, seen from above, are exempt.
"""

import heapq
import itertools
import math
import os
from concurrent.futures import ThreadPoolExecutor

import numpy as np

import airspace
import winds
from flightplan import EARTH_NM, Point, distance_nm
from glide import FT_PER_NM, Aircraft, GlideError, offsets, sample_route, unit_vectors, usable_fields

GRID_NM = 2.0
RASTER_NM = 0.5  # resolution of the altitude map that edges are integrated over
EDGE_STEP_NM = 1.0
OUTSIDE_NM = 0.75  # slack at the corridor's edge, just over the diagonal of a raster cell
DIRECTION_NM = 50.0  # stretch of the leg that defines "forwards"
EXEMPT_NM = 2.0  # how near the nominal route's own class B parts others are not avoided
TURN_COST = 10.0  # ft x nm for each edge: far too little to matter, but it avoids pointless turns
OUT_OF_REACH_FT = 120_000  # stands in for the altitude where not even 60,000 ft is enough
MAX_NODES = 6500
MAX_WORK = 1.0e9  # rough number of altitude look-ups, up to about a minute


class NoSafePath(GlideError):
    """No path could be planned, though the nominal route may still have an answer."""


def angle_nm(cosine):
    return np.arccos(np.clip(cosine, -1, 1)) * EARTH_NM


class Corridor:
    """Everything within `width` nm of the nominal route."""

    def __init__(self, points: list[Point], width: float):
        self.width = width
        self.samples = np.array(sample_route(points))
        self.vectors = unit_vectors(self.samples[:, 0], self.samples[:, 1])
        self.stations = self.samples[:, 2]
        self.length = self.stations[-1]
        corners = unit_vectors([p.lat for p in points], [p.lon for p in points])
        self.legs, start = [], 0.0
        for a, b in zip(corners, corners[1:]):
            angle = 2 * math.asin(min(1.0, np.linalg.norm(b - a) / 2))
            if angle * EARTH_NM < 1e-6:
                continue
            normal = np.cross(a, b)
            normal /= np.linalg.norm(normal)
            self.legs.append((a, np.cross(normal, a), normal, angle, start))
            start += angle * EARTH_NM

    def locate(self, vectors: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """(nm from the route, nm along the route) for each unit vector."""
        distance = np.full(len(vectors), np.inf)
        station = np.zeros(len(vectors))
        for a, ahead, normal, angle, start in self.legs:
            along = np.clip(np.arctan2(vectors @ ahead, vectors @ a), 0, angle)
            nearest = np.outer(np.cos(along), a) + np.outer(np.sin(along), ahead)
            # From the chord, which stays accurate for points very close to the route.
            chord = np.linalg.norm(vectors - nearest, axis=1)
            nm = 2 * EARTH_NM * np.arcsin(np.minimum(1, chord / 2))
            closer = nm < distance
            distance[closer] = nm[closer]
            station[closer] = start + along[closer] * EARTH_NM
        return distance, station

    def directions(self) -> np.ndarray:
        """For each route sample, the main direction of the 50 nm around it, found by PCA."""
        result = np.empty_like(self.vectors)
        for i, station in enumerate(self.stations):
            low, high = np.searchsorted(self.stations, [station - DIRECTION_NM / 2, station + DIRECTION_NM / 2])
            window = self.vectors[low:max(high, low + 2)]
            if len(window) < 2:
                window = self.vectors[-2:]
            centred = window - window.mean(axis=0)
            axis = np.linalg.eigh(centred.T @ centred)[1][:, -1]
            # PCA finds a line, not a heading: point it the way the route is flown.
            result[i] = axis if axis @ (window[-1] - window[0]) >= 0 else -axis
        return result


def corridor_shape(points: list[Point], width: float) -> dict:
    """The corridor around a route, for drawing.

    "areas" has one closed ring of (lat, lon) per leg, all wound the same way. "outline" has
    the lines around their union, leaving out the parts of a ring that lie inside another leg.
    """
    corridor = Corridor(points, width)
    out, across = math.cos(width / EARTH_NM), math.sin(width / EARTH_NM)
    half_turn = np.linspace(0, math.pi, 49)[:, None]
    areas, outline, lon = [], [], points[0].lon
    for start, ahead, normal, angle, _ in corridor.legs:
        steps = min(2000, max(1, math.ceil(angle * EARTH_NM / RASTER_NM)))
        t = np.linspace(0, angle, steps + 1)[:, None]
        middle = np.cos(t) * start + np.sin(t) * ahead
        end = middle[-1]
        end_ahead = np.cross(normal, end)
        ring = np.concatenate([
            out * middle - across * normal,
            out * end + across * (np.sin(half_turn) * end_ahead - np.cos(half_turn) * normal),
            out * middle[::-1] + across * normal,
            out * start + across * (np.cos(half_turn) * normal - np.sin(half_turn) * ahead),
        ])
        lats = np.degrees(np.arcsin(np.clip(ring[:, 2], -1, 1)))
        lons = np.degrees(np.arctan2(ring[:, 1], ring[:, 0]))
        # Continuous over the antimeridian, and on the same copy of the world as the route.
        lons = np.unwrap(np.concatenate([[lon], lons]), period=360)[1:]
        places = np.stack([lats, lons], axis=1).round(6)
        areas.append(places.tolist())

        hidden = corridor.locate(ring)[0] < width - 1e-3
        visible = np.flatnonzero(~hidden)
        for run in np.split(visible, np.flatnonzero(np.diff(visible) > 1) + 1):
            if len(run) > 1:
                outline.append(places[run].tolist())
        lon += (math.degrees(math.atan2(end[1], end[0])) - lon + 180) % 360 - 180
    return {"areas": areas, "outline": outline}


def grid_nodes(corridor: Corridor) -> np.ndarray:
    """(lat, lon) of the worldwide grid points in the corridor.

    Rows are fixed parallels 2 nm apart. Each row is divided evenly into the whole number of
    steps nearest to 2 nm, starting at 180 W. Neither depends on the route.
    """
    pad = (corridor.width + GRID_NM) / 60
    lats, lons = corridor.samples[:, 0], corridor.samples[:, 1]
    step = GRID_NM / 60
    found = []
    for row in range(math.floor((lats.min() - pad) / step), math.ceil((lats.max() + pad) / step) + 1):
        lat = row * step
        if abs(lat) > 90:
            continue
        columns = max(1, round(360 * math.cos(math.radians(lat)) / step))
        lon_pad = pad / max(1e-6, math.cos(math.radians(min(90, abs(lat) + pad))))
        first = math.floor((lons.min() - lon_pad + 180) * columns / 360)
        last = math.ceil((lons.max() + lon_pad + 180) * columns / 360)
        index = np.arange(first, min(last, first + columns - 1) + 1) % columns
        found.append(np.stack([np.full(len(index), lat), index * 360 / columns - 180], axis=1))
    nodes = np.concatenate(found)
    distance, _ = corridor.locate(unit_vectors(nodes[:, 0], nodes[:, 1]))
    return nodes[distance <= corridor.width]


class ClassB:
    """The class B zones to avoid, and the parts of the nominal route that are inside them."""

    def __init__(self, zones: list[dict], points: list[Point]):
        self.zones = zones
        route = []
        for start, ahead, _, angle, _ in Corridor(points, 0).legs:
            t = np.linspace(0, angle, math.ceil(angle * EARTH_NM / 0.25) + 1)[:, None]
            route.append(np.cos(t) * start + np.sin(t) * ahead)
        route = np.concatenate(route)
        lat, lon = lat_lon(route)
        within = np.zeros(len(route), bool)
        for zone in zones:
            within |= airspace.inside(zone, lat, lon)
        self.exempt = route[within]

    def contains(self, vectors: np.ndarray, altitude: np.ndarray) -> np.ndarray:
        """Whether each place, at its altitude, is in class B."""
        lat, lon = lat_lon(vectors)
        found = np.zeros(len(vectors), bool)
        for zone in self.zones:
            at_level = np.flatnonzero((altitude >= zone["floor_ft"]) & (altitude <= zone["ceiling_ft"]) & ~found)
            found[at_level] = airspace.inside(zone, lat[at_level], lon[at_level])
        return found

    def is_exempt(self, vectors: np.ndarray) -> np.ndarray:
        """Whether each place is near a part of the nominal route that is inside class B."""
        near = math.cos(EXEMPT_NM / EARTH_NM)
        return np.concatenate([(part @ self.exempt.T).max(axis=1, initial=-1) >= near
                               for part in np.array_split(vectors, len(vectors) // 2000 + 1)])


def lat_lon(vectors: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    return (np.degrees(np.arcsin(np.clip(vectors[:, 2], -1, 1))),
            np.degrees(np.arctan2(vectors[:, 1], vectors[:, 0])))


class AltitudeMap:
    """Local minimum altitude and distance from the route, on a flat raster.

    The projection is gnomonic, which turns every great circle into a straight line, so
    points along an edge can be found by plain linear interpolation.
    """

    def __init__(self, corridor: Corridor, fields: list[dict], aircraft: Aircraft,
                 floor_ft: float = -math.inf, class_b: ClassB | None = None,
                 flight: winds.Flight | None = None, hours: np.ndarray | None = None):
        """`hours` is the time at each corridor station, for a flight in the wind."""
        route = corridor.vectors
        centre = route.mean(axis=0)
        centre /= np.linalg.norm(centre)
        if (route @ centre).min() < 0.8:
            raise NoSafePath("The route is too long to plan a safe path for.")
        ahead = route[-1] - route[0]
        ahead -= (ahead @ centre) * centre
        ahead /= np.linalg.norm(ahead)
        self.basis = np.stack([ahead, np.cross(centre, ahead)])
        self.centre = centre

        flat = self.flatten(route)
        margin = (corridor.width + 3) / (route @ centre).min() ** 2
        self.origin = flat.min(axis=0) - margin
        self.shape = np.ceil((flat.max(axis=0) + margin - self.origin) / RASTER_NM).astype(int) + 2
        x, y = np.meshgrid(*(np.arange(n) * RASTER_NM for n in self.shape), indexing="ij")
        x, y = (x.ravel() + self.origin[0]) / EARTH_NM, (y.ravel() + self.origin[1]) / EARTH_NM
        cells = centre + np.outer(x, self.basis[0]) + np.outer(y, self.basis[1])
        cells /= np.linalg.norm(cells, axis=1)[:, None]
        distance, self.station = corridor.locate(cells)
        inside = np.flatnonzero(distance <= corridor.width + OUTSIDE_NM)

        # Infinite outside the corridor, so any edge that strays out gets an infinite cost.
        self.altitude = np.full(len(cells), np.inf, np.float32)
        if flight:
            when = np.interp(self.station[inside], corridor.stations, hours)
            self.altitude[inside] = local_altitudes_in_wind(cells[inside], when, corridor, hours, fields, aircraft, flight)
        else:
            self.altitude[inside] = local_altitudes(cells[inside], corridor, fields, aircraft)
        # Class B is closed in the same way. The leg itself may always be flown, so keep both maps.
        self.unrestricted = self.altitude
        if class_b:
            found = np.zeros(self.shape, bool)
            found.flat[inside] = class_b.contains(cells[inside], np.maximum(self.altitude[inside], floor_ft))
            # One cell wider all round, so that an edge cannot clip a corner between two readings.
            # The raster has a margin, so nothing wraps round to the other side.
            wide = np.logical_or.reduce([np.roll(found, (dx, dy), (0, 1)) for dx in (-1, 0, 1) for dy in (-1, 0, 1)])
            blocked = np.flatnonzero(wide)
            blocked = blocked[~class_b.is_exempt(cells[blocked])]
            if len(blocked):
                self.altitude = self.altitude.copy()
                self.altitude[blocked] = np.inf

    def flatten(self, vectors: np.ndarray) -> np.ndarray:
        return (vectors @ self.basis.T) / (vectors @ self.centre)[:, None] * EARTH_NM

    def nearest_cell(self, flat: np.ndarray) -> np.ndarray:
        cell = np.rint((flat - self.origin) / RASTER_NM).astype(int)
        return cell[:, 0] * self.shape[1] + cell[:, 1]

    def sample(self, x: np.ndarray, y: np.ndarray) -> np.ndarray:
        """Bilinear altitude at each flat position, not finite outside the corridor."""
        x, y = (x - self.origin[0]) / RASTER_NM, (y - self.origin[1]) / RASTER_NM
        column, row = x.astype(np.int32), y.astype(np.int32)
        fx, fy = (x - column).astype(np.float32), (y - row).astype(np.float32)
        near = column * int(self.shape[1]) + row
        far = near + int(self.shape[1])
        a = self.altitude
        low = a.take(near) * (1 - fy) + a.take(near + 1) * fy
        high = a.take(far) * (1 - fy) + a.take(far + 1) * fy
        return low * (1 - fx) + high * fx


def local_altitudes(at: np.ndarray, corridor: Corridor, fields: list[dict], aircraft: Aircraft) -> np.ndarray:
    """Lowest altitude in feet that keeps a field in reach, at each unit vector in the corridor."""
    per_nm = FT_PER_NM / aircraft.safe_ratio
    elevation = np.array([f["elev_ft"] for f in fields], float)
    where = unit_vectors([f["lat"] for f in fields], [f["lon"] for f in fields])

    # Drop fields too far away to be the best choice anywhere in the corridor.
    closest = np.full(len(fields), np.inf)
    highest = -np.inf
    for block in np.array_split(corridor.vectors, max(1, len(corridor.vectors) // 50)):
        nm = angle_nm(block @ where.T)
        closest = np.minimum(closest, nm.min(axis=0))
        highest = max(highest, (elevation + nm * per_nm).min(axis=1).max())
    reach = corridor.width + 3
    keep = closest <= (highest + reach * per_nm - elevation) / per_nm + reach
    elevation, where = elevation[keep], where[keep]

    rows = max(1, 4_000_000 // len(elevation))
    return np.concatenate([
        (elevation + angle_nm(at[i:i + rows] @ where.T) * per_nm).min(axis=1)
        for i in range(0, len(at), rows)
    ])


def local_altitudes_in_wind(at: np.ndarray, when: np.ndarray, corridor: Corridor, hours: np.ndarray,
                            fields: list[dict], aircraft: Aircraft, flight: winds.Flight) -> np.ndarray:
    """Like local_altitudes, for glides that drift with the wind at the time in `when`."""
    ratio, per_nm = aircraft.safe_ratio, FT_PER_NM / aircraft.safe_ratio
    elevation = np.array([f["elev_ft"] for f in fields], float)
    where = unit_vectors([f["lat"] for f in fields], [f["lon"] for f in fields])
    caps = np.array([10_000, 20_000, 30_000, 44_000, 60_000])
    levels = np.searchsorted(winds.LEVELS, caps)

    def enough(still, elevation, strength):
        """An altitude that is certain to be enough at each place, from the altitudes in still air."""
        result = np.full(len(still), float(caps[-1]))
        for cap, share in zip(caps[::-1], strength[levels][::-1]):
            if share < .95:
                worst = (elevation + (still - elevation) / (1 - share)).min(axis=1)
                result = np.where(worst <= cap, np.minimum(result, worst), result)
        return result

    # Drop fields too far away to be the best choice anywhere in the corridor.
    lat, lon = lat_lon(corridor.vectors)
    share = winds.strength(flight.tables(lat, lon, hours, ratio), ratio)
    closest, highest = np.full(len(fields), np.inf), -np.inf
    for block in np.array_split(corridor.vectors, max(1, len(corridor.vectors) // 50)):
        nm = angle_nm(block @ where.T)
        closest = np.minimum(closest, nm.min(axis=0))
        highest = max(highest, enough(elevation + nm * per_nm, elevation, share).max())
    reach = corridor.width + 3
    # The wind away from the centre line may be somewhat stronger than on it.
    highest = min(caps[-1], highest + 2 * reach * per_nm)
    most = 1.2 * share[levels[np.searchsorted(caps, highest)]] + .1
    keep = elevation + np.maximum(0, closest - reach) * per_nm / (1 + most) <= highest
    elevation, where = elevation[keep], where[keep]

    result = np.empty(len(at))
    order = np.argsort(when, kind="stable")  # neighbours in one block share similar winds
    for block in np.array_split(order, max(1, len(at) // 500)):
        lat, lon = lat_lon(at[block])
        tables = flight.tables(lat, lon, when[block], ratio)
        share = winds.strength(tables, ratio)
        cosines = at[block] @ where.T
        still = elevation + angle_nm(cosines) * per_nm

        def solve(place, field, top):
            east, north = offsets(lat[place], lon[place], where[field], cosines[place, field])
            return winds.glide_altitudes(tables, place, east, north, elevation[field], ratio, top)

        # The best field in still air is a good first guess. Only fields that beat it matter.
        everywhere = np.arange(len(block))
        limit = enough(still, elevation, share)
        lowest = solve(everywhere, still.argmin(axis=1), limit.max() + 1)
        limit = np.minimum(limit, lowest)
        strongest = share[levels[np.searchsorted(caps, limit.max())]]
        place, field = np.nonzero(elevation + (still - elevation) / (1 + strongest) <= limit[:, None])
        if strongest < .95:  # then more altitude always helps, so one look at the limit is enough
            east, north = offsets(lat[place], lon[place], where[field], cosines[place, field])
            better = winds.in_reach(tables, place, east, north, elevation[field], ratio, limit[place] + 1)
            place, field = place[better], field[better]
        np.minimum.at(lowest, place, solve(place, field, limit.max() + 1))
        lowest[np.isinf(lowest)] = OUT_OF_REACH_FT
        result[block] = lowest
    return result


def build_edges(vectors: np.ndarray, corridor: Corridor, chart: AltitudeMap, floor_ft: float = -math.inf):
    """Generator that returns (length, cost) matrices, infinite where there is no edge.

    Cost is the integral of local minimum altitude along the edge, in ft x nm: altitudes are
    read at steps of at most 1 nm, raised to `floor_ft`, and taken to vary linearly in between.
    """
    count = len(vectors)
    length = np.full((count, count), np.inf, np.float32)
    cost = np.full((count, count), np.inf, np.float32)
    flat = chart.flatten(vectors)
    forwards = corridor.directions()
    # Look twice as often if there is class B to miss, so that no corner is cut.
    spacing = EDGE_STEP_NM if chart.altitude is chart.unrestricted else EDGE_STEP_NM / 2

    def edges_from(i: int) -> None:
        middle = chart.nearest_cell((flat[i] + flat) / 2)
        sample = np.minimum(np.searchsorted(corridor.stations, chart.station[middle]), len(forwards) - 1)
        heading = np.einsum("ij,ij->i", vectors - vectors[i], forwards[sample])
        ok = (heading > 1e-9) & np.isfinite(chart.altitude[middle])
        ok[0] = False  # nothing returns to the departure
        to = np.flatnonzero(ok)
        if not len(to):
            return
        nm = 2 * EARTH_NM * np.arcsin(np.linalg.norm(vectors[to] - vectors[i], axis=1) / 2)
        parts = np.maximum(1, np.ceil(nm / spacing - 1e-6)).astype(int)
        first = np.concatenate([[0], np.cumsum(parts + 1)[:-1]])
        step = np.arange(first[-1] + parts[-1] + 1) - np.repeat(first, parts + 1)
        dx, dy = ((flat[to] - flat[i]) / parts[:, None]).T
        with np.errstate(invalid="ignore"):  # infinity times zero, on the corridor's edge
            read = chart.sample(flat[i, 0] + step * np.repeat(dx, parts + 1),
                                flat[i, 1] + step * np.repeat(dy, parts + 1))
            read = np.maximum(read, np.float32(floor_ft))
            ends = (read[first] + read[first + parts]) / 2
            total = nm * (np.add.reduceat(read, first, dtype=float) - ends) / parts
        inside = np.isfinite(total)
        length[i, to[inside]] = nm[inside]
        cost[i, to[inside]] = total[inside]

    # NumPy lets go of Python's lock while it works, so threads really do run side by side.
    last = count - 1  # the destination, which nothing leaves
    with ThreadPoolExecutor(min(6, max(1, (os.cpu_count() or 2) - 1))) as pool:
        for start in range(0, last, 24):
            stop = min(last, start + 24)
            list(pool.map(edges_from, range(start, stop)))
            yield "edges", stop, last
    if chart.altitude is not chart.unrestricted:
        # The leg itself is always open: its class B parts are exempt by definition.
        chart.altitude = chart.unrestricted
        length[0], cost[0], blocked = np.inf, np.inf, (length[0].copy(), cost[0].copy())
        edges_from(0)
        direct = length[0, last], cost[0, last]
        length[0], cost[0] = blocked
        length[0, last], cost[0, last] = direct
    return length, cost


def cost_to_go(weights: np.ndarray, corrections: int) -> np.ndarray:
    """table[r][n]: least total weight from node n to the last node using at most r more nodes."""
    table = [weights[:, -1].astype(float)]
    table[0][-1] = 0
    for _ in range(corrections):
        table.append(np.minimum(table[-1], (weights + table[-1]).min(axis=1)))
    return np.array(table)


def price_of_distance(length: np.ndarray, cost: np.ndarray, corrections: int, limit: float):
    """(price, cost_to_go table) giving the best lower bound on the cost of a path within limit.

    For any price >= 0, a path of length <= limit costs at least its cost + price x (length - limit).
    The bound is concave in the price, so it is maximised by golden-section search.
    """
    def bound(price):
        priced = cost + np.float32(price) * length if price else cost  # 0 x infinity is not a number
        table = cost_to_go(priced, corrections)
        return table[corrections][0] - price * limit, price, table

    best = bound(0.0)
    low, high = 0.0, max(1.0, abs(best[0]) / limit) / 8
    trial = bound(high)
    while trial[0] > best[0] and high < 1e7:
        low, best, high = best[1], trial, high * 4
        trial = bound(high)
    golden = (math.sqrt(5) - 1) / 2
    a, b = bound(high - golden * (high - low)), bound(low + golden * (high - low))
    for _ in range(9):
        best = max(best, a, b, key=lambda t: t[0])
        if a[0] >= b[0]:
            high, b = b[1], a
            a = bound(high - golden * (high - low))
        else:
            low, a = a[1], b
            b = bound(low + golden * (high - low))
    return max(best, a, b, key=lambda t: t[0])[1:]


def focal_search(length: np.ndarray, cost: np.ndarray, corrections: int, extra: float) -> list[int] | None:
    """Node indices of a path from the first node to the last, or None.

    Among paths at most (1 + extra) times as long as the shortest, returns one of least cost.

    A state is (node, corrections used). Both heuristics are exact distances-to-go through the
    graph, so they are admissible, and the lowest f = g + h in OPEN always equals the shortest
    length. FOCAL, the states with f within (1 + extra) of that, therefore has a fixed limit
    and one heap ordered by the second cost is enough.
    """
    goal = len(length) - 1
    length_left, cost_left = cost_to_go(length, corrections), cost_to_go(cost, corrections)
    shortest = length_left[corrections][0]
    if not np.isfinite(shortest):
        return None
    limit = shortest * (1 + extra) + 1e-3
    price, priced_left = price_of_distance(length, cost, corrections, limit)

    def estimate(nm, so_far, left, node):
        """Least possible final cost, also counting what the remaining distance allows."""
        return np.maximum(so_far + cost_left[left][node],
                          so_far + priced_left[left][node] + price * (nm - limit))

    # A longer way to a node may be the cheaper one, so keep every label that is not beaten on
    # length, cost and corrections at once.
    kept: list[list[tuple[float, float, int]]] = [[] for _ in range(goal + 1)]
    serial = itertools.count()  # settles ties before the parents are compared
    heap = [(0.0, 0.0, 0.0, 0, 0, next(serial), None)]  # estimate, nm, cost, used, node, serial, parent
    while heap:
        label = heapq.heappop(heap)
        _, nm, so_far, used, node, _, _ = label
        if node == goal:
            path = []
            while label:
                path.append(label[4])
                label = label[6]
            return path[::-1]
        if any(a <= nm and b <= so_far and c <= used for a, b, c in kept[node]):
            continue
        kept[node].append((nm, so_far, used))
        # From here the goal can always be next; anything else uses up a correction.
        left = corrections - used - 1
        if left < 0:
            to = np.array([goal])
        else:
            to = np.arange(goal + 1)
        next_nm = nm + length[node, to].astype(float)
        fits = next_nm + length_left[max(left, 0)][to] <= limit
        to, next_nm = to[fits], next_nm[fits]
        next_cost = so_far + cost[node, to].astype(float)
        likely = estimate(next_nm, next_cost, max(left, 0), to)
        for item in zip(likely.tolist(), next_nm.tolist(), next_cost.tolist(), to.tolist()):
            heapq.heappush(heap, (*item[:3], used + (item[3] != goal), item[3], next(serial), label))
    return None


def plan_leg(start: Point, end: Point, fields: list[dict], aircraft: Aircraft,
             width: float, corrections: int, extra: float, floor_ft: float, class_b: ClassB | None,
             flight: winds.Flight | None, clock):
    """Generator that returns ([(lat, lon) of each course correction], grid nodes)."""
    corridor = Corridor([start, end], width)
    expected = (corridor.length * 2 * width + math.pi * width ** 2) / GRID_NM ** 2  # with rounded ends
    if expected > MAX_NODES or expected ** 2 * corridor.length / 6 * (2 if class_b else 1) > MAX_WORK:
        raise NoSafePath(f"The leg from {start.ident} to {end.ident} is too long to search with a corridor "
                         "this wide. Make the corridor narrower, or add a waypoint to split the leg.")
    nodes = grid_nodes(corridor)
    chart = AltitudeMap(corridor, fields, aircraft, floor_ft, class_b, flight, clock and clock(corridor.stations))
    places = np.concatenate([[(start.lat, start.lon)], nodes, [(end.lat, end.lon)]])
    length, cost = yield from build_edges(unit_vectors(places[:, 0], places[:, 1]), corridor, chart, floor_ft)
    path = focal_search(length, cost + np.float32(TURN_COST), corrections, extra)
    if path is None:  # not expected, since the straight leg is always one of the edges
        raise NoSafePath(f"No path was found from {start.ident} to {end.ident}.")
    return [tuple(map(float, places[n])) for n in path[1:-1]], nodes


def plan(points: list[Point], airports: list[dict], aircraft: Aircraft,
         width: float, corrections: int, extra: float, floor_ft: float = -math.inf, avoid: list[dict] = (),
         flight: winds.Flight | None = None):
    """Generator that returns (points of the safe path, grid nodes), yielding progress.

    Every point of the nominal route is kept. `corrections` and `extra` apply to each leg.
    `floor_ft` is the minimum flight plan altitude, and `avoid` has the class B zones to keep out of.
    With a flight, places are passed at the time they would be on the nominal route.
    Points added in between have the kind "turn".
    """
    fields = usable_fields(airports, aircraft)
    class_b = ClassB(avoid, points) if avoid else None
    legs = list(zip(points, points[1:]))
    route, grids = [points[0]], [np.empty((0, 2))]
    clock, flown = None, 0.0
    if flight:
        samples = np.array(sample_route(points))
        times = flight.hours(samples)
    for i, (start, end) in enumerate(legs):
        if flight:
            def clock(stations, flown=flown):
                return np.interp(stations + flown, samples[:, 2], times)
        flown += distance_nm(start, end)
        yield "legs", i * 100, len(legs) * 100
        if distance_nm(start, end) >= GRID_NM:  # shorter legs have nothing to gain
            work = plan_leg(start, end, fields, aircraft, width, corrections, extra, floor_ft, class_b, flight, clock)
            while True:
                try:
                    _, done, total = next(work)
                except StopIteration as stop:
                    turns, nodes = stop.value
                    break
                yield "legs", i * 100 + 99 * done // total, len(legs) * 100
            route += [Point("", lat, lon, kind="turn") for lat, lon in turns]
            grids.append(nodes)
        route.append(end)
    return route, np.unique(np.concatenate(grids), axis=0)  # corridors overlap at the waypoints

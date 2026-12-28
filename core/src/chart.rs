//! The altitude map of one leg's corridor, and the cost of every edge between its nodes.
//!
//! Every worker builds the same Chart. The slow parts, finding altitudes and costing edges, are
//! asked for in pieces, so that the workers can share them. roadmap.py explains the reasoning.

use std::arch::wasm32::*;

use crate::airspace::Zone;
use crate::corridor::Corridor;
use crate::geo::*;
use crate::glide::{Aircraft, Fields, MAX_ALTITUDE_FT};
use crate::winds::{self, Flight, Table, LEVELS};

const GRID_NM: f64 = 2.0;
const RASTER_NM: f64 = 0.5;
const EDGE_STEP_NM: f64 = 1.0;
const OUTSIDE_NM: f64 = 0.75;
const EXEMPT_NM: f64 = 2.0;
const OUT_OF_REACH_FT: f64 = 120_000.0;
const MAX_NODES: f64 = 6500.0;
const MAX_WORK: f64 = 1.0e9;
/// Altitudes between which the strongest wind is told apart.
const CAPS: [f64; 5] = [10_000.0, 20_000.0, 30_000.0, 44_000.0, MAX_ALTITUDE_FT];
/// Places whose winds are looked at together.
const BLOCK: usize = 500;

/// The class B zones to avoid, and the parts of the nominal route that are inside them.
pub struct ClassB<'a> {
    zones: &'a [Zone],
    exempt: Vec<V3>,
}

impl<'a> ClassB<'a> {
    pub fn new(zones: &'a [Zone], points: &[Place]) -> Result<Self, String> {
        let mut exempt = Corridor::new(points, 0.0)?.trace(0.25);
        exempt.retain(|&v| zones.iter().any(|z| z.inside(lat_lon(v))));
        Ok(ClassB { zones, exempt })
    }

    fn contains(&self, v: V3, altitude: f64) -> bool {
        let place = lat_lon(v);
        self.zones.iter().any(|z| altitude >= z.floor_ft && altitude <= z.ceiling_ft && z.inside(place))
    }

    fn is_exempt(&self, v: V3) -> bool {
        let near = (EXEMPT_NM / EARTH_NM).cos();
        self.exempt.iter().any(|&e| dot(v, e) >= near)
    }
}

pub struct Chart {
    pub places: Vec<Place>,
    corridor: Corridor,
    fields: Fields,
    hours: Option<Vec<f64>>,
    origin: [f64; 2],
    shape: [usize; 2],
    cells: Vec<V3>,
    station: Vec<f64>,
    /// The cells in the corridor. With wind, in the order they are passed.
    inside: Vec<u32>,
    altitude: Vec<f32>,
    /// The altitudes without class B, if any of it is in the way.
    unrestricted: Option<Vec<f32>>,
    vectors: Vec<V3>,
    flat: Vec<[f64; 2]>,
    /// For each cell, which way is forwards.
    forwards: Vec<V3>,
    floor_ft: f64,
}

impl Chart {
    /// `hours` is the time at each corridor station, for a flight in the wind.
    pub fn new(leg: usize, points: &[Place], fields: &Fields, aircraft: &Aircraft, width: f64, floor_ft: f64,
               avoiding: bool, flight: Option<(&Flight, &dyn Fn(f64) -> f64)>) -> Result<Self, String> {
        let ends = [points[leg], points[leg + 1]];
        let corridor = Corridor::new(&ends, width)?;
        let expected = (corridor.length * 2.0 * width + std::f64::consts::PI * width * width) / (GRID_NM * GRID_NM);
        let work = expected * expected * corridor.length / 6.0 * if avoiding { 2.0 } else { 1.0 };
        if expected > MAX_NODES || work > MAX_WORK {
            return Err(format!("The leg from waypoint {} to waypoint {} is too long to search with a corridor \
                                this wide. Make the corridor narrower, or add a waypoint to split the leg.",
                               leg + 1, leg + 2));
        }
        let mut places = vec![ends[0]];
        places.extend(corridor.nodes());
        places.push(ends[1]);

        // The projection is gnomonic, which turns every great circle into a straight line.
        let route = &corridor.vectors;
        let centre = unit(route.iter().fold([0.0; 3], |sum, v| mix(sum, 1.0, *v, 1.0)));
        let lowest = route.iter().map(|v| dot(*v, centre)).fold(f64::INFINITY, f64::min);
        if lowest < 0.8 {
            return Err("The route is too long to plan a safe path for.".into());
        }
        let ahead = sub(route[route.len() - 1], route[0]);
        let ahead = unit(mix(ahead, 1.0, centre, -dot(ahead, centre)));
        let basis = [ahead, cross(centre, ahead)];
        let margin = (width + 3.0) / (lowest * lowest);
        let (mut origin, mut shape) = ([0.0; 2], [0; 2]);
        for k in 0..2 {
            let along = route.iter().map(|v| dot(*v, basis[k]) / dot(*v, centre) * EARTH_NM);
            let (low, high) = along.fold((f64::INFINITY, f64::NEG_INFINITY), |r, x| (r.0.min(x), r.1.max(x)));
            origin[k] = low - margin;
            shape[k] = ((high + margin - origin[k]) / RASTER_NM).ceil() as usize + 2;
        }

        let directions = corridor.directions();
        let count = shape[0] * shape[1];
        let (mut cells, mut station) = (Vec::with_capacity(count), Vec::with_capacity(count));
        let (mut inside, mut forwards) = (Vec::new(), Vec::with_capacity(count));
        for i in 0..count {
            let x = ((i / shape[1]) as f64 * RASTER_NM + origin[0]) / EARTH_NM;
            let y = ((i % shape[1]) as f64 * RASTER_NM + origin[1]) / EARTH_NM;
            let cell = unit(mix(centre, 1.0, mix(basis[0], x, basis[1], y), 1.0));
            let (nm, along) = corridor.locate(cell);
            if nm <= width + OUTSIDE_NM {
                inside.push(i as u32);
            }
            cells.push(cell);
            station.push(along);
            forwards.push(directions[search_left(&corridor.stations, along).min(directions.len() - 1)]);
        }
        let hours = flight.map(|(_, clock)| corridor.stations.iter().map(|s| clock(*s)).collect::<Vec<f64>>());
        if hours.is_some() {
            inside.sort_by(|a, b| station[*a as usize].total_cmp(&station[*b as usize]));
        }
        let vectors: Vec<V3> = places.iter().map(|p| vector(*p)).collect();
        let flat = vectors.iter().map(|v| [0, 1].map(|k| dot(*v, basis[k]) / dot(*v, centre) * EARTH_NM)).collect();
        let fields = nearby(&corridor, fields, aircraft, flight.map(|f| f.0).zip(hours.as_deref()));
        Ok(Chart {
            places, corridor, fields, hours, origin, shape, cells, station, inside,
            altitude: Vec::new(), unrestricted: None, vectors, flat, forwards, floor_ft,
        })
    }

    pub fn altitude_count(&self) -> usize {
        self.inside.len()
    }

    /// Lowest altitude in ft that keeps a field in reach, for some of the cells in the corridor.
    pub fn altitudes(&self, from: usize, to: usize, aircraft: &Aircraft, flight: Option<&Flight>, out: &mut Vec<f32>) {
        let cells = &self.inside[from..to];
        match (flight, &self.hours) {
            (Some(flight), Some(hours)) => for block in cells.chunks(BLOCK) {
                self.altitudes_in_wind(block, hours, aircraft.safe_ratio, flight, out);
            },
            _ => {
                let per_nm = FT_PER_NM / aircraft.safe_ratio;
                let mut guess = 0; // neighbouring cells tend to have the same best field
                for &cell in cells {
                    let best;
                    (best, guess) = lowest_in_still_air(self.cells[cell as usize], &self.fields, per_nm, guess);
                    out.push(best as f32);
                }
            }
        }
    }

    fn altitudes_in_wind(&self, cells: &[u32], hours: &[f64], ratio: f64, flight: &Flight, out: &mut Vec<f32>) {
        let per_nm = FT_PER_NM / ratio;
        let Fields { elevation, at, .. } = &self.fields;
        let stations = &self.corridor.stations;
        let tables: Vec<Table> = cells.iter().map(|&cell| {
            let hour = interpolate(self.station[cell as usize], |i| stations[i], |i| hours[i], hours.len());
            flight.table(lat_lon(self.cells[cell as usize]), hour, ratio)
        }).collect();
        let shares = shares(&winds::strength(&tables, ratio));
        let mut rise = vec![0.0; at.len()];
        for (&cell, table) in cells.iter().zip(&tables) {
            let v = self.cells[cell as usize];
            let frame = Frame::new(lat_lon(v));
            let (mut guess, mut lowest) = (0, f64::INFINITY);
            for f in 0..at.len() {
                rise[f] = angle_nm(dot(v, at[f])) * per_nm;
                if elevation[f] + rise[f] < lowest {
                    (guess, lowest) = (f, elevation[f] + rise[f]);
                }
            }
            let to = |f: usize| offset(&frame, at[f], rise[f] / per_nm);
            // The best field in still air is a good first guess. Only fields that beat it matter.
            let limit = enough(elevation, &rise, &shares);
            let mut best = winds::glide_altitude(table, to(guess), elevation[guess], ratio, MAX_ALTITUDE_FT);
            let mut limit = limit.min(best);
            let strongest = shares[CAPS.partition_point(|c| *c < limit)];
            for f in 0..at.len() {
                if elevation[f] + rise[f] / (1.0 + strongest) > limit || f == guess {
                    continue;
                }
                // If more altitude always helps, one look at the limit is enough.
                if strongest < 0.95 && !winds::in_reach(table, to(f), elevation[f], ratio, limit + 1.0) {
                    continue;
                }
                best = best.min(winds::glide_altitude(table, to(f), elevation[f], ratio, limit + 1.0));
                limit = limit.min(best);
            }
            out.push(if best.is_finite() { best } else { OUT_OF_REACH_FT } as f32);
        }
    }

    /// Take the altitudes of all cells in the corridor, and close class B.
    pub fn complete(&mut self, altitudes: &[f32], class_b: Option<&ClassB>) {
        // Infinite outside the corridor, so any edge that strays out gets an infinite cost.
        self.altitude = vec![f32::INFINITY; self.cells.len()];
        for (&cell, &altitude) in self.inside.iter().zip(altitudes) {
            self.altitude[cell as usize] = altitude;
        }
        self.unrestricted = None;
        let Some(class_b) = class_b else { return };
        // One cell wider all round, so that an edge cannot clip a corner between two readings.
        let mut wide = vec![false; self.cells.len()];
        for &cell in &self.inside {
            let i = cell as usize;
            if class_b.contains(self.cells[i], (self.altitude[i] as f64).max(self.floor_ft)) {
                for row in [i - self.shape[1], i, i + self.shape[1]] {
                    wide[row - 1..=row + 1].fill(true);
                }
            }
        }
        let blocked: Vec<usize> = (0..wide.len()).filter(|&i| wide[i] && !class_b.is_exempt(self.cells[i])).collect();
        if !blocked.is_empty() {
            self.unrestricted = Some(self.altitude.clone());
            for i in blocked {
                self.altitude[i] = f32::INFINITY;
            }
        }
    }

    /// Lengths of the edges from some nodes to every node, then their costs. Infinite where there is no edge.
    pub fn edges(&self, from: usize, to: usize, out: &mut Vec<f32>) {
        let count = self.vectors.len();
        out.resize(2 * (to - from) * count, f32::INFINITY);
        let (lengths, costs) = out.split_at_mut((to - from) * count);
        // Look twice as often if there is class B to miss, so that no corner is cut.
        let spacing = if self.unrestricted.is_some() { EDGE_STEP_NM / 2.0 } else { EDGE_STEP_NM };
        for i in from..to {
            let row = (i - from) * count;
            for j in 1..count { // nothing returns to the departure
                if let Some((length, cost)) = self.edge(i, j, spacing, &self.altitude) {
                    (lengths[row + j], costs[row + j]) = (length, cost);
                }
            }
        }
        if let (0, Some(open)) = (from, &self.unrestricted) {
            // The leg itself is always open: its class B parts are exempt by definition.
            if let Some((length, cost)) = self.edge(0, count - 1, spacing, open) {
                (lengths[count - 1], costs[count - 1]) = (length, cost);
            }
        }
    }

    #[inline]
    fn edge(&self, i: usize, j: usize, spacing: f64, raster: &[f32]) -> Option<(f32, f32)> {
        let (a, b) = (self.flat[i], self.flat[j]);
        let cell = |k: usize| (((a[k] + b[k]) / 2.0 - self.origin[k]) / RASTER_NM).round_ties_even() as usize;
        let middle = cell(0) * self.shape[1] + cell(1);
        let way = sub(self.vectors[j], self.vectors[i]);
        if !(dot(way, self.forwards[middle]) > 1e-9) || !raster[middle].is_finite() {
            return None;
        }
        let nm = chord_nm(norm(way));
        let parts = (nm / spacing - 1e-6).ceil().max(1.0);
        let scale = 1.0 / (parts * RASTER_NM);
        let sum = trapezoid(raster, self.shape[1], [0, 1].map(|k| ((a[k] - self.origin[k]) / RASTER_NM) as f32),
                            [0, 1].map(|k| ((b[k] - a[k]) * scale) as f32), parts as usize, self.floor_ft as f32);
        sum.is_finite().then(|| (nm as f32, (nm * sum as f64 / parts) as f32))
    }
}

/// Bilinear readings of the raster at parts + 1 places, raised to the floor, and added up with the
/// first and last counting half. Not finite if any reading is outside the corridor.
#[inline]
fn trapezoid(raster: &[f32], columns: usize, start: [f32; 2], step: [f32; 2], parts: usize, floor: f32) -> f32 {
    let last = raster.len() - columns - 2;
    let zero = f32x4_splat(0.0);
    let lanes = f32x4(0.0, 1.0, 2.0, 3.0);
    let (x0, y0, dx, dy) = (f32x4_splat(start[0]), f32x4_splat(start[1]), f32x4_splat(step[0]), f32x4_splat(step[1]));
    let (width, floor) = (i32x4_splat(columns as i32), f32x4_splat(floor));
    let read = |k: usize| -> v128 {
        let n = f32x4_add(f32x4_splat(k as f32), lanes);
        let (x, y) = (f32x4_add(x0, f32x4_mul(n, dx)), f32x4_add(y0, f32x4_mul(n, dy)));
        let (column, row) = (i32x4_trunc_sat_f32x4(x), i32x4_trunc_sat_f32x4(y));
        let (fx, fy) = (f32x4_sub(x, f32x4_convert_i32x4(column)), f32x4_sub(y, f32x4_convert_i32x4(row)));
        let near = i32x4_add(i32x4_mul(column, width), row);
        // Lanes past the end of the edge may point anywhere, so keep them on the raster.
        let near = u32x4_min(near, u32x4_splat(last as u32));
        // Each has the four readings around one place: near, near + 1, far, far + 1.
        let around = |i: u32| -> v128 {
            let i = i as usize;
            // SAFETY: i <= last, and last + columns + 1 is the final index of the raster.
            unsafe {
                let p = raster.as_ptr().add(i);
                v128_load64_lane::<1>(v128_load64_zero(p as *const u64), p.add(columns) as *const u64)
            }
        };
        let (a, b) = (around(u32x4_extract_lane::<0>(near)), around(u32x4_extract_lane::<1>(near)));
        let (c, d) = (around(u32x4_extract_lane::<2>(near)), around(u32x4_extract_lane::<3>(near)));
        let (ab0, ab1) = (i32x4_shuffle::<0, 4, 1, 5>(a, b), i32x4_shuffle::<2, 6, 3, 7>(a, b));
        let (cd0, cd1) = (i32x4_shuffle::<0, 4, 1, 5>(c, d), i32x4_shuffle::<2, 6, 3, 7>(c, d));
        let blend = |p, q, t| f32x4_add(f32x4_mul(p, f32x4_sub(f32x4_splat(1.0), t)), f32x4_mul(q, t));
        let low = blend(i64x2_shuffle::<0, 2>(ab0, cd0), i64x2_shuffle::<1, 3>(ab0, cd0), fy);
        let high = blend(i64x2_shuffle::<0, 2>(ab1, cd1), i64x2_shuffle::<1, 3>(ab1, cd1), fy);
        let value = blend(low, high, fx);
        v128_bitselect(floor, value, f32x4_lt(value, floor)) // keeps NaN, which marks a miss
    };
    let count = parts + 1;
    let first = read(0);
    let mut sum = zero;
    let mut k = 0;
    while k + 4 <= count {
        sum = f32x4_add(sum, read(k));
        k += 4;
        // Long edges that stray out of the corridor tend to do so early on.
        if k & 31 == 0 && !(f32x4_extract_lane::<0>(sum) + f32x4_extract_lane::<2>(sum)).is_finite() {
            return f32::INFINITY;
        }
    }
    if k < count {
        let used = i32x4_lt(i32x4(0, 1, 2, 3), i32x4_splat((count - k) as i32));
        sum = f32x4_add(sum, v128_and(read(k), used));
    }
    let end = read(parts);
    let total = f32x4_extract_lane::<0>(sum) + f32x4_extract_lane::<1>(sum)
        + f32x4_extract_lane::<2>(sum) + f32x4_extract_lane::<3>(sum);
    total - (f32x4_extract_lane::<0>(first) + f32x4_extract_lane::<0>(end)) / 2.0
}

/// The limit on wind strength below each of the CAPS.
fn shares(strength: &[f64]) -> [f64; CAPS.len()] {
    CAPS.map(|cap| strength[search_left(&LEVELS, cap)])
}

/// An altitude that is certain to be enough, from what each field asks for in still air.
fn enough(elevation: &[f64], rise: &[f64], shares: &[f64; CAPS.len()]) -> f64 {
    let mut result = MAX_ALTITUDE_FT;
    for (cap, share) in CAPS.iter().zip(shares) {
        if *share < 0.95 {
            let more = 1.0 / (1.0 - share);
            let worst = elevation.iter().zip(rise).map(|(e, r)| e + r * more).fold(f64::INFINITY, f64::min);
            if worst <= *cap {
                result = result.min(worst);
            }
        }
    }
    result
}

/// Without the fields too far away to be the best choice anywhere in the corridor.
fn nearby(corridor: &Corridor, fields: &Fields, aircraft: &Aircraft, flight: Option<(&Flight, &[f64])>) -> Fields {
    let per_nm = FT_PER_NM / aircraft.safe_ratio;
    let reach = corridor.width + 3.0;
    let closest = |fields: &Fields| -> Vec<f64> {
        fields.at.iter().map(|f| {
            angle_nm(corridor.vectors.iter().map(|v| dot(*v, *f)).fold(-1.0, f64::max))
        }).collect()
    };
    let Some((flight, hours)) = flight else {
        let mut guess = 0;
        let highest = corridor.vectors.iter().map(|v| {
            let best;
            (best, guess) = lowest_in_still_air(*v, fields, per_nm, guess);
            best
        }).fold(f64::NEG_INFINITY, f64::max);
        let closest = closest(fields);
        return fields.keep(|f| closest[f] <= (highest + reach * per_nm - fields.elevation[f]) / per_nm + reach);
    };

    let tables: Vec<Table> = corridor.vectors.iter().zip(hours)
        .map(|(v, h)| flight.table(lat_lon(*v), *h, aircraft.safe_ratio)).collect();
    let shares = shares(&winds::strength(&tables, aircraft.safe_ratio));
    // Nothing above the highest altitude counts, which rules out most of the world at once.
    let most = 1.2 * shares[CAPS.len() - 1] + 0.1;
    let furthest = corridor.length / 2.0 + reach
        + (MAX_ALTITUDE_FT - fields.elevation[0]) / per_nm * (1.0 + most);
    let middle = corridor.vectors[corridor.vectors.len() / 2];
    // The middle sample can be a step away from the true middle.
    let fields = fields.keep(|f| angle_nm(dot(middle, fields.at[f])) <= furthest + 2.0);
    let mut rise = vec![0.0; fields.at.len()];
    let mut highest = f64::NEG_INFINITY;
    for v in &corridor.vectors {
        for (rise, f) in rise.iter_mut().zip(&fields.at) {
            *rise = angle_nm(dot(*v, *f)) * per_nm;
        }
        highest = highest.max(enough(&fields.elevation, &rise, &shares));
    }
    // The wind away from the centre line may be somewhat stronger than on it.
    let highest = MAX_ALTITUDE_FT.min(highest + 2.0 * reach * per_nm);
    let most = 1.2 * shares[CAPS.partition_point(|c| *c < highest)] + 0.1;
    let closest = closest(&fields);
    fields.keep(|f| fields.elevation[f] + (closest[f] - reach).max(0.0) * per_nm / (1.0 + most) <= highest)
}

/// The lowest altitude with a field in reach of a place, and that field, which `guess` may be near to.
fn lowest_in_still_air(v: V3, fields: &Fields, per_nm: f64, mut guess: usize) -> (f64, usize) {
    let Fields { elevation, at, .. } = fields;
    let mut best = elevation[guess] + angle_nm(dot(v, at[guess])) * per_nm;
    for f in 0..at.len() {
        if elevation[f] >= best {
            break; // they are sorted by elevation
        }
        // The straight line is shorter than the way over the earth.
        let square = 2.0 - 2.0 * dot(v, at[f]);
        let bound = (best - elevation[f]) / (per_nm * EARTH_NM);
        if square < bound * bound {
            let altitude = elevation[f] + chord_nm(square.max(0.0).sqrt()) * per_nm;
            if altitude < best {
                (best, guess) = (altitude, f);
            }
        }
    }
    (best, guess)
}

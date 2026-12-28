//! What the forecast wind does to a glide. winds.py explains the reasoning.

use crate::geo::*;

pub const LEVEL_COUNT: usize = 49;
const FINE_COUNT: usize = 621;
const FINE_LOW: f64 = -2000.0;
const FINE_STEP: f64 = 100.0;
const PRESSURES: usize = 14;
/// Numbers per place and hour in the forecast handed over: wind at 10 m, then height, speed and direction.
const PER_HOUR: usize = 2 + 3 * PRESSURES;
const MAX_CELLS: usize = 100;
const GRADIENT_NM: f64 = 30.0;
const MIN_GROUND_SPEED: f64 = 0.25;
const NO_WINDS: &str = "Open-Meteo has no winds aloft for part of this route at that time.";

/// Heights in ft at which the integrals are kept.
pub static LEVELS: [f64; LEVEL_COUNT] = {
    let mut levels = [0.0; LEVEL_COUNT];
    let mut i = 0;
    while i < LEVEL_COUNT {
        levels[i] = if i < 2 { -2000.0 + 1000.0 * i as f64 }
            else if i < 14 { 500.0 * (i - 2) as f64 }
            else if i < 28 { 6000.0 + 1000.0 * (i - 14) as f64 }
            else { 20000.0 + 2000.0 * (i - 28) as f64 };
        i += 1;
    }
    levels
};

pub type Row = [f64; 10];
pub type Table = [Row; LEVEL_COUNT];

fn true_airspeed_factor(ft: f64) -> f64 {
    let density = if ft < 36089.0 { (1.0 - 6.87535e-6 * ft).max(0.1).powf(4.2561) }
        else { 0.29707 * (-(ft - 36089.0) / 20806.0).exp() };
    1.0 / density.sqrt()
}

/// The places to ask a forecast for: (step in degrees, [(row, column)]), sorted.
pub fn cells(samples: &[V3], reach_nm: f64) -> (f64, Vec<(i32, i32)>) {
    let pad = (reach_nm + GRADIENT_NM + 3.0) / 60.0;
    let tenth = |v: f64| (v * 10.0).round_ties_even() / 10.0;
    let mut step = 0.5;
    loop {
        let mut cells = Vec::new();
        for s in samples {
            let (a, o) = (tenth(s[0]), tenth(s[1]));
            let wide = pad / (a.abs() + pad).min(89.0).to_radians().cos().max(0.05);
            let range = |v: f64, pad: f64| {
                ((v - pad - 0.05) / step).floor() as i32..((v + pad + 0.05) / step).floor() as i32 + 2
            };
            for r in range(a, pad) {
                if (r as f64 * step).abs() <= 90.0 {
                    cells.extend(range(o, wide).map(|c| (r, c)));
                }
            }
            cells.sort_unstable();
            cells.dedup();
        }
        if cells.len() <= MAX_CELLS {
            return (step, cells);
        }
        step *= 2.0;
    }
}

/// The wind over an area for some hours, on a regular grid of latitude and longitude.
pub struct Forecast {
    step: f64,
    south: f64,
    west: f64,
    rows: usize,
    columns: usize,
    hours: usize,
    winds: Vec<[[f64; 2]; LEVEL_COUNT]>,
    integrals: Vec<[[f64; 4]; LEVEL_COUNT]>,
}

impl Forecast {
    /// `data` has for each cell its row, column and ground elevation in m, then PER_HOUR numbers for each hour.
    pub fn new(step: f64, hours: usize, data: &[f64]) -> Result<Self, String> {
        let items: Vec<&[f64]> = data.chunks_exact(3 + hours * PER_HOUR).collect();
        let span = |k: usize| {
            let low = items.iter().map(|c| c[k]).fold(f64::INFINITY, f64::min);
            (low, (items.iter().map(|c| c[k]).fold(f64::NEG_INFINITY, f64::max) - low) as usize + 1)
        };
        let ((south, rows), (west, columns)) = (span(0), span(1));
        let count = rows * columns * hours;
        let mut result = Forecast {
            step, south, west, rows, columns, hours,
            winds: vec![[[f64::NAN; 2]; LEVEL_COUNT]; count],
            integrals: vec![[[f64::NAN; 4]; LEVEL_COUNT]; count],
        };
        // Time spent at a height is inversely proportional to true airspeed.
        let factors: Vec<f64> = (0..FINE_COUNT).map(|i| true_airspeed_factor(fine(i))).collect();
        for item in items {
            let place = (item[0] - south) as usize * columns + (item[1] - west) as usize;
            for h in 0..hours {
                let at = place * hours + h;
                let profile = profile(item[2], &item[3 + h * PER_HOUR..][..PER_HOUR])?;
                let (mut sum, mut before, mut level) = ([0.0; 4], [0.0; 4], 0);
                for i in 0..FINE_COUNT {
                    let ft = fine(i);
                    let wind = [0, 1].map(|k| interpolate(ft, |j| profile[j].0, |j| profile[j].1[k], profile.len()));
                    let moved = [wind[0] / factors[i], wind[1] / factors[i],
                                 wind[0] / factors[i] * ft / 1000.0, wind[1] / factors[i] * ft / 1000.0];
                    if i > 0 {
                        for k in 0..4 {
                            sum[k] += (moved[k] + before[k]) / 2.0 * FINE_STEP;
                        }
                    }
                    before = moved;
                    if level < LEVEL_COUNT && LEVELS[level] == ft {
                        result.winds[at][level] = wind;
                        result.integrals[at][level] = sum;
                        level += 1;
                    }
                }
            }
        }
        Ok(result)
    }

    /// The grid points around a place and time with their weights, for linear interpolation.
    fn corners(&self, lat: f64, lon: f64, hour: f64) -> [(usize, f64); 8] {
        let middle = (self.west + (self.columns as f64 - 1.0) / 2.0) * self.step;
        let lon = lon - 360.0 * ((lon - middle) / 360.0).round_ties_even();
        let split = |position: f64, size: usize| {
            let position = position.clamp(0.0, size as f64 - 1.0);
            let low = (position as usize).min(size.saturating_sub(2));
            let t = position - low as f64;
            [(low, 1.0 - t), ((low + 1).min(size - 1), t)]
        };
        let y = split(lat / self.step - self.south, self.rows);
        let x = split(lon / self.step - self.west, self.columns);
        let t = split(hour, self.hours);
        std::array::from_fn(|i| {
            let ((row, a), (column, b), (hour, c)) = (y[i >> 2], x[i >> 1 & 1], t[i & 1]);
            ((row * self.columns + column) * self.hours + hour, a * b * c)
        })
    }

    fn integrals_at(&self, lat: f64, lon: f64, hour: f64) -> [[f64; 4]; LEVEL_COUNT] {
        let mut total = [[0.0; 4]; LEVEL_COUNT];
        for (at, weight) in self.corners(lat, lon, hour) {
            for (sum, value) in total.iter_mut().zip(&self.integrals[at]) {
                for k in 0..4 {
                    sum[k] += value[k] * weight;
                }
            }
        }
        total
    }

    /// (east, north) in kt.
    pub fn wind_at(&self, lat: f64, lon: f64, hour: f64, altitude: f64) -> (f64, f64) {
        let k = search_left(&LEVELS, altitude).saturating_sub(1).min(LEVEL_COUNT - 2);
        let t = ((altitude - LEVELS[k]) / (LEVELS[k + 1] - LEVELS[k])).clamp(0.0, 1.0);
        let mut total = [0.0; 2];
        for (at, weight) in self.corners(lat, lon, hour) {
            for (n, sum) in total.iter_mut().enumerate() {
                *sum += (self.winds[at][k][n] * (1.0 - t) + self.winds[at][k + 1][n] * t) * weight;
            }
        }
        (total[0], total[1])
    }
}

fn fine(i: usize) -> f64 {
    FINE_LOW + FINE_STEP * i as f64
}

/// Heights in ft with the (east, north) wind there, for one place and hour. NaN stands for no value.
fn profile(elevation: f64, data: &[f64]) -> Result<Vec<(f64, [f64; 2])>, String> {
    let ground = if elevation.is_nan() { 0.0 } else { elevation / 0.3048 };
    let mut points = vec![(ground + 33.0, data[0], data[1])]; // 10 m up
    for p in data[2..].chunks_exact(3) {
        // Pressure levels under the ground are made up by the model.
        if p[0] / 0.3048 > ground + 100.0 {
            points.push((p[0] / 0.3048, p[1], p[2]));
        }
    }
    points.retain(|p| !p.1.is_nan() && !p.2.is_nan());
    if points.len() < 3 {
        return Err(NO_WINDS.into());
    }
    points.sort_by(|a, b| a.0.total_cmp(&b.0));
    Ok(points.into_iter().map(|(height, speed, direction)| {
        let angle = direction.to_radians();
        (height, [-speed * angle.sin(), -speed * angle.cos()])
    }).collect())
}

/// When the aircraft is where, and how far the forecast wind carries it in a glide.
pub struct Flight {
    pub forecast: Forecast,
    pub leaves: f64,
    pub cruise_kt: f64,
    pub glide_kt: f64,
    pub altitude_ft: f64,
}

impl Flight {
    /// (hours since the start of the forecast at each sample, least ground speed), counting time
    /// with at least the ground speed `slowest`.
    fn follow(&self, samples: &[V3], altitude_ft: f64, slowest: f64) -> (Vec<f64>, f64) {
        let count = samples.len() - 1;
        let courses: Vec<(f64, f64)> = samples.windows(2)
            .map(|s| course((s[0][0], s[0][1]), (s[1][0], s[1][1])).sin_cos()).collect();
        let mut speed = vec![self.cruise_kt; count];
        let mut hours = vec![self.leaves; count + 1];
        for _ in 0..6 { // the wind depends on the time and the time on the wind
            let mut total = 0.0;
            for i in 0..count {
                total += (samples[i + 1][2] - samples[i][2]) / speed[i].max(slowest);
                hours[i + 1] = self.leaves + total;
            }
            for i in 0..count {
                let (a, b, (sin, cos)) = (samples[i], samples[i + 1], courses[i]);
                let (east, north) = self.forecast.wind_at((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0,
                                                          (hours[i] + hours[i + 1]) / 2.0, altitude_ft);
                let (along, across) = (east * sin + north * cos, east * cos - north * sin);
                speed[i] = if across.abs() < self.cruise_kt {
                    (self.cruise_kt * self.cruise_kt - across * across).max(0.0).sqrt() + along
                } else { 0.0 };
            }
        }
        (hours, speed.into_iter().fold(f64::INFINITY, f64::min))
    }

    /// Hours since the start of the forecast at each sample. Always has an answer.
    pub fn hours(&self, samples: &[V3]) -> Vec<f64> {
        self.follow(samples, self.altitude_ft, self.cruise_kt * MIN_GROUND_SPEED).0
    }

    /// Minutes since departure at each sample, or None if the wind is too strong.
    pub fn minutes(&self, samples: &[V3], altitude_ft: f64) -> Option<Vec<f64>> {
        let (hours, slowest) = self.follow(samples, altitude_ft, 1.0);
        if slowest < 1.0 || hours[hours.len() - 1] > self.forecast.hours as f64 - 1.0 {
            return None;
        }
        Some(hours.iter().map(|h| (h - hours[0]) * 60.0).collect())
    }

    /// The integrals from the lowest level up, for a glide from one place. See winds.py for the columns.
    pub fn table(&self, (lat, lon): Place, hour: f64, ratio: f64) -> Table {
        let up = GRADIENT_NM / 60.0;
        let aside = up / lat.to_radians().cos().max(0.05);
        let at = |lat, lon| self.forecast.integrals_at(lat, lon, hour);
        let (here, east, west) = (at(lat, lon), at(lat, lon + aside), at(lat, lon - aside));
        let (north, south) = (at(lat + up, lon), at(lat - up, lon));
        let scale = ratio / self.glide_kt / FT_PER_NM;
        let per_nm = scale / (2.0 * GRADIENT_NM);
        std::array::from_fn(|l| {
            let e: [f64; 4] = std::array::from_fn(|k| (east[l][k] - west[l][k]) * per_nm);
            let n: [f64; 4] = std::array::from_fn(|k| (north[l][k] - south[l][k]) * per_nm);
            [here[l][0] * scale, here[l][1] * scale, e[0], e[1], n[0], n[1], e[2], e[3], n[2], n[3]]
        })
    }
}

/// How far the wind carries a glide towards (east, north), given the change of its table row.
#[inline]
fn drift(change: &Row, high: f64, low: f64, east: f64, north: f64) -> (f64, f64) {
    let depth = (high - low).max(1e-6);
    let part = |k: usize| {
        let per_east = (high * change[2 + k] - 1000.0 * change[6 + k]) / depth;
        let per_north = (high * change[4 + k] - 1000.0 * change[8 + k]) / depth;
        change[k] + per_east * east + per_north * north
    };
    (part(0), part(1))
}

/// For each level, a limit on wind speed / airspeed anywhere below it, for ruling fields out.
pub fn strength(tables: &[Table], ratio: f64) -> [f64; LEVEL_COUNT] {
    let mut result = [0.0; LEVEL_COUNT];
    for l in 1..LEVEL_COUNT {
        let air = (LEVELS[l] - LEVELS[l - 1]) / FT_PER_NM * ratio;
        let (mut here, mut change) = (0.0f64, 0.0f64);
        for table in tables {
            let row: Row = std::array::from_fn(|k| (table[l][k] - table[l - 1][k]) / air);
            here = here.max(row[0].hypot(row[1]));
            change = change.max((row[2] * row[2] + row[3] * row[3] + row[4] * row[4] + row[5] * row[5]).sqrt());
        }
        let far = ratio * LEVELS[l].max(0.0) / FT_PER_NM * 1.5;
        result[l] = (here + change * far).max(result[l - 1]);
    }
    result
}

fn blend(a: &Row, b: &Row, t: f64) -> Row {
    std::array::from_fn(|k| a[k] * (1.0 - t) + b[k] * t)
}

/// The table row at an altitude.
pub fn row_at(table: &Table, ft: f64) -> Row {
    let k = LEVELS.partition_point(|l| *l <= ft).saturating_sub(1).min(LEVEL_COUNT - 2);
    blend(&table[k], &table[k + 1], (ft - LEVELS[k]) / (LEVELS[k + 1] - LEVELS[k]))
}

/// How much further a glide could go than it needs to, in nm.
#[inline]
fn margin(row: &Row, ground: &Row, high: f64, low: f64, east: f64, north: f64, ratio: f64) -> f64 {
    let change: Row = std::array::from_fn(|k| row[k] - ground[k]);
    let (dx, dy) = drift(&change, high, low, east, north);
    let (x, y) = (east - dx, north - dy);
    ratio * (high - low) / FT_PER_NM - (x * x + y * y).sqrt()
}

/// Whether a glide reaches its field from the given altitude.
pub fn in_reach(table: &Table, (east, north): (f64, f64), low: f64, ratio: f64, high: f64) -> bool {
    margin(&row_at(table, high), &row_at(table, low), high, low, east, north, ratio) >= 0.0
}

/// The lowest altitude in ft from which a glide reaches its field, infinite if above `top`.
pub fn glide_altitude(table: &Table, (east, north): (f64, f64), low: f64, ratio: f64, top: f64) -> f64 {
    let count = LEVEL_COUNT.min(search_left(&LEVELS, top) + 1);
    let ground = row_at(table, low);
    let good = |row: &Row, high: f64| margin(row, &ground, high, low, east, north, ratio) >= 0.0;
    let Some(first) = (0..count).find(|&l| LEVELS[l] > low && good(&table[l], LEVELS[l])) else {
        return f64::INFINITY;
    };
    let first = first.max(1);
    let (bottom, height) = (LEVELS[first - 1], LEVELS[first] - LEVELS[first - 1]);
    let (mut lower, mut upper) = (bottom.max(low), LEVELS[first]);
    for _ in 0..18 {
        let middle = (lower + upper) / 2.0;
        if good(&blend(&table[first - 1], &table[first], (middle - bottom) / height), middle) {
            upper = middle;
        } else {
            lower = middle;
        }
    }
    if upper <= top { upper } else { f64::INFINITY }
}

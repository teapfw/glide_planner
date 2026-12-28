//! The lowest cruise altitude that always leaves a landing field within gliding range.
//! glide.py explains the reasoning.

use crate::geo::*;
use crate::winds::{self, Flight, Table, LEVELS};

pub const MAX_ALTITUDE_FT: f64 = 60_000.0;
/// Cruise altitudes that flight times are worked out for.
const TIMES: usize = 61;

pub struct Aircraft {
    pub safe_ratio: f64,
    pub landing_ft: f64,
    pub unpaved_ok: bool,
}

/// Landing fields, from lowest to highest.
#[derive(Default)]
pub struct Fields {
    /// Position in the list of all airports.
    pub index: Vec<usize>,
    pub elevation: Vec<f64>,
    pub at: Vec<V3>,
}

impl Fields {
    /// The airports an aircraft can land at. `airports` has columns: lat, lon, elevation, paved, unpaved.
    pub fn usable(airports: &[f64], aircraft: &Aircraft) -> Result<Self, String> {
        let count = airports.len() / 5;
        let column = |k: usize, i: usize| airports[k * count + i];
        let mut index: Vec<usize> = (0..count).filter(|&i| {
            let (paved, unpaved) = (column(3, i), column(4, i));
            (if aircraft.unpaved_ok { paved.max(unpaved) } else { paved }) >= aircraft.landing_ft
        }).collect();
        if index.is_empty() {
            return Err("No airport in OpenAIP meets these landing requirements.".into());
        }
        index.sort_by(|&a, &b| column(2, a).total_cmp(&column(2, b)));
        Ok(Fields {
            elevation: index.iter().map(|&i| column(2, i)).collect(),
            at: index.iter().map(|&i| vector((column(0, i), column(1, i)))).collect(),
            index,
        })
    }

    pub fn keep(&self, wanted: impl Fn(usize) -> bool) -> Self {
        let chosen: Vec<usize> = (0..self.index.len()).filter(|&f| wanted(f)).collect();
        Fields {
            index: chosen.iter().map(|&f| self.index[f]).collect(),
            elevation: chosen.iter().map(|&f| self.elevation[f]).collect(),
            at: chosen.iter().map(|&f| self.at[f]).collect(),
        }
    }
}

struct Choice {
    field: usize,
    nm: f64,
    need: f64,
}

/// The result for a path, as a flat list of numbers that engine.js unpacks.
pub fn calculate(points: &[Place], fields: &Fields, aircraft: &Aircraft, floor_ft: f64,
                 flight: Option<&Flight>, out: &mut Vec<f64>) -> Result<(), String> {
    let samples = sample_route(points)?;
    let ratio = aircraft.safe_ratio;
    let per_nm = FT_PER_NM / ratio;
    let hours = flight.map(|f| f.hours(&samples));
    let tables: Vec<Table> = match (flight, &hours) {
        (Some(f), Some(hours)) => samples.iter().zip(hours).map(|(s, h)| f.table((s[0], s[1]), *h, ratio)).collect(),
        _ => Vec::new(),
    };
    // Not even the strongest tailwind brings fields beyond this cosine into reach.
    let most = if flight.is_some() { 1.0 + winds::strength(&tables, ratio)[LEVELS.len() - 1] } else { 1.0 };
    let limits: Vec<f64> = fields.elevation.iter().map(|e| {
        let nm = (MAX_ALTITUDE_FT - e) / per_nm * most;
        if nm < 0.0 { 2.0 } else { (nm / EARTH_NM).min(std::f64::consts::PI).cos() - 1e-12 }
    }).collect();

    // The fields in reach of one sample from the highest altitude, in order.
    let reach = |i: usize| -> Vec<Choice> {
        let place = (samples[i][0], samples[i][1]);
        let (at, frame) = (vector(place), Frame::new(place));
        let mut found = Vec::new();
        for field in 0..limits.len() {
            let cosine = dot(fields.at[field], at);
            if cosine < limits[field] {
                continue;
            }
            let (nm, low) = (angle_nm(cosine), fields.elevation[field]);
            let need = if flight.is_some() {
                winds::glide_altitude(&tables[i], offset(&frame, fields.at[field], nm), low, ratio, MAX_ALTITUDE_FT)
            } else { low + nm * per_nm };
            if need <= MAX_ALTITUDE_FT {
                found.push(Choice { field, nm, need });
            }
        }
        found
    };
    let least = |choices: &[Choice]| choices.iter().map(|c| c.need).fold(f64::INFINITY, f64::min);

    // For each stretch list the fields worth considering, from far to near: one that is both
    // further away and needs no less altitude than another is never the nearest in reach.
    let mut options: Vec<Vec<Choice>> = Vec::with_capacity(samples.len() - 1);
    let mut before = reach(0);
    let mut local = vec![least(&before)];
    for i in 0..samples.len() - 1 {
        let after = reach(i + 1);
        let (mut near, mut k) = (Vec::new(), 0);
        for a in &before {
            while k < after.len() && after[k].field < a.field {
                k += 1;
            }
            if k < after.len() && after[k].field == a.field {
                near.push(Choice { field: a.field, nm: a.nm.max(after[k].nm), need: a.need.max(after[k].need) });
            }
        }
        if near.is_empty() {
            return Err(format!("No suitable landing field is within reach at some points, even from 60,000 ft. \
                                The first is {:.0} nm along the route.", samples[i][2]));
        }
        near.sort_by(|a, b| a.nm.total_cmp(&b.nm).then(a.need.total_cmp(&b.need)));
        let mut best = f64::INFINITY;
        near.retain(|c| { let better = c.need < best; best = best.min(c.need); better });
        near.reverse();
        options.push(near);
        local.push(least(&after));
        before = after;
    }

    let nearest = |altitude: f64| -> Option<Vec<usize>> {
        options.iter().map(|o| o.iter().rposition(|c| c.need <= altitude)).collect()
    };
    let mut chosen = nearest(MAX_ALTITUDE_FT).unwrap_or_default();
    // Binary search to the foot: `low` never works or is not allowed, `high` always does.
    let (mut low, mut high) = (fields.elevation[0].max(floor_ft).ceil() as i64 - 1, MAX_ALTITUDE_FT as i64);
    while high - low > 1 {
        let middle = (low + high).div_euclid(2);
        match nearest(middle as f64) {
            Some(attempt) => (high, chosen) = (middle, attempt),
            None => low = middle,
        }
    }

    // The stretch that sets the altitude is the one whose cheapest option costs the most.
    let (mut limit, mut needed) = (0, f64::NEG_INFINITY);
    for (i, o) in options.iter().enumerate() {
        if least(o) > needed {
            (limit, needed) = (i, least(o));
        }
    }
    let mut used: Vec<usize> = Vec::new();
    let mut number = vec![usize::MAX; fields.index.len()];
    let mut name = |field: usize| {
        if number[field] == usize::MAX {
            number[field] = used.len();
            used.push(fields.index[field]);
        }
        number[field] as f64
    };
    let assigned: Vec<f64> = options.iter().zip(&chosen).map(|(o, &c)| name(o[c].field)).collect();
    let mut choices = Vec::new();
    for o in &options {
        choices.push(o.len() as f64);
        for c in o {
            choices.extend([name(c.field), (c.need * 10.0).round_ties_even() / 10.0]);
        }
    }

    let length = samples[samples.len() - 1][2];
    let area: f64 = (1..samples.len()).map(|i| {
        (local[i].max(floor_ft) + local[i - 1].max(floor_ft)) / 2.0 * (samples[i][2] - samples[i - 1][2])
    }).sum();
    out.extend([high as f64, area / length, length]);
    out.extend([assigned[limit], samples[limit][2], options[limit][chosen[limit]].nm, needed,
                (needed <= floor_ft) as u8 as f64]);
    out.push(samples.len() as f64);
    out.extend(samples.iter().flatten());
    out.extend(local.iter().map(|v| (v * 10.0).round_ties_even() / 10.0));
    out.extend(assigned);
    out.push(used.len() as f64);
    out.extend(used.iter().map(|&u| u as f64));
    out.extend(choices);
    if let (Some(flight), Some(hours)) = (flight, hours) {
        let speeds = samples.iter().zip(&hours).map(|(s, h)| {
            let (east, north) = flight.forecast.wind_at(s[0], s[1], *h, high as f64);
            east.hypot(north)
        });
        let (from, to) = speeds.fold((f64::INFINITY, 0.0f64), |(a, b), v| (a.min(v), b.max(v)));
        out.extend([from.round_ties_even(), to.round_ties_even()]);
        for k in 0..TIMES {
            let minutes = flight.minutes(&samples, k as f64 * 1000.0);
            out.push(minutes.is_some() as u8 as f64);
            out.extend(minutes.unwrap_or_default().iter().map(|m| (m * 100.0).round_ties_even() / 100.0));
        }
        out.extend(tables.iter().flatten().flatten());
    }
    Ok(())
}

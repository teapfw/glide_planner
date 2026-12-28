//! Class B zones, as outlines with a floor and a ceiling.

use crate::geo::*;

struct Ring {
    edges: Vec<[f64; 4]>,
    low: Place,
    high: Place,
}

pub struct Zone {
    pub floor_ft: f64,
    pub ceiling_ft: f64,
    rings: Vec<Ring>,
}

/// Zones from: floor, ceiling, ring count, then for each ring its point count and (lon, lat) points.
pub fn read(data: &[f64]) -> Vec<Zone> {
    let (mut zones, mut at) = (Vec::new(), 0);
    let mut next = || { at += 1; data[at - 1] };
    let count = next() as usize;
    for _ in 0..count {
        let (floor_ft, ceiling_ft, rings) = (next(), next(), next() as usize);
        let rings = (0..rings).map(|_| {
            let mut points: Vec<Place> = Vec::new();
            for _ in 0..next() as usize {
                let (lon, lat) = (next(), next());
                points.push((lat, points.last().map_or(lon, |p| near_lon(lon, p.1))));
            }
            let mut ring = Ring { edges: Vec::new(), low: (f64::MAX, f64::MAX), high: (f64::MIN, f64::MIN) };
            for (i, a) in points.iter().enumerate() {
                let b = points[(i + 1) % points.len()];
                ring.low = (ring.low.0.min(a.0), ring.low.1.min(a.1));
                ring.high = (ring.high.0.max(a.0), ring.high.1.max(a.1));
                if a.0 != b.0 {
                    ring.edges.push([a.1, a.0, b.1, b.0]);
                }
            }
            ring
        }).collect();
        zones.push(Zone { floor_ft, ceiling_ft, rings });
    }
    zones
}

impl Zone {
    /// Whether a place is within the zone's outline, whatever its altitude.
    pub fn inside(&self, (lat, lon): Place) -> bool {
        let mut result = false;
        for ring in &self.rings {
            if lat < ring.low.0 || lat > ring.high.0 {
                continue;
            }
            let x = near_lon(lon, (ring.low.1 + ring.high.1) / 2.0); // on the ring's copy of the world
            if x < ring.low.1 || x > ring.high.1 {
                continue;
            }
            for &[x1, y1, x2, y2] in &ring.edges {
                if (y1 > lat) != (y2 > lat) && x < x1 + (lat - y1) * (x2 - x1) / (y2 - y1) {
                    result = !result; // a ring inside another is a hole
                }
            }
        }
        result
    }
}

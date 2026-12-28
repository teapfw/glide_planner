//! The corridor around a route, its grid of nodes, and its shape on the map.

use crate::geo::*;

const GRID_NM: f64 = 2.0;
const DIRECTION_NM: f64 = 50.0;
const SHAPE_STEP_NM: f64 = 0.5;

struct Leg {
    start: V3,
    ahead: V3,
    normal: V3,
    angle: f64,
    from_nm: f64,
}

/// Everything within `width` nm of a route.
pub struct Corridor {
    pub width: f64,
    pub samples: Vec<V3>,
    pub vectors: Vec<V3>,
    pub stations: Vec<f64>,
    pub length: f64,
    legs: Vec<Leg>,
}

impl Corridor {
    pub fn new(points: &[Place], width: f64) -> Result<Self, String> {
        let samples = sample_route(points)?;
        let (mut legs, mut from_nm) = (Vec::new(), 0.0);
        for p in points.windows(2) {
            let (a, b) = (vector(p[0]), vector(p[1]));
            let angle = 2.0 * (norm(sub(b, a)) / 2.0).min(1.0).asin();
            if angle * EARTH_NM < 1e-6 {
                continue;
            }
            let normal = unit(cross(a, b));
            legs.push(Leg { start: a, ahead: cross(normal, a), normal, angle, from_nm });
            from_nm += angle * EARTH_NM;
        }
        let stations: Vec<f64> = samples.iter().map(|s| s[2]).collect();
        Ok(Corridor {
            width,
            vectors: samples.iter().map(|s| vector((s[0], s[1]))).collect(),
            length: stations[stations.len() - 1],
            stations,
            samples,
            legs,
        })
    }

    /// (nm from the route, nm along the route)
    pub fn locate(&self, v: V3) -> (f64, f64) {
        let mut best = (f64::INFINITY, 0.0);
        for leg in &self.legs {
            let along = dot(v, leg.ahead).atan2(dot(v, leg.start)).clamp(0.0, leg.angle);
            let nm = chord_nm(norm(sub(v, mix(leg.start, along.cos(), leg.ahead, along.sin()))));
            if nm < best.0 {
                best = (nm, leg.from_nm + along * EARTH_NM);
            }
        }
        best
    }

    /// For each route sample, the main direction of the 50 nm around it, found by PCA.
    pub fn directions(&self) -> Vec<V3> {
        self.stations.iter().map(|station| {
            let low = search_left(&self.stations, station - DIRECTION_NM / 2.0);
            let high = search_left(&self.stations, station + DIRECTION_NM / 2.0);
            let end = high.max(low + 2).min(self.vectors.len());
            let window = if end < low + 2 { &self.vectors[self.vectors.len() - 2..] } else { &self.vectors[low..end] };
            let axis = main_axis(window);
            // PCA finds a line, not a heading: point it the way the route is flown.
            if dot(axis, sub(window[window.len() - 1], window[0])) >= 0.0 { axis } else { axis.map(|v| -v) }
        }).collect()
    }

    /// Points along the middle of each leg, at most `step` nm apart.
    pub fn trace(&self, step: f64) -> Vec<V3> {
        self.legs.iter().flat_map(|leg| {
            let count = (leg.angle * EARTH_NM / step).ceil() as usize;
            (0..=count).map(move |i| {
                let t = leg.angle * i as f64 / count as f64;
                mix(leg.start, t.cos(), leg.ahead, t.sin())
            })
        }).collect()
    }

    /// (lat, lon) of the worldwide grid points in the corridor. roadmap.py describes the grid.
    pub fn nodes(&self) -> Vec<Place> {
        let pad = (self.width + GRID_NM) / 60.0;
        let step = GRID_NM / 60.0;
        let range = |k: usize| self.samples.iter().fold((f64::INFINITY, f64::NEG_INFINITY), |r, s| (r.0.min(s[k]), r.1.max(s[k])));
        let (lats, lons) = (range(0), range(1));
        let mut found = Vec::new();
        for row in ((lats.0 - pad) / step).floor() as i64..=((lats.1 + pad) / step).ceil() as i64 {
            let lat = row as f64 * step;
            if lat.abs() > 90.0 {
                continue;
            }
            let columns = (360.0 * lat.to_radians().cos() / step).round_ties_even().max(1.0);
            let lon_pad = pad / (lat.abs() + pad).min(90.0).to_radians().cos().max(1e-6);
            let first = ((lons.0 - lon_pad + 180.0) * columns / 360.0).floor() as i64;
            let last = ((lons.1 + lon_pad + 180.0) * columns / 360.0).ceil() as i64;
            for index in first..=last.min(first + columns as i64 - 1) {
                let place = (lat, index.rem_euclid(columns as i64) as f64 * 360.0 / columns - 180.0);
                if self.locate(vector(place)).0 <= self.width {
                    found.push(place);
                }
            }
        }
        found
    }

    /// The shape for drawing, as numbers: how many areas, then for each its point count and (lat, lon)
    /// points; and how many outlines, in the same form. roadmap.corridor_shape describes both.
    pub fn shape(&self, first_lon: f64, out: &mut Vec<f64>) {
        let (inner, across) = ((self.width / EARTH_NM).cos(), (self.width / EARTH_NM).sin());
        let half_turn: Vec<(f64, f64)> = (0..49).map(|i| (std::f64::consts::PI * i as f64 / 48.0).sin_cos()).collect();
        let round = |v: f64| (v * 1e6).round_ties_even() / 1e6;
        let (mut areas, mut outline): (Vec<Vec<Place>>, Vec<Vec<Place>>) = Default::default();
        let mut lon = first_lon;
        for leg in &self.legs {
            let steps = (leg.angle * EARTH_NM / SHAPE_STEP_NM).ceil().clamp(1.0, 2000.0) as usize;
            let middle: Vec<V3> = (0..=steps).map(|i| {
                let t = leg.angle * i as f64 / steps as f64;
                mix(leg.start, t.cos(), leg.ahead, t.sin())
            }).collect();
            let end = middle[steps];
            let end_ahead = cross(leg.normal, end);
            let mut ring: Vec<V3> = middle.iter().map(|&m| mix(m, inner, leg.normal, -across)).collect();
            ring.extend(half_turn.iter().map(|&(sin, cos)| mix(end, inner, mix(end_ahead, sin, leg.normal, -cos), across)));
            ring.extend(middle.iter().rev().map(|&m| mix(m, inner, leg.normal, across)));
            ring.extend(half_turn.iter().map(|&(sin, cos)| mix(leg.start, inner, mix(leg.normal, cos, leg.ahead, -sin), across)));
            // Continuous over the antimeridian, and on the same copy of the world as the route.
            let mut before = lon;
            let places: Vec<Place> = ring.iter().map(|&v| {
                let (lat, lon) = lat_lon(v);
                before = near_lon(lon, before);
                (round(lat), round(before))
            }).collect();
            let mut run = Vec::new();
            for (&v, &place) in ring.iter().zip(&places) {
                if self.locate(v).0 < self.width - 1e-3 { // hidden inside another leg
                    outline.push(std::mem::take(&mut run));
                } else {
                    run.push(place);
                }
            }
            outline.push(run);
            areas.push(places);
            lon = near_lon(lat_lon(end).1, lon);
        }
        outline.retain(|run| run.len() > 1);
        for lines in [areas, outline] {
            out.push(lines.len() as f64);
            for line in lines {
                out.push(line.len() as f64);
                out.extend(line.iter().flat_map(|p| [p.0, p.1]));
            }
        }
    }
}

/// The direction in which points vary most: the leading eigenvector of their scatter, by Jacobi's method.
fn main_axis(points: &[V3]) -> V3 {
    let count = points.len() as f64;
    let mean = points.iter().fold([0.0; 3], |sum, p| mix(sum, 1.0, *p, 1.0 / count));
    let mut a = [[0.0; 3]; 3];
    for p in points {
        let d = sub(*p, mean);
        for i in 0..3 {
            for j in 0..3 {
                a[i][j] += d[i] * d[j];
            }
        }
    }
    let mut vectors = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]; // in columns
    for _ in 0..12 {
        for (p, q) in [(0, 1), (0, 2), (1, 2)] {
            if a[p][q] == 0.0 {
                continue;
            }
            let theta: f64 = (a[q][q] - a[p][p]) / (2.0 * a[p][q]);
            let t = theta.signum() / (theta.abs() + (theta * theta + 1.0).sqrt());
            let c = 1.0 / (t * t + 1.0).sqrt();
            let s = t * c;
            for k in 0..3 {
                (a[k][p], a[k][q]) = (c * a[k][p] - s * a[k][q], s * a[k][p] + c * a[k][q]);
            }
            for k in 0..3 {
                (a[p][k], a[q][k]) = (c * a[p][k] - s * a[q][k], s * a[p][k] + c * a[q][k]);
                (vectors[k][p], vectors[k][q]) =
                    (c * vectors[k][p] - s * vectors[k][q], s * vectors[k][p] + c * vectors[k][q]);
            }
        }
    }
    let top = (0..3).max_by(|&i, &j| a[i][i].total_cmp(&a[j][j])).unwrap_or(0);
    unit([vectors[0][top], vectors[1][top], vectors[2][top]])
}

//! Geometry on a spherical earth, and the route as a list of samples.

pub const EARTH_NM: f64 = 3440.065;
pub const FT_PER_NM: f64 = 1852.0 / 0.3048;
const MAX_ROUTE_NM: f64 = 10_000.0;
const STEP_NM: f64 = 1.0;

pub type V3 = [f64; 3];
/// Latitude and longitude in degrees.
pub type Place = (f64, f64);

pub fn dot(a: V3, b: V3) -> f64 {
    a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}

pub fn cross(a: V3, b: V3) -> V3 {
    [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
}

pub fn sub(a: V3, b: V3) -> V3 {
    [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
}

/// a x s + b x t
pub fn mix(a: V3, s: f64, b: V3, t: f64) -> V3 {
    [a[0] * s + b[0] * t, a[1] * s + b[1] * t, a[2] * s + b[2] * t]
}

pub fn norm(a: V3) -> f64 {
    dot(a, a).sqrt()
}

pub fn unit(a: V3) -> V3 {
    let n = norm(a);
    [a[0] / n, a[1] / n, a[2] / n]
}

pub fn vector((lat, lon): Place) -> V3 {
    let (lat, lon) = (lat.to_radians(), lon.to_radians());
    [lat.cos() * lon.cos(), lat.cos() * lon.sin(), lat.sin()]
}

pub fn lat_lon(v: V3) -> Place {
    (v[2].clamp(-1.0, 1.0).asin().to_degrees(), v[1].atan2(v[0]).to_degrees())
}

/// Distance along the earth for a straight line of this length through a unit sphere.
#[inline]
pub fn chord_nm(chord: f64) -> f64 {
    let x = chord / 2.0;
    if x > 0.15 {
        return 2.0 * EARTH_NM * x.min(1.0).asin();
    }
    // The first terms of the series for the arcsine: within 1e-8 nm here, and much quicker.
    let y = x * x;
    2.0 * EARTH_NM * x
        * (1.0 + y * (1.0 / 6.0 + y * (3.0 / 40.0 + y * (15.0 / 336.0 + y * (105.0 / 3456.0 + y * (945.0 / 42240.0))))))
}

/// Distance along the earth, given the cosine of the angle.
#[inline]
pub fn angle_nm(cosine: f64) -> f64 {
    chord_nm((2.0 - 2.0 * cosine).max(0.0).sqrt())
}

pub fn distance_nm(a: Place, b: Place) -> f64 {
    let (la, lb) = (a.0.to_radians(), b.0.to_radians());
    let h = ((lb - la) / 2.0).sin().powi(2) + la.cos() * lb.cos() * ((b.1 - a.1).to_radians() / 2.0).sin().powi(2);
    2.0 * EARTH_NM * h.sqrt().min(1.0).asin()
}

/// Radians, clockwise from north.
pub fn course(a: Place, b: Place) -> f64 {
    let (la, lb, dl) = (a.0.to_radians(), b.0.to_radians(), (b.1 - a.1).to_radians());
    (dl.sin() * lb.cos()).atan2(la.cos() * lb.sin() - la.sin() * lb.cos() * dl.cos())
}

pub fn project(a: Place, course: f64, nm: f64) -> Place {
    let (la, lo, d) = (a.0.to_radians(), a.1.to_radians(), nm / EARTH_NM);
    let lb = (la.sin() * d.cos() + la.cos() * d.sin() * course.cos()).asin();
    let dl = (course.sin() * d.sin() * la.cos()).atan2(d.cos() - la.sin() * lb.sin());
    (lb.to_degrees(), ((lo + dl).to_degrees() + 180.0).rem_euclid(360.0) - 180.0)
}

/// The copy of a longitude nearest to another.
pub fn near_lon(lon: f64, to: f64) -> f64 {
    lon + 360.0 * ((to - lon) / 360.0).round_ties_even()
}

/// (lat, lon, nm along the route) every 1 nm along each leg, and at every waypoint.
pub fn sample_route(points: &[Place]) -> Result<Vec<V3>, String> {
    let total: f64 = points.windows(2).map(|p| distance_nm(p[0], p[1])).sum();
    if total > MAX_ROUTE_NM {
        return Err("That route is too long (the limit is 10,000 nm).".into());
    }
    let mut samples = vec![[points[0].0, points[0].1, 0.0]];
    let mut add = |(lat, lon): Place, along| {
        let before = samples[samples.len() - 1][1];
        samples.push([lat, near_lon(lon, before), along]); // continuous over the antimeridian
    };
    let mut start = 0.0;
    for p in points.windows(2) {
        let (nm, course) = (distance_nm(p[0], p[1]), course(p[0], p[1]));
        if nm < 1e-6 {
            continue;
        }
        for step in 1..(nm / STEP_NM).ceil() as usize {
            let along = step as f64 * STEP_NM;
            add(project(p[0], course, along), start + along);
        }
        start += nm;
        add(p[1], start);
    }
    if samples.len() < 2 {
        return Err("The route has no length.".into());
    }
    Ok(samples)
}

/// (east, north) in nm from a place to a unit vector, given its distance.
#[inline]
pub fn offset(at: &Frame, to: V3, nm: f64) -> (f64, f64) {
    let east = to[1] * at.cos_lon - to[0] * at.sin_lon;
    let north = to[2] * at.cos_lat - at.sin_lat * (to[0] * at.cos_lon + to[1] * at.sin_lon);
    let scale = nm / east.hypot(north).max(1e-12);
    (east * scale, north * scale)
}

/// The directions of east and north at a place.
pub struct Frame {
    sin_lat: f64,
    cos_lat: f64,
    sin_lon: f64,
    cos_lon: f64,
}

impl Frame {
    pub fn new((lat, lon): Place) -> Self {
        let ((sin_lat, cos_lat), (sin_lon, cos_lon)) = (lat.to_radians().sin_cos(), lon.to_radians().sin_cos());
        Frame { sin_lat, cos_lat, sin_lon, cos_lon }
    }
}

/// numpy.searchsorted, side "left".
pub fn search_left(sorted: &[f64], value: f64) -> usize {
    sorted.partition_point(|v| *v < value)
}

/// numpy.interp
pub fn interpolate(x: f64, xs: impl Fn(usize) -> f64, ys: impl Fn(usize) -> f64, count: usize) -> f64 {
    if x <= xs(0) {
        return ys(0);
    }
    if x >= xs(count - 1) {
        return ys(count - 1);
    }
    let (mut low, mut high) = (0, count - 1);
    while high - low > 1 {
        let middle = (low + high) / 2;
        if xs(middle) <= x { low = middle } else { high = middle }
    }
    ys(low) + (ys(high) - ys(low)) * (x - xs(low)) / (xs(high) - xs(low))
}

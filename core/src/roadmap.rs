//! One request: the aircraft, the route, the weather, and the leg being planned.

use crate::airspace::Zone;
use crate::chart::{Chart, ClassB};
use crate::geo::*;
use crate::glide::{self, Aircraft, Fields};
use crate::search::Edges;
use crate::winds::{self, Flight, Forecast};

#[derive(Default)]
pub struct Planner {
    pub airports: Vec<f64>,
    pub zones: Vec<Zone>,
    pub found: Edges,
    request: Option<Request>,
    chart: Option<Chart>,
}

struct Request {
    aircraft: Aircraft,
    width: f64,
    corrections: usize,
    extra: f64,
    floor_ft: f64,
    avoid: bool,
    points: Vec<Place>,
    fields: Fields,
    weather: Option<Weather>,
}

struct Weather {
    flight: Flight,
    samples: Vec<V3>,
    hours: Vec<f64>,
}

pub fn places(data: &[f64]) -> Vec<Place> {
    data.chunks_exact(2).map(|p| (p[0], p[1])).collect()
}

const NO_REQUEST: &str = "The calculation was not prepared.";

impl Planner {
    fn request(&self) -> Result<&Request, String> {
        self.request.as_ref().ok_or_else(|| NO_REQUEST.into())
    }

    fn chart(&self) -> Result<&Chart, String> {
        self.chart.as_ref().ok_or_else(|| NO_REQUEST.into())
    }

    pub fn begin(&mut self, data: &[f64]) -> Result<(), String> {
        (self.request, self.chart) = (None, None);
        let aircraft = Aircraft { safe_ratio: data[0], landing_ft: data[1], unpaved_ok: data[2] != 0.0 };
        self.request = Some(Request {
            fields: Fields::usable(&self.airports, &aircraft)?,
            aircraft, width: data[3], corrections: data[4] as usize, extra: data[5], floor_ft: data[6],
            avoid: data[7] != 0.0, points: places(&data[8..]), weather: None,
        });
        Ok(())
    }

    pub fn forecast_cells(&self, out: &mut Vec<f64>) -> Result<(), String> {
        let request = self.request()?;
        let (step, cells) = winds::cells(&sample_route(&request.points)?, request.width);
        out.push(step);
        out.extend(cells.iter().flat_map(|c| [c.0 as f64, c.1 as f64]));
        Ok(())
    }

    pub fn set_forecast(&mut self, data: &[f64]) -> Result<(), String> {
        let request = self.request.as_mut().ok_or(NO_REQUEST)?;
        let flight = Flight {
            forecast: Forecast::new(data[0], data[1] as usize, &data[6..])?,
            leaves: data[2], cruise_kt: data[3], glide_kt: data[4], altitude_ft: data[5],
        };
        let samples = sample_route(&request.points)?;
        request.weather = Some(Weather { hours: flight.hours(&samples), samples, flight });
        Ok(())
    }

    pub fn calculate(&self, path: &[f64], in_wind: bool, out: &mut Vec<f64>) -> Result<(), String> {
        let request = self.request()?;
        let flight = request.weather.as_ref().filter(|_| in_wind).map(|w| &w.flight);
        glide::calculate(&places(path), &request.fields, &request.aircraft, request.floor_ft, flight, out)
    }

    pub fn leg(&mut self, index: usize, out: &mut Vec<f64>) -> Result<(), String> {
        self.chart = None;
        let r = self.request()?;
        let flown: f64 = r.points[..=index].windows(2).map(|p| distance_nm(p[0], p[1])).sum();
        // Places are passed at the time they would be on the nominal route.
        let clock = |station: f64| r.weather.as_ref().map_or(0.0, |w| {
            interpolate(station + flown, |i| w.samples[i][2], |i| w.hours[i], w.hours.len())
        });
        let flight = r.weather.as_ref().map(|w| (&w.flight, &clock as &dyn Fn(f64) -> f64));
        let chart = Chart::new(index, &r.points, &r.fields, &r.aircraft, r.width, r.floor_ft,
                               r.avoid && !self.zones.is_empty(), flight)?;
        out.push(chart.altitude_count() as f64);
        out.extend(chart.places.iter().flat_map(|p| [p.0, p.1]));
        self.chart = Some(chart);
        Ok(())
    }

    pub fn altitudes(&self, from: usize, to: usize, out: &mut Vec<f32>) -> Result<(), String> {
        let request = self.request()?;
        self.chart()?.altitudes(from, to, &request.aircraft, request.weather.as_ref().map(|w| &w.flight), out);
        Ok(())
    }

    pub fn set_altitudes(&mut self, altitudes: &[f32]) -> Result<(), String> {
        let request = self.request.as_ref().ok_or(NO_REQUEST)?;
        let class_b = if request.avoid { Some(ClassB::new(&self.zones, &request.points)?) } else { None };
        self.chart.as_mut().ok_or(NO_REQUEST)?.complete(altitudes, class_b.as_ref());
        Ok(())
    }

    pub fn edges(&self, from: usize, to: usize, out: &mut Vec<f32>) -> Result<(), String> {
        self.chart()?.edges(from, to, out);
        Ok(())
    }

    pub fn reset_edges(&mut self) -> Result<(), String> {
        let count = self.chart()?.places.len();
        self.found.reset(count);
        Ok(())
    }

    pub fn search(&self, out: &mut Vec<f64>) -> Result<(), String> {
        let (request, chart) = (self.request()?, self.chart()?);
        let path = self.found.search(request.corrections, request.extra)
            .ok_or("No path was found on one of the legs.")?; // not expected: the straight leg is an edge
        out.extend(path[1..path.len() - 1].iter().flat_map(|&n| [chart.places[n].0, chart.places[n].1]));
        Ok(())
    }
}

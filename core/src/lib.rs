//! The calculations of Glide Planner. The Python modules of the same names in
//! tests/reference are what the tests compare them with, and explain the reasoning.
//!
//! The caller writes numbers to the buffer that input() or input32() returns, calls a function, and
//! reads what it left in output() or output32(). A function returns the count of numbers there, or
//! a negative number for an error, whose message is then in message().

mod airspace;
mod chart;
mod corridor;
mod geo;
mod glide;
mod roadmap;
mod search;
mod winds;

use std::cell::RefCell;

use roadmap::Planner;

#[derive(Default)]
struct State {
    input: Vec<f64>,
    input32: Vec<f32>,
    output: Vec<f64>,
    output32: Vec<f32>,
    message: String,
    planner: Planner,
}

thread_local!(static STATE: RefCell<State> = RefCell::default());

fn with<T>(work: impl FnOnce(&mut State) -> T) -> T {
    STATE.with(|state| work(&mut state.borrow_mut()))
}

fn run(work: impl FnOnce(&mut State) -> Result<(), String>) -> i32 {
    with(|s| {
        s.output.clear();
        s.output32.clear();
        match work(s) {
            Ok(()) => s.output.len().max(s.output32.len()) as i32,
            Err(message) => {
                s.message = message;
                -(s.message.len() as i32)
            }
        }
    })
}

#[no_mangle]
pub extern "C" fn input(count: usize) -> *mut f64 {
    with(|s| { s.input.clear(); s.input.resize(count, 0.0); s.input.as_mut_ptr() })
}

#[no_mangle]
pub extern "C" fn input32(count: usize) -> *mut f32 {
    with(|s| { s.input32.clear(); s.input32.resize(count, 0.0); s.input32.as_mut_ptr() })
}

#[no_mangle]
pub extern "C" fn output() -> *const f64 {
    with(|s| s.output.as_ptr())
}

#[no_mangle]
pub extern "C" fn output32() -> *const f32 {
    with(|s| s.output32.as_ptr())
}

#[no_mangle]
pub extern "C" fn message() -> *const u8 {
    with(|s| s.message.as_ptr())
}

/// Columns: latitude, longitude, elevation, and longest paved and unpaved runway in ft.
#[no_mangle]
pub extern "C" fn set_airports() -> i32 {
    run(|s| { s.planner.airports = std::mem::take(&mut s.input); Ok(()) })
}

/// See airspace::read.
#[no_mangle]
pub extern "C" fn set_zones() -> i32 {
    run(|s| { s.planner.zones = airspace::read(&s.input); Ok(()) })
}

/// Safe glide ratio, landing distance, unpaved, corridor width, corrections, extra, floor, avoid
/// class B; then (lat, lon) of each waypoint. Forgets any weather.
#[no_mangle]
pub extern "C" fn begin() -> i32 {
    run(|s| s.planner.begin(&s.input))
}

/// Returns the step in degrees and the (row, column) of each place to get a forecast for.
#[no_mangle]
pub extern "C" fn forecast_cells() -> i32 {
    run(|s| s.planner.forecast_cells(&mut s.output))
}

/// Step, hours, hours until departure, cruise and glide speed, altitude; then as Forecast::new.
#[no_mangle]
pub extern "C" fn set_forecast() -> i32 {
    run(|s| s.planner.set_forecast(&s.input))
}

/// The result for the path with these (lat, lon) points. See engine.js for its form.
#[no_mangle]
pub extern "C" fn calculate(in_wind: i32) -> i32 {
    run(|s| s.planner.calculate(&s.input, in_wind != 0, &mut s.output))
}

/// Corridor width, then (lat, lon) points. See Corridor::shape for what it returns.
#[no_mangle]
pub extern "C" fn corridor_shape() -> i32 {
    run(|s| {
        let points = roadmap::places(&s.input[1..]);
        corridor::Corridor::new(&points, s.input[0])?.shape(points[0].1, &mut s.output);
        Ok(())
    })
}

/// Prepare a leg. Returns how many altitudes there are to find, then (lat, lon) of each node.
#[no_mangle]
pub extern "C" fn leg(index: usize) -> i32 {
    run(|s| s.planner.leg(index, &mut s.output))
}

#[no_mangle]
pub extern "C" fn altitudes(from: usize, to: usize) -> i32 {
    run(|s| s.planner.altitudes(from, to, &mut s.output32))
}

/// Takes all altitudes, in input32.
#[no_mangle]
pub extern "C" fn set_altitudes() -> i32 {
    run(|s| s.planner.set_altitudes(&s.input32))
}

#[no_mangle]
pub extern "C" fn edges(from: usize, to: usize) -> i32 {
    run(|s| s.planner.edges(from, to, &mut s.output32))
}

/// Get ready to collect the edges of the current leg.
#[no_mangle]
pub extern "C" fn reset_edges() -> i32 {
    run(|s| s.planner.reset_edges())
}

/// Collect rows that edges() returned, in input32.
#[no_mangle]
pub extern "C" fn put_edges(from: usize) -> i32 {
    run(|s| { s.planner.found.put(from, &s.input32); Ok(()) })
}

/// Collect rows that this instance has just found itself.
#[no_mangle]
pub extern "C" fn keep_edges(from: usize) -> i32 {
    with(|s| s.planner.found.put(from, &s.output32));
    0
}

/// Returns (lat, lon) of each course correction on the current leg.
#[no_mangle]
pub extern "C" fn search() -> i32 {
    run(|s| s.planner.search(&mut s.output))
}

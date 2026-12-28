//! The search for a path through the edges. roadmap.py explains the reasoning.

use std::arch::wasm32::*;
use std::cmp::Ordering;
use std::collections::BinaryHeap;

const TURN_COST: f32 = 10.0;

/// Square matrices of the length and cost of every edge.
#[derive(Default)]
pub struct Edges {
    count: usize,
    length: Vec<f32>,
    cost: Vec<f32>,
}

/// table[r][n]: least total weight from node n to the last node using at most r more nodes.
type Table = Vec<Vec<f64>>;

impl Edges {
    pub fn reset(&mut self, count: usize) {
        self.count = count;
        for matrix in [&mut self.length, &mut self.cost] {
            matrix.clear();
            matrix.resize(count * count, f32::INFINITY);
        }
    }

    /// Store rows as Chart::edges returns them.
    pub fn put(&mut self, from: usize, data: &[f32]) {
        let (length, cost) = data.split_at(data.len() / 2);
        let at = from * self.count;
        self.length[at..at + length.len()].copy_from_slice(length);
        for (to, from) in self.cost[at..].iter_mut().zip(cost) {
            *to = from + TURN_COST;
        }
    }

    /// Weights are cost + price x length, or just the length if there is no price.
    fn cost_to_go(&self, price: Option<f32>, corrections: usize) -> Table {
        let n = self.count;
        let row = |matrix: &'_ [f32], i: usize| matrix[i * n..][..n].as_ptr();
        let weight = |i: usize| match price {
            None => self.length[i * n + n - 1],
            Some(p) if p > 0.0 => self.cost[i * n + n - 1] + p * self.length[i * n + n - 1],
            Some(_) => self.cost[i * n + n - 1],
        };
        let mut table = vec![(0..n).map(|i| weight(i) as f64).collect::<Vec<f64>>()];
        table[0][n - 1] = 0.0;
        for _ in 0..corrections {
            let last = &table[table.len() - 1];
            let next = (0..n).map(|i| {
                let best = match price {
                    None => least(row(&self.length, i), None, last),
                    Some(p) if p > 0.0 => least(row(&self.cost, i), Some((row(&self.length, i), p)), last),
                    Some(_) => least(row(&self.cost, i), None, last),
                };
                best.min(last[i])
            }).collect();
            table.push(next);
        }
        table
    }

    /// (price, cost_to_go table) giving the best lower bound on the cost of a path within limit.
    fn price_of_distance(&self, corrections: usize, limit: f64) -> (f64, Table) {
        let bound = |price: f64| {
            let table = self.cost_to_go(Some(price as f32), corrections);
            (table[corrections][0] - price * limit, price, table)
        };
        let mut best = bound(0.0);
        let (mut low, mut high) = (0.0, (best.0.abs() / limit).max(1.0) / 8.0);
        let mut trial = bound(high);
        while trial.0 > best.0 && high < 1e7 {
            low = best.1;
            best = trial;
            high *= 4.0;
            trial = bound(high);
        }
        let golden = (5f64.sqrt() - 1.0) / 2.0;
        let left = |low: f64, high: f64| bound(high - golden * (high - low));
        let right = |low: f64, high: f64| bound(low + golden * (high - low));
        let (mut a, mut b) = (left(low, high), right(low, high));
        for _ in 0..9 {
            let beaten = if a.0 >= b.0 {
                high = b.1;
                let next = left(low, high);
                std::mem::replace(&mut b, std::mem::replace(&mut a, next))
            } else {
                low = a.1;
                let next = right(low, high);
                std::mem::replace(&mut a, std::mem::replace(&mut b, next))
            };
            if beaten.0 > best.0 {
                best = beaten;
            }
        }
        for last in [a, b] {
            if last.0 > best.0 {
                best = last;
            }
        }
        (best.1, best.2)
    }

    /// Nodes of a path from the first to the last. Among paths at most (1 + extra) times as long as
    /// the shortest, one of least cost.
    pub fn search(&self, corrections: usize, extra: f64) -> Option<Vec<usize>> {
        let goal = self.count - 1;
        let length_left = self.cost_to_go(None, corrections);
        let cost_left = self.cost_to_go(Some(0.0), corrections);
        let shortest = length_left[corrections][0];
        if !shortest.is_finite() {
            return None;
        }
        let limit = shortest * (1.0 + extra) + 1e-3;
        let (price, priced_left) = self.price_of_distance(corrections, limit);

        // A longer way to a node may be the cheaper one, so keep every label that is not beaten on
        // length, cost and corrections at once.
        let mut kept: Vec<Vec<(f64, f64, usize)>> = vec![Vec::new(); goal + 1];
        let mut expanded: Vec<(usize, usize)> = Vec::new(); // (node, parent in this list)
        let mut heap = BinaryHeap::from([Label { estimate: 0.0, nm: 0.0, cost: 0.0, used: 0, node: 0, parent: usize::MAX }]);
        while let Some(label) = heap.pop() {
            let Label { nm, cost, used, node, parent, .. } = label;
            if node == goal {
                let (mut path, mut at) = (vec![goal], parent);
                while at != usize::MAX {
                    path.push(expanded[at].0);
                    at = expanded[at].1;
                }
                path.reverse();
                return Some(path);
            }
            if kept[node].iter().any(|k| k.0 <= nm && k.1 <= cost && k.2 <= used) {
                continue;
            }
            kept[node].push((nm, cost, used));
            expanded.push((node, parent));
            // From here the goal can always be next; anything else uses up a correction.
            let left = (corrections - used).saturating_sub(1);
            for to in if used == corrections { goal..goal + 1 } else { 0..goal + 1 } {
                let next_nm = nm + self.length[node * self.count + to] as f64;
                if !(next_nm + length_left[left][to] <= limit) {
                    continue;
                }
                let next_cost = cost + self.cost[node * self.count + to] as f64;
                // Least possible final cost, also counting what the remaining distance allows.
                let estimate = (next_cost + cost_left[left][to])
                    .max(next_cost + priced_left[left][to] + price * (next_nm - limit));
                heap.push(Label {
                    estimate, nm: next_nm, cost: next_cost, used: used + (to != goal) as usize, node: to,
                    parent: expanded.len() - 1,
                });
            }
        }
        None
    }
}

/// The least of weights + price x lengths + rest.
#[inline]
fn least(weights: *const f32, priced: Option<(*const f32, f32)>, rest: &[f64]) -> f64 {
    let mut best = [f64x2_splat(f64::INFINITY); 2];
    let mut result = f64::INFINITY;
    let whole = rest.len() / 4 * 4;
    // SAFETY: both rows are as long as `rest`.
    unsafe {
        for j in (0..whole).step_by(4) {
            let mut w = v128_load(weights.add(j) as *const v128);
            if let Some((lengths, price)) = priced {
                w = f32x4_add(w, f32x4_mul(v128_load(lengths.add(j) as *const v128), f32x4_splat(price)));
            }
            let upper = i64x2_shuffle::<1, 1>(w, w);
            let rest = rest.as_ptr().add(j) as *const v128;
            best[0] = f64x2_pmin(best[0], f64x2_add(f64x2_promote_low_f32x4(w), v128_load(rest)));
            best[1] = f64x2_pmin(best[1], f64x2_add(f64x2_promote_low_f32x4(upper), v128_load(rest.add(1))));
        }
        for j in whole..rest.len() {
            let w = *weights.add(j) + priced.map_or(0.0, |(lengths, price)| *lengths.add(j) * price);
            result = result.min(w as f64 + rest[j]);
        }
    }
    for b in best {
        result = result.min(f64x2_extract_lane::<0>(b)).min(f64x2_extract_lane::<1>(b));
    }
    result
}

struct Label {
    estimate: f64,
    nm: f64,
    cost: f64,
    used: usize,
    node: usize,
    parent: usize,
}

impl Ord for Label {
    /// Reversed, since BinaryHeap returns the greatest.
    fn cmp(&self, other: &Self) -> Ordering {
        other.estimate.total_cmp(&self.estimate)
            .then(other.nm.total_cmp(&self.nm))
            .then(other.cost.total_cmp(&self.cost))
            .then(other.used.cmp(&self.used))
            .then(other.node.cmp(&self.node))
    }
}
impl PartialOrd for Label {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}
impl PartialEq for Label {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}
impl Eq for Label {}

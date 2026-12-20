//! `impute.seasonal` (spec 061): holes and missing timestamps get the series' rhythm at the
//! level the series has at the edges of the gap.

use super::fill::{fill, interval, Usable};
use super::reference::{between, first_estimable, share, Profile};
use super::Patch;
use crate::error::Result;
use crate::finding::Window;
use crate::frame::SeriesFrame;
use std::cell::Cell;

/// A usable sample beside a gap: its time and how far it lies above its own profile.
type Edge = Option<(i64, f64)>;

pub(super) fn seasonal(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    window: Window,
    period_ns: i64,
    periods: usize,
    known: &Usable,
) -> Result<Patch> {
    let profile = Profile::new(known, "impute.seasonal", interval(raw), period_ns, periods)?;
    let grid = profile.grid();
    // The offset of the usable sample at `i`, when the profile exists at its time.
    let edge = |i: usize| -> Edge { profile.at(known.ts[i]).map(|p| (known.ts[i], known.values[i] - p)) };
    // The last usable sample before `t` and the first after it. Every timestamp of one gap
    // has the same two, so the last answer is kept.
    let last = Cell::new(None::<((Option<usize>, Option<usize>), (Edge, Edge))>);
    let edges = |t: i64| -> ((Option<usize>, Option<usize>), (Edge, Edge)) {
        let before = known.ts.partition_point(|&u| u < t).checked_sub(1);
        let after = Some(known.ts.partition_point(|&u| u <= t)).filter(|&i| i < known.ts.len());
        match last.get() {
            Some(kept) if kept.0 == (before, after) => kept,
            _ => {
                let found = ((before, after), (before.and_then(edge), after.and_then(edge)));
                last.set(Some(found));
                found
            }
        }
    };
    let estimate = |t: i64| {
        let at = profile.at(t)?;
        let offset = match edges(t).1 {
            (Some((t0, o0)), Some((t1, o1))) => between(o0, o1, share(t0, t, t1)),
            (Some((_, o)), None) | (None, Some((_, o))) => o,
            (None, None) => 0.0,
        };
        Some(at + offset).filter(|v| v.is_finite())
    };
    let hope = |t: i64| {
        // The gap ends at the first usable sample after `t` at the latest.
        let end = edges(t).0 .1.map(|i| known.ts[i]);
        let reach = |u: i64| profile.hope(u).filter(|c| end.is_none_or(|e| *c < e));
        first_estimable(t, grid, reach, estimate)
    };
    fill(raw, lo, hi, window, Some(grid), estimate, hope, None)
}

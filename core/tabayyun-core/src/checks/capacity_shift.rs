//! `energy.pv.capacity_shift` — a lasting step in a PV plant's daily peak (catalogue #32,
//! spec 064).
//!
//! A changed capacity data set, a re-rated inverter or a swapped sensor moves the daily peak
//! of a power series by a factor that stays. On the solar days of the site (UTC days without
//! a location) each day's peak over `ac_capacity` is its peak share. Cuts between the judged
//! days are tried with `min_days` days on each side; the level of a side is the 80 % upper
//! quantile of its `2 × min_days` judged days (clipped to the segment): clear days set a
//! plant's ceiling and cloudy days only pull days below it, so a cloudy week at the cut does
//! not lower the level of a lasting change. A cut counts when the lower of the two levels
//! lasts: the old level is no longer reached, so the 90 % upper quantile of the `2 × min_days`
//! judged days on its side of the cut stays at or below the midpoint of the two levels (at
//! most one of fourteen days may still reach above it) — and the lower side (the new
//! plateau after a drop, the old one before a rise) must hold the full `2 × min_days` judged
//! days inside the segment: so a cloudy week at the end of the record, or a short changed
//! plateau at its start or end, is no lasting shift. A drop is confirmed once its new level
//! has lasted the fortnight, a rise once the old level had lasted the fortnight before it.
//! Scattered cloudy days pull single days
//! down without lowering the ceiling of a steady plant, so ordinary weather gives no step
//! down and back up. Among the cuts whose change is within `LOCALISE_TOLERANCE` of the
//! largest, the one with the fewest days on the wrong side of the midpoint in its two
//! `2 × min_days` neighbourhoods is the day of the step (noise moves the quantile of a
//! window, not the day the plateau changes); the two halves are searched in turn (binary
//! segmentation).

use super::pv_clipping::{is_power_unit, NOT_POWER};
use super::{metric, Check, CheckContext, CheckOutput};
use crate::cross::num;
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::SeriesFrame;
use crate::solar;
use crate::time::format_utc;
use serde::{Deserialize, Serialize};

pub const ID: &str = "energy.pv.capacity_shift";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct CapacityShift {
    /// Days a step needs on each side; a level is taken over up to `2 × min_days` days.
    pub min_days: usize,
    /// Smallest relative change of the daily peak share that is reported.
    pub min_change: f64,
    pub severity: Severity,
}

impl Default for CapacityShift {
    fn default() -> Self {
        Self { min_days: 7, min_change: 0.10, severity: Severity::Medium }
    }
}

/// One judged day: its solar (or UTC) day number and the daily peak over the capacity.
#[derive(Debug, Clone, Copy)]
struct DayPeak {
    day: i64,
    share: f64,
}

/// A step found at `cut` in the judged days `lo..end`.
#[derive(Debug, Clone, Copy)]
struct Step {
    cut: usize,
    end: usize,
    before: f64,
    after: f64,
    change: f64,
}

impl CapacityShift {
    pub(crate) fn validate(&self) -> Result<()> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if self.min_days == 0 {
            return Err(invalid("min_days must be at least 1"));
        }
        if !(self.min_change.is_finite() && self.min_change > 0.0 && self.min_change < 1.0) {
            return Err(invalid("min_change must be above 0 and below 1"));
        }
        Ok(())
    }

    fn summary(before: f64, after: f64, change: f64, capacity: f64, unit: &str, day: i64) -> String {
        let verb = if change < 0.0 { "fell" } else { "rose" };
        format!(
            "Daily peak power {verb} from {} % to {} % of the AC capacity of {} {unit} on {} \
             (a change of {} %): the capacity data or the sensor shifted",
            num(before * 100.0),
            num(after * 100.0),
            num(capacity),
            format_utc(day),
            num(change * 100.0)
        )
    }
}

/// Nearest-rank upper quantile of a non-empty slice: `rank = ceil(q × n)`.
fn quantile(xs: &[f64], q: f64) -> f64 {
    let mut v = xs.to_vec();
    v.sort_by(|a, b| a.total_cmp(b));
    let n = v.len();
    let rank = ((n as f64 * q).ceil() as usize).clamp(1, n);
    v[rank - 1]
}

/// The level of a side: its 80 % upper quantile. Clear days set a PV plant's ceiling;
/// cloudy days only pull days below it, so the ceiling of a window is its upper quantile.
fn level(xs: &[f64]) -> f64 {
    quantile(xs, LEVEL_QUANTILE)
}

const LEVEL_QUANTILE: f64 = 0.8;

/// Quantile of the lower side's `2 × min_days` neighbourhood in the persistence rule: at most
/// one of its days may still reach above the midpoint (`ceil(0.9 × 14) = 13` of fourteen).
const HOLD_QUANTILE: f64 = 0.9;

/// Whether the lower of two levels lasts: the `2 × min_days` judged days on its own side of
/// the cut — the days after the cut when the series dropped, the days before it when it rose
/// — must no longer reach above the midpoint, their 90 % upper quantile at or below it, and
/// that side must hold its full `2 × min_days` judged days inside the segment. A short
/// clipped side (a cloudy week at the end of the record, a changed plateau shorter than the
/// fortnight at its start or end) is no lasting shift: the quantile of seven days is their
/// maximum, which a cloudy week meets trivially. A capacity ceiling that moved is not reached
/// any more: clear days would sit above the midpoint, so scattered cloudy days alone, which
/// pull single days down and leave the ceiling of the neighbourhood up, are no step.
fn lower_level_holds(
    shares: &[f64],
    lo: usize,
    hi: usize,
    cut: usize,
    mid: f64,
    dropping: bool,
    min_days: usize,
) -> bool {
    let span = min_days.saturating_mul(2);
    let days = if dropping {
        let end = hi.min(cut.saturating_add(span));
        if end.saturating_sub(cut) < span {
            return false;
        }
        &shares[cut..end]
    } else {
        let start = lo.max(cut.saturating_sub(span));
        if cut.saturating_sub(start) < span {
            return false;
        }
        &shares[start..cut]
    };
    quantile(days, HOLD_QUANTILE) <= mid
}

/// Days on the wrong side of the midpoint in the two `2 × min_days` neighbourhoods of the
/// cut (clipped to the segment): for a drop, a left day at or below the midpoint and a right
/// day above it; the opposite for a rise. A cut on the true day of a step puts no judged day
/// on the wrong side, while a cut shifted into the plateau puts days there — which localises
/// the step on noisy plateaus where the quantiles of several cuts differ only by noise, and
/// over two weeks a single cloudy day at a window's edge cannot tie the true cut.
fn wrong_side(
    shares: &[f64],
    lo: usize,
    hi: usize,
    cut: usize,
    mid: f64,
    dropping: bool,
    min_days: usize,
) -> usize {
    let span = min_days.saturating_mul(2);
    let left = &shares[lo.max(cut.saturating_sub(span))..cut];
    let right = &shares[cut..hi.min(cut.saturating_add(span))];
    if dropping {
        left.iter().filter(|&&x| x <= mid).count() + right.iter().filter(|&&x| x > mid).count()
    } else {
        left.iter().filter(|&&x| x > mid).count() + right.iter().filter(|&&x| x <= mid).count()
    }
}

/// The ceiling of one side of a cut: the 80 % upper quantile of the `2 × min_days` judged
/// days on that side of the cut (clipped to the segment). Clear days set a plant's ceiling
/// and cloudy days only pull days below it; over the fortnight on each side a cloudy week
/// near the cut — or a single cloudy day that happens to sit above the new level — does not
/// lower the ceiling, so a lasting change reports the clear-day levels of both sides instead
/// of the level of a cloudy first week after a step.
fn side_level(shares: &[f64], lo: usize, hi: usize, cut: usize, min_days: usize, before: bool) -> f64 {
    let span = min_days.saturating_mul(2);
    let days = if before {
        &shares[lo.max(cut.saturating_sub(span))..cut]
    } else {
        &shares[cut..hi.min(cut.saturating_add(span))]
    };
    level(days)
}

/// Relative width below the largest change within which a cut is still a candidate for the day
/// of the step: over a fortnight the 80 % quantile moves by less than a percent of the change
/// under daily noise, while a cut a few days into the plateau has a different change (a cloudy
/// day above the new level in its window lifts that side's level and lowers its change).
const LOCALISE_TOLERANCE: f64 = 0.02;

/// Binary segmentation: find the cut with the largest relative change between the levels
/// (`side_level`) of the `2 × min_days` days on each side, keep it when it reaches `min_change`
/// and the lower level lasts (`lower_level_holds`), and search both halves. Among the cuts
/// whose change is within `LOCALISE_TOLERANCE` of the largest, the one with the fewest days on
/// the wrong side of the midpoint is the day of the step; equal cuts are decided by the cost of
/// their windows and then by the change itself. A cut below `min_change` is no candidate.
fn find_steps(shares: &[f64], lo: usize, hi: usize, min_days: usize, min_change: f64, out: &mut Vec<Step>) {
    // Compared this way round, a huge `min_days` (up to `usize::MAX`) cannot overflow.
    let n = hi.saturating_sub(lo);
    if min_days == 0 || n < 2 || min_days > n / 2 {
        return;
    }
    let deviation = |slice: &[f64], m: f64| slice.iter().map(|x| (x - m).abs()).sum::<f64>();
    // (cut, before, after, change, wrong-side days, cost)
    let mut candidates: Vec<(usize, f64, f64, f64, usize, f64)> = Vec::new();
    for k in (lo + min_days)..=(hi - min_days) {
        let (left, right) = (&shares[k - min_days..k], &shares[k..k + min_days]);
        let before = side_level(shares, lo, hi, k, min_days, true);
        let after = side_level(shares, lo, hi, k, min_days, false);
        if before <= 0.0 {
            continue;
        }
        let change = after / before - 1.0;
        if change.abs() + 1e-12 < min_change {
            continue;
        }
        // A cloudy spell of a few days lifts or lowers one window without moving the plant:
        // the cut only counts when the old ceiling is no longer reached (see the rule).
        let mid = (before + after) / 2.0;
        if !lower_level_holds(shares, lo, hi, k, mid, change < 0.0, min_days) {
            continue;
        }
        // Among cuts with the same change the one whose windows sit closest to their levels
        // is the day of the step: a step at day 10 is not at day 7 with a mixed window.
        let cost = deviation(left, before) + deviation(right, after);
        let wrong = wrong_side(shares, lo, hi, k, mid, change < 0.0, min_days);
        candidates.push((k, before, after, change, wrong, cost));
    }
    if candidates.is_empty() {
        return;
    }
    let largest = candidates.iter().map(|c| c.3.abs()).fold(0.0_f64, f64::max);
    let floor = largest * (1.0 - LOCALISE_TOLERANCE) - 1e-12;
    let best = candidates.into_iter().filter(|c| c.3.abs() >= floor).min_by(|a, b| {
        a.4.cmp(&b.4).then_with(|| a.5.total_cmp(&b.5)).then_with(|| b.3.abs().total_cmp(&a.3.abs()))
    });
    let Some((k, before, after, change, _, _)) = best else { return };
    out.push(Step { cut: k, end: hi, before, after, change });
    find_steps(shares, lo, k, min_days, min_change, out);
    find_steps(shares, k, hi, min_days, min_change, out);
}

impl Check for CapacityShift {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Consistency
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }

    fn run(&self, frame: &SeriesFrame, ctx: &CheckContext) -> Result<CheckOutput> {
        self.validate()?;
        let mut out = CheckOutput::default();
        if !is_power_unit(frame.meta.unit.as_deref()) {
            out.skipped.push((ID.into(), NOT_POWER.into()));
            return Ok(out);
        }
        let Some(capacity) = frame.meta.capacity() else {
            return Err(Error::MissingMetadata { check: ID.into(), field: "ac_capacity" });
        };
        let (f, _) = frame.normalized();
        if f.is_empty() {
            return Ok(out);
        }
        // Without a location the days are UTC days: solar days at longitude 0.
        let lon = f.meta.location().map_or(0.0, |(_, lon)| lon);
        let counts = |i: usize| f.values[i].is_finite() && f.quality[i] != crate::Quality::Bad;

        // Each day with data: its peak over the capacity.
        let mut judged: Vec<DayPeak> = Vec::new();
        let mut s = 0;
        while s < f.len() {
            let day = solar::solar_day(f.ts[s], lon);
            let mut e = s + 1;
            while e < f.len() && solar::solar_day(f.ts[e], lon) == day {
                e += 1;
            }
            let peak = (s..e).filter(|&i| counts(i)).map(|i| f.values[i]).fold(f64::NEG_INFINITY, f64::max);
            if peak.is_finite() {
                let share = peak / capacity;
                out.metrics.push(metric(ID, &f, "peak_share", solar::solar_day_start(day, lon), share));
                if peak > 0.0 {
                    judged.push(DayPeak { day, share });
                }
            }
            s = e;
        }
        let mut steps: Vec<Step> = Vec::new();
        let shares: Vec<f64> = judged.iter().map(|d| d.share).collect();
        find_steps(&shares, 0, judged.len(), self.min_days, self.min_change, &mut steps);
        steps.sort_by_key(|s| s.cut);

        let unit = f.meta.unit.as_deref().map_or("", str::trim);
        for step in steps {
            let first = &judged[step.cut];
            let last = &judged[step.end - 1];
            let window = Window::new(
                solar::solar_day_start(first.day, lon),
                solar::solar_day_start(last.day.saturating_add(1), lon),
            );
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Consistency,
                self.severity,
                window,
                ctx.window.overlap_fraction(&window),
                Self::summary(step.before, step.after, step.change, capacity, unit, window.start),
                serde_json::json!({
                    "rule": "capacity_shift", "before": step.before, "after": step.after,
                    "change_pct": step.change * 100.0, "limit_pct": self.min_change * 100.0,
                    "ac_capacity": capacity, "capacity_before": step.before * capacity,
                    "capacity_after": step.after * capacity, "day_of_change": window.start,
                    "days_before": self.min_days, "days_after": self.min_days,
                    "from": window.start, "to": window.end,
                }),
            ));
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::frame::SeriesMeta;
    use crate::time::{NS_PER_MIN, NS_PER_SEC};

    const T0: i64 = 1_718_841_600 * NS_PER_SEC; // 2024-06-20T00:00Z
    const STEP: i64 = 10 * NS_PER_MIN;
    const PER_DAY: usize = 144;
    const CAP: f64 = 100.0;

    /// A PV plant with a sine-shaped daily curve whose peak is `share` × the capacity.
    fn plant(shares: &[f64]) -> SeriesFrame {
        let mut ts = Vec::new();
        let mut values = Vec::new();
        for (d, &share) in shares.iter().enumerate() {
            for k in 0..PER_DAY {
                let hour = k as f64 * 24.0 / PER_DAY as f64;
                let shape = if (6.0..=18.0).contains(&hour) {
                    (std::f64::consts::PI * (hour - 6.0) / 12.0).sin()
                } else {
                    0.0
                };
                ts.push(T0 + (d * PER_DAY + k) as i64 * STEP);
                values.push(CAP * share * shape);
            }
        }
        let mut meta = SeriesMeta::new("power");
        meta.unit = Some("kW".into());
        meta.ac_capacity = Some(CAP);
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn run_with(params: serde_json::Value, f: &SeriesFrame) -> CheckOutput {
        let check: CapacityShift = serde_json::from_value(params).unwrap();
        check.run(f, &CheckContext::from_frame(f)).unwrap()
    }

    fn run(f: &SeriesFrame) -> CheckOutput {
        CapacityShift::default().run(f, &CheckContext::from_frame(f)).unwrap()
    }

    fn day_start(day: usize) -> i64 {
        T0 + day as i64 * PER_DAY as i64 * STEP
    }

    #[test]
    fn a_steady_plant_passes_with_a_peak_share_per_day() {
        let f = plant(&[0.9; 21]);
        let out = run(&f);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(out.skipped.is_empty());
        let shares: Vec<f64> =
            out.metrics.iter().filter(|m| m.name == "peak_share").map(|m| m.value).collect();
        assert_eq!(shares.len(), 21);
        assert!(shares.iter().all(|s| (s - 0.9).abs() < 1e-9), "{shares:?}");
        assert_eq!(out.metrics[0].ts, T0);
    }

    #[test]
    fn a_step_down_gives_one_finding_at_that_day() {
        let mut shares = vec![0.9; 10];
        shares.extend(vec![0.6; 14]);
        let out = run(&plant(&shares));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let x = &out.findings[0];
        assert_eq!((x.check_id.as_str(), x.series_id.as_str()), (ID, "power"));
        assert_eq!((x.dimension, x.severity), (Dimension::Consistency, Severity::Medium));
        let ev = &x.evidence;
        assert_eq!(ev["rule"], "capacity_shift");
        assert!((ev["before"].as_f64().unwrap() - 0.9).abs() < 1e-9);
        assert!((ev["after"].as_f64().unwrap() - 0.6).abs() < 1e-9);
        assert!((ev["change_pct"].as_f64().unwrap() + 100.0 / 3.0).abs() < 1e-6);
        assert_eq!(ev["ac_capacity"], CAP);
        assert!((ev["capacity_before"].as_f64().unwrap() - 90.0).abs() < 1e-9);
        assert!((ev["capacity_after"].as_f64().unwrap() - 60.0).abs() < 1e-9);
        assert_eq!(ev["day_of_change"], day_start(10));
        assert_eq!((x.window.start, x.window.end), (day_start(10), day_start(24)));
        assert_eq!((ev["from"].as_i64(), ev["to"].as_i64()), (Some(day_start(10)), Some(day_start(24))));
        assert_eq!((ev["days_before"].as_u64(), ev["days_after"].as_u64()), (Some(7), Some(7)));
        assert!(
            x.summary.contains("fell from 90 % to 60 %") && x.summary.contains("100 kW"),
            "{}",
            x.summary
        );
        assert!(x.summary.contains("2024-06-30"), "{}", x.summary);
    }

    #[test]
    fn a_step_up_and_back_gives_two_findings() {
        let mut shares = vec![0.9; 14];
        shares.extend(vec![0.6; 14]);
        shares.extend(vec![0.9; 14]);
        let out = run(&plant(&shares));
        assert_eq!(out.findings.len(), 2, "{:?}", out.findings);
        let (a, b) = (&out.findings[0], &out.findings[1]);
        assert_eq!(a.evidence["day_of_change"], day_start(14));
        assert!(a.evidence["change_pct"].as_f64().unwrap() < 0.0);
        assert_eq!(b.evidence["day_of_change"], day_start(28));
        assert!(b.evidence["change_pct"].as_f64().unwrap() > 0.0);
        assert!(b.evidence["change_pct"].as_f64().unwrap() > 40.0, "{:?}", b.evidence["change_pct"]);
        assert!(b.summary.contains("rose from 60 % to 90 %"), "{}", b.summary);
        // A small change is not reported.
        let mut small = vec![0.9; 10];
        small.extend(vec![0.85; 14]);
        assert!(run(&plant(&small)).findings.is_empty());
        assert!(run_with(serde_json::json!({"min_change": 0.02}), &plant(&small)).findings.len() == 1);
    }

    #[test]
    fn a_plateau_of_two_min_days_gives_both_steps_between_steady_stretches() {
        // Long steady stretches on both sides of a changed plateau of two weeks: the
        // persistence is judged in a bounded neighbourhood of the cut, not over the whole
        // remaining record.
        let mut shares = vec![0.9; 14];
        shares.extend(vec![0.6; 16]);
        shares.extend(vec![0.9; 14]);
        let out = run(&plant(&shares));
        assert_eq!(out.findings.len(), 2, "{:?}", out.findings);
        let (a, b) = (&out.findings[0], &out.findings[1]);
        assert_eq!(a.evidence["day_of_change"], day_start(14));
        assert!((a.evidence["change_pct"].as_f64().unwrap() + 100.0 / 3.0).abs() < 1e-6);
        assert_eq!(b.evidence["day_of_change"], day_start(30));
        assert!((b.evidence["change_pct"].as_f64().unwrap() - 50.0).abs() < 1e-6);
        // The same plateau at the very end of the record is one step.
        let mut end = vec![0.9; 14];
        end.extend(vec![0.6; 14]);
        let out = run(&plant(&end));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["day_of_change"], day_start(14));
        // A plateau shorter than the two-min_days neighbourhood is not told from a cloudy
        // spell and gives no step.
        let mut short = vec![0.9; 14];
        short.extend(vec![0.6; 10]);
        short.extend(vec![0.9; 14]);
        assert!(run(&plant(&short)).findings.is_empty());
    }

    #[test]
    fn a_cloudy_week_at_the_edge_of_the_record_and_a_short_plateau_there_are_no_step() {
        // The lower side must hold the full `2 × min_days` judged days inside the segment:
        // the quantile of a clipped seven-day side is its maximum, which one overcast week
        // meets trivially.
        let mut end_spell = vec![0.9; 30];
        end_spell.extend(vec![0.45; 7]);
        assert!(run(&plant(&end_spell)).findings.is_empty());
        // The mirror at the start of the record: the old level lasted eight days only.
        let mut start_spell = vec![0.45; 8];
        start_spell.extend(vec![0.9; 30]);
        assert!(run(&plant(&start_spell)).findings.is_empty());
        // A changed plateau shorter than the fortnight at the end gives no step; a level
        // lasting the fortnight gives one at its first day.
        for n in [8usize, 10, 12] {
            let mut short = vec![0.9; 30];
            short.extend(vec![0.6; n]);
            let out = run(&plant(&short));
            assert!(out.findings.is_empty(), "days={n}: {:?}", out.findings);
        }
        let mut lasting = vec![0.9; 30];
        lasting.extend(vec![0.6; 14]);
        let out = run(&plant(&lasting));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["day_of_change"], day_start(30));
        assert!((out.findings[0].evidence["change_pct"].as_f64().unwrap() + 100.0 / 3.0).abs() < 1e-6);
        // Thirteen low days at the end: the fortnight after cut 29 holds the one day above the
        // midpoint that the 90 % quantile tolerates, so the step is reported one day early.
        let mut thirteen = vec![0.9; 30];
        thirteen.extend(vec![0.6; 13]);
        let out = run(&plant(&thirteen));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["day_of_change"], day_start(29));
        // A rise is judged on the old level before its cut, not on the new level after it:
        // fourteen old days and seven new ones give a rise at day 14.
        let mut rise_end = vec![0.6; 14];
        rise_end.extend(vec![0.9; 7]);
        let out = run(&plant(&rise_end));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["day_of_change"], day_start(14));
    }

    #[test]
    fn noisy_plateaus_find_the_exact_day_of_change_both_ways() {
        // 0.1 % noise on every day: the 80 % quantile varies from cut to cut, so the cut whose
        // change is largest is not the day of the step; the cut with the fewest days on the
        // wrong side of the midpoint is.
        let mut state = 0x2f6e_2b1du64;
        let mut noise = || {
            state = state.wrapping_mul(6_364_136_223_846_793_005).wrapping_add(1_442_695_040_888_963_407);
            let u = ((state >> 33) as f64) / ((1u64 << 31) as f64);
            (u - 0.5) * 0.002 // +-0.001
        };
        for &(before, after) in &[(0.9, 0.6), (0.6, 0.9)] {
            for _ in 0..200 {
                let mut shares: Vec<f64> = Vec::with_capacity(40);
                for _ in 0..20 {
                    shares.push(before + noise());
                }
                for _ in 0..20 {
                    shares.push(after + noise());
                }
                let out = run(&plant(&shares));
                assert_eq!(out.findings.len(), 1, "{shares:?}: {:?}", out.findings);
                assert_eq!(out.findings[0].evidence["day_of_change"], day_start(20), "{shares:?}");
            }
        }
    }

    #[test]
    fn a_cloudy_day_a_zero_day_and_too_few_days_do_not_give_a_step() {
        // One day at 0.3 is no step.
        let mut shares = vec![0.9; 21];
        shares[10] = 0.3;
        assert!(run(&plant(&shares)).findings.is_empty());
        // A day with zero peak is not judged (an outage), and a short series gives no step.
        let mut zero = vec![0.9; 10];
        zero.extend(vec![0.0; 5]);
        zero.extend(vec![0.9; 6]);
        let out = run(&plant(&zero));
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(out.metrics.iter().filter(|m| m.name == "peak_share").count(), 21);
        let mut shares = vec![0.9; 5];
        shares.extend(vec![0.6; 5]);
        let out = run(&plant(&shares));
        assert!(out.findings.is_empty());
        assert_eq!(out.metrics.iter().filter(|m| m.name == "peak_share").count(), 10);
    }

    #[test]
    fn a_cloudy_spell_of_a_few_days_inside_a_steady_plant_is_no_step() {
        // Four to six overcast days in a row happen in winter; the plant did not change.
        for (low, n) in [(0.45, 4usize), (0.45, 5), (0.8, 5), (0.3, 6), (0.45, 7)] {
            let mut shares = vec![0.9; 14];
            shares.extend(vec![low; n]);
            shares.extend(vec![0.9; 14]);
            let out = run(&plant(&shares));
            assert!(out.findings.is_empty(), "low={low} days={n}: {:?}", out.findings);
        }
        // Also a dull spell of eight to twelve days leaves the ceiling of the fortnight
        // around it up, so it is no step either (a changed plateau of two weeks is).
        for n in 8..=12usize {
            let mut shares = vec![0.9; 14];
            shares.extend(vec![0.45; n]);
            shares.extend(vec![0.9; 14]);
            let out = run(&plant(&shares));
            assert!(out.findings.is_empty(), "days={n}: {:?}", out.findings);
        }
        // A real step still counts when a cloudy spell sits in the stretch before it, and
        // the cut lands on its day.
        let mut shares = vec![0.9; 14];
        for s in &mut shares[4..8] {
            *s = 0.3;
        }
        shares.extend(vec![0.6; 14]);
        let out = run(&plant(&shares));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["day_of_change"], day_start(14));
        assert!(out.findings[0].evidence["change_pct"].as_f64().unwrap() < -30.0);
    }

    /// Linear congruential generator for reproducible cloudy weather in the tests.
    struct Weather(u64);

    impl Weather {
        /// Uniform in `[0, 1)`.
        fn unit(&mut self) -> f64 {
            self.0 = self.0.wrapping_mul(6_364_136_223_846_793_005).wrapping_add(1_442_695_040_888_963_407);
            ((self.0 >> 33) as f64) / ((1u64 << 31) as f64)
        }

        /// A day's peak share: `base` on a clear day, 20 to 70 % of `base` on a cloudy one,
        /// which is the case with probability `p`.
        fn day(&mut self, base: f64, p: f64) -> f64 {
            if self.unit() < p {
                base * (0.2 + 0.5 * self.unit())
            } else {
                base
            }
        }
    }

    #[test]
    fn scattered_cloudy_days_in_a_steady_plant_give_no_step() {
        // A steady plant at 0.9 of capacity, 90 days, each day cloudy with probability p. The
        // cloudy days pull single days down; the ceiling of a fortnight stays at 0.9 unless a
        // whole two weeks lose their clear days.
        for &p in &[0.2, 0.3] {
            let mut weather = Weather(0x2f6e_2b1d);
            for _ in 0..50 {
                let shares: Vec<f64> = (0..90).map(|_| weather.day(0.9, p)).collect();
                let out = run(&plant(&shares));
                assert!(out.findings.is_empty(), "p={p}: {:?}", out.findings);
            }
        }
    }

    #[test]
    fn a_step_amid_scattered_cloudy_days_is_found_with_its_day() {
        // A 0.9 -> 0.6 step at day 30 of 60 with 20 % cloudy days: one finding per series,
        // the change of the two clear-day levels, the day of change exact in most series and
        // never more than five days off (cloudy weeks leave the localisation fuzzy).
        let mut weather = Weather(0x2f6e_2b1d);
        let mut exact = 0;
        for _ in 0..50 {
            let shares: Vec<f64> =
                (0..60).map(|d| weather.day(if d < 30 { 0.9 } else { 0.6 }, 0.2)).collect();
            let out = run(&plant(&shares));
            assert_eq!(out.findings.len(), 1, "{shares:?}");
            let ev = &out.findings[0].evidence;
            assert!(
                (ev["change_pct"].as_f64().unwrap() + 100.0 / 3.0).abs() < 1e-6,
                "{:?}",
                ev["change_pct"]
            );
            let day = (ev["day_of_change"].as_i64().unwrap() - T0) / (PER_DAY as i64 * STEP);
            assert!((day - 30).abs() <= 5, "day {day} of 60: {shares:?}");
            if day == 30 {
                exact += 1;
            }
        }
        assert!(exact >= 30, "the exact day in {exact} of 50 series");
    }

    #[test]
    fn a_step_amid_scattered_cloudy_days_keeps_the_clear_day_levels() {
        // The review's probe: a 0.9 -> 0.6 step at day 30 of 60, each day cloudy with
        // probability p, 500 seeded series per p. The level of a side is the 80 % quantile of
        // its fortnight, so the week at the cut being overcast does not pull the level of a
        // lasting change down: the step is reported with the two clear-day levels in every
        // series, at the day of the step in most and never more than eight days off (a long
        // overcast run after the step leaves the localisation fuzzy).
        for &p in &[0.2_f64, 0.3] {
            let mut weather = Weather(0x2f6e_2b1d);
            let mut exact = 0;
            for _ in 0..500 {
                let shares: Vec<f64> =
                    (0..60).map(|d| weather.day(if d < 30 { 0.9 } else { 0.6 }, p)).collect();
                let out = run(&plant(&shares));
                assert!(!out.findings.is_empty(), "p={p}: {shares:?}");
                let ev = &out.findings[0].evidence;
                assert!(
                    (ev["before"].as_f64().unwrap() - 0.9).abs() < 1e-9,
                    "p={p}: {:?}: {shares:?}",
                    ev["before"]
                );
                assert!(
                    (ev["after"].as_f64().unwrap() - 0.6).abs() < 1e-9,
                    "p={p}: {:?}: {shares:?}",
                    ev["after"]
                );
                assert!(
                    (ev["change_pct"].as_f64().unwrap() + 100.0 / 3.0).abs() < 1e-6,
                    "p={p}: {:?}",
                    ev["change_pct"]
                );
                let day = (ev["day_of_change"].as_i64().unwrap() - T0) / (PER_DAY as i64 * STEP);
                assert!((day - 30).abs() <= 8, "p={p}: day {day} of 60: {shares:?}");
                if day == 30 {
                    exact += 1;
                }
            }
            assert!(exact >= 300, "p={p}: the exact day in {exact} of 500 series");
        }
    }

    #[test]
    fn a_step_just_above_the_threshold_is_found_with_small_noise() {
        // A 0.90 -> 0.805 step (10.6 %, just above min_change 10 %) with +-0.05 % daily noise:
        // every series gives one finding — a cut a hair under the threshold is no candidate
        // and cannot take the finding from a cut that reaches it.
        let mut state = 0x9e37_79b9_7f4a_7c15u64;
        let mut noise = || {
            state = state.wrapping_mul(6_364_136_223_846_793_005).wrapping_add(1_442_695_040_888_963_407);
            let u = ((state >> 33) as f64) / ((1u64 << 31) as f64);
            (u - 0.5) * 0.0009
        };
        for _ in 0..200 {
            let mut shares: Vec<f64> = Vec::with_capacity(40);
            for _ in 0..20 {
                shares.push(0.9 + noise());
            }
            for _ in 0..20 {
                shares.push(0.805 + noise());
            }
            let out = run(&plant(&shares));
            assert_eq!(out.findings.len(), 1, "{shares:?}: {:?}", out.findings);
            let ch = out.findings[0].evidence["change_pct"].as_f64().unwrap();
            assert!((ch + 100.0 * 0.095 / 0.9).abs() < 0.1, "{ch}: {shares:?}");
        }
    }

    #[test]
    fn a_cloudy_week_at_the_cut_keeps_the_clear_day_levels_in_both_directions() {
        // Drop: days 0-29 at 0.9, the first six days after the step overcast, then 0.5 until
        // the end. Rise: the mirror, days 0-29 at 0.6 with the last six days overcast, then
        // 0.9. In both the finding is the step between the clear-day levels, not to or from
        // the cloudy week at the cut.
        let mut down = vec![0.9; 30];
        down.extend([0.15, 0.10, 0.20, 0.125, 0.25, 0.175]);
        down.extend(vec![0.5; 24]);
        let out = run(&plant(&down));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let ev = &out.findings[0].evidence;
        assert_eq!(ev["day_of_change"], day_start(30));
        assert!((ev["before"].as_f64().unwrap() - 0.9).abs() < 1e-9, "{:?}", ev["before"]);
        assert!((ev["after"].as_f64().unwrap() - 0.5).abs() < 1e-9, "{:?}", ev["after"]);
        assert!(
            (ev["change_pct"].as_f64().unwrap() + 100.0 * 4.0 / 9.0).abs() < 1e-6,
            "{:?}",
            ev["change_pct"]
        );

        let mut up = vec![0.6; 30];
        up.extend([0.12, 0.09, 0.20, 0.15, 0.10, 0.18]);
        up.extend(vec![0.9; 24]);
        let out = run(&plant(&up));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let ev = &out.findings[0].evidence;
        // The clear-day levels are reported; the day sits on the step or at the end of the
        // cloudy week (clouds below the new level count as days of the old regime).
        let day = (ev["day_of_change"].as_i64().unwrap() - T0) / (PER_DAY as i64 * STEP);
        assert!((30..=36).contains(&day), "day {day}: {:?}", out.findings);
        assert!((ev["before"].as_f64().unwrap() - 0.6).abs() < 1e-9, "{:?}", ev["before"]);
        assert!((ev["after"].as_f64().unwrap() - 0.9).abs() < 1e-9, "{:?}", ev["after"]);
        assert!((ev["change_pct"].as_f64().unwrap() - 50.0).abs() < 1e-6, "{:?}", ev["change_pct"]);
    }

    #[test]
    fn other_units_and_a_missing_capacity_are_skipped_or_reported() {
        let f = plant(&[0.9; 21]);
        let ctx = CheckContext::from_frame(&f);
        let mut energy = f.clone();
        energy.meta.unit = Some("kWh".into());
        assert_eq!(
            CapacityShift::default().run(&energy, &ctx).unwrap().skipped,
            vec![(ID.to_string(), NOT_POWER.to_string())]
        );
        let mut no_capacity = f.clone();
        no_capacity.meta.ac_capacity = None;
        let err = CapacityShift::default().run(&no_capacity, &ctx).unwrap_err();
        assert!(matches!(err, Error::MissingMetadata { ref check, field: "ac_capacity" } if check == ID));
        let empty = SeriesFrame::with_default_quality(f.meta.clone(), vec![], vec![]).unwrap();
        assert_eq!(CapacityShift::default().run(&empty, &ctx).unwrap().findings.len(), 0);
    }

    #[test]
    fn bad_params_are_invalid() {
        let f = plant(&[0.9; 21]);
        let ctx = CheckContext::from_frame(&f);
        for (params, message) in [
            (serde_json::json!({"min_days": 0}), "min_days must be at least 1"),
            (serde_json::json!({"min_change": 0}), "min_change must be above 0"),
            (serde_json::json!({"min_change": 1.5}), "min_change must be above 0"),
        ] {
            let check: CapacityShift = serde_json::from_value(params).unwrap();
            let err = check.run(&f, &ctx).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
        assert!(crate::Registry::build(ID, &serde_json::json!({"min_change": 2})).is_err());
    }

    #[test]
    fn a_huge_min_days_gives_no_finding_and_no_overflow() {
        let f = plant(&[0.9; 10]);
        let out = run_with(serde_json::json!({"min_days": 9_223_372_036_854_775_808u64}), &f);
        assert!(out.findings.is_empty());
        let out = run_with(serde_json::json!({"min_days": 5}), &f);
        assert!(out.findings.is_empty(), "2 × min_days days are not there");
    }

    #[test]
    fn the_lower_level_holds_only_while_the_old_ceiling_is_no_longer_reached() {
        // 2 × min_days = 6 days on the lower side of the cut: the 90 % quantile of six is
        // the largest, so every one of them must lie at or below the midpoint.
        let six_low = [0.9, 0.9, 0.9, 0.9, 0.45, 0.45, 0.45, 0.45, 0.45, 0.45, 0.9, 0.9];
        assert!(lower_level_holds(&six_low, 0, 12, 4, 0.675, true, 3));
        let mut one_clear = six_low;
        one_clear[6] = 0.9;
        assert!(!lower_level_holds(&one_clear, 0, 12, 4, 0.675, true, 3));
        // The side is clipped to the segment, so it must hold the full `2 × min_days` judged
        // days there: a cloudy week at the end of the record is no lasting shift.
        let end = [0.9, 0.9, 0.9, 0.6, 0.6, 0.6, 0.6];
        assert!(!lower_level_holds(&end, 0, 7, 3, 0.75, true, 3));
        assert!(!lower_level_holds(&end, 0, 6, 3, 0.75, true, 3));
        let full = [0.9, 0.9, 0.9, 0.6, 0.6, 0.6, 0.6, 0.6, 0.6];
        assert!(lower_level_holds(&full, 0, 9, 3, 0.75, true, 3));
        // Fourteen days tolerate one day that still reaches above the midpoint (at most one
        // of fourteen, `ceil(0.9 × 14) = 13`); two are too many.
        let mut fortnight = vec![0.45; 20];
        fortnight[..3].iter_mut().for_each(|x| *x = 0.9);
        assert!(lower_level_holds(&fortnight, 0, 20, 3, 0.675, true, 7));
        fortnight[10] = 0.9;
        assert!(lower_level_holds(&fortnight, 0, 20, 3, 0.675, true, 7));
        fortnight[11] = 0.9;
        assert!(!lower_level_holds(&fortnight, 0, 20, 3, 0.675, true, 7));
        // A rise is judged on the days before the cut.
        let mut rise = vec![0.45; 20];
        rise[14..].iter_mut().for_each(|x| *x = 0.9);
        assert!(lower_level_holds(&rise, 0, 20, 14, 0.675, false, 7));
        rise[2] = 0.9;
        assert!(lower_level_holds(&rise, 0, 20, 14, 0.675, false, 7));
        rise[8] = 0.9;
        assert!(!lower_level_holds(&rise, 0, 20, 14, 0.675, false, 7));
    }

    #[test]
    fn the_level_is_the_eighty_percent_upper_quantile_by_nearest_rank() {
        // 7 days: rank ceil(5.6) = 6 -> the second largest value.
        assert_eq!(level(&[0.9, 0.9, 0.9, 0.9, 0.9, 0.2, 0.1]), 0.9);
        assert_eq!(level(&[0.9, 0.9, 0.45, 0.45, 0.45, 0.45, 0.45]), 0.9);
        // 6 of 7 cloudy days pull the level down.
        assert_eq!(level(&[0.9, 0.45, 0.45, 0.45, 0.45, 0.45, 0.45]), 0.45);
        // Two values: rank ceil(1.6) = 2 -> the larger one.
        assert_eq!(level(&[0.9, 0.6]), 0.9);
        // One value and 14 values keep the rank inside the slice.
        assert_eq!(level(&[0.7]), 0.7);
        assert_eq!(level(&[0.6; 12]), 0.6);
    }

    #[test]
    fn the_registry_runs_the_check_under_its_id() {
        let info = crate::Registry::catalogue().into_iter().find(|c| c.id == ID).expect("in catalogue");
        assert_eq!(info.scope, crate::registry::CheckScope::Series);
        let configs =
            vec![crate::CheckConfig { id: ID.into(), params: serde_json::Value::Null, enabled: true }];
        let f = plant(&[0.9; 21]);
        let out = crate::Registry::run(&configs, &f, &CheckContext::from_frame(&f)).unwrap();
        assert!(out.findings.is_empty() && out.skipped.is_empty());
    }
}

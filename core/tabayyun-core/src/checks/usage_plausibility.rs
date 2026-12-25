//! `energy.metering.usage_plausibility` — a meter stopped, slowed or jumped (catalogue #26,
//! spec 042, ADR-0021).
//!
//! The single-series part of check 26, for interval energy (unit Wh, kWh, MWh or GWh, and not of kind
//! `counter`). Days are UTC days; a day counts when it has at least `min_coverage` of its
//! expected intervals with usable values. Two rules:
//!
//! - `zeros` (AEMO Metrology Procedure Part B §10.2(c)): a day with more zero intervals than
//!   the `zeros_quantile` (nearest rank) of all other counted days in the frame. Needs
//!   `min_days` other days.
//! - `high_low` (UBP §1.5.1): the average daily usage of the last `recent` deviates by more
//!   than `pct` from the same span one year (365 days) earlier, or, when the frame does not
//!   hold that, from the span directly before. Each span needs counted days for half its
//!   length.
//!
//! Negative values count as usage as they are (negative consumption is `tby.non_negative`'s
//! finding). The reactive rule of check 26 needs a second series and is the cross check
//! `energy.metering.reactive_without_active`.

use super::{duration_param, expected_interval, metric, Check, CheckContext, CheckOutput};
use crate::cross::num;
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::{SeriesFrame, SeriesKind};
use crate::time::{format_utc, NS_PER_DAY};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const ID: &str = "energy.metering.usage_plausibility";
/// Why the check did not run on a series that is no meter's interval data.
pub const NOT_METERING: &str = "not a metering series";
const ENERGY_UNITS: &[&str] = &["wh", "kwh", "mwh", "gwh"];
/// "One year earlier" in days: UTC days carry no calendar, and 365 keeps the span's length.
const YEAR_DAYS: i64 = 365;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct UsagePlausibility {
    /// Quantile of zero intervals per day in the other days (AEMO §10.2(c)).
    pub zeros_quantile: f64,
    /// Other days needed for the zero rule.
    pub min_days: usize,
    /// Allowed deviation of average daily usage (UBP §1.5.1: 25 %).
    pub pct: f64,
    /// Span whose average daily usage is judged, ending at the newest full day.
    pub recent: String,
    /// Share of a day's intervals needed for the day to count.
    pub min_coverage: f64,
    pub severity: Severity,
}

impl Default for UsagePlausibility {
    fn default() -> Self {
        Self {
            zeros_quantile: 0.99,
            min_days: 14,
            pct: 0.25,
            recent: "30d".into(),
            min_coverage: 0.9,
            severity: Severity::Medium,
        }
    }
}

/// One UTC day of a meter.
#[derive(Debug, Clone, Copy, Default)]
struct Day {
    usable: usize,
    zeros: usize,
    usage: f64,
}

/// Nearest-rank quantile of `xs` (not empty): the value at rank `ceil(q · n)`.
fn nearest_rank(xs: &[usize], q: f64) -> usize {
    let mut v = xs.to_vec();
    v.sort_unstable();
    let rank = (q * v.len() as f64).ceil() as usize;
    v[rank.clamp(1, v.len()) - 1]
}

/// Whether the series is a meter's interval data as far as its metadata says.
fn is_metering(frame: &SeriesFrame) -> bool {
    let unit = frame.meta.unit.as_deref().map(|u| u.trim().to_ascii_lowercase());
    // A counter holds cumulative reads, not usage per interval: its level always grows.
    frame.meta.kind != SeriesKind::Counter && unit.is_some_and(|u| ENERGY_UNITS.contains(&u.as_str()))
}

impl UsagePlausibility {
    /// Needs no series: the registry calls it when the check is built, so that a
    /// configuration the check would refuse is not saved.
    pub(crate) fn validate(&self) -> Result<i64> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if !(self.zeros_quantile > 0.0 && self.zeros_quantile <= 1.0) {
            return Err(invalid("zeros_quantile must be above 0 and at most 1"));
        }
        if self.min_days == 0 {
            return Err(invalid("min_days must be at least 1"));
        }
        if !(self.pct.is_finite() && self.pct >= 0.0) {
            return Err(invalid("pct must be a number of 0 or more"));
        }
        if !(self.min_coverage > 0.0 && self.min_coverage <= 1.0) {
            return Err(invalid("min_coverage must be above 0 and at most 1"));
        }
        let recent = duration_param(ID, "recent", &self.recent)?;
        if recent < NS_PER_DAY {
            return Err(invalid("recent must be at least 1d"));
        }
        Ok(recent / NS_PER_DAY)
    }

    /// The zero rule: one finding per run of days that follow each other.
    fn zeros(
        &self,
        f: &SeriesFrame,
        days: &BTreeMap<i64, Day>,
        in_window: &[i64],
        ctx: &CheckContext,
    ) -> Vec<Finding> {
        let mut findings = Vec::new();
        if days.len() <= self.min_days {
            return findings; // fewer than `min_days` other days for any day
        }
        let others = days.len() - 1;
        let threshold_without = |day: i64| {
            let rest: Vec<usize> = days.iter().filter(|(d, _)| **d != day).map(|(_, x)| x.zeros).collect();
            nearest_rank(&rest, self.zeros_quantile)
        };
        // (day, zero intervals, threshold) of the days above their threshold, in time order.
        let flagged: Vec<(i64, usize, usize)> = in_window
            .iter()
            .map(|&d| (d, days[&d].zeros, threshold_without(d)))
            .filter(|(_, zeros, threshold)| zeros > threshold)
            .collect();
        let mut s = 0;
        while s < flagged.len() {
            let mut e = s + 1;
            while e < flagged.len() && flagged[e].0 == flagged[e - 1].0 + 1 {
                e += 1;
            }
            let run = &flagged[s..e];
            s = e;
            let (day, zeros, threshold) =
                run.iter().copied().max_by_key(|(_, zeros, _)| *zeros).unwrap_or(run[0]);
            let window = Window::new(run[0].0 * NS_PER_DAY, (run[run.len() - 1].0 + 1) * NS_PER_DAY);
            let span = if run.len() == 1 {
                format!("on {}", format_utc(day * NS_PER_DAY))
            } else {
                format!("on {}, the worst of {} days in a row", format_utc(day * NS_PER_DAY), run.len())
            };
            let summary = format!(
                "{zeros} zero intervals {span}: more than the {}th percentile of the other {others} days \
                 ({threshold})",
                num(self.zeros_quantile * 100.0),
            );
            findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Plausibility,
                self.severity,
                window,
                ctx.window.overlap_fraction(&window),
                summary,
                serde_json::json!({
                    "rule": "zeros", "day": day * NS_PER_DAY, "zero_intervals": zeros,
                    "threshold": threshold, "days_compared": others, "quantile": self.zeros_quantile,
                }),
            ));
        }
        findings
    }

    /// The high/low rule: at most one finding, over the recent span.
    fn high_low(
        &self,
        f: &SeriesFrame,
        days: &BTreeMap<i64, Day>,
        newest: i64,
        span: i64,
        ctx: &CheckContext,
    ) -> Option<Finding> {
        // Average daily usage of the counted days in `[from, from + span)`, when they cover at
        // least half of it.
        let average = |from: i64| {
            let (n, sum) =
                days.range(from..from + span).fold((0i64, 0.0), |(n, s), (_, d)| (n + 1, s + d.usage));
            (n > 0 && n * 2 >= span).then_some(sum / n as f64)
        };
        let recent_from = newest + 1 - span;
        let recent = average(recent_from)?;
        let (reference_from, reference, basis) = match average(recent_from - YEAR_DAYS) {
            Some(r) => (recent_from - YEAR_DAYS, r, "same_period_last_year"),
            None => (recent_from - span, average(recent_from - span)?, "preceding_period"),
        };
        let deviation = (reference != 0.0).then(|| (recent - reference) / reference.abs());
        let direction = match deviation {
            Some(d) if d > self.pct => "high",
            Some(d) if d < -self.pct => "low",
            None if recent > 0.0 => "high", // usage where there was none
            _ => return None,
        };
        let unit = f.meta.unit.as_deref().map(|u| format!(" {u}")).unwrap_or_default();
        let window = Window::new(recent_from * NS_PER_DAY, (newest + 1) * NS_PER_DAY);
        let against =
            if basis == "same_period_last_year" { "the same days a year earlier" } else { "the days before" };
        let change = match deviation {
            Some(d) => format!("{} % {}", num(d.abs() * 100.0), if d > 0.0 { "above" } else { "below" }),
            None => "above".into(),
        };
        let summary = format!(
            "Average daily usage of {}{unit} from {} to {} is {change} the {}{unit} of {against} \
             (allowed {} %)",
            num(recent),
            format_utc(window.start),
            format_utc(window.end),
            num(reference),
            num(self.pct * 100.0),
        );
        Some(Finding::new(
            ID,
            &f.meta.id,
            Dimension::Plausibility,
            self.severity,
            window,
            ctx.window.overlap_fraction(&window),
            summary,
            serde_json::json!({
                "rule": "high_low", "direction": direction,
                "recent_from": window.start, "recent_to": window.end, "recent_daily": recent,
                "reference_from": reference_from * NS_PER_DAY,
                "reference_to": (reference_from + span) * NS_PER_DAY,
                "reference_daily": reference, "reference": basis,
                "deviation": deviation, "pct": self.pct,
            }),
        ))
    }
}

impl Check for UsagePlausibility {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Plausibility
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }

    fn run(&self, frame: &SeriesFrame, ctx: &CheckContext) -> Result<CheckOutput> {
        let span = self.validate()?;
        let mut out = CheckOutput::default();
        if !is_metering(frame) {
            out.skipped.push((ID.into(), NOT_METERING.into()));
            return Ok(out);
        }
        let (f, _) = frame.normalized();
        let Some(interval) = expected_interval(&f, ctx).filter(|i| (1..=NS_PER_DAY).contains(i)) else {
            return Ok(out);
        };
        // Expected samples of a UTC day: the positions of the series' grid inside it. A step
        // that does not divide the day gives days with different counts.
        let anchor = f.ts.first().copied().unwrap_or(0);
        let per_day = |day: i64| {
            // In i128: a first timestamp far from the day must not saturate the differences.
            let floor = |t: i128| (t - i128::from(anchor) - 1).div_euclid(i128::from(interval));
            let start = i128::from(day) * i128::from(NS_PER_DAY);
            (floor(start + i128::from(NS_PER_DAY)) - floor(start)) as f64
        };
        let mut all: BTreeMap<i64, Day> = BTreeMap::new();
        for i in 0..f.len() {
            let v = f.values[i];
            if v.is_finite() && f.quality[i].is_usable() {
                let day = all.entry(f.ts[i].div_euclid(NS_PER_DAY)).or_default();
                day.usable += 1;
                day.zeros += usize::from(v == 0.0);
                day.usage += v;
            }
        }
        // The days that count, and those of them that touch the window.
        let days: BTreeMap<i64, Day> =
            all.into_iter().filter(|(k, d)| d.usable as f64 >= self.min_coverage * per_day(*k)).collect();
        let in_window: Vec<i64> = days
            .keys()
            .copied()
            .filter(|d| d * NS_PER_DAY < ctx.window.end && (d + 1) * NS_PER_DAY > ctx.window.start)
            .collect();
        for &d in &in_window {
            out.metrics.push(metric(ID, &f, "zero_intervals", d * NS_PER_DAY, days[&d].zeros as f64));
            out.metrics.push(metric(ID, &f, "daily_usage", d * NS_PER_DAY, days[&d].usage));
        }
        out.findings.extend(self.zeros(&f, &days, &in_window, ctx));
        if let Some(&newest) = in_window.last() {
            out.findings.extend(self.high_low(&f, &days, newest, span, ctx));
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::frame::SeriesMeta;
    use crate::synth::Rng;
    use crate::time::NS_PER_MIN;

    const T0: i64 = 1_672_531_200 * 1_000_000_000; // 2023-01-01T00:00Z
    const STEP: i64 = 30 * NS_PER_MIN;
    const PER_DAY: usize = 48;

    /// `days` of half-hourly kWh from `T0`: a daily load curve with 5 % noise, times
    /// `level(day)`; `night_zeros` intervals at the start of every day read 0.
    fn meter(days: usize, night_zeros: usize, level: impl Fn(usize) -> f64) -> SeriesFrame {
        let mut rng = Rng::new(3);
        let n = days * PER_DAY;
        let values = (0..n)
            .map(|i| {
                let (day, slot) = (i / PER_DAY, i % PER_DAY);
                let load = 1.0 + 0.3 * (slot as f64 / PER_DAY as f64 * std::f64::consts::TAU).sin();
                let v = 2.0 * load * level(day) * (1.0 + 0.05 * rng.uniform());
                if slot < night_zeros {
                    0.0
                } else {
                    v
                }
            })
            .collect();
        let ts = (0..n as i64).map(|i| T0 + i * STEP).collect();
        let mut meta = SeriesMeta::new("kwh");
        meta.unit = Some("kWh".into());
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn run_with(check: &UsagePlausibility, f: &SeriesFrame) -> CheckOutput {
        check.run(f, &CheckContext::from_frame(f)).unwrap()
    }

    fn run(f: &SeriesFrame) -> CheckOutput {
        run_with(&UsagePlausibility::default(), f)
    }

    fn rule<'a>(out: &'a CheckOutput, rule: &str) -> Vec<&'a Finding> {
        out.findings.iter().filter(|f| f.evidence["rule"] == rule).collect()
    }

    /// The last `n` days of `f`.
    fn tail(f: &SeriesFrame, n: usize) -> SeriesFrame {
        let from = f.len() - n * PER_DAY;
        SeriesFrame::with_default_quality(f.meta.clone(), f.ts[from..].to_vec(), f.values[from..].to_vec())
            .unwrap()
    }

    #[test]
    fn aemo_a_day_with_a_run_of_zeros_on_a_meter_that_has_none_gives_the_zero_finding() {
        // AEMO §10.2(c): more zero intervals in a day than the meter's history shows.
        let mut f = meter(30, 0, |_| 1.0);
        assert!(run(&f).findings.is_empty());
        for v in &mut f.values[20 * PER_DAY + 10..20 * PER_DAY + 22] {
            *v = 0.0;
        }
        let out = run(&f);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let z = &out.findings[0];
        assert_eq!((z.check_id.as_str(), z.series_id.as_str()), (ID, "kwh"));
        assert_eq!((z.dimension, z.severity), (Dimension::Plausibility, Severity::Medium));
        let day = T0 + 20 * NS_PER_DAY;
        assert_eq!((z.window.start, z.window.end), (day, day + NS_PER_DAY));
        assert_eq!(
            z.evidence,
            serde_json::json!({
                "rule": "zeros", "day": day, "zero_intervals": 12, "threshold": 0,
                "days_compared": 29, "quantile": 0.99,
            })
        );
        assert_eq!(
            z.summary,
            "12 zero intervals on 2023-01-21: more than the 99th percentile of the other 29 days (0)"
        );
    }

    #[test]
    fn aemo_a_meter_with_nightly_zeros_every_day_gives_none() {
        let f = meter(30, 12, |_| 1.0);
        let out = run(&f);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let zeros: Vec<f64> =
            out.metrics.iter().filter(|m| m.name == "zero_intervals").map(|m| m.value).collect();
        assert_eq!(zeros, vec![12.0; 30]);
        // One more zero than on any other night is a finding again.
        let mut f = f;
        f.values[9 * PER_DAY + 30] = 0.0;
        let out = run(&f);
        assert_eq!(rule(&out, "zeros").len(), 1);
        assert_eq!(out.findings[0].evidence["threshold"], 12);
    }

    #[test]
    fn aemo_fewer_than_14_other_days_skip_the_zero_rule() {
        let zeroed = |days: usize| {
            let mut f = meter(days, 0, |_| 1.0);
            for v in &mut f.values[5 * PER_DAY + 10..5 * PER_DAY + 22] {
                *v = 0.0;
            }
            f
        };
        assert!(run(&zeroed(14)).findings.is_empty());
        assert_eq!(run(&zeroed(15)).findings.len(), 1);
        let few = UsagePlausibility { min_days: 5, ..Default::default() };
        assert_eq!(run_with(&few, &zeroed(14)).findings.len(), 1);
    }

    #[test]
    fn zero_days_that_follow_each_other_form_one_finding() {
        // Three days in a row with more zeros each: the quantile over all other days lets
        // only days above the worst other day through, so a lower quantile is used here.
        let mut f = meter(40, 0, |_| 1.0);
        for (day, zeros) in [(20, 6), (21, 10), (22, 8), (30, 4)] {
            for v in &mut f.values[day * PER_DAY..day * PER_DAY + zeros] {
                *v = 0.0;
            }
        }
        let out = run_with(&UsagePlausibility { zeros_quantile: 0.8, ..Default::default() }, &f);
        let zeros = rule(&out, "zeros");
        assert_eq!(zeros.len(), 2, "{:?}", out.findings);
        let first = zeros[0];
        assert_eq!((first.window.start, first.window.end), (T0 + 20 * NS_PER_DAY, T0 + 23 * NS_PER_DAY));
        assert_eq!(first.evidence["day"], T0 + 21 * NS_PER_DAY);
        assert_eq!(first.evidence["zero_intervals"], 10);
        assert!(first.summary.contains("on 2023-01-22, the worst of 3 days in a row"), "{}", first.summary);
        assert_eq!(zeros[1].evidence["day"], T0 + 30 * NS_PER_DAY);
    }

    #[test]
    fn ubp_usage_30_pct_below_the_same_month_a_year_earlier_is_low_and_20_pct_is_not() {
        // UBP §1.5.1: average daily usage more than 25 % from the same period a year earlier.
        // The meter is seasonal: the last 30 days are far above the days before, as they
        // were a year earlier.
        let days = 400;
        let season = |day: usize| if (5..35).contains(&(day % 365)) { 1.0 } else { 0.4 };
        let dropped =
            |by: f64| meter(days, 0, move |day| season(day) * if day >= days - 30 { by } else { 1.0 });
        let out = run(&dropped(0.7));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        let e = &f.evidence;
        assert_eq!((e["rule"].as_str(), e["direction"].as_str()), (Some("high_low"), Some("low")));
        assert_eq!(e["reference"], "same_period_last_year");
        let recent_from = T0 + 370 * NS_PER_DAY;
        assert_eq!((f.window.start, f.window.end), (recent_from, T0 + 400 * NS_PER_DAY));
        assert_eq!(e["recent_from"], recent_from);
        assert_eq!(e["recent_to"], T0 + 400 * NS_PER_DAY);
        assert_eq!(e["reference_from"], T0 + 5 * NS_PER_DAY);
        assert_eq!(e["reference_to"], T0 + 35 * NS_PER_DAY);
        let (recent, reference) =
            (e["recent_daily"].as_f64().unwrap(), e["reference_daily"].as_f64().unwrap());
        let deviation = e["deviation"].as_f64().unwrap();
        assert!((deviation - (recent - reference) / reference).abs() < 1e-12);
        assert!((deviation + 0.3).abs() < 0.01, "{deviation}");
        assert_eq!(e["pct"], 0.25);
        assert_eq!(e.as_object().unwrap().len(), 11);
        assert!(
            f.summary.starts_with("Average daily usage of ")
                && f.summary.contains(" kWh from 2024-01-06 to 2024-02-05 is ")
                && f.summary.contains(" % below the ")
                && f.summary.ends_with(" kWh of the same days a year earlier (allowed 25 %)"),
            "{}",
            f.summary
        );
        assert!(run(&dropped(0.8)).findings.is_empty());
        // 30 % above is `high`.
        let out = run(&dropped(1.3));
        assert_eq!(out.findings[0].evidence["direction"], "high");
        // A seasonal change that the year before had too is no finding, although usage is
        // 2.5 times that of the days before.
        assert!(run(&dropped(1.0)).findings.is_empty());
    }

    #[test]
    fn ubp_with_the_year_before_missing_usage_is_judged_against_the_preceding_period() {
        let days = 400;
        let dropped = |by: f64| meter(days, 0, move |day| if day >= days - 30 { by } else { 1.0 });
        // The last 60 days only: no year before.
        let out = run(&tail(&dropped(0.7), 60));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let e = &out.findings[0].evidence;
        assert_eq!(
            (e["direction"].as_str(), e["reference"].as_str()),
            (Some("low"), Some("preceding_period"))
        );
        assert_eq!(e["reference_from"], T0 + 340 * NS_PER_DAY);
        assert_eq!(e["reference_to"], T0 + 370 * NS_PER_DAY);
        assert!(out.findings[0].summary.contains(" kWh of the days before (allowed 25 %)"));
        assert!(run(&tail(&dropped(0.8), 60)).findings.is_empty());
        // The year before is in the frame but has no data for those days: the same.
        let mut holed = dropped(0.7);
        for v in &mut holed.values[..40 * PER_DAY] {
            *v = f64::NAN;
        }
        assert_eq!(run(&holed).findings[0].evidence["reference"], "preceding_period");
        // Fewer than half the days of a reference: the rule is skipped.
        assert!(run(&tail(&dropped(0.7), 44)).findings.is_empty());
        assert_eq!(run(&tail(&dropped(0.7), 45)).findings.len(), 1);
    }

    #[test]
    fn usage_where_there_was_none_counts_as_high() {
        let f = meter(60, 0, |day| if day >= 30 { 1.0 } else { 0.0 });
        let out = run_with(&UsagePlausibility { min_days: 100, ..Default::default() }, &f);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let e = &out.findings[0].evidence;
        assert_eq!(e["direction"], "high");
        assert!(e["deviation"].is_null() && e["reference_daily"] == 0.0);
        // No usage before and none now is no finding.
        let idle = meter(60, 0, |_| 0.0);
        assert!(run_with(&UsagePlausibility { min_days: 100, ..Default::default() }, &idle)
            .findings
            .is_empty());
    }

    #[test]
    fn a_temperature_series_is_skipped_with_the_reason() {
        let mut f = meter(30, 0, |_| 1.0);
        for v in &mut f.values[20 * PER_DAY..21 * PER_DAY] {
            *v = 0.0;
        }
        f.meta.unit = Some("degC".into());
        let out = run(&f);
        assert!(out.findings.is_empty() && out.metrics.is_empty());
        assert_eq!(out.skipped, vec![(ID.to_string(), "not a metering series".to_string())]);
        f.meta.unit = None;
        assert_eq!(run(&f).skipped.len(), 1);
        // Energy units in any case are judged; a counter (cumulative reads) is not.
        for unit in ["Wh", "kWh", " MWH ", "gwh"] {
            f.meta.unit = Some(unit.into());
            let out = run(&f);
            assert!(out.skipped.is_empty() && out.findings.len() == 1, "{unit}");
        }
        f.meta.unit = Some("kWh".into());
        f.meta.kind = SeriesKind::Counter;
        let out = run(&f);
        assert!(out.findings.is_empty());
        assert_eq!(out.skipped, vec![(ID.to_string(), "not a metering series".to_string())]);
    }

    #[test]
    fn days_below_min_coverage_do_not_count() {
        // Day 20 has zeros but only 40 of 48 intervals (83 %): it is not judged and not a
        // day the others are compared with.
        let mut f = meter(30, 0, |_| 1.0);
        for v in &mut f.values[20 * PER_DAY..20 * PER_DAY + 8] {
            *v = 0.0;
        }
        for v in &mut f.values[20 * PER_DAY + 40..21 * PER_DAY] {
            *v = f64::NAN;
        }
        let out = run(&f);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(out.metrics.len(), 2 * 29);
        let out = run_with(&UsagePlausibility { min_coverage: 0.8, ..Default::default() }, &f);
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].evidence["days_compared"], 29);
    }

    #[test]
    fn coverage_counts_the_grid_positions_of_each_day() {
        // A seven-hour cadence from midnight: days have four positions or three. Every day is
        // complete; without its 21:00 sample the first day has 75 % and does not count.
        let step = 7 * 60 * NS_PER_MIN;
        let n = 60usize;
        let ts: Vec<i64> = (0..n as i64).map(|i| T0 + i * step).collect();
        let mut meta = SeriesMeta::new("kwh");
        meta.unit = Some("kWh".into());
        meta.expected_interval_ns = Some(step);
        let full = SeriesFrame::with_default_quality(meta.clone(), ts.clone(), vec![2.0; n]).unwrap();
        let days = ts.iter().map(|t| t.div_euclid(NS_PER_DAY)).collect::<std::collections::BTreeSet<_>>();
        // The last day ends with the data: its positions after the last sample are missing.
        let whole_days = days.len() - 1;
        assert_eq!(run(&full).metrics.len(), 2 * whole_days);
        let mut gap = ts.clone();
        gap.remove(3);
        let short = SeriesFrame::with_default_quality(meta, gap, vec![2.0; n - 1]).unwrap();
        assert_eq!(run(&short).metrics.len(), 2 * (whole_days - 1));
    }

    #[test]
    fn a_first_timestamp_far_away_does_not_let_a_thin_day_count() {
        // One sample of bad quality eight billion seconds before the data, then one sample on
        // a day in 2023: that day has 1 of 48 intervals and does not count.
        let mut meta = SeriesMeta::new("kwh");
        meta.unit = Some("kWh".into());
        meta.expected_interval_ns = Some(STEP);
        let mut f =
            SeriesFrame::with_default_quality(meta, vec![-8_000_000_000_000_000_000, T0], vec![1.0, 2.0])
                .unwrap();
        f.quality[0] = crate::Quality::Bad;
        let out = run(&f);
        assert!(out.metrics.is_empty() && out.findings.is_empty(), "{:?}", out.metrics);
    }

    #[test]
    fn metrics_per_day_and_negative_values_count_as_usage() {
        let mut f = meter(3, 0, |_| 1.0);
        f.values[PER_DAY..2 * PER_DAY].iter_mut().for_each(|v| *v = -1.0);
        f.values[5] = 0.0;
        let out = run(&f);
        assert!(out.findings.is_empty());
        let named = |name: &str| -> Vec<(i64, f64)> {
            out.metrics.iter().filter(|m| m.name == name).map(|m| (m.ts, m.value)).collect()
        };
        assert_eq!(named("zero_intervals"), [(T0, 1.0), (T0 + NS_PER_DAY, 0.0), (T0 + 2 * NS_PER_DAY, 0.0)]);
        let usage = named("daily_usage");
        assert_eq!(usage[1], (T0 + NS_PER_DAY, -48.0));
        assert!((usage[0].1 - f.values[..PER_DAY].iter().sum::<f64>()).abs() < 1e-9);
    }

    #[test]
    fn only_days_of_the_window_are_judged() {
        // The zeros of day 5 are history for a window over the last ten days.
        let mut f = meter(30, 0, |_| 1.0);
        for v in &mut f.values[5 * PER_DAY..5 * PER_DAY + 6] {
            *v = 0.0;
        }
        let mut ctx = CheckContext::from_frame(&f);
        ctx.window = Window::new(T0 + 20 * NS_PER_DAY, T0 + 30 * NS_PER_DAY);
        let out = UsagePlausibility::default().run(&f, &ctx).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(out.metrics.len(), 20);
    }

    #[test]
    fn the_affected_fraction_is_the_part_of_the_finding_inside_the_window() {
        // Zeros on day 20; the run's window starts at its noon and is two days long.
        let mut f = meter(30, 0, |_| 1.0);
        for v in &mut f.values[20 * PER_DAY + 10..20 * PER_DAY + 22] {
            *v = 0.0;
        }
        let start = T0 + 20 * NS_PER_DAY + NS_PER_DAY / 2;
        let window = Window::new(start, start + 2 * NS_PER_DAY);
        let ctx = CheckContext { now_ns: window.end, window, profile: None, shut_in: None };
        let out = UsagePlausibility::default().run(&f, &ctx).unwrap();
        let zeros = rule(&out, "zeros");
        assert_eq!(zeros.len(), 1, "{:?}", out.findings);
        assert_eq!(zeros[0].window.duration(), NS_PER_DAY);
        // Half a day of two, at the weight of a medium finding (0.3).
        assert!((zeros[0].score_impact - 0.3 * 0.25).abs() < 1e-9, "{}", zeros[0].score_impact);
        // Usage 30 % low for the last 30 days; the window holds the last 15 of them and as
        // many days after the data.
        let days = 400;
        let f = meter(days, 0, move |day| if day >= days - 30 { 0.7 } else { 1.0 });
        let start = T0 + (days as i64 - 15) * NS_PER_DAY;
        let window = Window::new(start, start + 30 * NS_PER_DAY);
        let ctx = CheckContext { now_ns: window.end, window, profile: None, shut_in: None };
        let out = UsagePlausibility::default().run(&f, &ctx).unwrap();
        let low = rule(&out, "high_low");
        assert_eq!(low.len(), 1, "{:?}", out.findings);
        assert_eq!(low[0].window.duration(), 30 * NS_PER_DAY);
        assert!((low[0].score_impact - 0.3 * 0.5).abs() < 1e-9, "{}", low[0].score_impact);
    }

    #[test]
    fn bad_params_are_invalid() {
        let f = meter(3, 0, |_| 1.0);
        let ctx = CheckContext::from_frame(&f);
        for (params, message) in [
            (serde_json::json!({"zeros_quantile": 0}), "zeros_quantile must be"),
            (serde_json::json!({"zeros_quantile": 1.5}), "zeros_quantile must be"),
            (serde_json::json!({"min_days": 0}), "min_days must be"),
            (serde_json::json!({"pct": -0.25}), "pct must be"),
            (serde_json::json!({"recent": "a month"}), "cannot parse duration"),
            (serde_json::json!({"recent": "6h"}), "recent must be at least 1d"),
            (serde_json::json!({"min_coverage": 0}), "min_coverage must be"),
            (serde_json::json!({"min_coverage": 2}), "min_coverage must be"),
        ] {
            let check: UsagePlausibility = serde_json::from_value(params).unwrap();
            let err = check.run(&f, &ctx).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
        assert!(serde_json::from_value::<UsagePlausibility>(serde_json::json!({"min_days": -1})).is_err());
    }
}

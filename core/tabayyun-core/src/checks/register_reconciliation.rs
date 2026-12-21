//! `energy.metering.register_reconciliation` — the intervals between two register reads do
//! not sum to the register's advance (catalogue #25, spec 042, ADR-0021).
//!
//! A `metering` group names a meter's interval series and, optionally, its register series.
//! Usable register reads (finite, not bad quality) are taken in time order; a period runs
//! from one read to the next, or with `period` set to the first later read at least that far
//! away. The register's advance, `(end − start) × multiplier`, is compared with the sum of the
//! intervals of the period. A period fails when the two differ by more than
//! `max(multipliers × multiplier, pct × |advance|)`: UBP §1.4.3 allows 2 multipliers, Elexon
//! 0.7 % of a weekly and 5 % of a daily advance, MHHS 0.1 %.
//!
//! A register that goes backwards rolled over when the group has a `rollover` value that
//! makes the advance non-negative; otherwise the period is not compared and the register
//! series gets a finding of its own. A period with a missing or unusable interval is not
//! compared either: completeness is another check's.

use super::{duration_param, CheckContext, CheckOutput};
use crate::cross::{
    in_group, member_name as name, member_with_role, meter_params, num, with_group_params, CrossCheck,
    GroupKind, MemberRole, SeriesGroup,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Metric, Severity, Window};
use crate::frame::SeriesFrame;
use crate::quality::Quality;
use crate::time::format_utc;
use serde::{Deserialize, Serialize};

pub const ID: &str = "energy.metering.register_reconciliation";
/// Most failing periods listed in one finding's evidence.
const MAX_PERIODS: usize = 20;
/// Sums of many intervals carry rounding error; a difference is over the tolerance only when
/// it exceeds it by more than this share of the larger of sum and advance.
const REL_EPS: f64 = 1e-9;

/// Whether an interval's timestamp is the end or the start of the interval.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum Stamp {
    #[default]
    End,
    Start,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct RegisterReconciliation {
    /// Tolerance in register units × the meter's multiplier (UBP §1.4.3: 2).
    pub multipliers: f64,
    /// Tolerance as a fraction of the advance (Elexon: 0.007 weekly, 0.05 daily; MHHS: 0.001).
    pub pct: f64,
    /// Shortest span between the two reads of a period (`1d`, `7d`); empty: consecutive reads.
    pub period: String,
    pub stamp: Stamp,
    pub severity: Severity,
}

impl Default for RegisterReconciliation {
    fn default() -> Self {
        Self {
            multipliers: 2.0,
            pct: 0.0,
            period: String::new(),
            stamp: Stamp::End,
            severity: Severity::High,
        }
    }
}

/// One compared reading period.
#[derive(Debug, Clone, Serialize)]
struct Period {
    from: i64,
    to: i64,
    register_start: f64,
    register_end: f64,
    advance: f64,
    interval_sum: f64,
    diff: f64,
    tolerance: f64,
    rollover: bool,
    #[serde(skip)]
    failed: bool,
    /// Position among all periods, compared or not: a skipped period separates findings.
    #[serde(skip)]
    index: usize,
}

/// How many grid points `anchor + k·step` lie in `(from, to]` (`Stamp::End`) or `[from, to)`.
fn expected_count(anchor: i64, step: i64, from: i64, to: i64, stamp: Stamp) -> i64 {
    let floor = |t: i64| t.saturating_sub(anchor).div_euclid(step);
    match stamp {
        Stamp::End => floor(to) - floor(from),
        // ceil(x / step) = floor((x − 1) / step) + 1; the +1 cancels in the difference.
        Stamp::Start => floor(to.saturating_sub(1)) - floor(from.saturating_sub(1)),
    }
}

impl RegisterReconciliation {
    /// What the check refuses whatever the group: the registry calls it when the check is
    /// built, so that such a configuration is not saved; `run` calls it again on the check's
    /// params with the group's on top. Returns the shortest period in ns.
    pub(crate) fn validate(&self) -> Result<i64> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if !(self.multipliers.is_finite() && self.multipliers >= 0.0) {
            return Err(invalid("multipliers must be a number of 0 or more"));
        }
        if !(self.pct.is_finite() && self.pct >= 0.0) {
            return Err(invalid("pct must be a number of 0 or more"));
        }
        let min_span =
            if self.period.trim().is_empty() { 0 } else { duration_param(ID, "period", &self.period)? };
        if min_span < 0 {
            return Err(invalid("period must not be negative"));
        }
        Ok(min_span)
    }
}

impl CrossCheck for RegisterReconciliation {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Consistency
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }
    fn kinds(&self) -> &'static [GroupKind] {
        &[GroupKind::Metering]
    }

    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput> {
        let p = with_group_params(self, ID, group)?;
        let min_span = p.validate().map_err(in_group(group))?;
        let meter = meter_params(ID, group)?;

        let mut out = CheckOutput::default();
        let (Some(interval), Some(register)) = (
            member_with_role(frames, group, MemberRole::Interval),
            member_with_role(frames, group, MemberRole::Register),
        ) else {
            return Ok(out);
        };
        let (iv, _) = interval.normalized();
        let (reg, _) = register.normalized();
        let reads: Vec<(i64, f64)> = (0..reg.len())
            .filter(|&i| reg.values[i].is_finite() && reg.quality[i] != Quality::Bad)
            .map(|i| (reg.ts[i], reg.values[i]))
            .collect();
        // Without a cadence no period can be compared; a register that goes backwards still shows.
        let step = iv.expected_interval_ns().filter(|s| *s > 0);
        let anchor = iv.ts.first().copied().unwrap_or(0);
        let unit = interval.meta.unit.as_deref().map(|u| format!(" {u}")).unwrap_or_default();

        let mut periods: Vec<Period> = Vec::new();
        let (mut incomplete, mut backwards) = (0usize, 0usize);
        let mut backwards_findings: Vec<Finding> = Vec::new();
        let (mut a, mut index) = (0usize, 0usize);
        while a < reads.len() {
            let (from, r0) = reads[a];
            let Some(b) = (a + 1..reads.len()).find(|&j| reads[j].0.saturating_sub(from) >= min_span.max(1))
            else {
                break;
            };
            let (to, r1) = reads[b];
            a = b;
            index += 1;
            let mut raw = r1 - r0;
            let mut rolled = false;
            if raw < 0.0 {
                if let Some(r) = meter.rollover {
                    raw += r;
                    rolled = true;
                }
            }
            if raw < 0.0 {
                backwards += 1;
                let mut evidence = group.evidence_base();
                evidence.extend(
                    serde_json::json!({
                        "from": from, "to": to, "register_start": r0, "register_end": r1,
                        "multiplier": meter.multiplier, "rollover_value": meter.rollover,
                    })
                    .as_object()
                    .cloned()
                    .unwrap_or_default(),
                );
                backwards_findings.push(Finding::new(
                    ID,
                    &register.meta.id,
                    Dimension::Consistency,
                    p.severity,
                    Window::new(from, to),
                    ctx.window.overlap_fraction(&Window::new(from, to)),
                    format!(
                        "{}: register went backwards from {} to {} between {} and {}",
                        name(register),
                        num(r0),
                        num(r1),
                        format_utc(from),
                        format_utc(to),
                    ),
                    serde_json::Value::Object(evidence),
                ));
                continue;
            }
            let advance = raw * meter.multiplier;
            // The intervals of the period, by their stamp.
            let (lo, hi) = match p.stamp {
                Stamp::End => (iv.ts.partition_point(|&t| t <= from), iv.ts.partition_point(|&t| t <= to)),
                Stamp::Start => (iv.ts.partition_point(|&t| t < from), iv.ts.partition_point(|&t| t < to)),
            };
            let Some(step) = step else {
                incomplete += 1;
                continue;
            };
            // Complete means one usable sample at each expected grid position and no other:
            // a sample between two positions must not stand in for a missing one.
            let slot = |t: i64| {
                let d = t.saturating_sub(anchor);
                let k = d.div_euclid(step);
                (d.rem_euclid(step) == 0).then_some(k)
            };
            let all_usable = (lo..hi).all(|i| iv.values[i].is_finite() && iv.quality[i].is_usable());
            let slots: Vec<Option<i64>> = (lo..hi).map(|i| slot(iv.ts[i])).collect();
            let on_grid = slots.iter().all(Option::is_some) && slots.windows(2).all(|w| w[0] < w[1]);
            let n = (hi - lo) as i64;
            if !all_usable || !on_grid || n != expected_count(anchor, step, from, to, p.stamp) {
                incomplete += 1;
                continue;
            }
            let interval_sum: f64 = iv.values[lo..hi].iter().sum();
            let diff = interval_sum - advance;
            let tolerance = (p.multipliers * meter.multiplier).max(p.pct * advance.abs());
            let slack = REL_EPS * advance.abs().max(interval_sum.abs()).max(1.0);
            out.metrics.push(Metric {
                check_id: ID.into(),
                series_id: interval.meta.id.clone(),
                name: "reconciliation_diff".into(),
                ts: to,
                value: diff,
            });
            periods.push(Period {
                from,
                to,
                register_start: r0,
                register_end: r1,
                advance,
                interval_sum,
                diff,
                tolerance,
                rollover: rolled,
                failed: diff.abs() > tolerance + slack,
                index,
            });
        }

        let skipped = serde_json::json!({"incomplete_intervals": incomplete, "backwards": backwards});
        let failing: Vec<&Period> = periods.iter().filter(|q| q.failed).collect();
        let mut s = 0;
        while s < failing.len() {
            let mut e = s + 1;
            while e < failing.len() && failing[e].index == failing[e - 1].index + 1 {
                e += 1;
            }
            let run = &failing[s..e];
            s = e;
            let window = Window::new(run[0].from, run[run.len() - 1].to);
            let total = |f: fn(&Period) -> f64| run.iter().map(|q| f(q)).sum::<f64>();
            let (sum, advance, diff) = (total(|q| q.interval_sum), total(|q| q.advance), total(|q| q.diff));
            let n_periods = if run.len() == 1 {
                "1 reading period".into()
            } else {
                format!("{} reading periods", run.len())
            };
            let summary = format!(
                "{} does not reconcile with its register from {} to {} ({n_periods}): the intervals sum to \
                 {}{unit}, the register advanced {}{unit}, a difference of {}{unit}",
                name(interval),
                format_utc(window.start),
                format_utc(window.end),
                num(sum),
                num(advance),
                num(diff),
            );
            let mut evidence = group.evidence_base();
            evidence.extend(
                serde_json::json!({
                    "periods": run.iter().take(MAX_PERIODS).collect::<Vec<_>>(),
                    "period_count": run.len(),
                    "diff_total": diff,
                    "multiplier": meter.multiplier,
                    "rollover_value": meter.rollover,
                    "params": {"multipliers": p.multipliers, "pct": p.pct, "period": p.period, "stamp": p.stamp},
                    "skipped_periods": skipped,
                })
                .as_object()
                .cloned()
                .unwrap_or_default(),
            );
            out.findings.push(Finding::new(
                ID,
                &interval.meta.id,
                Dimension::Consistency,
                p.severity,
                window,
                ctx.window.overlap_fraction(&window),
                summary,
                serde_json::Value::Object(evidence),
            ));
        }
        out.findings.extend(backwards_findings);
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cross::GroupMember;
    use crate::frame::SeriesMeta;
    use crate::synth::Rng;
    use crate::time::{NS_PER_DAY, NS_PER_MIN};

    const T0: i64 = 1_704_067_200 * 1_000_000_000; // 2024-01-01T00:00Z
    const STEP: i64 = 30 * NS_PER_MIN;
    const PER_DAY: usize = 48;

    /// A synthetic meter: `days` of half-hourly kWh (whole numbers of `multiplier`, stamped at
    /// the interval's end) and a register read every `read_days` days, starting at `r0` and
    /// starting again at 0 at `rollover`.
    fn meter(
        days: usize,
        read_days: usize,
        multiplier: f64,
        r0: f64,
        rollover: Option<f64>,
    ) -> (SeriesFrame, SeriesFrame) {
        let mut rng = Rng::new(7);
        let n = days * PER_DAY;
        let values: Vec<f64> = (0..n).map(|_| multiplier * (1 + rng.below(5)) as f64).collect();
        let ts: Vec<i64> = (1..=n as i64).map(|i| T0 + i * STEP).collect();
        let mut reads = (vec![T0], vec![r0]);
        let mut total = 0.0;
        for (i, v) in values.iter().enumerate() {
            total += v / multiplier;
            if (i + 1) % (read_days * PER_DAY) == 0 {
                let r = r0 + total;
                reads.0.push(ts[i]);
                reads.1.push(rollover.map_or(r, |limit| r % limit));
            }
        }
        let mut meta = SeriesMeta::new("kwh");
        meta.name = Some("Meter 7 kWh".into());
        meta.unit = Some("kWh".into());
        let interval = SeriesFrame::with_default_quality(meta, ts, values).unwrap();
        let mut meta = SeriesMeta::new("reg");
        meta.name = Some("Meter 7 register".into());
        let register = SeriesFrame::with_default_quality(meta, reads.0, reads.1).unwrap();
        (interval, register)
    }

    /// A meter of constant intervals of 10 kWh, read every `read_days` days: the advance of a
    /// period is `480 × read_days` kWh.
    fn flat_meter(days: usize, read_days: usize) -> (SeriesFrame, SeriesFrame) {
        let (mut interval, mut register) = meter(days, read_days, 1.0, 1000.0, None);
        interval.values.iter_mut().for_each(|v| *v = 10.0);
        for (k, r) in register.values.iter_mut().enumerate() {
            *r = 1000.0 + (k * read_days * PER_DAY) as f64 * 10.0;
        }
        (interval, register)
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        let member = |id: &str, role| GroupMember { series_id: id.into(), role };
        SeriesGroup {
            id: "g-m7".into(),
            name: "Meter 7".into(),
            kind: GroupKind::Metering,
            members: vec![member("kwh", MemberRole::Interval), member("reg", MemberRole::Register)],
            params,
        }
    }

    fn check(
        interval: &SeriesFrame,
        register: &SeriesFrame,
        params: serde_json::Value,
    ) -> Result<CheckOutput> {
        let ctx = CheckContext::from_frame(interval);
        RegisterReconciliation::default().run(&[interval, register], &group(params), &ctx)
    }

    fn run(interval: &SeriesFrame, register: &SeriesFrame, params: serde_json::Value) -> CheckOutput {
        check(interval, register, params).unwrap()
    }

    /// The findings of a flat meter whose first period's intervals are off by `share` of the
    /// advance in total.
    fn off_by(read_days: usize, share: f64, params: serde_json::Value) -> Vec<Finding> {
        let (mut interval, register) = flat_meter(4 * read_days, read_days);
        let advance = (read_days * PER_DAY) as f64 * 10.0;
        interval.values[5] += share * advance;
        run(&interval, &register, params).findings
    }

    #[test]
    fn reconciles_with_daily_and_weekly_reads_a_rollover_and_a_multiplier_of_40() {
        let (interval, register) = meter(14, 1, 1.0, 5000.0, None);
        let out = run(&interval, &register, serde_json::Value::Null);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        // One metric per reading period, at its end, on the interval series.
        assert_eq!(out.metrics.len(), 14);
        assert!(out.metrics.iter().all(|m| m.series_id == "kwh" && m.name == "reconciliation_diff"));
        assert!(out.metrics.iter().all(|m| m.value.abs() < 1e-9));
        assert_eq!(out.metrics[0].ts, T0 + NS_PER_DAY);

        let (interval, register) = meter(28, 7, 1.0, 5000.0, None);
        let out = run(&interval, &register, serde_json::Value::Null);
        assert!(out.findings.is_empty() && out.metrics.len() == 4, "{:?}", out.findings);

        // The register passes 100 000 on the first days and starts again at 0.
        let (interval, register) = meter(14, 1, 1.0, 99_800.0, Some(100_000.0));
        assert!(register.values.windows(2).any(|w| w[1] < w[0]));
        let out = run(&interval, &register, serde_json::json!({"rollover": 100_000}));
        assert!(out.findings.is_empty() && out.metrics.len() == 14, "{:?}", out.findings);

        let (interval, register) = meter(14, 1, 40.0, 5000.0, None);
        let out = run(&interval, &register, serde_json::json!({"multiplier": 40}));
        assert!(out.findings.is_empty() && out.metrics.len() == 14, "{:?}", out.findings);
        // Without the multiplier the same meter does not reconcile at all.
        assert_eq!(run(&interval, &register, serde_json::Value::Null).findings.len(), 1);
    }

    #[test]
    fn intervals_scaled_for_three_days_give_one_finding_over_those_periods() {
        let (mut interval, register) = meter(14, 1, 1.0, 5000.0, None);
        for v in &mut interval.values[5 * PER_DAY..8 * PER_DAY] {
            *v *= 0.9;
        }
        let out = run(&interval, &register, serde_json::Value::Null);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!((f.check_id.as_str(), f.series_id.as_str()), (ID, "kwh"));
        assert_eq!((f.dimension, f.severity), (Dimension::Consistency, Severity::High));
        assert_eq!((f.window.start, f.window.end), (T0 + 5 * NS_PER_DAY, T0 + 8 * NS_PER_DAY));
        let e = &f.evidence;
        assert_eq!((e["group_id"].as_str(), e["group_name"].as_str()), (Some("g-m7"), Some("Meter 7")));
        assert_eq!(e["members"], serde_json::json!(["kwh", "reg"]));
        assert_eq!(e["period_count"], 3);
        let periods = e["periods"].as_array().unwrap();
        assert_eq!(periods.len(), 3);
        let first = periods[0].as_object().unwrap();
        let mut keys: Vec<&str> = first.keys().map(String::as_str).collect();
        keys.sort_unstable();
        assert_eq!(
            keys,
            [
                "advance",
                "diff",
                "from",
                "interval_sum",
                "register_end",
                "register_start",
                "rollover",
                "to",
                "tolerance"
            ]
        );
        assert_eq!(
            (first["from"].as_i64(), first["to"].as_i64()),
            (Some(T0 + 5 * NS_PER_DAY), Some(T0 + 6 * NS_PER_DAY))
        );
        let (sum, advance) = (first["interval_sum"].as_f64().unwrap(), first["advance"].as_f64().unwrap());
        assert!((sum - 0.9 * advance).abs() < 1e-6, "{sum} {advance}");
        assert!((first["diff"].as_f64().unwrap() - (sum - advance)).abs() < 1e-9);
        assert_eq!((first["tolerance"].as_f64(), first["rollover"].as_bool()), (Some(2.0), Some(false)));
        let total: f64 = periods.iter().map(|q| q["diff"].as_f64().unwrap()).sum();
        assert!((e["diff_total"].as_f64().unwrap() - total).abs() < 1e-9);
        assert_eq!((e["multiplier"].as_f64(), e["rollover_value"].is_null()), (Some(1.0), true));
        assert_eq!(
            e["params"],
            serde_json::json!({"multipliers": 2.0, "pct": 0.0, "period": "", "stamp": "end"})
        );
        assert_eq!(e["skipped_periods"], serde_json::json!({"incomplete_intervals": 0, "backwards": 0}));
        assert!(
            f.summary.starts_with(
                "Meter 7 kWh does not reconcile with its register from 2024-01-06 to 2024-01-09 \
                 (3 reading periods): the intervals sum to "
            ) && f.summary.contains(" kWh, the register advanced ")
                && f.summary.contains(" kWh, a difference of -"),
            "{}",
            f.summary
        );
        assert!((f.score_impact - 0.6 * 3.0 / 14.0).abs() < 0.01, "{}", f.score_impact);
        // The metric of a failing period is its difference.
        let m = out.metrics.iter().find(|m| m.ts == T0 + 6 * NS_PER_DAY).unwrap();
        assert!((m.value - (sum - advance)).abs() < 1e-9);
    }

    #[test]
    fn failing_periods_apart_give_findings_apart() {
        let (mut interval, register) = meter(14, 1, 1.0, 5000.0, None);
        interval.values[2 * PER_DAY + 3] += 10.0;
        interval.values[9 * PER_DAY + 3] += 10.0;
        let out = run(&interval, &register, serde_json::Value::Null);
        assert_eq!(out.findings.len(), 2, "{:?}", out.findings);
        assert!(out.findings[0].summary.contains("(1 reading period)"), "{}", out.findings[0].summary);
    }

    #[test]
    fn ubp_a_difference_of_2_multipliers_passes_and_3_fails() {
        // UBP §1.4.3: the sum of the intervals may differ from the register's advance by two
        // meter multipliers.
        for (multiplier, params) in
            [(1.0, serde_json::Value::Null), (40.0, serde_json::json!({"multiplier": 40}))]
        {
            let (interval, register) = meter(7, 1, multiplier, 5000.0, None);
            let off = |by: f64| {
                let mut interval = interval.clone();
                interval.values[3 * PER_DAY + 7] += by * multiplier;
                run(&interval, &register, params.clone()).findings
            };
            assert!(off(2.0).is_empty() && off(-2.0).is_empty());
            let failed = off(3.0);
            assert_eq!(failed.len(), 1);
            assert_eq!(failed[0].evidence["periods"][0]["tolerance"], 2.0 * multiplier);
            assert_eq!(off(-3.0).len(), 1);
        }
    }

    #[test]
    fn elexon_0_7_pct_of_a_weekly_advance_passes_and_0_8_pct_fails() {
        let params = serde_json::json!({"multipliers": 0, "pct": 0.007, "period": "7d"});
        assert!(off_by(7, 0.007, params.clone()).is_empty());
        assert!(off_by(7, -0.007, params.clone()).is_empty());
        let failed = off_by(7, 0.008, params.clone());
        assert_eq!(failed.len(), 1);
        assert!(
            (failed[0].evidence["periods"][0]["tolerance"].as_f64().unwrap() - 0.007 * 3360.0).abs() < 1e-9
        );
        assert_eq!(off_by(7, -0.008, params).len(), 1);
    }

    #[test]
    fn elexon_5_pct_of_a_daily_advance_passes_and_6_pct_fails() {
        let params = serde_json::json!({"multipliers": 0, "pct": 0.05, "period": "1d"});
        assert!(off_by(1, 0.05, params.clone()).is_empty());
        assert_eq!(off_by(1, 0.06, params.clone()).len(), 1);
        assert_eq!(off_by(1, -0.06, params).len(), 1);
    }

    #[test]
    fn mhhs_0_1_pct_passes_and_0_2_pct_fails() {
        let params = serde_json::json!({"multipliers": 0, "pct": 0.001});
        assert!(off_by(1, 0.001, params.clone()).is_empty());
        assert_eq!(off_by(1, 0.002, params.clone()).len(), 1);
        assert_eq!(off_by(1, -0.002, params).len(), 1);
    }

    #[test]
    fn the_larger_of_the_two_tolerances_counts() {
        // 1 % of a daily advance of 480 is 4.8: a difference of 4 passes although it is more
        // than 2 multipliers, and with pct 0 it fails.
        let (mut interval, register) = flat_meter(4, 1);
        interval.values[5] += 4.0;
        assert!(run(&interval, &register, serde_json::json!({"pct": 0.01})).findings.is_empty());
        assert_eq!(run(&interval, &register, serde_json::Value::Null).findings.len(), 1);
    }

    #[test]
    fn period_takes_the_first_read_far_enough_away() {
        // Daily reads compared weekly: two periods in 14 days, and a difference of 20 kWh on
        // one day is inside 0.7 % of a week's advance.
        let (mut interval, register) = flat_meter(14, 1);
        interval.values[5] += 20.0;
        let weekly = serde_json::json!({"multipliers": 0, "pct": 0.007, "period": "7d"});
        let out = run(&interval, &register, weekly);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(
            out.metrics.iter().map(|m| m.ts).collect::<Vec<_>>(),
            [T0 + 7 * NS_PER_DAY, T0 + 14 * NS_PER_DAY]
        );
        let daily = serde_json::json!({"multipliers": 0, "pct": 0.007});
        assert_eq!(run(&interval, &register, daily).findings.len(), 1);
    }

    #[test]
    fn a_period_with_a_missing_interval_is_skipped_and_counted() {
        let (mut interval, register) = meter(10, 1, 1.0, 5000.0, None);
        // Day 2 misses a value, day 3 has an interval of bad quality, day 4 misses a row; day 7
        // does not reconcile.
        interval.values[2 * PER_DAY + 4] = f64::NAN;
        interval.quality[3 * PER_DAY + 4] = Quality::Bad;
        let gone = 4 * PER_DAY + 4;
        interval.ts.remove(gone);
        interval.values.remove(gone);
        interval.quality.remove(gone);
        let out = run(&interval, &register, serde_json::Value::Null);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(out.metrics.len(), 7);
        interval.values[7 * PER_DAY] += 50.0;
        let out = run(&interval, &register, serde_json::Value::Null);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(
            out.findings[0].evidence["skipped_periods"],
            serde_json::json!({"incomplete_intervals": 3, "backwards": 0})
        );
    }

    #[test]
    fn a_sample_between_two_intervals_does_not_stand_in_for_a_missing_one() {
        // Day 2 misses an interval and has a sample a quarter of an hour after another: the
        // count is right, the coverage is not. Day 7 does not reconcile.
        let (mut interval, register) = meter(10, 1, 1.0, 5000.0, None);
        let at = 2 * PER_DAY + 4;
        interval.ts[at] = interval.ts[at - 1] + STEP / 2;
        interval.values[7 * PER_DAY] += 50.0;
        let out = run(&interval, &register, serde_json::Value::Null);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].window.start, T0 + 7 * NS_PER_DAY);
        assert_eq!(out.findings[0].evidence["skipped_periods"]["incomplete_intervals"], 1);
        assert_eq!(out.metrics.len(), 9);
    }

    #[test]
    fn a_register_that_goes_backwards_shows_without_an_interval_cadence() {
        // One interval sample and no expected interval: nothing can be summed, but the
        // register's fall from 100 to 0 is still a finding.
        let mut meta = SeriesMeta::new("kwh");
        meta.unit = Some("kWh".into());
        let interval = SeriesFrame::with_default_quality(meta, vec![T0 + STEP], vec![1.0]).unwrap();
        let register = SeriesFrame::with_default_quality(
            SeriesMeta::new("reg"),
            vec![T0, T0 + NS_PER_DAY, T0 + 2 * NS_PER_DAY],
            vec![100.0, 0.0, 5.0],
        )
        .unwrap();
        let out = run(&interval, &register, serde_json::Value::Null);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].series_id, "reg");
        assert!(out.metrics.is_empty());
    }

    #[test]
    fn a_register_that_goes_backwards_without_a_rollover_value_gives_the_finding_on_the_register_series() {
        let (interval, mut register) = meter(10, 1, 1.0, 5000.0, None);
        // The register was exchanged after the read of day 4: it starts again near 0.
        let base = register.values[5] - 12.0;
        for r in &mut register.values[5..] {
            *r -= base;
        }
        let out = run(&interval, &register, serde_json::Value::Null);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!((f.series_id.as_str(), f.severity), ("reg", Severity::High));
        assert_eq!((f.window.start, f.window.end), (T0 + 4 * NS_PER_DAY, T0 + 5 * NS_PER_DAY));
        assert!(
            f.summary.starts_with("Meter 7 register: register went backwards from ")
                && f.summary.ends_with(" to 12 between 2024-01-05 and 2024-01-06"),
            "{}",
            f.summary
        );
        assert_eq!(f.evidence["group_id"], "g-m7");
        assert_eq!(f.evidence["register_end"], 12.0);
        // The period is not compared: nine metrics for ten periods.
        assert_eq!(out.metrics.len(), 9);
        // The count shows on a reconciliation finding of the same run.
        let mut off = interval.clone();
        off.values[8 * PER_DAY] += 50.0;
        let out = run(&off, &register, serde_json::json!({"severity": "low"}));
        assert_eq!(out.findings.len(), 2);
        assert_eq!(out.findings[0].evidence["skipped_periods"]["backwards"], 1);
        assert!(out.findings.iter().all(|f| f.severity == Severity::Low));
        // A rollover value too small to make the advance positive leaves it backwards.
        let out = run(&interval, &register, serde_json::json!({"rollover": 100}));
        assert_eq!(out.findings.iter().filter(|f| f.series_id == "reg").count(), 1);
    }

    #[test]
    fn register_reads_of_bad_quality_or_without_a_value_are_not_reads() {
        let (interval, mut register) = meter(10, 1, 1.0, 5000.0, None);
        register.values[3] = f64::NAN;
        register.values[6] = 0.0;
        register.quality[6] = Quality::Bad;
        let out = run(&interval, &register, serde_json::Value::Null);
        // Two periods of two days take the place of four of one day.
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(out.metrics.len(), 8);
    }

    #[test]
    fn intervals_stamped_at_their_start() {
        let (mut interval, register) = meter(10, 1, 1.0, 5000.0, None);
        interval.ts.iter_mut().for_each(|t| *t -= STEP);
        let out = run(&interval, &register, serde_json::json!({"stamp": "start"}));
        assert!(out.findings.is_empty() && out.metrics.len() == 10, "{:?}", out.findings);
        // Read as end stamps, every period takes one interval of its neighbour and the last
        // one misses an interval.
        let out = run(&interval, &register, serde_json::Value::Null);
        assert_eq!(out.metrics.len(), 9);
    }

    #[test]
    fn a_group_without_a_register_gives_no_output() {
        let (interval, register) = meter(5, 1, 1.0, 5000.0, None);
        let mut g = group(serde_json::Value::Null);
        g.members[1].role = MemberRole::Reactive;
        let ctx = CheckContext::from_frame(&interval);
        let out = RegisterReconciliation::default().run(&[&interval, &register], &g, &ctx).unwrap();
        assert_eq!(out, CheckOutput::default());
    }

    #[test]
    fn the_affected_fraction_is_the_part_of_the_finding_inside_the_window() {
        // Days 5 to 7 do not reconcile; the run's window starts with day 7 and is four days long.
        let (mut interval, register) = meter(14, 1, 1.0, 5000.0, None);
        for v in &mut interval.values[5 * PER_DAY..8 * PER_DAY] {
            *v *= 0.9;
        }
        let window = Window::new(T0 + 7 * NS_PER_DAY, T0 + 11 * NS_PER_DAY);
        let ctx = CheckContext { now_ns: window.end, window, profile: None, shut_in: None };
        let g = group(serde_json::Value::Null);
        let out = RegisterReconciliation::default().run(&[&interval, &register], &g, &ctx).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].window.duration(), 3 * NS_PER_DAY);
        // One day of four, at the weight of a high finding (0.6).
        assert!((out.findings[0].score_impact - 0.6 * 0.25).abs() < 1e-9, "{}", out.findings[0].score_impact);
        // The same for a register that goes backwards between the reads of days 4 and 5.
        let (interval, mut register) = meter(10, 1, 1.0, 5000.0, None);
        let base = register.values[5] - 12.0;
        for r in &mut register.values[5..] {
            *r -= base;
        }
        let window = Window::new(T0 + 4 * NS_PER_DAY + NS_PER_DAY / 2, T0 + 6 * NS_PER_DAY + NS_PER_DAY / 2);
        let ctx = CheckContext { now_ns: window.end, window, profile: None, shut_in: None };
        let out = RegisterReconciliation::default().run(&[&interval, &register], &g, &ctx).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].series_id, "reg");
        assert!((out.findings[0].score_impact - 0.6 * 0.25).abs() < 1e-9, "{}", out.findings[0].score_impact);
    }

    #[test]
    fn an_interval_member_of_bad_quality_does_not_hide_a_register_that_goes_backwards() {
        // The interval series is required: with rows that cannot count it is still there, and
        // the register's fall from 100 to 0 is reported.
        let mut meta = SeriesMeta::new("kwh");
        meta.unit = Some("kWh".into());
        let mut interval = SeriesFrame::with_default_quality(meta, vec![T0 + STEP], vec![1.0]).unwrap();
        interval.quality.fill(Quality::Bad);
        let register = SeriesFrame::with_default_quality(
            SeriesMeta::new("reg"),
            vec![T0, T0 + NS_PER_DAY, T0 + 2 * NS_PER_DAY],
            vec![100.0, 0.0, 5.0],
        )
        .unwrap();
        let out = run(&interval, &register, serde_json::Value::Null);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].series_id, "reg");
    }

    #[test]
    fn a_register_member_without_usable_rows_is_absent() {
        let (mut interval, register) = meter(6, 1, 1.0, 5000.0, None);
        for v in &mut interval.values[2 * PER_DAY..3 * PER_DAY] {
            *v *= 0.9;
        }
        assert_eq!(run(&interval, &register, serde_json::Value::Null).findings.len(), 1);
        let mut all_nan = register.clone();
        all_nan.values.fill(f64::NAN);
        let mut all_bad = register.clone();
        all_bad.quality.fill(Quality::Bad);
        let empty = SeriesFrame::with_default_quality(register.meta.clone(), vec![], vec![]).unwrap();
        for member in [&all_nan, &all_bad, &empty] {
            assert_eq!(run(&interval, member, serde_json::Value::Null), CheckOutput::default());
        }
    }

    #[test]
    fn bad_params_are_invalid() {
        let (interval, register) = meter(5, 1, 1.0, 5000.0, None);
        for (params, message) in [
            (serde_json::json!({"multipliers": -1}), "multipliers must be"),
            (serde_json::json!({"pct": -0.1}), "pct must be"),
            (serde_json::json!({"stamp": "middle"}), "unknown variant"),
            (serde_json::json!({"period": "weekly"}), "cannot parse duration"),
            (serde_json::json!({"multiplier": 0}), "multiplier must be a number above 0"),
            (serde_json::json!({"multiplier": -40}), "multiplier must be a number above 0"),
            (serde_json::json!({"rollover": 0}), "rollover must be a number above 0"),
            (serde_json::json!({"rollover": "never"}), "rollover must be a number above 0"),
        ] {
            let err = check(&interval, &register, params).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
    }

    #[test]
    fn registry_runs_them_on_metering_groups_only() {
        use crate::checks::{reactive_without_active, usage_plausibility};
        use crate::registry::{CheckConfig, Registry};
        use std::collections::BTreeMap;
        let (mut interval, register) = meter(10, 1, 1.0, 5000.0, None);
        interval.values[7 * PER_DAY] += 50.0;
        // Reactive energy on the same grid, with one interval of 9 kvarh while active is 0.
        let mut reactive = interval.clone();
        reactive.meta = SeriesMeta::new("kvarh");
        reactive.values.iter_mut().for_each(|v| *v = 1.0);
        // (its energy moves to the next interval, so the day still reconciles).
        let k = 2 * PER_DAY + 3;
        interval.values[k + 1] += interval.values[k];
        interval.values[k] = 0.0;
        reactive.values[k] = 9.0;
        let frames = vec![interval, register, reactive];
        let ctx = CheckContext::from_frame(&frames[0]);
        let configs: Vec<CheckConfig> = [ID, reactive_without_active::ID]
            .iter()
            .map(|id| CheckConfig { id: id.to_string(), params: serde_json::Value::Null, enabled: true })
            .collect();
        let mut metering = group(serde_json::Value::Null);
        metering.members.push(GroupMember { series_id: "kvarh".into(), role: MemberRole::Reactive });
        let out =
            Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[metering.clone()], &ctx).unwrap();
        let ids: Vec<&str> = out.per_series["kwh"].findings.iter().map(|f| f.check_id.as_str()).collect();
        assert_eq!(ids, [ID, reactive_without_active::ID]);
        assert!(out.per_series["reg"].findings.is_empty() && out.per_series["kvarh"].findings.is_empty());
        // The same series as a balance or as related series: neither check runs.
        for kind in [GroupKind::Balance, GroupKind::Related, GroupKind::Redundant] {
            let role = |i: usize| match kind {
                GroupKind::Balance if i == 0 => MemberRole::Input,
                GroupKind::Balance => MemberRole::Output,
                _ => MemberRole::Member,
            };
            let other = SeriesGroup {
                kind,
                members: frames
                    .iter()
                    .enumerate()
                    .map(|(i, f)| GroupMember { series_id: f.meta.id.clone(), role: role(i) })
                    .collect(),
                ..metering.clone()
            };
            let out = Registry::run_multi(&configs, &frames, &BTreeMap::new(), &[other], &ctx).unwrap();
            assert!(out.per_series.values().all(|o| o.findings.is_empty()), "{kind:?}");
        }
        // The other cross checks do not run on a metering group.
        for id in Registry::cross_builtin_ids() {
            let kinds = Registry::build_cross(id, &serde_json::Value::Null).unwrap().kinds().to_vec();
            let ours = [ID, reactive_without_active::ID].contains(id);
            assert_eq!(kinds.contains(&GroupKind::Metering), ours, "{id}");
            assert_eq!(kinds == [GroupKind::Metering], ours, "{id}");
        }
        let defaults: Vec<String> = Registry::default_multi_configs().into_iter().map(|c| c.id).collect();
        for id in [ID, usage_plausibility::ID, reactive_without_active::ID] {
            assert!(defaults.iter().any(|d| d == id), "{id}");
        }
        assert!(Registry::builtin_ids().contains(&usage_plausibility::ID));
        assert!(Registry::default_configs().iter().any(|c| c.id == usage_plausibility::ID));
    }
}

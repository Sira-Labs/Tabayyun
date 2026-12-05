//! `energy.metering.reactive_without_active` — reactive energy while active energy is zero
//! (catalogue #26b, spec 042, ADR-0021).
//!
//! The group part of check 26: a `metering` group with a reactive series. On the aligned grid
//! of the interval and the reactive series (spec 008), an interval is flagged when active
//! energy is exactly 0 and reactive energy is above `reactive_pulses × multiplier` (UBP
//! §1.4.5: kWh = 0 while kvarh is above a number of pulses). Flagged intervals form episodes
//! (`cross::episodes`) of at least `min_duration`; the finding goes to the interval series.

use super::{duration_param, CheckContext, CheckOutput};
use crate::align::align;
use crate::cross::{
    episodes, member_name as name, member_with_role, meter_params, num, with_group_params, CrossCheck,
    GroupKind, MemberRole, SeriesGroup,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity};
use crate::frame::SeriesFrame;
use crate::time::{format_duration, format_utc};
use serde::{Deserialize, Serialize};

pub const ID: &str = "energy.metering.reactive_without_active";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ReactiveWithoutActive {
    /// Reactive energy above this many register units × the meter's multiplier while active
    /// energy is 0 is a finding (UBP §1.4.5).
    pub reactive_pulses: f64,
    /// Shortest episode; empty: one interval.
    pub min_duration: String,
    pub severity: Severity,
}

impl Default for ReactiveWithoutActive {
    fn default() -> Self {
        Self { reactive_pulses: 4.0, min_duration: String::new(), severity: Severity::Medium }
    }
}

impl CrossCheck for ReactiveWithoutActive {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Plausibility
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }
    fn kinds(&self) -> &'static [GroupKind] {
        &[GroupKind::Metering]
    }

    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput> {
        let p = with_group_params(self, ID, group)?;
        if !(p.reactive_pulses.is_finite() && p.reactive_pulses >= 0.0) {
            return Err(Error::InvalidParams {
                check: ID.into(),
                reason: format!("group {}: reactive_pulses must be a number of 0 or more", group.id),
            });
        }
        let min_duration = if p.min_duration.trim().is_empty() {
            0
        } else {
            duration_param(ID, "min_duration", &p.min_duration)?
        };
        let meter = meter_params(ID, group)?;

        let mut out = CheckOutput::default();
        let (Some(active), Some(reactive)) = (
            member_with_role(frames, group, MemberRole::Interval),
            member_with_role(frames, group, MemberRole::Reactive),
        ) else {
            return Ok(out);
        };
        let threshold = p.reactive_pulses * meter.multiplier;
        let aligned = align(&[active, reactive], None);
        // Bins where both series have a value; the others break an episode.
        let bins: Vec<usize> = (0..aligned.len()).filter(|&i| aligned.complete(i)).collect();
        let ts: Vec<i64> = bins.iter().map(|&i| aligned.ts[i]).collect();
        let flags: Vec<bool> =
            bins.iter().map(|&i| aligned.columns[0][i] == 0.0 && aligned.columns[1][i] > threshold).collect();
        let unit = reactive.meta.unit.as_deref().map(|u| format!(" {u}")).unwrap_or_default();
        for ep in episodes(&ts, &flags, aligned.grid_ns, min_duration.max(0)) {
            let q: Vec<f64> = ep.bins.iter().map(|&k| aligned.columns[1][bins[k]]).collect();
            let (sum, max) = (q.iter().sum::<f64>(), q.iter().copied().fold(f64::MIN, f64::max));
            let intervals = if q.len() == 1 { "1 interval".into() } else { format!("{} intervals", q.len()) };
            let summary = format!(
                "{} shows no active energy for {} ({intervals}) from {} while {} recorded {}{unit} of \
                 reactive energy (up to {}{unit} per interval, limit {}{unit})",
                name(active),
                format_duration(ep.window.duration()),
                format_utc(ep.window.start),
                name(reactive),
                num(sum),
                num(max),
                num(threshold),
            );
            let mut evidence = group.evidence_base();
            evidence.extend(
                serde_json::json!({
                    "intervals": q.len(), "reactive_max": max, "reactive_sum": sum,
                    "threshold": threshold, "from": ep.window.start, "to": ep.window.end,
                })
                .as_object()
                .cloned()
                .unwrap_or_default(),
            );
            out.findings.push(Finding::new(
                ID,
                &active.meta.id,
                Dimension::Plausibility,
                p.severity,
                ep.window,
                ep.window.duration() as f64 / ctx.window.duration().max(1) as f64,
                summary,
                serde_json::Value::Object(evidence),
            ));
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cross::GroupMember;
    use crate::frame::SeriesMeta;
    use crate::synth::Rng;
    use crate::time::NS_PER_MIN;

    const T0: i64 = 1_704_067_200 * 1_000_000_000; // 2024-01-01T00:00Z
    const STEP: i64 = 30 * NS_PER_MIN;
    const N: usize = 4 * 48;

    /// Four days of half-hourly active (kWh) and reactive (kvarh) energy of one meter.
    fn meter() -> (SeriesFrame, SeriesFrame) {
        let mut rng = Rng::new(11);
        let ts: Vec<i64> = (0..N as i64).map(|i| T0 + i * STEP).collect();
        let active: Vec<f64> = (0..N).map(|_| 3.0 + 4.0 * rng.uniform()).collect();
        let reactive: Vec<f64> = active.iter().map(|a| 0.3 * a + 0.1 * rng.uniform()).collect();
        let frame = |id: &str, name: &str, unit: &str, values| {
            let mut meta = SeriesMeta::new(id);
            meta.name = Some(name.into());
            meta.unit = Some(unit.into());
            SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap()
        };
        (frame("kwh", "Meter 7 kWh", "kWh", active), frame("kvarh", "Meter 7 kvarh", "kvarh", reactive))
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        let member = |id: &str, role| GroupMember { series_id: id.into(), role };
        SeriesGroup {
            id: "g-m7".into(),
            name: "Meter 7".into(),
            kind: GroupKind::Metering,
            members: vec![member("kwh", MemberRole::Interval), member("kvarh", MemberRole::Reactive)],
            params,
        }
    }

    fn check(active: &SeriesFrame, reactive: &SeriesFrame, params: serde_json::Value) -> Result<CheckOutput> {
        let ctx = CheckContext::from_frame(active);
        ReactiveWithoutActive::default().run(&[active, reactive], &group(params), &ctx)
    }

    fn run(active: &SeriesFrame, reactive: &SeriesFrame, params: serde_json::Value) -> CheckOutput {
        check(active, reactive, params).unwrap()
    }

    #[test]
    fn ubp_reactive_of_5_units_with_active_0_is_flagged_and_4_units_is_not() {
        // UBP §1.4.5: kWh = 0 while kvarh is above a number of pulses (here the default, 4).
        let (mut active, mut reactive) = meter();
        assert!(run(&active, &reactive, serde_json::Value::Null).findings.is_empty());
        for k in 100..103 {
            active.values[k] = 0.0;
            reactive.values[k] = 4.0;
        }
        assert!(run(&active, &reactive, serde_json::Value::Null).findings.is_empty());
        reactive.values[100..103].fill(5.0);
        let out = run(&active, &reactive, serde_json::Value::Null);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!((f.check_id.as_str(), f.series_id.as_str()), (ID, "kwh"));
        assert_eq!((f.dimension, f.severity), (Dimension::Plausibility, Severity::Medium));
        assert_eq!((f.window.start, f.window.end), (T0 + 100 * STEP, T0 + 103 * STEP));
        assert_eq!(
            f.evidence,
            serde_json::json!({
                "group_id": "g-m7", "group_name": "Meter 7", "members": ["kwh", "kvarh"],
                "intervals": 3, "reactive_max": 5.0, "reactive_sum": 15.0, "threshold": 4.0,
                "from": T0 + 100 * STEP, "to": T0 + 103 * STEP,
            })
        );
        assert_eq!(
            f.summary,
            "Meter 7 kWh shows no active energy for 1h30m (3 intervals) from 2024-01-03 02:00Z while \
             Meter 7 kvarh recorded 15 kvarh of reactive energy (up to 5 kvarh per interval, limit 4 kvarh)"
        );
        assert!(out.metrics.is_empty() && out.skipped.is_empty());
    }

    #[test]
    fn reactive_with_active_above_0_is_not_flagged() {
        let (mut active, mut reactive) = meter();
        for k in 100..103 {
            active.values[k] = 0.001;
            reactive.values[k] = 50.0;
        }
        assert!(run(&active, &reactive, serde_json::Value::Null).findings.is_empty());
        // Nor is an interval whose active energy is missing.
        active.values[101] = f64::NAN;
        assert!(run(&active, &reactive, serde_json::Value::Null).findings.is_empty());
    }

    #[test]
    fn the_threshold_is_in_register_units_times_the_multiplier() {
        let (mut active, mut reactive) = meter();
        active.values[60] = 0.0;
        reactive.values[60] = 150.0;
        // 4 pulses × 40 = 160 kvarh: 150 is below it; with 3 pulses (120) it is above.
        assert!(run(&active, &reactive, serde_json::json!({"multiplier": 40})).findings.is_empty());
        let out = run(&active, &reactive, serde_json::json!({"multiplier": 40, "reactive_pulses": 3}));
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].evidence["threshold"], 120.0);
    }

    #[test]
    fn episodes_shorter_than_min_duration_are_dropped() {
        let (mut active, mut reactive) = meter();
        for k in [20, 100, 101, 102, 103] {
            active.values[k] = 0.0;
            reactive.values[k] = 9.0;
        }
        assert_eq!(run(&active, &reactive, serde_json::Value::Null).findings.len(), 2);
        let out = run(&active, &reactive, serde_json::json!({"min_duration": "2h"}));
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["intervals"], 4);
    }

    #[test]
    fn a_group_without_a_reactive_member_gives_no_output() {
        let (mut active, mut reactive) = meter();
        active.values[60] = 0.0;
        reactive.values[60] = 9.0;
        let mut g = group(serde_json::Value::Null);
        g.members[1].role = MemberRole::Register;
        let ctx = CheckContext::from_frame(&active);
        let out = ReactiveWithoutActive::default().run(&[&active, &reactive], &g, &ctx).unwrap();
        assert_eq!(out, CheckOutput::default());
    }

    #[test]
    fn bad_params_are_invalid() {
        let (active, reactive) = meter();
        for (params, message) in [
            (serde_json::json!({"reactive_pulses": -1}), "reactive_pulses must be"),
            (serde_json::json!({"reactive_pulses": "few"}), "invalid type"),
            (serde_json::json!({"min_duration": "soon"}), "cannot parse duration"),
            (serde_json::json!({"multiplier": 0}), "multiplier must be a number above 0"),
        ] {
            let err = check(&active, &reactive, params).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
    }
}

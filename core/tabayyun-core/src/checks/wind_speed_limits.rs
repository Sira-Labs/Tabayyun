//! `energy.wind.speed_limits` — wind speeds that the measurement cannot have produced
//! (catalogue #33, spec 065).
//!
//! A wind-speed series in m/s is judged against the physical limits of the instrument: a
//! cup or sonic anemometer reads a small negative value near calm (offset, tower sway) and
//! nothing above a storm the sensor survives. Samples below `min` and above `max` are
//! flagged, `below_min` and `above_max`; samples of one rule that follow each other at the
//! expected interval form an episode of at least `min_duration`, and each episode is one
//! finding with the worst sample. The statistics rule of the catalogue (a 10-minute minimum
//! above the mean, a standard deviation below zero) needs the minimum, maximum and standard
//! deviation channels of an average as series of their own and stays out (ADR-0023).

use super::power_curve_outlier::is_wind_speed_unit;
use super::{duration_param, expected_interval, metric, Check, CheckContext, CheckOutput};
use crate::cross::num;
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::SeriesFrame;
use crate::time::{format_duration, format_utc, NS_PER_DAY};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const ID: &str = "energy.wind.speed_limits";
/// Why the check did not run on a series whose unit is not m/s.
pub const NOT_WIND_SPEED: &str = "not a wind-speed series";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct WindSpeedLimits {
    /// Lowest plausible wind speed, m/s.
    pub min: f64,
    /// Highest plausible wind speed, m/s.
    pub max: f64,
    /// Shortest episode of one rule; empty: one sample.
    pub min_duration: String,
    pub severity: Severity,
}

impl Default for WindSpeedLimits {
    fn default() -> Self {
        Self { min: -0.5, max: 60.0, min_duration: "30m".into(), severity: Severity::High }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Rule {
    BelowMin,
    AboveMax,
}

impl Rule {
    fn as_str(self) -> &'static str {
        match self {
            Rule::BelowMin => "below_min",
            Rule::AboveMax => "above_max",
        }
    }
}

/// One flagged sample: its rule, the limit it broke and by how much.
#[derive(Debug, Clone, Copy)]
struct Flag {
    rule: Rule,
    limit: f64,
    excess: f64,
}

impl WindSpeedLimits {
    /// Needs no series: the registry calls it when the check is built, so that a
    /// configuration the check would refuse is not saved. Returns `min_duration` in ns.
    pub(crate) fn validate(&self) -> Result<i64> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if !self.min.is_finite() {
            return Err(invalid("min must be a number"));
        }
        if !(self.max.is_finite() && self.max > 0.0) {
            return Err(invalid("max must be a number above 0"));
        }
        if self.min >= self.max {
            return Err(invalid("min must be below max"));
        }
        if self.min_duration.trim().is_empty() {
            return Ok(0);
        }
        Ok(duration_param(ID, "min_duration", &self.min_duration)?.max(0))
    }

    fn judge(&self, v: f64) -> Option<Flag> {
        if v < self.min {
            Some(Flag { rule: Rule::BelowMin, limit: self.min, excess: self.min - v })
        } else if v > self.max {
            Some(Flag { rule: Rule::AboveMax, limit: self.max, excess: v - self.max })
        } else {
            None
        }
    }

    fn summary(flag: &Flag, name: &str, value: f64, ts: i64, samples: usize, window: Window) -> String {
        let at = format_utc(ts);
        let span = if samples == 1 {
            "1 sample".to_string()
        } else {
            format!("{samples} samples over {}", format_duration(window.duration()))
        };
        let (v, limit) = (num(value), num(flag.limit));
        match flag.rule {
            Rule::BelowMin => format!(
                "{name} of {v} m/s at {at} is below the lowest wind speed of {limit} m/s an \
                 anemometer can show ({span})"
            ),
            Rule::AboveMax => format!(
                "{name} of {v} m/s at {at} is above the highest wind speed of {limit} m/s an \
                 anemometer can show ({span})"
            ),
        }
    }
}

impl Check for WindSpeedLimits {
    fn id(&self) -> &'static str {
        ID
    }
    fn dimension(&self) -> Dimension {
        Dimension::Validity
    }
    fn default_severity(&self) -> Severity {
        self.severity
    }

    fn run(&self, frame: &SeriesFrame, ctx: &CheckContext) -> Result<CheckOutput> {
        let min_duration = self.validate()?;
        let mut out = CheckOutput::default();
        if !is_wind_speed_unit(frame.meta.unit.as_deref()) {
            out.skipped.push((ID.into(), NOT_WIND_SPEED.into()));
            return Ok(out);
        }
        let name = frame.meta.name.as_deref().unwrap_or(&frame.meta.id).to_string();
        let (f, _) = frame.normalized();
        let interval = expected_interval(&f, ctx).unwrap_or(1).max(1);
        // Two samples follow each other when no more than one and a half intervals apart.
        let follows = |a: i64, b: i64| b.abs_diff(a) <= (interval as u64).saturating_add(interval as u64 / 2);

        // Per UTC day: violations, and the largest wind speed that is usable.
        let mut days: BTreeMap<i64, (usize, Option<f64>)> = BTreeMap::new();
        let mut flags: Vec<Option<Flag>> = Vec::with_capacity(f.len());
        for i in 0..f.len() {
            let v = f.values[i];
            if !(v.is_finite() && f.quality[i].is_usable()) {
                flags.push(None);
                continue;
            }
            let flag = self.judge(v);
            let day = days.entry(f.ts[i].div_euclid(NS_PER_DAY)).or_default();
            day.0 += usize::from(flag.is_some());
            day.1 = Some(day.1.map_or(v, |m: f64| m.max(v)));
            flags.push(flag);
        }
        for (day, (violations, max)) in &days {
            let ts = day.saturating_mul(NS_PER_DAY);
            out.metrics.push(metric(ID, &f, "limit_violations", ts, *violations as f64));
            if let Some(max) = max {
                out.metrics.push(metric(ID, &f, "max_wind_speed", ts, *max));
            }
        }

        let mut i = 0;
        while i < f.len() {
            let Some(first) = flags[i] else {
                i += 1;
                continue;
            };
            let s = i;
            while i + 1 < f.len()
                && flags[i + 1].is_some_and(|x| x.rule == first.rule)
                && follows(f.ts[i], f.ts[i + 1])
            {
                i += 1;
            }
            let (e, window) = (i + 1, Window::new(f.ts[s], f.ts[i].saturating_add(interval)));
            i += 1;
            if window.duration() < min_duration {
                continue;
            }
            // The worst sample: the one furthest beyond its limit (the first of equals).
            let (worst, flag) = (s..e)
                .filter_map(|k| flags[k].map(|x| (k, x)))
                .fold((s, first), |best, cur| if cur.1.excess > best.1.excess { cur } else { best });
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Validity,
                self.severity,
                window,
                ctx.window.overlap_fraction(&window),
                Self::summary(&flag, &name, f.values[worst], f.ts[worst], e - s, window),
                serde_json::json!({
                    "rule": first.rule.as_str(), "samples": e - s,
                    "worst_value": f.values[worst], "worst_limit": flag.limit,
                    "worst_ts": f.ts[worst],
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

    const T0: i64 = 1_704_067_200 * NS_PER_SEC; // 2024-01-01T00:00Z
    const STEP: i64 = 10 * NS_PER_MIN;
    const N: usize = 3 * 144;

    /// Three days of ten-minute wind speed between 2 and 16 m/s.
    fn wind() -> SeriesFrame {
        let ts: Vec<i64> = (0..N as i64).map(|i| T0 + i * STEP).collect();
        let tau = std::f64::consts::TAU;
        let values: Vec<f64> = (0..N)
            .map(|i| 9.0 + 6.0 * (tau * i as f64 / 144.0).sin() + 0.8 * (tau * i as f64 / 17.3).sin())
            .collect();
        let mut meta = SeriesMeta::new("ws");
        meta.name = Some("WT 1 wind speed".into());
        meta.unit = Some("m/s".into());
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    fn run_with(params: serde_json::Value, f: &SeriesFrame) -> CheckOutput {
        let mut all = serde_json::json!({"min_duration": ""});
        all.as_object_mut().unwrap().extend(params.as_object().cloned().unwrap());
        let check: WindSpeedLimits = serde_json::from_value(all).unwrap();
        check.run(f, &CheckContext::from_frame(f)).unwrap()
    }

    fn run(f: &SeriesFrame) -> CheckOutput {
        run_with(serde_json::json!({}), f)
    }

    fn metric_values(out: &CheckOutput, name: &str) -> Vec<f64> {
        out.metrics.iter().filter(|m| m.name == name).map(|m| m.value).collect()
    }

    #[test]
    fn a_plausible_wind_speed_series_passes() {
        let f = wind();
        let out = run(&f);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(out.skipped.is_empty());
        assert_eq!(metric_values(&out, "limit_violations"), vec![0.0; 3]);
        let max = metric_values(&out, "max_wind_speed");
        assert_eq!(max.len(), 3);
        assert!(max.iter().all(|v| *v > 10.0 && *v < 16.0), "{max:?}");
        assert_eq!(out.metrics[0].ts, T0);
        assert!(out.metrics.iter().all(|m| m.series_id == "ws"));
    }

    #[test]
    fn wind_speed_above_the_maximum_for_an_hour_gives_one_high_finding_with_the_worst_sample() {
        let mut f = wind();
        let at = 144 + 30;
        f.values[at..at + 6].fill(64.0);
        f.values[at + 2] = 75.0;
        let out = run(&f);
        let fs: Vec<_> = out.findings.iter().filter(|x| x.check_id == ID).collect();
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        let fnd = fs[0];
        assert_eq!((fnd.dimension, fnd.severity), (Dimension::Validity, Severity::High));
        let start = T0 + at as i64 * STEP;
        assert_eq!((fnd.window.start, fnd.window.end), (start, start + 6 * STEP));
        assert_eq!(
            fnd.evidence,
            serde_json::json!({
                "rule": "above_max", "samples": 6, "worst_value": 75.0, "worst_limit": 60.0,
                "worst_ts": start + 2 * STEP,
            })
        );
        assert_eq!(
            fnd.summary,
            format!(
                "WT 1 wind speed of 75 m/s at {} is above the highest wind speed of 60 m/s an \
                 anemometer can show (6 samples over 1h)",
                format_utc(start + 2 * STEP)
            )
        );
        let violations = metric_values(&out, "limit_violations");
        assert_eq!(violations, vec![0.0, 6.0, 0.0]);
        assert_eq!(metric_values(&out, "max_wind_speed")[1], 75.0);
    }

    #[test]
    fn negative_wind_speed_below_the_minimum_is_flagged() {
        let mut f = wind();
        let at = 50;
        f.values[at..at + 3].fill(-1.2);
        f.values[at + 1] = -2.0;
        let out = run(&f);
        let fs: Vec<_> = out.findings.iter().filter(|x| x.check_id == ID).collect();
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        let e = &fs[0].evidence;
        assert_eq!((e["rule"].as_str(), e["samples"].as_u64()), (Some("below_min"), Some(3)));
        assert_eq!((e["worst_value"].as_f64(), e["worst_limit"].as_f64()), (Some(-2.0), Some(-0.5)));
        assert_eq!(e["worst_ts"].as_i64(), Some(T0 + (at as i64 + 1) * STEP));
        assert!(fs[0].summary.contains("below the lowest wind speed of -0.5 m/s"), "{}", fs[0].summary);
    }

    #[test]
    fn a_short_excursion_needs_the_default_duration() {
        let mut f = wind();
        let at = 300;
        f.values[at..at + 2].fill(70.0); // 20 minutes
        let out = WindSpeedLimits::default().run(&f, &CheckContext::from_frame(&f)).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        // 30 minutes count, and three samples of 10 minutes are 30 minutes.
        let mut f = wind();
        f.values[at..at + 3].fill(70.0);
        let out = WindSpeedLimits::default().run(&f, &CheckContext::from_frame(&f)).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        // Without a shortest duration a single sample is reported.
        assert_eq!(out.findings[0].evidence["samples"], 3);
    }

    #[test]
    fn samples_of_the_other_rule_end_an_episode_and_rules_stay_apart() {
        // One above-max run, then a below-min sample, then the same again: two findings.
        let mut f = wind();
        f.values[10..13].fill(61.0);
        f.values[13] = -1.0;
        f.values[14..17].fill(61.0);
        let out = run(&f);
        let rules: Vec<String> =
            out.findings.iter().map(|x| x.evidence["rule"].as_str().unwrap().to_string()).collect();
        assert_eq!(rules, ["above_max", "below_min", "above_max"]);
    }

    #[test]
    fn missing_values_and_unusable_quality_are_not_judged() {
        let mut f = wind();
        f.values[20] = f64::NAN;
        f.values[21] = 70.0;
        f.quality[21] = crate::quality::Quality::Bad;
        let out = run(&f);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        // A value marked `estimated` is usable and judged (a repaired spike is still a spike).
        f.quality[21] = crate::quality::Quality::Estimated;
        let out = run(&f);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
    }

    #[test]
    fn a_series_not_in_m_per_s_is_skipped() {
        let mut f = wind();
        f.meta.unit = Some("kW".into());
        let out = run(&f);
        assert!(out.findings.is_empty());
        assert_eq!(out.skipped, vec![(ID.to_string(), NOT_WIND_SPEED.to_string())]);
        // The spellings of m/s the wind checks accept.
        for unit in ["m/s", "m s-1", "M/S", "m·s^-1"] {
            let mut f = wind();
            f.meta.unit = Some(unit.into());
            f.values[10..13].fill(70.0);
            let out = run(&f);
            assert_eq!(out.findings.len(), 1, "{unit}: {:?}", out.skipped);
        }
    }

    #[test]
    fn invalid_parameters_are_refused_when_the_check_is_built_and_run() {
        // The registry refuses them before a run.
        for bad in [
            serde_json::json!({"min": 60, "max": 60}),
            serde_json::json!({"min": 70, "max": 60}),
            serde_json::json!({"max": 0}),
            serde_json::json!({"min": "low"}),
            serde_json::json!({"min_duration": "soon"}),
        ] {
            let err = match crate::Registry::build(ID, &bad) {
                Err(e) => e,
                Ok(_) => panic!("{bad} was accepted"),
            };
            assert!(matches!(err, Error::InvalidParams { .. }), "{bad}: {err}");
        }
        // And `run` refuses a check deserialized around them.
        let f = wind();
        let check: WindSpeedLimits =
            serde_json::from_value(serde_json::json!({"min": 70, "max": 60})).unwrap();
        assert!(check.run(&f, &CheckContext::from_frame(&f)).is_err());
    }
}

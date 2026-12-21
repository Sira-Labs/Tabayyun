//! `energy.wind.icing` — a wind turbine's icing signature: no power or a derated power curve
//! in the cold (catalogue #34, spec 065, ADR-0023).
//!
//! A `turbine` group names the power series of a turbine, the wind-speed series at it and,
//! optionally, the ambient temperature at the turbine in °C (role `temperature`). On the
//! aligned grid of the three (spec 008):
//!
//! 1. A point is `cold` when its temperature is at or below `temp_max` (default 0 °C) and
//!    in the turbine's wind range `[cut_in, cut_out]`.
//! 2. `icing_stop`: a cold point whose power is at or below `zero_power` × rated power —
//!    there is wind to produce and the turbine stands still in freezing air.
//! 3. `icing_derate`: a cold point whose power is at least `derate` below the centre of its
//!    wind-speed bin (the median power of the turbine's own data in that bin, as check 30
//!    builds it) — ice on the blades before a stop, or a cold, degraded curve.
//! 4. Points of one rule that follow each other on the grid for at least `min_duration`
//!    (default 2h) give one finding on the power series. A point whose power sample is
//!    `estimated` counts as flagged (ADR-0023): it stays on the grid, in the bin centres and
//!    in the day's metrics, but gives no finding and ends a run. A power sample of quality
//!    `uncertain` or `bad` is not usable: alignment leaves its bin empty and it is not
//!    judged. A point of the other rule, a warm point and a bin without all three values end
//!    a run.
//!
//! Power must be in a unit of power, wind speed in m/s and temperature in °C (nothing is
//! converted); otherwise the check is skipped for the group, naming the member and its
//! unit. Without a temperature member with data the check is skipped for the group. The
//! IEC 61400-12-1 filter presets (air-density correction, sector exclusion, a status filter)
//! are a follow-up of spec 065; the turbine's event log is check 39
//! (`energy.wind.event_log`, spec 072).

use super::power_curve_outlier::is_wind_speed_unit;
use super::pv_clipping::is_power_unit;
use super::{duration_param, metric, CheckContext, CheckOutput};
use crate::align::align;
use crate::cross::{
    in_group, member_name as name, member_with_role, num, runs, turbine_params, with_group_params,
    CrossCheck, GroupKind, MemberRole, SeriesGroup,
};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity};
use crate::frame::SeriesFrame;
use crate::profile::median_mad;
use crate::quality::Quality;
use crate::time::{format_duration, format_utc, NS_PER_DAY, NS_PER_MIN};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashMap, HashSet};

pub const ID: &str = "energy.wind.icing";
/// Why the check did not run on a turbine group without a temperature series that has data.
pub const NO_TEMPERATURE: &str = "no temperature series in the group";

/// Whether `unit` is a degree Celsius (`°C`, `degC`, `C`, `celsius`, any case, also the
/// single code point U+2103).
pub(crate) fn is_celsius_unit(unit: Option<&str>) -> bool {
    let Some(unit) = unit else { return false };
    let u: String = unit.trim().to_lowercase().chars().filter(|c| !c.is_whitespace()).collect();
    matches!(u.as_str(), "°c" | "℃" | "degc" | "c" | "celsius")
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct WindIcing {
    /// Temperature at or below which a point is cold, °C.
    pub temp_max: f64,
    /// Power at or below this share of rated power counts as none.
    pub zero_power: f64,
    /// Power at least this share below its bin's centre counts as derated.
    pub derate: f64,
    /// Width of a wind-speed bin, m/s.
    pub bin_width: f64,
    /// Points a bin needs to have a centre.
    pub min_bin: usize,
    /// Shortest episode of either rule; empty: one point.
    pub min_duration: String,
    pub severity: Severity,
}

impl Default for WindIcing {
    fn default() -> Self {
        Self {
            temp_max: 0.0,
            zero_power: 0.01,
            derate: 0.25,
            bin_width: 0.5,
            min_bin: 20,
            min_duration: "2h".into(),
            severity: Severity::Medium,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Mark {
    /// No power with wind to produce, in the cold.
    IcingStop,
    /// Power at least `derate` below its bin's centre, in the cold.
    IcingDerate,
}

/// One point of the aligned grid in which all three members have a value.
#[derive(Debug, Clone, Copy)]
struct Point {
    ts: i64,
    power: f64,
    wind: f64,
    temp: f64,
    mark: Option<Mark>,
    /// The power sample's quality is not `good`: its source marked it, and it gives no finding.
    marked: bool,
    /// The centre of its wind-speed bin (0 when the bin has none).
    expected: f64,
}

impl WindIcing {
    /// What the check refuses whatever the group: the registry calls it when the check is
    /// built, so that such a configuration is not saved; `run` calls it again on the check's
    /// params with the group's on top. Returns `min_duration` in ns.
    pub(crate) fn validate(&self) -> Result<i64> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if !self.temp_max.is_finite() {
            return Err(invalid("temp_max must be a number"));
        }
        if !(self.zero_power >= 0.0 && self.zero_power < 1.0) {
            return Err(invalid("zero_power must be 0 or more and below 1"));
        }
        if !(self.derate.is_finite() && self.derate > 0.0 && self.derate < 1.0) {
            return Err(invalid("derate must be above 0 and below 1"));
        }
        if !(self.bin_width.is_finite() && self.bin_width > 0.0) {
            return Err(invalid("bin_width must be a number above 0"));
        }
        if self.min_bin == 0 {
            return Err(invalid("min_bin must be at least 1"));
        }
        if self.min_duration.trim().is_empty() {
            return Ok(0);
        }
        Ok(duration_param(ID, "min_duration", &self.min_duration)?.max(0))
    }
}

impl CrossCheck for WindIcing {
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
        &[GroupKind::Turbine]
    }

    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput> {
        let p = with_group_params(self, ID, group)?;
        let min_duration = p.validate().map_err(in_group(group))?;
        let turbine = turbine_params(ID, group)?;
        let mut out = CheckOutput::default();
        // Power and wind speed are required and taken as they are.
        let (Some(power), Some(wind)) = (
            member_with_role(frames, group, MemberRole::Power),
            member_with_role(frames, group, MemberRole::WindSpeed),
        ) else {
            return Ok(out);
        };
        // The temperature is optional: a turbine group without one is not judged for icing.
        let Some(temp) = member_with_role(frames, group, MemberRole::Temperature) else {
            out.skipped.push((ID.into(), NO_TEMPERATURE.into()));
            return Ok(out);
        };
        let units = [
            (power, is_power_unit(power.meta.unit.as_deref()), "a unit of power (W, kW, MW, GW)"),
            (wind, is_wind_speed_unit(wind.meta.unit.as_deref()), "m/s"),
            (temp, is_celsius_unit(temp.meta.unit.as_deref()), "°C"),
        ];
        for (member, fits, wanted) in units {
            if !fits {
                let reason = match member.meta.unit.as_deref().map(str::trim).filter(|u| !u.is_empty()) {
                    Some(unit) => format!("{} is in {unit}, not {wanted}", name(member)),
                    None => format!("{} has no unit, not {wanted}", name(member)),
                };
                out.skipped.push((ID.into(), reason));
                return Ok(out);
            }
        }
        let (power_n, wind_n, temp_n) = (power.normalized().0, wind.normalized().0, temp.normalized().0);
        let aligned = align(&[&power_n, &wind_n, &temp_n], None);
        let grid = aligned.grid_ns;
        if grid <= 0 || aligned.is_empty() {
            return Ok(out);
        }
        let usable = |f: &SeriesFrame, i: usize| f.values[i].is_finite() && f.quality[i].is_usable();
        let largest = (0..power_n.len()).filter(|&i| usable(&power_n, i)).map(|i| power_n.values[i]);
        let Some(rated) = turbine.rated_power.or_else(|| largest.reduce(f64::max)).filter(|r| *r > 0.0)
        else {
            return Ok(out); // a turbine that never gave power has no curve
        };
        let zero = p.zero_power * rated;
        // Grid bins in which the power series has a sample its source marked.
        let marked: HashSet<i64> = (0..power_n.len())
            .filter(|&i| {
                power_n.values[i].is_finite()
                    && matches!(power_n.quality[i], Quality::Uncertain | Quality::Estimated)
            })
            .map(|i| power_n.ts[i].div_euclid(grid))
            .collect();

        let wind_bin = |w: f64| (w / p.bin_width).floor() as i64;
        let mut points: Vec<Point> = (0..aligned.len())
            .filter(|&i| aligned.complete(i))
            .map(|i| Point {
                ts: aligned.ts[i],
                power: aligned.columns[0][i],
                wind: aligned.columns[1][i],
                temp: aligned.columns[2][i],
                mark: None,
                marked: marked.contains(&aligned.ts[i].div_euclid(grid)),
                expected: 0.0,
            })
            .collect();
        let mut by_bin: HashMap<i64, Vec<f64>> = HashMap::new();
        for point in &points {
            by_bin.entry(wind_bin(point.wind)).or_default().push(point.power);
        }
        // The centre (median power) of every wind-speed bin with enough points.
        let centres: HashMap<i64, f64> = by_bin
            .into_iter()
            .filter(|(_, powers)| powers.len() >= p.min_bin)
            .filter_map(|(bin, powers)| median_mad(&powers).map(|(median, _)| (bin, median)))
            .collect();
        for point in &mut points {
            let in_range = (turbine.cut_in..=turbine.cut_out).contains(&point.wind);
            if !(in_range && point.temp <= p.temp_max) {
                continue;
            }
            if point.power <= zero {
                point.mark = Some(Mark::IcingStop);
                continue;
            }
            if let Some(&centre) = centres.get(&wind_bin(point.wind)) {
                point.expected = centre;
                if centre > zero && point.power <= (1.0 - p.derate) * centre {
                    point.mark = Some(Mark::IcingDerate);
                }
            }
        }

        // Per UTC day: points of both rules (marked ones count here, as in check 30).
        let mut days: BTreeMap<i64, (usize, usize)> = BTreeMap::new();
        for point in &points {
            let day = days.entry(point.ts.div_euclid(NS_PER_DAY)).or_default();
            match point.mark {
                None => {}
                Some(Mark::IcingStop) => day.0 += 1,
                Some(Mark::IcingDerate) => day.1 += 1,
            }
        }
        let grid_minutes = grid as f64 / NS_PER_MIN as f64;
        for (day, (stop, derate)) in &days {
            let ts = day.saturating_mul(NS_PER_DAY);
            out.metrics.push(metric(ID, &power_n, "icing_minutes", ts, *stop as f64 * grid_minutes));
            out.metrics.push(metric(ID, &power_n, "derated_minutes", ts, *derate as f64 * grid_minutes));
        }

        let ts: Vec<i64> = points.iter().map(|x| x.ts).collect();
        let unit = power_n.meta.unit.as_deref().map_or("", str::trim);
        for (rule, wanted) in [("icing_stop", Mark::IcingStop), ("icing_derate", Mark::IcingDerate)] {
            // A point its source marked gives no finding and ends a run; it stays in the
            // curve and in the day's metrics.
            let flagged: Vec<bool> = points.iter().map(|x| x.mark == Some(wanted) && !x.marked).collect();
            for ep in runs(&ts, &flagged, grid, min_duration) {
                let span = format!(
                    "for {} from {}",
                    format_duration(ep.window.duration()),
                    format_utc(ep.window.start)
                );
                let members: Vec<Point> = ep.bins.iter().map(|&k| points[k]).collect();
                let mean = |pick: fn(&Point) -> f64| -> f64 {
                    members.iter().map(pick).sum::<f64>() / members.len() as f64
                };
                let mut evidence = group.evidence_base();
                let mut add = |more: serde_json::Value| {
                    evidence.extend(more.as_object().cloned().unwrap_or_default());
                };
                add(serde_json::json!({
                    "rule": rule, "samples": members.len(), "from": ep.window.start,
                    "to": ep.window.end, "rated_power": rated, "temp_max": p.temp_max,
                    "cut_in": turbine.cut_in, "cut_out": turbine.cut_out,
                }));
                let summary = match wanted {
                    Mark::IcingStop => {
                        let worst = members
                            .iter()
                            .copied()
                            .reduce(|a, b| if b.temp < a.temp { b } else { a })
                            .expect("an episode has at least one point");
                        let (wind_mean, temp_mean) = (mean(|x| x.wind), mean(|x| x.temp));
                        add(serde_json::json!({
                            "temperature_min": worst.temp, "temperature_mean": temp_mean,
                            "wind_speed_mean": wind_mean, "unflagged_samples": members.len(),
                        }));
                        format!(
                            "{} gives no power {span} at a mean wind speed of {} m/s (inside the \
                             turbine's range of {} to {} m/s) in the cold (down to {} °C, mean {} °C): \
                             an icing stoppage, and the samples are not flagged",
                            name(power),
                            num(wind_mean),
                            num(turbine.cut_in),
                            num(turbine.cut_out),
                            num(worst.temp),
                            num(temp_mean),
                        )
                    }
                    Mark::IcingDerate => {
                        let shortfall =
                            |x: &Point| if x.expected > 0.0 { 1.0 - x.power / x.expected } else { 0.0 };
                        let worst = members
                            .iter()
                            .copied()
                            .reduce(|a, b| if shortfall(&b) > shortfall(&a) { b } else { a })
                            .expect("an episode has at least one point");
                        add(serde_json::json!({
                            "worst_power": worst.power, "worst_expected": worst.expected,
                            "worst_wind_speed": worst.wind, "worst_temperature": worst.temp,
                            "derate": p.derate,
                        }));
                        format!(
                            "{} is at least {} % below its power curve {span} in the cold: at {} it \
                             gives {} {unit} at {} m/s and {} °C, where the turbine's own data has \
                             {} {unit} (allowed {} % below), and the samples are not flagged",
                            name(power),
                            num(100.0 * p.derate),
                            format_utc(worst.ts),
                            num(worst.power),
                            num(worst.wind),
                            num(worst.temp),
                            num(worst.expected),
                            num(100.0 * p.derate),
                        )
                    }
                };
                out.findings.push(Finding::new(
                    ID,
                    &power.meta.id,
                    Dimension::Plausibility,
                    p.severity,
                    ep.window,
                    ctx.window.overlap_fraction(&ep.window),
                    summary,
                    serde_json::Value::Object(evidence),
                ));
            }
        }
        out.findings.sort_by_key(|f| f.window.start);
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cross::GroupMember;
    use crate::frame::SeriesMeta;
    use crate::time::NS_PER_SEC;

    const T0: i64 = 1_704_067_200 * NS_PER_SEC; // 2024-01-01T00:00Z
    const STEP: i64 = 10 * NS_PER_MIN;
    const N: usize = 7 * 144;
    const RATED: f64 = 2000.0;
    const AT: usize = 3 * 144 + 30;

    /// The turbine's curve in kW: nothing below 3 m/s, a cube up to the rated 2000 kW at 12 m/s.
    fn curve(wind: f64) -> f64 {
        RATED * ((wind - 3.0) / 9.0).clamp(0.0, 1.0).powi(3)
    }

    /// A week of ten-minute wind (2 to 15 m/s), the power on the curve and a mild 6 °C.
    fn turbine() -> [SeriesFrame; 3] {
        let ts: Vec<i64> = (0..N as i64).map(|i| T0 + i * STEP).collect();
        let tau = std::f64::consts::TAU;
        let wind: Vec<f64> = (0..N)
            .map(|i| 8.5 + 5.5 * (tau * i as f64 / 97.0).sin() + 1.2 * (tau * i as f64 / 23.7).sin())
            .collect();
        let frame = |id: &str, name: &str, unit: &str, values: Vec<f64>| {
            let mut meta = SeriesMeta::new(id);
            meta.name = Some(name.into());
            meta.unit = Some(unit.into());
            SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap()
        };
        let power = wind.iter().map(|&w| curve(w)).collect();
        let temp = vec![6.0; N];
        [
            frame("p", "WT 1 power", "kW", power),
            frame("w", "WT 1 wind speed", "m/s", wind),
            frame("t", "WT 1 temperature", "°C", temp),
        ]
    }

    /// `n` points from `at` with the wind at `wind` m/s, the power at `power` kW and `temp` °C.
    fn set(frames: &mut [SeriesFrame; 3], at: usize, n: usize, wind: f64, power: f64, temp: f64) {
        frames[0].values[at..at + n].fill(power);
        frames[1].values[at..at + n].fill(wind);
        frames[2].values[at..at + n].fill(temp);
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        let member = |id: &str, role| GroupMember { series_id: id.into(), role };
        SeriesGroup {
            id: "g-wt1".into(),
            name: "WT 1".into(),
            kind: GroupKind::Turbine,
            members: vec![
                member("p", MemberRole::Power),
                member("w", MemberRole::WindSpeed),
                member("t", MemberRole::Temperature),
            ],
            params,
        }
    }

    fn check(frames: &[SeriesFrame; 3], params: serde_json::Value) -> Result<CheckOutput> {
        let ctx = CheckContext::from_frame(&frames[0]);
        WindIcing::default().run(&frames.iter().collect::<Vec<_>>(), &group(params), &ctx)
    }

    fn run(frames: &[SeriesFrame; 3]) -> CheckOutput {
        check(frames, serde_json::Value::Null).unwrap()
    }

    fn metric_values(out: &CheckOutput, name: &str) -> Vec<f64> {
        out.metrics.iter().filter(|m| m.name == name).map(|m| m.value).collect()
    }

    #[test]
    fn a_warm_turbine_on_its_curve_passes() {
        let frames = turbine();
        let out = run(&frames);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(out.skipped.is_empty());
        assert_eq!(metric_values(&out, "icing_minutes"), vec![0.0; 7]);
        assert_eq!(metric_values(&out, "derated_minutes"), vec![0.0; 7]);
        assert!(out.metrics.iter().all(|m| m.series_id == "p" && (m.ts - T0) % NS_PER_DAY == 0));
    }

    #[test]
    fn a_stopped_turbine_in_the_cold_for_three_hours_gives_one_icing_stop() {
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, -4.0);
        frames[0].values[AT + 4] = 5.0; // below 1 % of rated: still no power
        let out = run(&frames);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!((f.check_id.as_str(), f.series_id.as_str()), (ID, "p"));
        assert_eq!((f.dimension, f.severity), (Dimension::Plausibility, Severity::Medium));
        let start = T0 + AT as i64 * STEP;
        assert_eq!((f.window.start, f.window.end), (start, start + 18 * STEP));
        assert_eq!(
            f.evidence,
            serde_json::json!({
                "group_id": "g-wt1", "group_name": "WT 1", "members": ["p", "w", "t"],
                "rule": "icing_stop", "samples": 18, "from": start, "to": start + 18 * STEP,
                "rated_power": RATED, "temp_max": 0.0, "cut_in": 3.0, "cut_out": 25.0,
                "temperature_min": -4.0, "temperature_mean": -4.0, "wind_speed_mean": 9.0,
                "unflagged_samples": 18,
            })
        );
        assert!(
            f.summary.starts_with("WT 1 power gives no power for 3h from ")
                && f.summary.contains("an icing stoppage, and the samples are not flagged"),
            "{}",
            f.summary
        );
        // Three hours of icing on the third day, and nothing derated.
        let mut days = metric_values(&out, "icing_minutes");
        assert_eq!(days.remove(3), 180.0);
        assert!(days.iter().all(|m| *m == 0.0), "{days:?}");
        assert!(metric_values(&out, "derated_minutes").iter().all(|m| *m == 0.0));
    }

    #[test]
    fn power_below_the_curve_in_the_cold_gives_icing_derate() {
        let mut frames = turbine();
        set(&mut frames, AT, 18, 10.0, curve(10.0) / 2.0, -3.0);
        let out = run(&frames);
        let fs: Vec<_> = out.findings.iter().filter(|f| f.evidence["rule"] == "icing_derate").collect();
        assert_eq!(fs.len(), 1, "{:?}", out.findings);
        let f = fs[0];
        let (expected, power) =
            (f.evidence["worst_expected"].as_f64().unwrap(), f.evidence["worst_power"].as_f64().unwrap());
        // The bin from 10 to 10.5 m/s: its centre is on the curve.
        assert!((curve(10.0)..=curve(10.5)).contains(&expected), "{expected}");
        assert_eq!(power, curve(10.0) / 2.0);
        assert_eq!(f.evidence["worst_wind_speed"], 10.0);
        assert_eq!(f.evidence["worst_temperature"], -3.0);
        assert_eq!(f.evidence["derate"], 0.25);
        assert_eq!(f.evidence["samples"], 18);
        assert_eq!(f.evidence["members"], serde_json::json!(["p", "w", "t"]));
        assert!(
            f.summary.contains("is at least 25 % below its power curve for 3h from ")
                && f.summary.contains("and the samples are not flagged"),
            "{}",
            f.summary
        );
        let mut days = metric_values(&out, "derated_minutes");
        assert_eq!(days.remove(3), 180.0);
        assert!(days.iter().all(|m| *m == 0.0), "{days:?}");
        assert!(metric_values(&out, "icing_minutes").iter().all(|m| *m == 0.0));
    }

    #[test]
    fn a_derate_within_the_allowed_share_is_no_finding() {
        let mut frames = turbine();
        // 10 % below the curve: less than the default 25 %.
        set(&mut frames, AT, 18, 10.0, curve(10.0) * 0.9, -3.0);
        let out = run(&frames);
        assert!(out.findings.iter().all(|f| f.evidence["rule"] != "icing_derate"), "{:?}", out.findings);
    }

    #[test]
    fn warmth_or_no_wind_to_produce_is_no_icing() {
        let mut frames = turbine();
        // A stoppage in mild air is check 30's business, not icing.
        set(&mut frames, AT, 18, 9.0, 0.0, 5.0);
        assert!(run(&frames).findings.is_empty());
        // Freezing, but below cut-in: the turbine may stand still.
        let mut frames = turbine();
        set(&mut frames, AT, 18, 1.5, 0.0, -6.0);
        assert!(run(&frames).findings.is_empty());
        // Freezing, at the cut-in itself: it has wind to produce.
        let mut frames = turbine();
        set(&mut frames, AT, 18, 3.0, 0.0, 0.0); // at the temperature limit: cold (<=)
        assert_eq!(run(&frames).findings.len(), 1);
    }

    #[test]
    fn the_group_cut_in_and_temperature_settings_apply() {
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, -4.0);
        // A cut-in above the wind of the stoppage: 9 m/s is outside the turbine's range.
        assert!(check(&frames, serde_json::json!({"cut_in": 10})).unwrap().findings.is_empty());
        // A cut-in at or above the default cut-out is refused.
        let err = check(&frames, serde_json::json!({"cut_in": 30})).unwrap_err();
        assert!(err.to_string().contains("cut_out must be above cut_in"), "{err}");
        // A temperature limit of -5 °C: -4 °C is warm.
        assert!(check(&frames, serde_json::json!({"temp_max": -5.0})).unwrap().findings.is_empty());
        // A shorter shortest duration reports it, a longer one not.
        assert_eq!(check(&frames, serde_json::json!({"min_duration": "1h"})).unwrap().findings.len(), 1);
        assert!(check(&frames, serde_json::json!({"min_duration": "4h"})).unwrap().findings.is_empty());
    }

    #[test]
    fn the_default_two_hours_and_an_unflagged_run_of_samples() {
        let mut frames = turbine();
        set(&mut frames, AT, 12, 9.0, 0.0, -4.0); // two hours
        assert_eq!(run(&frames).findings.len(), 1);
        let mut frames = turbine();
        set(&mut frames, AT, 6, 9.0, 0.0, -4.0); // one hour
        assert!(run(&frames).findings.is_empty());
        // Two hours without a shortest duration: a single cold stopped point is a finding.
        let mut frames = turbine();
        set(&mut frames, AT, 1, 9.0, 0.0, -4.0);
        assert!(run(&frames).findings.is_empty());
        let out = check(&frames, serde_json::json!({"min_duration": ""})).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
    }

    #[test]
    fn a_marked_power_sample_gives_no_finding_and_ends_a_run() {
        let mut frames = turbine();
        set(&mut frames, AT, 24, 9.0, 0.0, -4.0);
        // Six points marked `estimated` (usable, so on the grid): 9 points on either side of
        // them, 1.5 h each, under the default 2 h.
        for q in &mut frames[0].quality[AT + 9..AT + 15] {
            *q = Quality::Estimated;
        }
        let out = run(&frames);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        // The marked points stay in the day's metric.
        let mut days = metric_values(&out, "icing_minutes");
        assert_eq!(days.remove(3), 240.0);
        // A single marked point in a 3-hour run leaves 1.5 h on either side: still no finding;
        // unmarked, the same run is one finding.
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, -4.0);
        frames[0].quality[AT + 9] = Quality::Estimated;
        assert!(run(&frames).findings.is_empty());
        frames[0].quality[AT + 9] = Quality::Good;
        assert_eq!(run(&frames).findings.len(), 1);
        // `uncertain` is not usable: the point is not on the grid at all and is not judged.
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, -4.0);
        for q in &mut frames[0].quality[AT + 8..AT + 10] {
            *q = Quality::Uncertain;
        }
        let out = run(&frames);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(metric_values(&out, "icing_minutes")[3], 160.0);
    }

    #[test]
    fn a_group_without_a_temperature_series_is_skipped() {
        let frames = turbine();
        let ctx = CheckContext::from_frame(&frames[0]);
        let member = |id: &str, role| GroupMember { series_id: id.into(), role };
        // A turbine group of the two roles only.
        let plain = SeriesGroup {
            id: "g-wt1".into(),
            name: "WT 1".into(),
            kind: GroupKind::Turbine,
            members: vec![member("p", MemberRole::Power), member("w", MemberRole::WindSpeed)],
            params: serde_json::Value::Null,
        };
        let out = WindIcing::default().run(&[&frames[0], &frames[1]], &plain, &ctx).unwrap();
        assert!(out.findings.is_empty());
        assert_eq!(out.skipped, vec![(ID.to_string(), NO_TEMPERATURE.to_string())]);
        // The optional member without data: the registry hands it over as an empty frame.
        let mut empty = frames[2].clone();
        empty.ts.clear();
        empty.values.clear();
        empty.quality.clear();
        let out = WindIcing::default()
            .run(&[&frames[0], &frames[1], &empty], &group(serde_json::Value::Null), &ctx)
            .unwrap();
        assert_eq!(out.skipped, vec![(ID.to_string(), NO_TEMPERATURE.to_string())]);
    }

    #[test]
    fn units_of_every_member_are_checked() {
        let g = group(serde_json::Value::Null);
        let ctx = {
            let mut frames = turbine();
            set(&mut frames, AT, 18, 9.0, 0.0, -4.0);
            CheckContext::from_frame(&frames[0])
        };
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, -4.0);
        assert_eq!(
            WindIcing::default().run(&frames.iter().collect::<Vec<_>>(), &g, &ctx).unwrap().findings.len(),
            1
        );
        // Temperature in Kelvin is not converted.
        frames[2].meta.unit = Some("K".into());
        let out = WindIcing::default().run(&frames.iter().collect::<Vec<_>>(), &g, &ctx).unwrap();
        assert_eq!(out.skipped, vec![(ID.to_string(), "WT 1 temperature is in K, not °C".to_string())]);
        // A wind-speed series in kW and a power series without a unit.
        let mut frames = turbine();
        frames[1].meta.unit = Some("kW".into());
        let out = WindIcing::default().run(&frames.iter().collect::<Vec<_>>(), &g, &ctx).unwrap();
        assert_eq!(out.skipped, vec![(ID.to_string(), "WT 1 wind speed is in kW, not m/s".to_string())]);
        let mut frames = turbine();
        frames[0].meta.unit = None;
        let out = WindIcing::default().run(&frames.iter().collect::<Vec<_>>(), &g, &ctx).unwrap();
        assert_eq!(
            out.skipped,
            vec![(ID.to_string(), "WT 1 power has no unit, not a unit of power (W, kW, MW, GW)".to_string())]
        );
        // The Celsius spellings the check accepts.
        for unit in ["°C", "degC", "C", "celsius", "℃"] {
            let mut frames = turbine();
            frames[2].meta.unit = Some(unit.into());
            let out = WindIcing::default().run(&frames.iter().collect::<Vec<_>>(), &g, &ctx).unwrap();
            assert!(out.skipped.is_empty(), "{unit}: {:?}", out.skipped);
        }
    }

    #[test]
    fn invalid_parameters_are_refused_when_the_check_is_built_and_run() {
        for bad in [
            serde_json::json!({"temp_max": "cold"}),
            serde_json::json!({"zero_power": 1}),
            serde_json::json!({"derate": 0}),
            serde_json::json!({"derate": 1}),
            serde_json::json!({"bin_width": 0}),
            serde_json::json!({"min_bin": 0}),
            serde_json::json!({"min_duration": "soon"}),
        ] {
            let err = match crate::Registry::build_cross(ID, &bad) {
                Err(e) => e,
                Ok(_) => panic!("{bad} was accepted"),
            };
            assert!(matches!(err, Error::InvalidParams { .. }), "{bad}: {err}");
        }
        // A group's params are checked when it runs, naming the group.
        let frames = turbine();
        let err = check(&frames, serde_json::json!({"derate": 2})).unwrap_err();
        assert!(err.to_string().contains("group g-wt1: derate must be above 0 and below 1"), "{err}");
    }
}

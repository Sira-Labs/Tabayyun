//! `energy.wind.event_log` — a turbine's stoppages matched against its event log (catalogue
//! #39, spec 072).
//!
//! A `turbine` group names the power series of a turbine, the wind-speed series at it and,
//! optionally, the ambient temperature (`temperature`) and the controller's event log
//! (`event_log`, a sparse series of event codes at their own timestamps, never aligned).
//! On the aligned grid of power and wind speed (spec 008):
//!
//! 1. A point is a **stop point** when its power is usable and at or below `zero_power`
//!    (default 1 %) × rated power and its wind speed is inside `[cut_in, cut_out]`.
//! 2. Consecutive unflagged stop points at the grid interval give an episode of at least
//!    `min_duration` (default 30m). A point whose power sample is `estimated` counts as
//!    flagged by its source (ADR-0023): it gives no finding, ends a run and is in no
//!    episode's minutes; a power sample of quality `uncertain` or `bad` is not usable and
//!    not on the grid.
//! 3. The log **explains** an episode when one of its usable samples has an integer code in
//!    `codes` (any code when `codes` is empty) and a timestamp within
//!    `[start − match_before, end + match_after]`. The log is read as it is: never aligned,
//!    averaged or deduplicated, so two codes at the same timestamp stay two events.
//!    Explained episodes give no finding.
//! 4. An episode the log does not explain gives one finding on the power series: `unlogged_icing`
//!    when the group has a temperature member with data and the mean of its usable samples in
//!    the episode's window is at or below `temp_max` (default 0 °C), else `unlogged_stop`.
//!
//! Power must be in a unit of power, wind speed in m/s, the log unitless and temperature (when
//! present) in °C; otherwise the check skips the group naming the member and its unit. Without
//! an event-log member with data the group is skipped with "no event log in the group".

use super::power_curve_outlier::is_wind_speed_unit;
use super::pv_clipping::is_power_unit;
use super::wind_icing::is_celsius_unit;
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
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

pub const ID: &str = "energy.wind.event_log";
/// Why the check did not run on a turbine group without an event log that has data.
pub const NO_EVENT_LOG: &str = "no event log in the group";

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct WindEventLog {
    /// Temperature at or below which a stoppage's mean is cold, °C.
    pub temp_max: f64,
    /// Power at or below this share of rated power counts as none.
    pub zero_power: f64,
    /// Width of a wind-speed bin, m/s.
    pub bin_width: f64,
    /// Points a bin needs to have a centre.
    pub min_bin: usize,
    /// Shortest stoppage; empty: one bin.
    pub min_duration: String,
    /// How long before an episode's start an event still explains it.
    pub match_before: String,
    /// How long after an episode's end an event still explains it.
    pub match_after: String,
    /// Event codes that explain an episode; empty: any event.
    pub codes: Vec<i64>,
    pub severity: Severity,
}

impl Default for WindEventLog {
    fn default() -> Self {
        Self {
            temp_max: 0.0,
            zero_power: 0.01,
            bin_width: 0.5,
            min_bin: 20,
            min_duration: "30m".into(),
            match_before: "15m".into(),
            match_after: "15m".into(),
            codes: Vec::new(),
            severity: Severity::Low,
        }
    }
}

/// The check's durations, in nanoseconds.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Spans {
    min_duration: i64,
    before: i64,
    after: i64,
}

/// Whether `unit` says nothing: an event code has no unit.
fn is_unitless_unit(unit: Option<&str>) -> bool {
    unit.is_none_or(|u| u.trim().is_empty())
}

/// Why a member is skipped: its name and unit, and the unit the check wants.
fn unit_reason(member: &SeriesFrame, wanted: &str) -> String {
    match member.meta.unit.as_deref().map(str::trim).filter(|u| !u.is_empty()) {
        Some(unit) => format!("{} is in {unit}, not {wanted}", name(member)),
        None => format!("{} has no unit, not {wanted}", name(member)),
    }
}

/// The integer value of a code sample, in the integer domain (an f64 cannot hold every i64,
/// so a configured code is never cast to f64). Non-finite or fractional values are no code.
fn code_int(value: f64) -> Option<i64> {
    (value.is_finite()
        && value.fract() == 0.0
        && value >= i64::MIN as f64
        && value < 9_223_372_036_854_775_808.0)
        .then_some(value as i64)
}

impl WindEventLog {
    /// What the check refuses whatever the group: the registry calls it when the check is
    /// built, so that such a configuration is not saved; `run` calls it again on the check's
    /// params with the group's on top. Returns the three durations in ns.
    pub(crate) fn validate(&self) -> Result<Spans> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if !self.temp_max.is_finite() {
            return Err(invalid("temp_max must be a number"));
        }
        if !(self.zero_power >= 0.0 && self.zero_power < 1.0) {
            return Err(invalid("zero_power must be 0 or more and below 1"));
        }
        if !(self.bin_width.is_finite() && self.bin_width > 0.0) {
            return Err(invalid("bin_width must be a number above 0"));
        }
        if self.min_bin == 0 {
            return Err(invalid("min_bin must be at least 1"));
        }
        let span = |param: &str, value: &str| -> Result<i64> {
            if value.trim().is_empty() {
                return Ok(0);
            }
            Ok(duration_param(ID, param, value)?.max(0))
        };
        Ok(Spans {
            min_duration: span("min_duration", &self.min_duration)?,
            before: span("match_before", &self.match_before)?,
            after: span("match_after", &self.match_after)?,
        })
    }
}

/// One grid point in which power and wind speed both have a value.
#[derive(Debug, Clone, Copy)]
struct Point {
    ts: i64,
    wind: f64,
    /// The power sample's quality is not `good`: its source marked it, and it gives no finding.
    marked: bool,
    /// Power at or below `zero_power` × rated and wind inside `[cut_in, cut_out]`.
    stop: bool,
}

impl CrossCheck for WindEventLog {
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
        let spans = p.validate().map_err(in_group(group))?;
        let turbine = turbine_params(ID, group)?;
        let mut out = CheckOutput::default();
        // Power and wind speed are required and taken as they are.
        let (Some(power), Some(wind)) = (
            member_with_role(frames, group, MemberRole::Power),
            member_with_role(frames, group, MemberRole::WindSpeed),
        ) else {
            return Ok(out);
        };
        // The log is optional as a role and required for this check: without one there is
        // nothing to match an episode against.
        let Some(log) = member_with_role(frames, group, MemberRole::EventLog) else {
            out.skipped.push((ID.into(), NO_EVENT_LOG.into()));
            return Ok(out);
        };
        let temp = member_with_role(frames, group, MemberRole::Temperature);
        let mut units = vec![
            (power, is_power_unit(power.meta.unit.as_deref()), "a unit of power (W, kW, MW, GW)"),
            (wind, is_wind_speed_unit(wind.meta.unit.as_deref()), "m/s"),
            (log, is_unitless_unit(log.meta.unit.as_deref()), "a code (no unit)"),
        ];
        if let Some(t) = temp {
            units.push((t, is_celsius_unit(t.meta.unit.as_deref()), "°C"));
        }
        for (member, fits, wanted) in units {
            if !fits {
                out.skipped.push((ID.into(), unit_reason(member, wanted)));
                return Ok(out);
            }
        }
        let (power_n, wind_n) = (power.normalized().0, wind.normalized().0);
        let aligned = align(&[&power_n, &wind_n], None);
        let grid = aligned.grid_ns;
        if grid <= 0 || aligned.is_empty() {
            return Ok(out);
        }
        let usable = |f: &SeriesFrame, i: usize| f.values[i].is_finite() && f.quality[i].is_usable();
        let largest = (0..power_n.len()).filter(|&i| usable(&power_n, i)).map(|i| power_n.values[i]);
        let Some(rated) = turbine.rated_power.or_else(|| largest.reduce(f64::max)).filter(|r| *r > 0.0)
        else {
            return Ok(out); // a turbine that never gave power has no rated power to judge with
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

        // The turbine's own curve in wind-speed bins: the median power of its data per bin with
        // enough points (as checks 30 and 34 build it).
        let wind_bin = |w: f64| (w / p.bin_width).floor() as i64;
        let mut by_bin: HashMap<i64, Vec<f64>> = HashMap::new();
        for i in (0..aligned.len()).filter(|&i| aligned.complete(i)) {
            by_bin.entry(wind_bin(aligned.columns[1][i])).or_default().push(aligned.columns[0][i]);
        }
        let centres: HashMap<i64, f64> = by_bin
            .into_iter()
            .filter(|(_, powers)| powers.len() >= p.min_bin)
            .filter_map(|(bin, powers)| median_mad(&powers).map(|(median, _)| (bin, median)))
            .collect();
        let expected = |w: f64| centres.get(&wind_bin(w)).copied().unwrap_or(0.0);

        let points: Vec<Point> = (0..aligned.len())
            .filter(|&i| aligned.complete(i))
            .map(|i| {
                let (pw, wind_speed) = (aligned.columns[0][i], aligned.columns[1][i]);
                let in_range = (turbine.cut_in..=turbine.cut_out).contains(&wind_speed);
                Point {
                    ts: aligned.ts[i],
                    wind: wind_speed,
                    marked: marked.contains(&aligned.ts[i].div_euclid(grid)),
                    // A bin whose centre gives no power expects none there (a low-wind bin of
                    // an idling turbine): a point in it is no stoppage (as in check 30).
                    stop: pw <= zero && in_range && expected(wind_speed) > zero,
                }
            })
            .collect();

        // The log's events: usable samples with an integer code, at their own timestamps. The
        // log is read as it is — never aligned, averaged or deduplicated — so two codes at
        // the same timestamp stay two events.
        let events: Vec<(i64, i64)> = (0..log.len())
            .filter(|&i| log.values[i].is_finite() && log.quality[i].is_usable())
            .filter_map(|i| code_int(log.values[i]).map(|code| (log.ts[i], code)))
            .collect();

        // Usable temperatures inside a window: their mean, if there are any.
        let temp_series = temp.map(|t| t.normalized().0);
        let mean_temperature = |start: i64, end: i64| -> Option<f64> {
            let t = temp_series.as_ref()?;
            let mut sum = 0.0;
            let mut n = 0usize;
            for i in 0..t.len() {
                if t.ts[i] >= start && t.ts[i] < end && usable(t, i) {
                    sum += t.values[i];
                    n += 1;
                }
            }
            (n > 0).then_some(sum / n as f64)
        };

        let ts: Vec<i64> = points.iter().map(|x| x.ts).collect();
        let flagged: Vec<bool> = points.iter().map(|x| x.stop && !x.marked).collect();
        let clock = grid as f64 / NS_PER_MIN as f64;
        // Per UTC day: stop points of explained episodes and of unexplained ones.
        let mut days: BTreeMap<i64, (f64, f64)> = BTreeMap::new();
        for point in &points {
            days.entry(point.ts.div_euclid(NS_PER_DAY)).or_default();
        }
        let mut findings: Vec<Finding> = Vec::new();
        for ep in runs(&ts, &flagged, grid, spans.min_duration) {
            let (start, end) = (ep.window.start, ep.window.end);
            let lo = start.saturating_sub(spans.before);
            let hi = end.saturating_add(spans.after);
            let mut nearby: BTreeSet<i64> = BTreeSet::new();
            let mut explained = false;
            for &(t, code) in &events {
                if t < lo || t > hi {
                    continue;
                }
                nearby.insert(code);
                if p.codes.is_empty() || p.codes.contains(&code) {
                    explained = true;
                }
            }
            let members: Vec<Point> = ep.bins.iter().map(|&k| points[k]).collect();
            for point in &members {
                let day = days.entry(point.ts.div_euclid(NS_PER_DAY)).or_default();
                if explained {
                    day.0 += clock;
                } else {
                    day.1 += clock;
                }
            }
            if explained {
                continue;
            }
            let wind_mean = members.iter().map(|x| x.wind).sum::<f64>() / members.len() as f64;
            let cold = mean_temperature(start, end).filter(|t| *t <= p.temp_max);
            let rule = if cold.is_some() { "unlogged_icing" } else { "unlogged_stop" };
            let span = format!("for {} from {}", format_duration(ep.window.duration()), format_utc(start));
            let mut evidence = group.evidence_base();
            let mut add = |more: serde_json::Value| {
                evidence.extend(more.as_object().cloned().unwrap_or_default());
            };
            add(serde_json::json!({
                "rule": rule, "samples": members.len(), "from": start, "to": end,
                "rated_power": rated, "cut_in": turbine.cut_in, "cut_out": turbine.cut_out,
                "wind_speed_mean": wind_mean, "match_before": spans.before,
                "match_after": spans.after, "codes": p.codes,
                "nearby_codes": nearby.iter().collect::<Vec<_>>(),
            }));
            let summary = match cold {
                Some(mean) => {
                    add(serde_json::json!({"temperature_mean": mean, "temp_max": p.temp_max}));
                    format!(
                        "{} gives no power {span} at a mean wind speed of {} m/s (inside the \
                         turbine's range of {} to {} m/s) in the cold (mean {} °C): an icing \
                         stoppage the event log has no entry for",
                        name(power),
                        num(wind_mean),
                        num(turbine.cut_in),
                        num(turbine.cut_out),
                        num(mean),
                    )
                }
                None => format!(
                    "{} gives no power {span} at a mean wind speed of {} m/s (inside the \
                     turbine's range of {} to {} m/s): a stoppage the event log has no entry for",
                    name(power),
                    num(wind_mean),
                    num(turbine.cut_in),
                    num(turbine.cut_out),
                ),
            };
            findings.push(Finding::new(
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
        for (day, (logged, unlogged)) in &days {
            let ts = day.saturating_mul(NS_PER_DAY);
            out.metrics.push(metric(ID, &power_n, "logged_minutes", ts, *logged));
            out.metrics.push(metric(ID, &power_n, "unlogged_minutes", ts, *unlogged));
        }
        findings.sort_by_key(|f| f.window.start);
        out.findings = findings;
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

    /// A week of ten-minute wind (2 to 15 m/s), the power on the curve and a mild 6 °C, with
    /// a temperature series and an event log that has one early entry.
    fn turbine() -> [SeriesFrame; 4] {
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
        let mut log_meta = SeriesMeta::new("e");
        log_meta.name = Some("WT 1 event log".into());
        log_meta.kind = crate::frame::SeriesKind::Status;
        let log =
            SeriesFrame::with_default_quality(log_meta, vec![T0 - 3600 * NS_PER_SEC], vec![0.0]).unwrap();
        [
            frame("p", "WT 1 power", "kW", power),
            frame("w", "WT 1 wind speed", "m/s", wind),
            frame("t", "WT 1 temperature", "°C", temp),
            log,
        ]
    }

    /// `n` points from `at` with the wind at `wind` m/s, the power at `power` kW and `temp` °C.
    fn set(frames: &mut [SeriesFrame; 4], at: usize, n: usize, wind: f64, power: f64, temp: f64) {
        frames[0].values[at..at + n].fill(power);
        frames[1].values[at..at + n].fill(wind);
        frames[2].values[at..at + n].fill(temp);
    }

    /// The log replaced by events at the given times (ns from `T0`) with the given codes.
    fn set_log(frames: &mut [SeriesFrame; 4], events: &[(i64, f64)]) {
        let ts: Vec<i64> = events.iter().map(|(t, _)| *t).collect();
        let values: Vec<f64> = events.iter().map(|(_, c)| *c).collect();
        let mut meta = SeriesMeta::new("e");
        meta.name = Some("WT 1 event log".into());
        meta.kind = crate::frame::SeriesKind::Status;
        frames[3] = SeriesFrame::with_default_quality(meta, ts, values).unwrap();
    }

    fn group(with_temp: bool, with_log: bool, params: serde_json::Value) -> SeriesGroup {
        let member = |id: &str, role| GroupMember { series_id: id.into(), role };
        let mut members = vec![member("p", MemberRole::Power), member("w", MemberRole::WindSpeed)];
        if with_temp {
            members.push(member("t", MemberRole::Temperature));
        }
        if with_log {
            members.push(member("e", MemberRole::EventLog));
        }
        SeriesGroup { id: "g-wt1".into(), name: "WT 1".into(), kind: GroupKind::Turbine, members, params }
    }

    /// Run the check with a group whose members follow the given flags.
    fn check(
        frames: &[SeriesFrame; 4],
        with_temp: bool,
        with_log: bool,
        params: serde_json::Value,
    ) -> Result<CheckOutput> {
        let g = group(with_temp, with_log, params);
        let picked: Vec<&SeriesFrame> = g
            .members
            .iter()
            .map(|m| match m.series_id.as_str() {
                "e" => &frames[3],
                "t" => &frames[2],
                "w" => &frames[1],
                _ => &frames[0],
            })
            .collect();
        let ctx = CheckContext::from_frame(&frames[0]);
        WindEventLog::default().run(&picked, &g, &ctx)
    }

    fn run(frames: &[SeriesFrame; 4]) -> CheckOutput {
        check(frames, true, true, serde_json::Value::Null).unwrap()
    }

    fn metric_values(out: &CheckOutput, name: &str) -> Vec<f64> {
        out.metrics.iter().filter(|m| m.name == name).map(|m| m.value).collect()
    }

    #[test]
    fn a_turbine_on_its_curve_passes() {
        let frames = turbine();
        let out = run(&frames);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(out.skipped.is_empty());
        assert_eq!(metric_values(&out, "logged_minutes"), vec![0.0; 7]);
        assert_eq!(metric_values(&out, "unlogged_minutes"), vec![0.0; 7]);
        assert!(out.metrics.iter().all(|m| m.series_id == "p" && (m.ts - T0) % NS_PER_DAY == 0));
    }

    #[test]
    fn a_three_hour_stop_without_a_log_entry_gives_one_unlogged_stop() {
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, 6.0);
        frames[0].values[AT + 4] = 5.0; // below 1 % of rated: still no power
        let out = run(&frames);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!((f.check_id.as_str(), f.series_id.as_str()), (ID, "p"));
        assert_eq!((f.dimension, f.severity), (Dimension::Plausibility, Severity::Low));
        let start = T0 + AT as i64 * STEP;
        assert_eq!((f.window.start, f.window.end), (start, start + 18 * STEP));
        assert_eq!(
            f.evidence,
            serde_json::json!({
                "group_id": "g-wt1", "group_name": "WT 1", "members": ["p", "w", "t", "e"],
                "rule": "unlogged_stop", "samples": 18, "from": start,
                "to": start + 18 * STEP, "rated_power": RATED, "cut_in": 3.0, "cut_out": 25.0,
                "wind_speed_mean": 9.0, "match_before": 15 * 60 * NS_PER_SEC,
                "match_after": 15 * 60 * NS_PER_SEC, "codes": [], "nearby_codes": [],
            })
        );
        assert!(
            f.summary.starts_with("WT 1 power gives no power for 3h from ")
                && f.summary.ends_with("a stoppage the event log has no entry for"),
            "{}",
            f.summary
        );
        let mut days = metric_values(&out, "unlogged_minutes");
        assert_eq!(days.remove(3), 180.0);
        assert!(days.iter().all(|m| *m == 0.0), "{days:?}");
        assert!(metric_values(&out, "logged_minutes").iter().all(|m| *m == 0.0));
    }

    #[test]
    fn an_event_inside_the_window_explains_the_stop() {
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, 6.0);
        let start = T0 + AT as i64 * STEP;
        // An event ten minutes before the start (the sample before the episode).
        set_log(&mut frames, &[(start - STEP, 12.0)]);
        let out = run(&frames);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let mut logged = metric_values(&out, "logged_minutes");
        assert_eq!(logged.remove(3), 180.0);
        assert!(logged.iter().all(|m| *m == 0.0), "{logged:?}");
        assert!(metric_values(&out, "unlogged_minutes").iter().all(|m| *m == 0.0));
        // `match_before` is the whole allowance: 20 minutes before is not inside 15 minutes.
        set_log(&mut frames, &[(start - 2 * STEP, 12.0)]);
        let out = run(&frames);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["nearby_codes"], serde_json::json!([]));
        let params = serde_json::json!({"match_before": "30m"});
        let out = check(&frames, true, true, params).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
    }

    #[test]
    fn codes_narrow_which_events_explain_an_episode() {
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, 6.0);
        let start = T0 + AT as i64 * STEP;
        set_log(&mut frames, &[(start + 6 * STEP, 4.0)]);
        // Empty `codes`: any event explains the episode.
        let out = run(&frames);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        // Code 4 is not in `[12]`: the episode stays unexplained and the code is reported.
        let out = check(&frames, true, true, serde_json::json!({"codes": [12]})).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["codes"], serde_json::json!([12]));
        assert_eq!(out.findings[0].evidence["nearby_codes"], serde_json::json!([4]));
        // The code in the list explains it.
        let out = check(&frames, true, true, serde_json::json!({"codes": [4, 9]})).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        // Two codes at the same timestamp stay two events: code 12 still explains the episode.
        set_log(&mut frames, &[(start + 6 * STEP, 4.0), (start + 6 * STEP, 12.0)]);
        let out = check(&frames, true, true, serde_json::json!({"codes": [12]})).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
    }

    #[test]
    fn a_cold_stop_is_unlogged_icing_with_its_mean_temperature() {
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, -4.0);
        let out = run(&frames);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let ev = &out.findings[0].evidence;
        assert_eq!(ev["rule"], "unlogged_icing");
        assert_eq!(ev["temperature_mean"], -4.0);
        assert_eq!(ev["temp_max"], 0.0);
        assert!(out.findings[0].summary.contains("an icing stoppage the event log has no entry for"));
        // Warmer than temp_max: a plain stoppage, without a temperature in the evidence.
        set(&mut frames, AT, 18, 9.0, 0.0, 5.0);
        let out = run(&frames);
        assert_eq!(out.findings[0].evidence["rule"], "unlogged_stop");
        assert!(out.findings[0].evidence.get("temperature_mean").is_none());
        // Without a temperature member no episode is cold.
        set(&mut frames, AT, 18, 9.0, 0.0, -4.0);
        let out = check(&frames, false, true, serde_json::Value::Null).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["rule"], "unlogged_stop");
    }

    #[test]
    fn a_marked_power_sample_ends_a_run_and_bad_or_fractional_log_samples_are_no_event() {
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, 6.0);
        frames[0].quality[AT + 5] = Quality::Estimated;
        let out = run(&frames);
        // Two runs: 5 points (50m) and 12 points (2h), both at least 30m.
        assert_eq!(out.findings.len(), 2, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["samples"], 5);
        assert_eq!(out.findings[1].evidence["samples"], 12);
        // A log sample of quality `bad` or a fractional code is no event.
        let start = T0 + AT as i64 * STEP;
        frames[0].quality[AT + 5] = Quality::Good;
        set_log(&mut frames, &[(start + 2 * STEP, 12.0), (start + 3 * STEP, 9.5)]);
        frames[3].quality[0] = Quality::Bad;
        let out = run(&frames);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert!(out.findings[0].evidence["nearby_codes"].as_array().unwrap().is_empty());
    }

    #[test]
    fn a_log_with_a_unit_and_a_group_without_a_log_are_skipped() {
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, 6.0);
        frames[3].meta.unit = Some("s".into());
        let out = run(&frames);
        assert!(out.findings.is_empty());
        assert_eq!(
            out.skipped,
            vec![(ID.to_string(), "WT 1 event log is in s, not a code (no unit)".to_string())]
        );
        // Without an event-log member the group is skipped.
        let frames = turbine();
        let out = check(&frames, true, false, serde_json::Value::Null).unwrap();
        assert!(out.findings.is_empty());
        assert_eq!(out.skipped, vec![(ID.to_string(), NO_EVENT_LOG.to_string())]);
    }

    #[test]
    fn cut_out_zero_power_min_duration_and_match_before_change_the_finding() {
        let mut frames = turbine();
        set(&mut frames, AT, 18, 9.0, 0.0, 6.0);
        // Wind 9 m/s outside the range: no stop point.
        assert!(check(&frames, true, true, serde_json::json!({"cut_out": 8.0})).unwrap().findings.is_empty());
        // zero_power 0: power 0 is at or below 0 × rated.
        let out = check(&frames, true, true, serde_json::json!({"zero_power": 0.0})).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        // Four hours: the three-hour stop is shorter than the minimum.
        assert!(check(&frames, true, true, serde_json::json!({"min_duration": "4h"}))
            .unwrap()
            .findings
            .is_empty());
        // The event one and a half hours after the end: `match_after` 10m is not enough, 2h is.
        let start = T0 + AT as i64 * STEP;
        set_log(&mut frames, &[(start + 18 * STEP + 90 * NS_PER_MIN, 12.0)]);
        let out = check(&frames, true, true, serde_json::json!({"match_after": "10m"})).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let out = check(&frames, true, true, serde_json::json!({"match_after": "2h"})).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
    }

    #[test]
    fn bad_params_are_refused_naming_the_group() {
        let frames = turbine();
        for (params, reason) in [
            (serde_json::json!({"zero_power": 1.5}), "zero_power must be 0 or more and below 1"),
            (serde_json::json!({"bin_width": 0.0}), "bin_width must be a number above 0"),
            (serde_json::json!({"min_duration": "soon"}), "min_duration"),
            (serde_json::json!({"codes": ["a"]}), "invalid type"),
        ] {
            let err = check(&frames, true, true, params).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }), "{err:?}");
            let msg = err.to_string();
            assert!(msg.contains("group g-wt1") && msg.contains(reason), "{msg}");
        }
    }
}

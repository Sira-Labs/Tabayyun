//! `energy.wind.power_curve_outlier` — a wind turbine's power against the wind speed at it:
//! points far off the turbine's own power curve, and stretches with wind to produce but no
//! power (catalogue #30, spec 044, ADR-0023).
//!
//! A `turbine` group names the power series of a turbine and the wind-speed series at it.
//! On the aligned grid of the two (spec 008):
//!
//! 1. Wind speed is binned in `bin_width` steps. A bin with at least `min_bin` points has a
//!    centre, the median power, and a robust standard deviation: 1.4826 × the median absolute
//!    deviation, at least 1 % of the rated power. The turbine's own data makes the curve.
//! 2. A point further than `k` robust standard deviations from its bin's centre is off the
//!    curve, `below` or `above`. Points in bins without a centre are not judged.
//! 3. A point off the curve below, with power at or below `zero_power` × rated power and wind
//!    speed inside `[cut_in, cut_out]`, is `stopped` instead: there is wind to produce, and
//!    the turbine's own data says it would. It gives a finding only when the power sample's
//!    quality is `good`; one its source marked `uncertain` or `estimated` counts as flagged
//!    (ADR-0023). No power outside `[cut_in, cut_out]` is what a turbine does, and not judged.
//! 4. Points of one rule (and one direction) that follow each other on the grid for at least
//!    `min_duration` give a finding on the power series; a point on the curve, a point that
//!    is not judged or a bin without both values ends a run (`cross::runs`). So does a point
//!    whose power sample is not of quality `good`, under `off_curve` as under `stopped`: it
//!    is counted in the day's metrics and in its bin's centre, and gives no finding.
//!
//! With `iec_filter` on (spec 069) the IEC 61400-12-1 filter runs before the bins: the
//! group's optional `temperature` (°C), `air_pressure` (Pa, hPa, mbar, kPa),
//! `wind_direction` (degrees) and `status` (code, no unit) members join the grid; wind speed
//! is normalised to `ref_air_density` (ρ = p / (287.058 × (t + 273.15)),
//! v_n = v × (ρ / ref_air_density)^(1/3)); points in the wake sector around `sector_centre`
//! of half-width `sector_width`, points whose status code is not in `status_ok` and points
//! whose air density cannot be computed are excluded from the bins, the judgements and the
//! metrics and counted in the day's `filtered_share`.
//!
//! `rated_power`, `cut_in` and `cut_out` are the group's params. Power must be in a unit of
//! power and wind speed in m/s (nothing is converted): otherwise the check is skipped for
//! the group, naming the member and its unit. The statistics rule of the catalogue (minimum
//! above mean, negative standard deviation) is not built (ADR-0023).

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
use std::collections::{BTreeMap, HashMap, HashSet};

pub const ID: &str = "energy.wind.power_curve_outlier";
/// Smallest robust standard deviation of a bin, as a share of the rated power.
const SIGMA_FLOOR: f64 = 0.01;
/// Specific gas constant of dry air, J/(kg·K): ρ = p / (R × T).
const AIR_GAS_CONSTANT: f64 = 287.058;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct PowerCurveOutlier {
    /// Distance from a bin's centre, in robust standard deviations, beyond which a point is
    /// off the curve.
    pub k: f64,
    /// Width of a wind-speed bin, m/s.
    pub bin_width: f64,
    /// Points a bin needs to have a centre.
    pub min_bin: usize,
    /// Power at or below this share of rated power counts as none.
    pub zero_power: f64,
    /// Shortest episode of either rule; empty: one point.
    pub min_duration: String,
    pub severity: Severity,
    /// Run the IEC 61400-12-1 filter before binning (spec 069).
    pub iec_filter: bool,
    /// Reference air density of the filter, kg/m³.
    pub ref_air_density: f64,
    /// Centre of the excluded wind-direction sector, degrees (taken mod 360).
    pub sector_centre: f64,
    /// Half-width of the excluded sector, degrees; 0 excludes no direction.
    pub sector_width: f64,
    /// Status codes of normal operation.
    pub status_ok: Vec<i64>,
}

impl Default for PowerCurveOutlier {
    fn default() -> Self {
        Self {
            k: 3.0,
            bin_width: 0.5,
            min_bin: 20,
            zero_power: 0.01,
            min_duration: "30m".into(),
            severity: Severity::Medium,
            iec_filter: false,
            ref_air_density: 1.225,
            sector_centre: 0.0,
            sector_width: 0.0,
            status_ok: vec![0],
        }
    }
}

/// What a point is against the curve.
#[derive(Debug, Clone, Copy, PartialEq)]
enum Mark {
    /// In a bin without a centre, or without power outside the turbine's range of wind.
    NotJudged,
    OnCurve,
    Below,
    Above,
    /// No power with wind to produce.
    Stopped,
}

/// One bin of the grid in which both members have a value.
#[derive(Debug, Clone, Copy)]
struct Point {
    ts: i64,
    wind: f64,
    power: f64,
    mark: Mark,
    /// The power sample's quality is not `good`: its source marked it, and it gives no finding.
    marked: bool,
    /// The centre of its wind-speed bin and its distance from it in robust standard
    /// deviations (signed); 0 when the bin has none.
    expected: f64,
    sigmas: f64,
}

/// The four members of the IEC filter (spec 069) and the pressure factor to Pa.
struct IecMembers<'a> {
    temp: &'a SeriesFrame,
    press: &'a SeriesFrame,
    dir: &'a SeriesFrame,
    status: &'a SeriesFrame,
    press_factor: f64,
}

/// The normalised IEC members on their own frames: the wind direction as its `sin` and `cos`
/// (aligned circularly), the status as it is (read categorically from its own samples).
struct IecFrames {
    temp: SeriesFrame,
    press: SeriesFrame,
    sin: SeriesFrame,
    cos: SeriesFrame,
    status: SeriesFrame,
}

/// A direction series in degrees as the sine or cosine of each sample; NaN stays NaN.
fn trig_frame(dir: &SeriesFrame, sin: bool) -> SeriesFrame {
    let mut out = dir.clone();
    for v in &mut out.values {
        let a = v.to_radians();
        *v = if sin { a.sin() } else { a.cos() };
    }
    out
}

/// Whether `unit` is metres per second (`m/s`, `m s-1`, any case).
pub(crate) fn is_wind_speed_unit(unit: Option<&str>) -> bool {
    let Some(unit) = unit else { return false };
    let u: String = unit
        .trim()
        .to_lowercase()
        .chars()
        .filter(|c| !(c.is_whitespace() || matches!(c, '·' | '*' | '.' | '^')))
        .collect();
    matches!(u.as_str(), "m/s" | "ms-1")
}

/// The factor from `unit` to Pa, when `unit` is a pressure (Pa, hPa, mbar, kPa).
fn pressure_factor(unit: Option<&str>) -> Option<f64> {
    let unit = unit?;
    let u: String = unit.trim().to_lowercase().chars().filter(|c| !c.is_whitespace()).collect();
    match u.as_str() {
        "pa" => Some(1.0),
        "hpa" | "mbar" => Some(100.0),
        "kpa" => Some(1_000.0),
        _ => None,
    }
}

/// Whether `unit` is degrees (`°`, `deg`, `degree`, `degrees`, any case).
fn is_direction_unit(unit: Option<&str>) -> bool {
    let Some(unit) = unit else { return false };
    let u: String = unit.trim().to_lowercase().chars().filter(|c| !c.is_whitespace()).collect();
    matches!(u.as_str(), "°" | "deg" | "degree" | "degrees")
}

/// Whether `unit` says nothing: a status code has no unit.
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

impl PowerCurveOutlier {
    /// What the check refuses whatever the group: the registry calls it when the check is
    /// built, so that such a configuration is not saved; `run` calls it again on the check's
    /// params with the group's on top. Returns `min_duration` in ns.
    pub(crate) fn validate(&self) -> Result<i64> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if !(self.k.is_finite() && self.k > 0.0) {
            return Err(invalid("k must be a number above 0"));
        }
        if !(self.bin_width.is_finite() && self.bin_width > 0.0) {
            return Err(invalid("bin_width must be a number above 0"));
        }
        if self.min_bin == 0 {
            return Err(invalid("min_bin must be at least 1"));
        }
        if !(self.zero_power >= 0.0 && self.zero_power < 1.0) {
            return Err(invalid("zero_power must be 0 or more and below 1"));
        }
        if !(self.ref_air_density.is_finite() && self.ref_air_density > 0.0) {
            return Err(invalid("ref_air_density must be a number above 0"));
        }
        if !self.sector_centre.is_finite() {
            return Err(invalid("sector_centre must be a finite number of degrees"));
        }
        if !(self.sector_width.is_finite() && (0.0..=180.0).contains(&self.sector_width)) {
            return Err(invalid("sector_width must be a number from 0 to 180"));
        }
        if self.iec_filter && self.status_ok.is_empty() {
            return Err(invalid("status_ok must name at least one status code"));
        }
        if self.min_duration.trim().is_empty() {
            return Ok(0);
        }
        Ok(duration_param(ID, "min_duration", &self.min_duration)?.max(0))
    }
}

impl CrossCheck for PowerCurveOutlier {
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
        // Both members are required: they are taken as they are.
        let (Some(power), Some(wind)) = (
            member_with_role(frames, group, MemberRole::Power),
            member_with_role(frames, group, MemberRole::WindSpeed),
        ) else {
            return Ok(out);
        };
        let units = [
            (power, is_power_unit(power.meta.unit.as_deref()), "a unit of power (W, kW, MW, GW)"),
            (wind, is_wind_speed_unit(wind.meta.unit.as_deref()), "m/s"),
        ];
        for (member, fits, wanted) in units {
            if !fits {
                out.skipped.push((ID.into(), unit_reason(member, wanted)));
                return Ok(out);
            }
        }
        // Spec 069: the four members of the IEC filter, then their units.
        let mut iec: Option<IecMembers> = None;
        if p.iec_filter {
            let roles = [
                MemberRole::Temperature,
                MemberRole::AirPressure,
                MemberRole::WindDirection,
                MemberRole::Status,
            ];
            let found: Vec<Option<&SeriesFrame>> =
                roles.iter().map(|&r| member_with_role(frames, group, r)).collect();
            let missing: Vec<&str> =
                roles.iter().zip(&found).filter(|(_, f)| f.is_none()).map(|(r, _)| r.as_str()).collect();
            if !missing.is_empty() {
                out.skipped.push((
                    ID.into(),
                    format!(
                        "iec_filter needs temperature, air_pressure, wind_direction and status in the \
                         group (missing: {})",
                        missing.join(", ")
                    ),
                ));
                return Ok(out);
            }
            let (Some(temp), Some(press), Some(dir), Some(status)) = (found[0], found[1], found[2], found[3])
            else {
                return Ok(out);
            };
            if !is_celsius_unit(temp.meta.unit.as_deref()) {
                out.skipped.push((ID.into(), unit_reason(temp, "°C")));
                return Ok(out);
            }
            let Some(press_factor) = pressure_factor(press.meta.unit.as_deref()) else {
                out.skipped.push((ID.into(), unit_reason(press, "Pa, hPa, mbar or kPa")));
                return Ok(out);
            };
            if !is_direction_unit(dir.meta.unit.as_deref()) {
                out.skipped.push((ID.into(), unit_reason(dir, "°")));
                return Ok(out);
            }
            if !is_unitless_unit(status.meta.unit.as_deref()) {
                out.skipped.push((ID.into(), unit_reason(status, "a status code (no unit)")));
                return Ok(out);
            }
            iec = Some(IecMembers { temp, press, dir, status, press_factor });
        }
        // Normalised first: a sample repeated at one timestamp counts once in its bin's mean.
        let (power_n, wind_n) = (power.normalized().0, wind.normalized().0);
        // Spec 069: the wind direction is aligned as its unit vector (a bin holding 350° and
        // 10° is 0°, not their arithmetic 180°); status codes are read per bin, not averaged
        // (a bin holding 1 and -1 is mixed, not 0).
        let iec_norm: Option<IecFrames> = iec.as_ref().map(|m| {
            let dir = m.dir.normalized().0;
            IecFrames {
                temp: m.temp.normalized().0,
                press: m.press.normalized().0,
                sin: trig_frame(&dir, true),
                cos: trig_frame(&dir, false),
                status: m.status.normalized().0,
            }
        });
        let aligned = match &iec_norm {
            Some(f) => align(&[&power_n, &wind_n, &f.temp, &f.press, &f.sin, &f.cos, &f.status], None),
            None => align(&[&power_n, &wind_n], None),
        };
        let grid = aligned.grid_ns;
        if grid <= 0 || aligned.is_empty() {
            return Ok(out);
        }
        // Status code of each grid bin: finite when every usable status sample in it has the
        // same code, NaN when they differ; a bin without one is not on the grid.
        let status_by_bin: HashMap<i64, f64> = match &iec_norm {
            Some(f) => {
                let mut map: HashMap<i64, f64> = HashMap::new();
                for i in 0..f.status.len() {
                    let v = f.status.values[i];
                    if !(v.is_finite() && f.status.quality[i].is_usable()) {
                        continue;
                    }
                    let bin = f.status.ts[i].div_euclid(grid);
                    match map.get_mut(&bin) {
                        None => {
                            map.insert(bin, v);
                        }
                        Some(existing) if existing.is_nan() || *existing == v => {}
                        Some(existing) => *existing = f64::NAN,
                    }
                }
                map
            }
            None => HashMap::new(),
        };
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

        // Spec 069: excluded grid points per UTC day (all six members present); 0 without filter.
        let centre = p.sector_centre.rem_euclid(360.0);
        let sector_on = p.sector_width > 0.0;
        let density_factor = |t: f64, press_pa: f64| -> Option<f64> {
            let kelvin = t + 273.15;
            if !(kelvin.is_finite() && press_pa.is_finite() && kelvin > 0.0 && press_pa > 0.0) {
                return None;
            }
            let ratio = press_pa / (AIR_GAS_CONSTANT * kelvin) / p.ref_air_density;
            (ratio > 0.0).then(|| ratio.cbrt())
        };
        let mut totals: BTreeMap<i64, usize> = BTreeMap::new();
        let mut points: Vec<Point> = Vec::new();
        for i in 0..aligned.len() {
            if !aligned.complete(i) {
                continue;
            }
            let ts = aligned.ts[i];
            let mut wind_speed = aligned.columns[1][i];
            if let Some(m) = &iec {
                *totals.entry(ts.div_euclid(NS_PER_DAY)).or_default() += 1;
                let Some(factor) =
                    density_factor(aligned.columns[2][i], aligned.columns[3][i] * m.press_factor)
                else {
                    continue;
                };
                // Columns: power, wind, temperature, air pressure, sin, cos, status.
                let (sin, cos) = (aligned.columns[4][i], aligned.columns[5][i]);
                if sin.hypot(cos) < 1e-9 {
                    continue; // opposite directions in one bin: no direction to judge
                }
                let direction = sin.atan2(cos).to_degrees().rem_euclid(360.0);
                let angle = (direction - centre).rem_euclid(360.0);
                let distance = angle.min(360.0 - angle);
                let code = status_by_bin.get(&ts.div_euclid(grid)).copied().unwrap_or(f64::NAN);
                // The status code is compared in the integer domain: an f64 cannot hold every
                // i64 (2^53 + 1 rounds to 2^53), so a configured code must not be cast to f64.
                let code_int = (code.is_finite()
                    && code.fract() == 0.0
                    && code >= i64::MIN as f64
                    && code < 9_223_372_036_854_775_808.0)
                    .then_some(code as i64);
                let status_ok = code_int.is_some_and(|c| p.status_ok.contains(&c));
                if (sector_on && distance <= p.sector_width) || !status_ok {
                    continue;
                }
                wind_speed *= factor;
            }
            points.push(Point {
                ts,
                power: aligned.columns[0][i],
                wind: wind_speed,
                mark: Mark::NotJudged,
                marked: marked.contains(&ts.div_euclid(grid)),
                expected: 0.0,
                sigmas: 0.0,
            });
        }
        let wind_bin = |w: f64| (w / p.bin_width).floor() as i64;
        let mut by_bin: HashMap<i64, Vec<f64>> = HashMap::new();
        for point in &points {
            by_bin.entry(wind_bin(point.wind)).or_default().push(point.power);
        }
        // (centre, robust standard deviation) of every bin with enough points.
        let centres: HashMap<i64, (f64, f64)> = by_bin
            .into_iter()
            .filter(|(_, powers)| powers.len() >= p.min_bin)
            .filter_map(|(bin, powers)| {
                median_mad(&powers)
                    .map(|(median, mad)| (bin, (median, (1.4826 * mad).max(SIGMA_FLOOR * rated))))
            })
            .collect();
        for point in &mut points {
            let none = point.power <= zero;
            let in_range = (turbine.cut_in..=turbine.cut_out).contains(&point.wind);
            let Some(&(centre, sigma)) = centres.get(&wind_bin(point.wind)).filter(|_| !none || in_range)
            else {
                continue;
            };
            point.expected = centre;
            point.sigmas = (point.power - centre) / sigma;
            point.mark = if point.sigmas < -p.k && none {
                Mark::Stopped
            } else if point.sigmas < -p.k {
                Mark::Below
            } else if point.sigmas > p.k {
                Mark::Above
            } else {
                Mark::OnCurve
            };
        }

        // Per UTC day: (points judged for the curve, of them off it, points without power).
        // With the filter on a day with a grid point keeps its rows even when every point is
        // excluded; without it every grid point is a point, as before.
        let mut days: BTreeMap<i64, (usize, usize, usize)> = if iec.is_some() {
            totals.keys().map(|&day| (day, (0, 0, 0))).collect()
        } else {
            BTreeMap::new()
        };
        for point in &points {
            let day = days.entry(point.ts.div_euclid(NS_PER_DAY)).or_default();
            match point.mark {
                Mark::NotJudged => {}
                Mark::OnCurve => day.0 += 1,
                Mark::Below | Mark::Above => (day.0, day.1) = (day.0 + 1, day.1 + 1),
                Mark::Stopped => day.2 += 1,
            }
        }
        let grid_minutes = grid as f64 / NS_PER_MIN as f64;
        for (day, (judged, off, stopped)) in &days {
            let ts = day.saturating_mul(NS_PER_DAY);
            let share = if *judged == 0 { 0.0 } else { *off as f64 / *judged as f64 };
            out.metrics.push(metric(ID, &power_n, "off_curve_share", ts, share));
            out.metrics.push(metric(ID, &power_n, "stopped_minutes", ts, *stopped as f64 * grid_minutes));
        }
        if iec.is_some() {
            let mut kept: BTreeMap<i64, usize> = BTreeMap::new();
            for point in &points {
                *kept.entry(point.ts.div_euclid(NS_PER_DAY)).or_default() += 1;
            }
            for (day, total) in &totals {
                let kept = kept.get(day).copied().unwrap_or(0);
                let share = if *total == 0 { 0.0 } else { (*total - kept) as f64 / *total as f64 };
                let ts = day.saturating_mul(NS_PER_DAY);
                out.metrics.push(metric(ID, &power_n, "filtered_share", ts, share));
            }
        }

        let iec_evidence = iec.as_ref().map(|_| {
            serde_json::json!({
                "ref_air_density": p.ref_air_density,
                "sector_centre": centre,
                "sector_width": p.sector_width,
                "status_ok": p.status_ok,
            })
        });
        let basis = if iec.is_some() {
            format!(" (normalised to {} kg/m³)", num(p.ref_air_density))
        } else {
            String::new()
        };
        let ts: Vec<i64> = points.iter().map(|x| x.ts).collect();
        let unit = power_n.meta.unit.as_deref().map_or("", str::trim);
        for (rule, direction, wanted) in [
            ("off_curve", Some("below"), Mark::Below),
            ("off_curve", Some("above"), Mark::Above),
            ("stopped", None, Mark::Stopped),
        ] {
            // A point its source marked gives no finding and ends a run, under every rule; it
            // stays in the curve and in the day's metrics.
            let flagged: Vec<bool> = points.iter().map(|x| x.mark == wanted && !x.marked).collect();
            for ep in runs(&ts, &flagged, grid, min_duration) {
                let Some(worst) = ep.bins.iter().map(|&k| points[k]).reduce(|a, b| {
                    if b.sigmas.abs() > a.sigmas.abs() {
                        b
                    } else {
                        a
                    }
                }) else {
                    continue;
                };
                let span = format!(
                    "for {} from {}",
                    format_duration(ep.window.duration()),
                    format_utc(ep.window.start)
                );
                let mut evidence = group.evidence_base();
                let mut add = |more: serde_json::Value| {
                    evidence.extend(more.as_object().cloned().unwrap_or_default());
                };
                add(serde_json::json!({
                    "rule": rule, "samples": ep.bins.len(), "from": ep.window.start, "to": ep.window.end,
                    "rated_power": rated,
                }));
                if let Some(filter) = &iec_evidence {
                    add(serde_json::json!({ "iec_filter": filter }));
                }
                let summary = if let Some(direction) = direction {
                    add(serde_json::json!({
                        "direction": direction, "worst_power": worst.power,
                        "worst_expected": worst.expected, "worst_wind_speed": worst.wind,
                        "worst_sigmas": worst.sigmas.abs(), "k": p.k,
                    }));
                    format!(
                        "{} is {direction} its power curve {span}: at {} it gives {} {unit} at {} m/s{basis}, \
                         where the turbine's own data has {} {unit} ({} robust standard deviations away, \
                         allowed {})",
                        name(power),
                        format_utc(worst.ts),
                        num(worst.power),
                        num(worst.wind),
                        num(worst.expected),
                        num(worst.sigmas.abs()),
                        num(p.k),
                    )
                } else {
                    let mean = ep.bins.iter().map(|&k| points[k].wind).sum::<f64>() / ep.bins.len() as f64;
                    add(serde_json::json!({
                        "wind_speed_mean": mean, "cut_in": turbine.cut_in, "cut_out": turbine.cut_out,
                        "unflagged_samples": ep.bins.len(),
                    }));
                    format!(
                        "{} gives no power {span} at a wind speed of {} m/s on average{basis}, inside the \
                         turbine's range of {} to {} m/s, and the samples are not flagged",
                        name(power),
                        num(mean),
                        num(turbine.cut_in),
                        num(turbine.cut_out),
                    )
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
    const N: usize = 14 * 144;
    const RATED: f64 = 2000.0;

    /// The turbine's curve in kW: nothing below 3 m/s, a cube up to the rated 2000 kW at 12 m/s.
    fn curve(wind: f64) -> f64 {
        RATED * ((wind - 3.0) / 9.0).clamp(0.0, 1.0).powi(3)
    }

    /// Two weeks of ten-minute wind speed (m/s, between 2 and 15) and the power on the curve.
    fn turbine() -> [SeriesFrame; 2] {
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
        [frame("p", "WT 1 power", "kW", power), frame("w", "WT 1 wind speed", "m/s", wind)]
    }

    /// `n` points from `at` with the wind at `wind` m/s and the power at `power` kW.
    fn set(frames: &mut [SeriesFrame; 2], at: usize, n: usize, wind: f64, power: f64) {
        frames[0].values[at..at + n].fill(power);
        frames[1].values[at..at + n].fill(wind);
    }

    fn group(params: serde_json::Value) -> SeriesGroup {
        let member = |id: &str, role| GroupMember { series_id: id.into(), role };
        SeriesGroup {
            id: "g-wt1".into(),
            name: "WT 1".into(),
            kind: GroupKind::Turbine,
            members: vec![member("p", MemberRole::Power), member("w", MemberRole::WindSpeed)],
            params,
        }
    }

    fn check(frames: &[SeriesFrame; 2], params: serde_json::Value) -> Result<CheckOutput> {
        let ctx = CheckContext::from_frame(&frames[0]);
        PowerCurveOutlier::default().run(&frames.iter().collect::<Vec<_>>(), &group(params), &ctx)
    }

    fn run(frames: &[SeriesFrame; 2]) -> CheckOutput {
        check(frames, serde_json::Value::Null).unwrap()
    }

    fn rules(out: &CheckOutput) -> Vec<String> {
        out.findings
            .iter()
            .map(|f| match f.evidence.get("direction") {
                Some(direction) => {
                    format!("{} {}", f.evidence["rule"].as_str().unwrap(), direction.as_str().unwrap())
                }
                None => f.evidence["rule"].as_str().unwrap().to_string(),
            })
            .collect()
    }

    fn metric_values(out: &CheckOutput, name: &str) -> Vec<f64> {
        out.metrics.iter().filter(|m| m.name == name).map(|m| m.value).collect()
    }

    const AT: usize = 5 * 144 + 30;

    #[test]
    fn a_turbine_on_its_curve_passes() {
        let frames = turbine();
        // The wind does stay between cut-in and the speed of 1 % of rated power for hours.
        let idle = frames[1].values.iter().filter(|w| (3.0..4.9).contains(*w)).count();
        assert!(idle > 100, "{idle}");
        let out = run(&frames);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(out.skipped.is_empty());
        // Two metrics per day on the power series: no minute without power, and next to no
        // point off the curve (a bin's own width of the curve is within its deviations).
        let shares = metric_values(&out, "off_curve_share");
        assert!(shares.len() == 14 && shares.iter().all(|s| *s < 0.01), "{shares:?}");
        assert_eq!(metric_values(&out, "stopped_minutes"), vec![0.0; 14]);
        assert!(out.metrics.iter().all(|m| m.series_id == "p" && (m.ts - T0) % NS_PER_DAY == 0));
    }

    #[test]
    fn power_at_half_the_curve_for_two_hours_gives_off_curve_below() {
        let mut frames = turbine();
        set(&mut frames, AT, 12, 10.0, curve(10.0) / 2.0);
        let out = run(&frames);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!((f.check_id.as_str(), f.series_id.as_str()), (ID, "p"));
        assert_eq!((f.dimension, f.severity), (Dimension::Plausibility, Severity::Medium));
        let start = T0 + AT as i64 * STEP;
        assert_eq!((f.window.start, f.window.end), (start, start + 12 * STEP));
        let (expected, sigmas) =
            (f.evidence["worst_expected"].as_f64().unwrap(), f.evidence["worst_sigmas"].as_f64().unwrap());
        // The bin from 10 to 10.5 m/s: its centre is on the curve.
        assert!((curve(10.0)..=curve(10.5)).contains(&expected), "{expected}");
        assert!(sigmas > 3.0, "{sigmas}");
        assert_eq!(
            f.evidence,
            serde_json::json!({
                "group_id": "g-wt1", "group_name": "WT 1", "members": ["p", "w"],
                "rule": "off_curve", "samples": 12, "from": start, "to": start + 12 * STEP,
                "rated_power": RATED, "direction": "below", "worst_power": curve(10.0) / 2.0,
                "worst_expected": expected, "worst_wind_speed": 10.0, "worst_sigmas": sigmas, "k": 3.0,
            })
        );
        assert!(
            f.summary.starts_with(
                "WT 1 power is below its power curve for 2h from 2024-01-06 05:00Z: at 2024-01-06 05:00Z it \
                 gives 471 kW at 10 m/s, where the turbine's own data has "
            ) && f.summary.ends_with("robust standard deviations away, allowed 3)"),
            "{}",
            f.summary
        );
        // The day's share: 12 of its 144 points.
        let shares = metric_values(&out, "off_curve_share");
        assert!((shares[5] - 12.0 / 144.0).abs() < 0.02, "{shares:?}");
        assert_eq!(shares.iter().filter(|s| **s > 0.01).count(), 1);
        assert_eq!(metric_values(&out, "stopped_minutes"), vec![0.0; 14]);
    }

    #[test]
    fn a_point_pattern_above_the_curve_gives_above_and_single_off_points_give_nothing() {
        let mut frames = turbine();
        set(&mut frames, AT, 12, 7.0, curve(7.0) * 2.0);
        let out = run(&frames);
        assert_eq!(rules(&out), vec!["off_curve above"], "{:?}", out.findings);
        let e = &out.findings[0].evidence;
        assert_eq!((&e["samples"], &e["worst_power"]), (&12.into(), &(curve(7.0) * 2.0).into()));
        assert!(out.findings[0].summary.starts_with("WT 1 power is above its power curve for 2h from"));
        // Every twentieth point at half or twice the curve: none follows another.
        let mut frames = turbine();
        for i in (0..N).step_by(20) {
            frames[0].values[i] *= if i % 40 == 0 { 0.5 } else { 2.0 };
        }
        let out = run(&frames);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        // They are off the curve all the same, and counted.
        assert!(metric_values(&out, "off_curve_share").iter().sum::<f64>() > 0.2);
        // With an empty minimum each of them is a finding.
        let out = check(&frames, serde_json::json!({"min_duration": ""})).unwrap();
        assert!(out.findings.len() > 30 && out.findings.iter().all(|f| f.evidence["samples"] == 1));
    }

    #[test]
    fn runs_are_not_joined_across_a_point_on_the_curve_or_of_the_other_direction() {
        // Two runs of twenty minutes below the curve with one point on it between them.
        let mut frames = turbine();
        set(&mut frames, AT, 5, 10.0, curve(10.0) / 2.0);
        frames[0].values[AT + 2] = curve(10.0);
        assert!(run(&frames).findings.is_empty());
        let out = check(&frames, serde_json::json!({"min_duration": "20m"})).unwrap();
        let at = |k: usize| T0 + k as i64 * STEP;
        let windows: Vec<(i64, i64)> = out.findings.iter().map(|f| (f.window.start, f.window.end)).collect();
        assert_eq!(windows, vec![(at(AT), at(AT + 2)), (at(AT + 3), at(AT + 5))]);
        // Below, then above: two directions are two runs, and neither is half an hour.
        let mut frames = turbine();
        set(&mut frames, AT, 4, 10.0, curve(10.0) / 2.0);
        frames[0].values[AT + 2..AT + 4].fill(curve(10.0) * 1.6);
        assert!(run(&frames).findings.is_empty());
        let out = check(&frames, serde_json::json!({"min_duration": "20m"})).unwrap();
        assert_eq!(rules(&out), vec!["off_curve below", "off_curve above"]);
        // A bin without a wind speed ends a run as well.
        let mut frames = turbine();
        set(&mut frames, AT, 5, 10.0, curve(10.0) / 2.0);
        frames[1].values[AT + 2] = f64::NAN;
        assert!(run(&frames).findings.is_empty());
    }

    #[test]
    fn power_0_for_an_hour_at_8_m_s_gives_stopped_and_nothing_when_marked_estimated() {
        let mut frames = turbine();
        set(&mut frames, AT, 6, 8.0, 0.0);
        let out = run(&frames);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        let start = T0 + AT as i64 * STEP;
        assert_eq!((f.series_id.as_str(), f.severity), ("p", Severity::Medium));
        assert_eq!(
            f.evidence,
            serde_json::json!({
                "group_id": "g-wt1", "group_name": "WT 1", "members": ["p", "w"],
                "rule": "stopped", "samples": 6, "from": start, "to": start + 6 * STEP,
                "rated_power": RATED, "wind_speed_mean": 8.0, "cut_in": 3.0, "cut_out": 25.0,
                "unflagged_samples": 6,
            })
        );
        assert_eq!(
            f.summary,
            "WT 1 power gives no power for 1h from 2024-01-06 05:00Z at a wind speed of 8 m/s on average, \
             inside the turbine's range of 3 to 25 m/s, and the samples are not flagged"
        );
        // The stopped points are not also off the curve.
        assert_eq!(metric_values(&out, "off_curve_share")[5], 0.0);
        assert_eq!(metric_values(&out, "stopped_minutes")[5], 60.0);
        // Marked by the source, the same hour gives nothing, under either rule; the minutes
        // stay in the metric.
        for quality in [Quality::Estimated, Quality::Uncertain] {
            let mut marked = frames.clone();
            marked[0].quality[AT..AT + 6].fill(quality);
            let out = run(&marked);
            assert!(out.findings.is_empty(), "{quality:?}: {:?}", out.findings);
            assert_eq!(metric_values(&out, "off_curve_share")[5], 0.0);
            // An uncertain sample is no usable one: its bin has no power at all.
            let minutes = if quality == Quality::Estimated { 60.0 } else { 0.0 };
            assert_eq!(metric_values(&out, "stopped_minutes")[5], minutes, "{quality:?}");
        }
        // One marked sample in the middle leaves two runs of twenty and thirty minutes.
        let mut marked = frames.clone();
        marked[0].quality[AT + 2] = Quality::Estimated;
        let out = run(&marked);
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].evidence["samples"], 3);
        // 1 % of the rated power still counts as none; 2 % does not, and is below the curve.
        frames[0].values[AT..AT + 6].fill(0.01 * RATED);
        assert_eq!(rules(&run(&frames)), vec!["stopped"]);
        frames[0].values[AT..AT + 6].fill(0.02 * RATED);
        assert_eq!(rules(&run(&frames)), vec!["off_curve below"]);
    }

    #[test]
    fn an_off_curve_run_of_marked_samples_gives_no_finding_in_either_direction() {
        for (wind, factor, rule) in [(10.0, 0.5, "off_curve below"), (7.0, 2.0, "off_curve above")] {
            let mut frames = turbine();
            set(&mut frames, AT, 12, wind, curve(wind) * factor);
            let clean = run(&frames);
            assert_eq!(rules(&clean), vec![rule]);
            // The same two hours marked by the source: no finding; the points stay off the
            // curve in the day's share, and in their bin's centre.
            let mut marked = frames.clone();
            marked[0].quality[AT..AT + 12].fill(Quality::Estimated);
            let out = run(&marked);
            assert!(out.findings.is_empty(), "{rule}: {:?}", out.findings);
            assert_eq!(metric_values(&out, "off_curve_share"), metric_values(&clean, "off_curve_share"));
            assert!(metric_values(&out, "off_curve_share")[5] > 0.05);
            // One marked sample in the middle ends the run: 50 and 60 minutes remain.
            let mut one = frames.clone();
            one[0].quality[AT + 5] = Quality::Estimated;
            let out = run(&one);
            assert_eq!(rules(&out), vec![rule, rule]);
            let samples: Vec<_> = out.findings.iter().map(|f| f.evidence["samples"].clone()).collect();
            assert_eq!(samples, vec![serde_json::json!(5), serde_json::json!(6)]);
            // The wind speed's quality is not the power's flag.
            let mut wind_marked = frames.clone();
            wind_marked[1].quality[AT..AT + 12].fill(Quality::Estimated);
            assert_eq!(rules(&run(&wind_marked)), vec![rule]);
        }
    }

    #[test]
    fn power_0_below_cut_in_or_above_cut_out_gives_nothing() {
        // Below cut-in the curve itself is 0.
        let mut frames = turbine();
        set(&mut frames, AT, 6, 2.5, 0.0);
        assert!(run(&frames).findings.is_empty());
        // A storm: 27 m/s for an hour and the turbine out of the wind.
        let mut frames = turbine();
        set(&mut frames, AT, 6, 27.0, 0.0);
        let out = run(&frames);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert_eq!(metric_values(&out, "stopped_minutes"), vec![0.0; 14]);
        // Nor does it with the group's own range: 8 m/s is above a cut-out of 7.5 and below a
        // cut-in of 9, and no power there is what the turbine does.
        let mut frames = turbine();
        set(&mut frames, AT, 6, 8.0, 0.0);
        assert_eq!(rules(&run(&frames)), vec!["stopped"]);
        for params in [serde_json::json!({"cut_out": 7.5}), serde_json::json!({"cut_in": 9})] {
            let out = check(&frames, params).unwrap();
            assert!(out.findings.is_empty(), "{:?}", out.findings);
        }
        // Just above cut-in the turbine's own data has no power either: nothing to produce.
        let mut frames = turbine();
        set(&mut frames, AT, 6, 3.6, 0.0);
        assert!(run(&frames).findings.is_empty());
    }

    #[test]
    fn a_group_with_wind_speed_in_km_h_is_skipped_with_the_members_name_and_unit() {
        let mut frames = turbine();
        set(&mut frames, AT, 6, 8.0, 0.0);
        assert_eq!(run(&frames).findings.len(), 1);
        let mut other = frames.clone();
        other[1].meta.unit = Some("km/h".into());
        let out = run(&other);
        assert_eq!(out.skipped, vec![(ID.to_string(), "WT 1 wind speed is in km/h, not m/s".to_string())]);
        assert!(out.findings.is_empty() && out.metrics.is_empty());
        other[1].meta.unit = None;
        assert_eq!(run(&other).skipped[0].1, "WT 1 wind speed has no unit, not m/s");
        // The power member in kWh, or without a name: its id.
        let mut other = frames.clone();
        other[0].meta.unit = Some("kWh".into());
        other[0].meta.name = None;
        assert_eq!(run(&other).skipped[0].1, "p is in kWh, not a unit of power (W, kW, MW, GW)");
        other[0].meta.unit = Some(" ".into());
        assert_eq!(run(&other).skipped[0].1, "p has no unit, not a unit of power (W, kW, MW, GW)");
        // The spellings that are m/s and power.
        for (power, wind) in [("MW", "M/S"), ("w", "m s-1"), ("kW", " m·s-1 ")] {
            let mut other = frames.clone();
            (other[0].meta.unit, other[1].meta.unit) = (Some(power.into()), Some(wind.into()));
            assert_eq!(run(&other).findings.len(), 1, "{power} {wind}");
        }
    }

    #[test]
    fn the_groups_params_override_the_checks_and_set_the_turbine() {
        let mut frames = turbine();
        set(&mut frames, AT, 12, 10.0, curve(10.0) / 2.0);
        assert_eq!(run(&frames).findings.len(), 1);
        assert!(check(&frames, serde_json::json!({"k": 50})).unwrap().findings.is_empty());
        let out = check(&frames, serde_json::json!({"severity": "high", "unknown": 1})).unwrap();
        assert_eq!(out.findings[0].severity, Severity::High);
        // A bin needs `min_bin` points for a centre.
        assert!(check(&frames, serde_json::json!({"min_bin": 5000})).unwrap().findings.is_empty());
        // The rated power is the group's, else the largest power in the frame.
        assert_eq!(run(&frames).findings[0].evidence["rated_power"], RATED);
        let out = check(&frames, serde_json::json!({"rated_power": 2500})).unwrap();
        assert_eq!(out.findings[0].evidence["rated_power"], 2500.0);
        // With a rated power of 60 MW the floor of a bin's deviation, 1 % of it, is wider than
        // the half of the curve that is missing.
        let out = check(&frames, serde_json::json!({"rated_power": 60000})).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        for (params, message) in [
            (serde_json::json!({"rated_power": 0}), "rated_power must be"),
            (serde_json::json!({"cut_in": 30}), "cut_out must be above cut_in"),
        ] {
            let err = check(&frames, params).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
    }

    #[test]
    fn members_without_usable_rows_or_power_give_no_output() {
        let frames = turbine();
        let empty =
            |f: &SeriesFrame| SeriesFrame::with_default_quality(f.meta.clone(), vec![], vec![]).unwrap();
        // Both members are required and taken as they are: one without rows, or with rows that
        // cannot count, has no bin with both values.
        let mut nan = frames.clone();
        nan[1].values.fill(f64::NAN);
        let mut bad = frames.clone();
        bad[0].quality.fill(Quality::Bad);
        for variant in
            [[frames[0].clone(), empty(&frames[1])], [empty(&frames[0]), frames[1].clone()], nan, bad]
        {
            assert_eq!(run(&variant), CheckOutput::default());
        }
        // A required member in the wrong unit is named also when it has no usable row.
        let mut other = frames.clone();
        other[1].meta.unit = Some("km/h".into());
        other[1].values.fill(f64::NAN);
        assert_eq!(run(&other).skipped.len(), 1);
        // A turbine that never gave power has no rated power and no curve.
        let mut still = frames.clone();
        still[0].values.fill(0.0);
        assert_eq!(run(&still), CheckOutput::default());
        // A sample repeated at one timestamp with another value counts once.
        let mut twice = frames.clone();
        for &t in &frames[0].ts[AT..AT + 12] {
            twice[0].ts.push(t);
            twice[0].values.push(0.0);
            twice[0].quality.push(Quality::Good);
        }
        assert!(run(&twice).findings.is_empty());
    }

    #[test]
    fn the_affected_fraction_is_the_part_of_the_episode_inside_the_window() {
        // Two hours below the curve; the run's window starts in their middle and is four hours long.
        let mut frames = turbine();
        set(&mut frames, AT, 12, 10.0, curve(10.0) / 2.0);
        let start = T0 + (AT as i64 + 6) * STEP;
        let window = crate::finding::Window::new(start, start + 24 * STEP);
        let ctx = CheckContext { now_ns: window.end, window, profile: None, shut_in: None };
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let out = PowerCurveOutlier::default().run(&refs, &group(serde_json::Value::Null), &ctx).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].window.duration(), 12 * STEP);
        // One hour of four, at the weight of a medium finding (0.3).
        assert!((out.findings[0].score_impact - 0.3 * 0.25).abs() < 1e-9, "{}", out.findings[0].score_impact);
    }

    #[test]
    fn bad_params_are_invalid() {
        let frames = turbine();
        for (params, message) in [
            (serde_json::json!({"k": 0}), "k must be"),
            (serde_json::json!({"k": -2}), "k must be"),
            (serde_json::json!({"bin_width": 0}), "bin_width must be"),
            (serde_json::json!({"min_bin": 0}), "min_bin must be"),
            (serde_json::json!({"min_bin": -3}), "invalid value"),
            (serde_json::json!({"zero_power": -0.1}), "zero_power must be"),
            (serde_json::json!({"zero_power": 1}), "zero_power must be"),
            (serde_json::json!({"k": "far"}), "invalid type"),
            (serde_json::json!({"min_duration": "soon"}), "cannot parse duration"),
            (serde_json::json!({"cut_in": -1}), "cut_in must be"),
        ] {
            let err = check(&frames, params).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
        // Huge values are parameters like any other: no bin has that many points, no point is
        // that far, no run that long; a bin a googol wide holds every point, and one a googol
        // narrow as well (the bin's number saturates).
        for (params, nothing) in [
            (serde_json::json!({"min_bin": usize::MAX}), true),
            (serde_json::json!({"k": 1e300}), true),
            (serde_json::json!({"min_duration": "100000d"}), true),
            (serde_json::json!({"rated_power": 1e300}), true),
            (serde_json::json!({"bin_width": 1e300}), false),
            (serde_json::json!({"bin_width": 1e-300}), false),
        ] {
            let mut frames = turbine();
            set(&mut frames, AT, 12, 10.0, curve(10.0) / 2.0);
            let out = check(&frames, params.clone()).unwrap();
            assert!(!nothing || out.findings.is_empty(), "{params}: {:?}", out.findings);
        }
    }

    // ---- spec 069: IEC 61400-12-1 filter presets ----

    fn extra_frame(id: &str, name: &str, unit: Option<&str>, ts: &[i64], values: Vec<f64>) -> SeriesFrame {
        let mut meta = SeriesMeta::new(id);
        meta.name = Some(name.into());
        meta.unit = unit.map(str::to_string);
        SeriesFrame::with_default_quality(meta, ts.to_vec(), values).unwrap()
    }

    /// The turbine's two members plus temperature 15 °C, air pressure 1013.25 hPa, wind
    /// direction 180° and status 0: air density 1.225 kg/m³, so the filter is the identity.
    fn iec_turbine() -> Vec<SeriesFrame> {
        let base = turbine();
        let mut frames: Vec<SeriesFrame> = base.into_iter().collect();
        let ts = frames[0].ts.clone();
        let n = ts.len();
        frames.push(extra_frame("t", "WT 1 temperature", Some("°C"), &ts, vec![15.0; n]));
        frames.push(extra_frame("ap", "WT 1 air pressure", Some("hPa"), &ts, vec![1013.25; n]));
        frames.push(extra_frame("wd", "WT 1 wind direction", Some("°"), &ts, vec![180.0; n]));
        frames.push(extra_frame("s", "WT 1 status", None, &ts, vec![0.0; n]));
        frames
    }

    fn group_of(params: serde_json::Value, members: &[(&str, &str)]) -> SeriesGroup {
        let members: Vec<serde_json::Value> =
            members.iter().map(|(id, role)| serde_json::json!({"series_id": id, "role": role})).collect();
        serde_json::from_value(serde_json::json!({
            "id": "g-wt1", "name": "WT 1", "kind": "turbine", "params": params, "members": members
        }))
        .unwrap()
    }

    fn iec_members() -> Vec<(&'static str, &'static str)> {
        vec![
            ("p", "power"),
            ("w", "wind_speed"),
            ("t", "temperature"),
            ("ap", "air_pressure"),
            ("wd", "wind_direction"),
            ("s", "status"),
        ]
    }

    fn iec_group(params: serde_json::Value) -> SeriesGroup {
        group_of(params, &iec_members())
    }

    fn iec_run(frames: &[SeriesFrame], params: serde_json::Value) -> Result<CheckOutput> {
        let refs: Vec<&SeriesFrame> = frames.iter().collect();
        let ctx = CheckContext::from_frame(&frames[0]);
        PowerCurveOutlier::default().run(&refs, &iec_group(params), &ctx)
    }

    #[test]
    fn iec_filter_on_a_clean_turbine_passes_with_no_filtered_points() {
        let frames = iec_turbine();
        let out = iec_run(&frames, serde_json::json!({"iec_filter": true})).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(out.skipped.is_empty(), "{:?}", out.skipped);
        assert_eq!(metric_values(&out, "filtered_share"), vec![0.0; 14]);
        assert_eq!(metric_values(&out, "stopped_minutes"), vec![0.0; 14]);
        assert_eq!(metric_values(&out, "off_curve_share").len(), 14);
        // With the filter off the members are ignored and no filtered_share is emitted.
        let out = iec_run(&frames, serde_json::Value::Null).unwrap();
        assert!(out.findings.is_empty());
        assert!(metric_values(&out, "filtered_share").is_empty());
        assert_eq!(metric_values(&out, "off_curve_share").len(), 14);
    }

    #[test]
    fn iec_filter_keeps_the_finding_and_names_the_filter() {
        let mut frames = iec_turbine();
        frames[0].values[AT..AT + 12].fill(curve(10.0) / 2.0);
        frames[1].values[AT..AT + 12].fill(10.0);
        let out = iec_run(&frames, serde_json::json!({"iec_filter": true})).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let f = &out.findings[0];
        assert_eq!(
            f.evidence["iec_filter"],
            serde_json::json!({
                "ref_air_density": 1.225, "sector_centre": 0.0, "sector_width": 0.0, "status_ok": [0]
            })
        );
        let wind = f.evidence["worst_wind_speed"].as_f64().unwrap();
        assert!((wind - 10.0).abs() < 1e-3, "{wind}");
        assert!(f.summary.contains("normalised to 1.23 kg/m³"), "{}", f.summary);
        // Without the filter the evidence has no iec_filter key and the summary no basis.
        let out = iec_run(&frames, serde_json::Value::Null).unwrap();
        assert_eq!(out.findings.len(), 1);
        assert!(out.findings[0].evidence.get("iec_filter").is_none());
        assert!(!out.findings[0].summary.contains("normalised"));
    }

    #[test]
    fn a_wake_sector_excludes_off_curve_points_and_wraps_around_north() {
        let mut frames = iec_turbine();
        frames[0].values[AT..AT + 12].fill(curve(10.0) / 2.0);
        frames[1].values[AT..AT + 12].fill(10.0);
        frames[4].values[AT..AT + 12].fill(90.0);
        assert_eq!(iec_run(&frames, serde_json::json!({"iec_filter": true})).unwrap().findings.len(), 1);
        // A sector of ±20° around 90° leaves them out: no finding, and they are counted.
        let params = serde_json::json!({"iec_filter": true, "sector_centre": 90, "sector_width": 20});
        let out = iec_run(&frames, params).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        let shares = metric_values(&out, "filtered_share");
        assert_eq!(shares.len(), 14);
        assert!((shares[5] - 12.0 / 144.0).abs() < 1e-9, "{shares:?}");
        assert!(shares.iter().enumerate().all(|(i, s)| i == 5 || *s == 0.0));
        // A sector wraps around north: 350 ± 20 excludes 330 to 10, not 30 or 329.
        for (direction, excluded) in
            [(355.0, true), (5.0, true), (330.0, true), (10.0, true), (30.0, false), (329.0, false)]
        {
            let mut d = frames.clone();
            d[4].values[AT..AT + 12].fill(direction);
            let out = iec_run(
                &d,
                serde_json::json!({"iec_filter": true, "sector_centre": 350, "sector_width": 20}),
            )
            .unwrap();
            assert_eq!(out.findings.is_empty(), excluded, "{direction}");
        }
    }

    #[test]
    fn a_status_code_outside_status_ok_excludes_the_point() {
        let mut frames = iec_turbine();
        frames[0].values[AT..AT + 12].fill(curve(10.0) / 2.0);
        frames[1].values[AT..AT + 12].fill(10.0);
        frames[5].values[AT..AT + 12].fill(2.0);
        let out = iec_run(&frames, serde_json::json!({"iec_filter": true})).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!((metric_values(&out, "filtered_share")[5] - 12.0 / 144.0).abs() < 1e-9);
        // Status 2 is normal when the filter says so beside status 0.
        let out = iec_run(&frames, serde_json::json!({"iec_filter": true, "status_ok": [0, 2]})).unwrap();
        assert_eq!(out.findings.len(), 1);
        assert_eq!(metric_values(&out, "filtered_share"), vec![0.0; 14]);
        // The comparison is exact: 0.4 is not status 0, and such points are excluded.
        let mut frac = iec_turbine();
        frac[0].values[AT..AT + 12].fill(curve(10.0) / 2.0);
        frac[1].values[AT..AT + 12].fill(10.0);
        frac[5].values[AT..AT + 12].fill(0.4);
        let out = iec_run(&frac, serde_json::json!({"iec_filter": true})).unwrap();
        assert!(out.findings.is_empty());
        assert!(metric_values(&out, "filtered_share")[5] > 0.0);
    }

    #[test]
    fn a_large_status_code_is_compared_in_the_integer_domain() {
        // 2^53 + 1 is not representable as f64: casting the configured code rounds it to
        // 2^53, the sample's value. The filter compares integer codes, so the sample is
        // excluded when its configured neighbours differ by one.
        let mut frames = iec_turbine();
        frames[0].values[AT..AT + 12].fill(curve(10.0) / 2.0);
        frames[1].values[AT..AT + 12].fill(10.0);
        frames[5].values[AT..AT + 12].fill(9_007_199_254_740_992.0);
        // The other days' status 0 stays accepted; day 5's code is 2^53, not 2^53 + 1.
        let out = iec_run(
            &frames,
            serde_json::json!({"iec_filter": true, "status_ok": [0, 9_007_199_254_740_993i64]}),
        )
        .unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!((metric_values(&out, "filtered_share")[5] - 12.0 / 144.0).abs() < 1e-9);
        // With the sample's own code beside 0 the points are kept and the finding is back.
        let out = iec_run(
            &frames,
            serde_json::json!({"iec_filter": true, "status_ok": [0, 9_007_199_254_740_992i64]}),
        )
        .unwrap();
        assert_eq!(out.findings.len(), 1);
        assert_eq!(metric_values(&out, "filtered_share"), vec![0.0; 14]);
    }

    #[test]
    fn air_density_normalises_the_wind_speed() {
        // At 900 hPa and 30 °C air density is 1.034 kg/m³ and 10 m/s is 9.45 m/s at 1.225.
        let mut frames = iec_turbine();
        frames[2].values.fill(30.0);
        frames[3].values.fill(900.0);
        frames[0].values[AT..AT + 12].fill(curve(10.0) / 2.0);
        frames[1].values[AT..AT + 12].fill(10.0);
        let out = iec_run(&frames, serde_json::json!({"iec_filter": true})).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let wind = out.findings[0].evidence["worst_wind_speed"].as_f64().unwrap();
        assert!((wind - 9.45).abs() < 0.01, "{wind}");
        // kPa, mbar and Pa are the same pressure as hPa.
        for (unit, value) in [("kPa", 90.0), ("mbar", 900.0), ("Pa", 90000.0)] {
            let mut other = frames.clone();
            other[3].meta.unit = Some(unit.into());
            other[3].values.fill(value);
            let got = iec_run(&other, serde_json::json!({"iec_filter": true})).unwrap();
            assert_eq!(
                got.findings[0].evidence["worst_wind_speed"], out.findings[0].evidence["worst_wind_speed"],
                "{unit}"
            );
        }
        // At 1013.25 hPa and 20 °C (1.204 kg/m³) 10 m/s is 9.94 m/s.
        let mut mild = iec_turbine();
        mild[2].values.fill(20.0);
        mild[0].values[AT..AT + 12].fill(curve(10.0) / 2.0);
        mild[1].values[AT..AT + 12].fill(10.0);
        let out = iec_run(&mild, serde_json::json!({"iec_filter": true})).unwrap();
        let wind = out.findings[0].evidence["worst_wind_speed"].as_f64().unwrap();
        assert!((wind - 9.94).abs() < 0.01, "{wind}");
    }

    #[test]
    fn iec_filter_skips_a_group_without_the_members_or_with_wrong_units() {
        let mut frames = iec_turbine();
        frames[0].values[AT..AT + 12].fill(curve(10.0) / 2.0);
        frames[1].values[AT..AT + 12].fill(10.0);
        let full = iec_members();
        let run_with = |members: &[(&str, &str)], frames: &[SeriesFrame]| -> CheckOutput {
            let refs: Vec<&SeriesFrame> = frames.iter().collect();
            let ctx = CheckContext::from_frame(&frames[0]);
            let params = serde_json::json!({"iec_filter": true});
            PowerCurveOutlier::default().run(&refs, &group_of(params, members), &ctx).unwrap()
        };
        assert_eq!(run_with(&full, &frames).findings.len(), 1);
        // Without the air pressure member the group is skipped, naming what is missing.
        let without: Vec<(&str, &str)> = full.iter().copied().filter(|(_, r)| *r != "air_pressure").collect();
        let out = run_with(&without, &frames);
        assert!(out.findings.is_empty());
        assert_eq!(
            out.skipped,
            vec![(
                ID.to_string(),
                "iec_filter needs temperature, air_pressure, wind_direction and status in the group \
                 (missing: air_pressure)"
                    .to_string()
            )]
        );
        // An optional member without data counts as missing.
        let mut nan = frames.clone();
        nan[3].values.fill(f64::NAN);
        assert_eq!(run_with(&full, &nan).skipped, out.skipped);
        // The units name the member and what the filter wants.
        let mut k = frames.clone();
        k[2].meta.unit = Some("K".into());
        assert_eq!(run_with(&full, &k).skipped[0].1, "WT 1 temperature is in K, not °C");
        let mut c = frames.clone();
        c[3].meta.unit = Some("°C".into());
        assert_eq!(run_with(&full, &c).skipped[0].1, "WT 1 air pressure is in °C, not Pa, hPa, mbar or kPa");
        let mut c2 = frames.clone();
        c2[3].meta.unit = None;
        assert_eq!(
            run_with(&full, &c2).skipped[0].1,
            "WT 1 air pressure has no unit, not Pa, hPa, mbar or kPa"
        );
        let mut m = frames.clone();
        m[4].meta.unit = Some("m/s".into());
        assert_eq!(run_with(&full, &m).skipped[0].1, "WT 1 wind direction is in m/s, not °");
        let mut u = frames.clone();
        u[5].meta.unit = Some("kW".into());
        assert_eq!(run_with(&full, &u).skipped[0].1, "WT 1 status is in kW, not a status code (no unit)");
        // With the filter off the members are not looked at, whatever their units.
        let refs: Vec<&SeriesFrame> = k.iter().collect();
        let ctx = CheckContext::from_frame(&k[0]);
        let off = PowerCurveOutlier::default().run(&refs, &iec_group(serde_json::Value::Null), &ctx).unwrap();
        assert!(off.skipped.is_empty());
    }

    #[test]
    fn wind_direction_is_aligned_circularly_across_a_bin() {
        // Every 10-minute bin holds two direction samples, 350° and 10°: circularly their
        // direction is 0°, their arithmetic mean would be 180°.
        let mut frames = iec_turbine();
        frames[0].values[AT..AT + 12].fill(curve(10.0) / 2.0);
        frames[1].values[AT..AT + 12].fill(10.0);
        let ts: Vec<i64> = frames[0].ts.iter().flat_map(|&t| [t, t + STEP / 2]).collect();
        let values: Vec<f64> = (0..ts.len()).map(|i| if i % 2 == 0 { 350.0 } else { 10.0 }).collect();
        frames[4] = extra_frame("wd", "WT 1 wind direction", Some("°"), &ts, values);
        // A sector of ±20° around 0° excludes every bin: no finding.
        let wake = serde_json::json!({"iec_filter": true, "sector_centre": 0, "sector_width": 20});
        let out = iec_run(&frames, wake).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(metric_values(&out, "filtered_share").iter().all(|s| *s == 1.0));
        // Around 180°, where the arithmetic mean would have put them, the bins are judged.
        let other = serde_json::json!({"iec_filter": true, "sector_centre": 180, "sector_width": 20});
        assert_eq!(iec_run(&frames, other).unwrap().findings.len(), 1);
    }

    #[test]
    fn status_codes_in_a_bin_are_not_averaged() {
        // Every 10-minute bin holds status 1 and -1: mixed, so excluded, although their
        // arithmetic mean would be 0 — the default approved code.
        let mut frames = iec_turbine();
        frames[0].values[AT..AT + 12].fill(curve(10.0) / 2.0);
        frames[1].values[AT..AT + 12].fill(10.0);
        let ts: Vec<i64> = frames[0].ts.iter().flat_map(|&t| [t, t + STEP / 2]).collect();
        let values: Vec<f64> = (0..ts.len()).map(|i| if i % 2 == 0 { 1.0 } else { -1.0 }).collect();
        frames[5] = extra_frame("s", "WT 1 status", None, &ts, values);
        let out = iec_run(&frames, serde_json::json!({"iec_filter": true})).unwrap();
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(metric_values(&out, "filtered_share").iter().all(|s| *s == 1.0));
    }

    #[test]
    fn iec_filter_params_are_validated() {
        let frames = iec_turbine();
        for (params, message) in [
            (serde_json::json!({"iec_filter": true, "ref_air_density": 0}), "ref_air_density must be"),
            (serde_json::json!({"iec_filter": true, "ref_air_density": -1.2}), "ref_air_density must be"),
            (serde_json::json!({"iec_filter": true, "sector_width": -1}), "sector_width must be"),
            (serde_json::json!({"iec_filter": true, "sector_width": 181}), "sector_width must be"),
            (serde_json::json!({"iec_filter": true, "status_ok": []}), "status_ok must name at least one"),
        ] {
            let err = iec_run(&frames, params).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
        // A non-finite sector centre is refused by validate itself.
        let bad = PowerCurveOutlier { sector_centre: f64::INFINITY, ..Default::default() };
        assert!(bad.validate().unwrap_err().to_string().contains("sector_centre must be"));
        // Accepted: a list of status codes, a zero-width sector, a centre outside 0..360.
        let out = iec_run(
            &frames,
            serde_json::json!({
                "iec_filter": true, "status_ok": [1, 2], "sector_width": 0, "sector_centre": 370
            }),
        )
        .unwrap();
        assert!(out.skipped.is_empty() && out.findings.is_empty());
    }
}

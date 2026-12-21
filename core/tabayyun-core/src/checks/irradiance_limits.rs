//! `energy.pv.irradiance_limits` — irradiance that the sun cannot have produced (catalogue
//! #27, spec 043, ADR-0022).
//!
//! The single-series part of check 27, for a series in W/m² at a site with latitude and
//! longitude. For every usable sample the solar position gives Sa (the solar constant at the
//! day's earth–sun distance) and μ0 = max(cos Z, 0); the value is compared with the limits of
//! the BSRN quality control (Long & Dutton, BSRN Global Network recommended QC tests V2):
//!
//! | Component | Physically possible | Extremely rare | Minimum (possible / rare) |
//! |---|---|---|---|
//! | GHI | Sa·1.5·μ0^1.2 + 100 | Sa·1.2·μ0^1.2 + 50 | −4 / −2 |
//! | DHI | Sa·0.95·μ0^1.2 + 50 | Sa·0.75·μ0^1.2 + 30 | −4 / −2 |
//! | DNI | Sa | Sa·0.95·μ0^0.2 + 10 | −4 / −2 |
//!
//! Which row applies is the `component` parameter, else the series' `irradiance_component`
//! metadata, else GHI; a series whose metadata says `poa` (plane of the array) is skipped: the
//! limits are those of a horizontal surface. The extremely-rare tier is reported with `rare`.
//!
//! At a zenith above `night_zenith` a value whose absolute value exceeds `night_max` is
//! flagged as `night` instead. Flagged samples of one rule that follow each other at the
//! expected interval form an episode; a sample that passes, or is flagged by another rule,
//! ends it. The comparison of several components is the cross check
//! `energy.pv.irradiance_consistency`.

use super::{duration_param, expected_interval, metric, Check, CheckContext, CheckOutput};
use crate::cross::num;
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::{IrradianceComponent, SeriesFrame};
use crate::solar::{self, SolarPosition};
use crate::time::{format_duration, format_utc, NS_PER_DAY};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const ID: &str = "energy.pv.irradiance_limits";
/// Why the check did not run on a series whose unit is not W/m².
pub const NOT_IRRADIANCE: &str = "not an irradiance series";
/// Why the check did not run on a series whose metadata says it is in the plane of the array.
pub const PLANE_OF_ARRAY: &str = "plane-of-array irradiance is not judged";
/// Lowest values of the two tiers, W/m² (thermal offset of a pyranometer at night).
const POSSIBLE_MIN: f64 = -4.0;
const RARE_MIN: f64 = -2.0;
/// The clear-sky index is computed below this zenith only: near the horizon the model's
/// GHI is small and the ratio means little.
const CLEARSKY_ZENITH_MAX: f64 = 80.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum Component {
    #[default]
    Ghi,
    Dni,
    Dhi,
}

impl Component {
    pub fn as_str(self) -> &'static str {
        match self {
            Component::Ghi => "ghi",
            Component::Dni => "dni",
            Component::Dhi => "dhi",
        }
    }

    /// `(physically possible, extremely rare)` maxima in W/m² for a solar position.
    pub fn maxima(self, pos: &SolarPosition) -> (f64, f64) {
        let (sa, mu0) = (pos.extraterrestrial, pos.cos_zenith.max(0.0));
        match self {
            Component::Ghi => (sa * 1.5 * mu0.powf(1.2) + 100.0, sa * 1.2 * mu0.powf(1.2) + 50.0),
            Component::Dhi => (sa * 0.95 * mu0.powf(1.2) + 50.0, sa * 0.75 * mu0.powf(1.2) + 30.0),
            Component::Dni => (sa, sa * 0.95 * mu0.powf(0.2) + 10.0),
        }
    }
}

/// Whether a unit text means W/m²: `W/m2`, `W/m²`, `W/m^2`, `W m-2`, `W·m-2`, in any case.
pub(crate) fn is_irradiance_unit(unit: Option<&str>) -> bool {
    let Some(unit) = unit else { return false };
    let u: String = unit
        .trim()
        .to_lowercase()
        .chars()
        .filter(|c| !(c.is_whitespace() || matches!(c, '·' | '*' | '.' | '^')))
        .map(|c| if c == '²' { '2' } else { c })
        .collect();
    matches!(u.as_str(), "w/m2" | "wm-2")
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct IrradianceLimits {
    /// Which component the series is; `None`: the series' `irradiance_component` metadata,
    /// else GHI.
    pub component: Option<Component>,
    /// Zenith (degrees) above which it is night.
    pub night_zenith: f64,
    /// Largest absolute value at night, W/m².
    pub night_max: f64,
    /// Also report the extremely-rare tier (severity low).
    pub rare: bool,
    /// Shortest episode; empty: one sample.
    pub min_duration: String,
    /// Severity of the physically-possible tier and of night values.
    pub severity: Severity,
}

impl Default for IrradianceLimits {
    fn default() -> Self {
        Self {
            component: None,
            night_zenith: 95.0,
            night_max: 6.0,
            rare: false,
            min_duration: "30m".into(),
            severity: Severity::High,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Rule {
    PossibleMax,
    PossibleMin,
    RareMax,
    RareMin,
    Night,
}

impl Rule {
    fn as_str(self) -> &'static str {
        match self {
            Rule::PossibleMax => "possible_max",
            Rule::PossibleMin => "possible_min",
            Rule::RareMax => "rare_max",
            Rule::RareMin => "rare_min",
            Rule::Night => "night",
        }
    }
}

/// One flagged sample: its rule, the limit it broke and by how much.
#[derive(Debug, Clone, Copy)]
struct Flag {
    rule: Rule,
    limit: f64,
    excess: f64,
    zenith: f64,
}

impl IrradianceLimits {
    /// Needs no series: the registry calls it when the check is built, so that a
    /// configuration the check would refuse is not saved.
    pub(crate) fn validate(&self) -> Result<i64> {
        let invalid = |reason: &str| Error::InvalidParams { check: ID.into(), reason: reason.into() };
        if !(0.0..=180.0).contains(&self.night_zenith) {
            return Err(invalid("night_zenith must be within 0..180 degrees"));
        }
        if !(self.night_max.is_finite() && self.night_max >= 0.0) {
            return Err(invalid("night_max must be a number of 0 or more"));
        }
        if self.min_duration.trim().is_empty() {
            return Ok(0);
        }
        Ok(duration_param(ID, "min_duration", &self.min_duration)?.max(0))
    }

    /// The component to judge the series as: the parameter, else the series' metadata, else
    /// GHI. `None` for a plane-of-array series without a parameter that says otherwise.
    fn component_of(&self, frame: &SeriesFrame) -> Option<Component> {
        self.component.or(match frame.meta.irradiance_component {
            None | Some(IrradianceComponent::Ghi) => Some(Component::Ghi),
            Some(IrradianceComponent::Dni) => Some(Component::Dni),
            Some(IrradianceComponent::Dhi) => Some(Component::Dhi),
            Some(IrradianceComponent::Poa) => None,
        })
    }

    fn judge(&self, component: Component, v: f64, pos: &SolarPosition) -> Option<Flag> {
        let flag = |rule, limit: f64, excess: f64| Some(Flag { rule, limit, excess, zenith: pos.zenith_deg });
        if pos.zenith_deg > self.night_zenith && v.abs() > self.night_max {
            return flag(Rule::Night, self.night_max, v.abs() - self.night_max);
        }
        let (possible, rare) = component.maxima(pos);
        if v > possible {
            flag(Rule::PossibleMax, possible, v - possible)
        } else if v < POSSIBLE_MIN {
            flag(Rule::PossibleMin, POSSIBLE_MIN, POSSIBLE_MIN - v)
        } else if self.rare && v > rare {
            flag(Rule::RareMax, rare, v - rare)
        } else if self.rare && v < RARE_MIN {
            flag(Rule::RareMin, RARE_MIN, RARE_MIN - v)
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
        let (v, limit, zenith) = (num(value), num(flag.limit), num(flag.zenith));
        match flag.rule {
            Rule::PossibleMax => format!(
                "{name} of {v} W/m² at {at} is above the {limit} W/m² that are physically possible with \
                 the sun at {zenith}° from the zenith ({span})"
            ),
            Rule::RareMax => format!(
                "{name} of {v} W/m² at {at} is above the {limit} W/m² that are extremely rare with the \
                 sun at {zenith}° from the zenith ({span})"
            ),
            Rule::PossibleMin => format!(
                "{name} of {v} W/m² at {at} is below the physically possible minimum of {limit} W/m² \
                 ({span})"
            ),
            Rule::RareMin => {
                format!(
                    "{name} of {v} W/m² at {at} is below the extremely rare minimum of {limit} W/m² ({span})"
                )
            }
            Rule::Night => format!(
                "{name} of {v} W/m² at {at} is not zero at night: the sun is {zenith}° from the zenith and \
                 at most {limit} W/m² are expected ({span})"
            ),
        }
    }
}

impl Check for IrradianceLimits {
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
        if !is_irradiance_unit(frame.meta.unit.as_deref()) {
            out.skipped.push((ID.into(), NOT_IRRADIANCE.into()));
            return Ok(out);
        }
        let Some(component) = self.component_of(frame) else {
            out.skipped.push((ID.into(), PLANE_OF_ARRAY.into()));
            return Ok(out);
        };
        let Some((lat, lon)) = frame.meta.location() else {
            return Err(Error::MissingMetadata { check: ID.into(), field: "latitude" });
        };
        let name = component.as_str().to_uppercase();
        let (f, _) = frame.normalized();
        let interval = expected_interval(&f, ctx).unwrap_or(1).max(1);
        // Two samples follow each other when no more than one and a half intervals apart.
        let follows = |a: i64, b: i64| b.abs_diff(a) <= (interval as u64).saturating_add(interval as u64 / 2);

        // Per UTC day: violations of the possible tier, and the largest clear-sky index.
        let mut days: BTreeMap<i64, (usize, Option<f64>)> = BTreeMap::new();
        let mut flags: Vec<Option<Flag>> = Vec::with_capacity(f.len());
        for i in 0..f.len() {
            let v = f.values[i];
            if !(v.is_finite() && f.quality[i].is_usable()) {
                flags.push(None);
                continue;
            }
            let pos = solar::position(f.ts[i], lat, lon);
            let flag = self.judge(component, v, &pos);
            let day = days.entry(f.ts[i].div_euclid(NS_PER_DAY)).or_default();
            day.0 += usize::from(matches!(flag.map(|x| x.rule), Some(Rule::PossibleMax | Rule::PossibleMin)));
            if component == Component::Ghi && pos.zenith_deg < CLEARSKY_ZENITH_MAX {
                let index = v / solar::haurwitz_ghi(pos.cos_zenith);
                day.1 = Some(day.1.map_or(index, |m: f64| m.max(index)));
            }
            flags.push(flag);
        }
        for (day, (violations, index)) in &days {
            let ts = day.saturating_mul(NS_PER_DAY);
            out.metrics.push(metric(ID, &f, "limit_violations", ts, *violations as f64));
            if let Some(index) = index {
                out.metrics.push(metric(ID, &f, "clearsky_index_max", ts, *index));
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
            let severity = match first.rule {
                Rule::RareMax | Rule::RareMin => Severity::Low,
                _ => self.severity,
            };
            out.findings.push(Finding::new(
                ID,
                &f.meta.id,
                Dimension::Validity,
                severity,
                window,
                ctx.window.overlap_fraction(&window),
                Self::summary(&flag, &name, f.values[worst], f.ts[worst], e - s, window),
                serde_json::json!({
                    "rule": first.rule.as_str(), "component": component.as_str(),
                    "samples": e - s, "worst_value": f.values[worst], "worst_limit": flag.limit,
                    "worst_ts": f.ts[worst], "zenith_at_worst": flag.zenith,
                    "latitude": lat, "longitude": lon,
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
    use crate::solar::testutil::sky;
    use crate::time::{NS_PER_HOUR, NS_PER_MIN, NS_PER_SEC};

    const T0: i64 = 1_718_841_600 * NS_PER_SEC; // 2024-06-20T00:00Z
    const STEP: i64 = 10 * NS_PER_MIN;
    const N: usize = 3 * 144;
    const LAT: f64 = 48.137;
    const LON: f64 = 11.575;
    /// 2024-06-21 11:10Z, near solar noon of the site (zenith about 25°).
    const NOON: usize = 144 + 67;
    /// 2024-06-21 00:00Z: night (zenith about 108°).
    const MIDNIGHT: usize = 144;

    /// Three days of ten-minute clear-sky irradiance of one component at the site.
    fn site(component: Component) -> SeriesFrame {
        let ts: Vec<i64> = (0..N as i64).map(|i| T0 + i * STEP).collect();
        let values = ts
            .iter()
            .map(|&t| {
                let (ghi, dni, dhi) = sky(t, LAT, LON, 0.15);
                match component {
                    Component::Ghi => ghi,
                    Component::Dni => dni,
                    Component::Dhi => dhi,
                }
            })
            .collect();
        let mut meta = SeriesMeta::new(component.as_str());
        meta.unit = Some("W/m2".into());
        (meta.latitude, meta.longitude) = (Some(LAT), Some(LON));
        SeriesFrame::with_default_quality(meta, ts, values).unwrap()
    }

    /// Run with single samples and the rare tier reported (the defaults ask for half an hour
    /// and the possible tier only), and `params` on top.
    fn run_with(params: serde_json::Value, f: &SeriesFrame) -> CheckOutput {
        let mut all = serde_json::json!({"min_duration": "", "rare": true});
        all.as_object_mut().unwrap().extend(params.as_object().cloned().unwrap());
        let check: IrradianceLimits = serde_json::from_value(all).unwrap();
        check.run(f, &CheckContext::from_frame(f)).unwrap()
    }

    fn run(f: &SeriesFrame) -> CheckOutput {
        run_with(serde_json::json!({}), f)
    }

    fn pos(i: usize) -> SolarPosition {
        solar::position(T0 + i as i64 * STEP, LAT, LON)
    }

    #[test]
    fn clear_sky_ghi_dni_and_dhi_of_a_synthetic_site_pass() {
        for component in [Component::Ghi, Component::Dni, Component::Dhi] {
            let f = site(component);
            let out = run_with(serde_json::json!({"component": component.as_str()}), &f);
            assert!(out.findings.is_empty(), "{component:?}: {:?}", out.findings);
            assert!(out.skipped.is_empty());
            let named = |name: &str| -> Vec<f64> {
                out.metrics.iter().filter(|m| m.name == name).map(|m| m.value).collect()
            };
            assert_eq!(named("limit_violations"), vec![0.0; 3]);
            // The clear-sky index is a metric of GHI only; a clear sky has an index of 1.
            let index = named("clearsky_index_max");
            if component == Component::Ghi {
                assert_eq!(index.len(), 3);
                assert!(index.iter().all(|x| (x - 1.0).abs() < 1e-9), "{index:?}");
            } else {
                assert!(index.is_empty());
            }
            assert_eq!(out.metrics[0].ts, T0);
        }
    }

    #[test]
    fn ghi_above_the_possible_limit_for_an_hour_gives_one_high_finding_with_the_worst_sample() {
        let mut f = site(Component::Ghi);
        for (k, v) in f.values.iter_mut().enumerate().skip(NOON).take(6) {
            *v = Component::Ghi.maxima(&pos(k)).0 + 20.0;
        }
        let limit = Component::Ghi.maxima(&pos(NOON + 2)).0;
        f.values[NOON + 2] = limit + 150.0;
        let out = run(&f);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let x = &out.findings[0];
        assert_eq!((x.check_id.as_str(), x.series_id.as_str()), (ID, "ghi"));
        assert_eq!((x.dimension, x.severity), (Dimension::Validity, Severity::High));
        assert_eq!((x.window.start, x.window.end), (T0 + NOON as i64 * STEP, T0 + (NOON as i64 + 6) * STEP));
        assert_eq!(
            x.evidence,
            serde_json::json!({
                "rule": "possible_max", "component": "ghi", "samples": 6,
                "worst_value": limit + 150.0, "worst_limit": limit,
                "worst_ts": T0 + (NOON as i64 + 2) * STEP, "zenith_at_worst": pos(NOON + 2).zenith_deg,
                "latitude": LAT, "longitude": LON,
            })
        );
        assert!((x.score_impact - 0.6 * NS_PER_HOUR as f64 / (N as i64 * STEP) as f64).abs() < 1e-4);
        assert_eq!(
            x.summary,
            format!(
                "GHI of {} W/m² at 2024-06-21 11:30Z is above the {} W/m² that are physically possible \
                 with the sun at {}° from the zenith (6 samples over 1h)",
                num(limit + 150.0),
                num(limit),
                num(pos(NOON + 2).zenith_deg)
            )
        );
        let violations: Vec<f64> =
            out.metrics.iter().filter(|m| m.name == "limit_violations").map(|m| m.value).collect();
        assert_eq!(violations, vec![0.0, 6.0, 0.0]);
        let index = out.metrics.iter().filter(|m| m.name == "clearsky_index_max").nth(1).unwrap();
        assert!(index.value > 1.9, "{}", index.value);
    }

    #[test]
    fn a_value_between_the_tiers_gives_a_low_finding_and_none_with_rare_false() {
        let mut f = site(Component::Ghi);
        let (possible, rare) = Component::Ghi.maxima(&pos(NOON));
        f.values[NOON] = (possible + rare) / 2.0;
        let out = run(&f);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let x = &out.findings[0];
        assert_eq!(x.severity, Severity::Low);
        assert_eq!((&x.evidence["rule"], &x.evidence["samples"]), (&"rare_max".into(), &1.into()));
        assert_eq!(x.evidence["worst_limit"], rare);
        assert!(x.summary.contains("extremely rare") && x.summary.ends_with("(1 sample)"), "{}", x.summary);
        // The rare tier is not a violation of the possible limits.
        assert!(out.metrics.iter().filter(|m| m.name == "limit_violations").all(|m| m.value == 0.0));
        assert!(run_with(serde_json::json!({"rare": false}), &f).findings.is_empty());
        // The severity parameter is the possible tier's: the rare tier stays low.
        let out = run_with(serde_json::json!({"severity": "critical"}), &f);
        assert_eq!(out.findings[0].severity, Severity::Low);
    }

    #[test]
    fn minus_5_gives_possible_min() {
        let mut f = site(Component::Ghi);
        f.values[NOON] = -5.0;
        f.values[NOON + 10] = -3.0;
        let out = run(&f);
        let rules: Vec<(&str, Severity)> =
            out.findings.iter().map(|x| (x.evidence["rule"].as_str().unwrap(), x.severity)).collect();
        assert_eq!(rules, vec![("possible_min", Severity::High), ("rare_min", Severity::Low)]);
        assert_eq!(out.findings[0].evidence["worst_value"], -5.0);
        assert_eq!(out.findings[0].evidence["worst_limit"], -4.0);
        assert_eq!(
            out.findings[0].summary,
            "GHI of -5 W/m² at 2024-06-21 11:10Z is below the physically possible minimum of -4 W/m² \
             (1 sample)"
        );
        // The same at night, where −5 is inside the night band of ±6: the limits still hold.
        let mut f = site(Component::Ghi);
        f.values[MIDNIGHT] = -5.0;
        assert_eq!(run(&f).findings[0].evidence["rule"], "possible_min");
        // −2 and −4 are at their limits, not below them.
        let mut f = site(Component::Ghi);
        (f.values[NOON], f.values[NOON + 10]) = (-2.0, -4.0);
        let out = run(&f);
        assert_eq!(out.findings.len(), 1);
        assert_eq!(out.findings[0].evidence["rule"], "rare_min");
    }

    #[test]
    fn forty_at_night_gives_night_and_five_does_not() {
        let mut f = site(Component::Ghi);
        assert!(pos(MIDNIGHT).zenith_deg > 100.0);
        f.values[MIDNIGHT..MIDNIGHT + 3].fill(5.0);
        assert!(run(&f).findings.is_empty());
        f.values[MIDNIGHT..MIDNIGHT + 3].fill(40.0);
        f.values[MIDNIGHT + 1] = -45.0;
        let out = run(&f);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        let x = &out.findings[0];
        assert_eq!(x.severity, Severity::High);
        assert_eq!(
            x.evidence,
            serde_json::json!({
                "rule": "night", "component": "ghi", "samples": 3, "worst_value": -45.0,
                "worst_limit": 6.0, "worst_ts": T0 + (MIDNIGHT as i64 + 1) * STEP,
                "zenith_at_worst": pos(MIDNIGHT + 1).zenith_deg, "latitude": LAT, "longitude": LON,
            })
        );
        assert!(x.summary.contains("is not zero at night"), "{}", x.summary);
        // Night values are no violation of the possible limits.
        assert!(out.metrics.iter().filter(|m| m.name == "limit_violations").all(|m| m.value == 0.0));
        // With the night starting later, 40 W/m² in twilight (zenith 96°) is inside the limits.
        let twilight = (MIDNIGHT..N).find(|&k| pos(k).zenith_deg < 97.0).unwrap();
        assert!(pos(twilight).zenith_deg > 95.0);
        let mut f = site(Component::Ghi);
        f.values[twilight] = 40.0;
        assert_eq!(run(&f).findings.len(), 1);
        assert!(run_with(serde_json::json!({"night_zenith": 100}), &f).findings.is_empty());
        assert!(run_with(serde_json::json!({"night_max": 40}), &f).findings.is_empty());
    }

    #[test]
    fn dhi_and_dni_have_their_own_limits() {
        // 700 W/m² at noon is fine for GHI and impossible for diffuse irradiance alone.
        let mut f = site(Component::Dhi);
        let (possible, rare) = Component::Dhi.maxima(&pos(NOON));
        assert!(rare < 1150.0 && possible > 1150.0, "{rare} {possible}");
        f.values[NOON] = possible + 1.0;
        f.values[NOON + 10] = (rare + Component::Dhi.maxima(&pos(NOON + 10)).0) / 2.0;
        let out = run_with(serde_json::json!({"component": "dhi"}), &f);
        let rules: Vec<&str> = out.findings.iter().map(|x| x.evidence["rule"].as_str().unwrap()).collect();
        assert_eq!(rules, vec!["possible_max", "rare_max"]);
        assert_eq!(out.findings[0].evidence["component"], "dhi");
        assert!(run(&f).findings.is_empty(), "as GHI the same values pass");
        // Direct irradiance cannot exceed the extraterrestrial irradiance, whatever the zenith.
        let mut f = site(Component::Dni);
        let sa = pos(NOON).extraterrestrial;
        (f.values[NOON], f.values[NOON + 10]) = (sa + 1.0, sa - 1.0);
        let out = run_with(serde_json::json!({"component": "dni"}), &f);
        assert_eq!(out.findings.len(), 2, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["rule"], "possible_max");
        assert_eq!(out.findings[0].evidence["worst_limit"], sa);
        assert_eq!(out.findings[1].evidence["rule"], "rare_max");
        assert!(out.findings[0].summary.starts_with("DNI of "));
    }

    #[test]
    fn a_series_in_kw_or_without_location_is_skipped_with_its_reason() {
        let mut f = site(Component::Ghi);
        f.values[NOON..NOON + 3].fill(5000.0);
        let ctx = CheckContext::from_frame(&f);
        let mut kw = f.clone();
        kw.meta.unit = Some("kW".into());
        let out = IrradianceLimits::default().run(&kw, &ctx).unwrap();
        assert_eq!(out.skipped, vec![(ID.to_string(), NOT_IRRADIANCE.to_string())]);
        assert!(out.findings.is_empty() && out.metrics.is_empty());
        kw.meta.unit = None;
        assert_eq!(IrradianceLimits::default().run(&kw, &ctx).unwrap().skipped.len(), 1);
        let mut nowhere = f.clone();
        (nowhere.meta.latitude, nowhere.meta.longitude) = (None, None);
        let err = IrradianceLimits::default().run(&nowhere, &ctx).unwrap_err();
        assert!(matches!(err, Error::MissingMetadata { ref check, field: "latitude" } if check == ID));
        // Half a location is none.
        nowhere.meta.latitude = Some(LAT);
        assert!(matches!(
            IrradianceLimits::default().run(&nowhere, &ctx),
            Err(Error::MissingMetadata { .. })
        ));
        // The registry reports both as skipped.
        let configs =
            vec![crate::CheckConfig { id: ID.into(), params: serde_json::Value::Null, enabled: true }];
        let out = crate::Registry::run(&configs, &nowhere, &ctx).unwrap();
        assert_eq!(out.skipped, vec![(ID.to_string(), "latitude".to_string())]);
        assert_eq!(crate::Registry::run(&configs, &f, &ctx).unwrap().findings.len(), 1);
    }

    #[test]
    fn the_defaults_need_half_an_hour_and_leave_out_the_rare_tier() {
        let default =
            |f: &SeriesFrame| IrradianceLimits::default().run(f, &CheckContext::from_frame(f)).unwrap();
        let mut f = site(Component::Ghi);
        // Twenty minutes above the possible limit are not reported, thirty are.
        f.values[NOON..NOON + 2].fill(3000.0);
        assert!(default(&f).findings.is_empty());
        f.values[NOON + 2] = 3000.0;
        let out = default(&f);
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].evidence["samples"], 3);
        // The metric counts every sample outside the possible tier, reported or not.
        let violations: f64 =
            out.metrics.iter().filter(|m| m.name == "limit_violations").map(|m| m.value).sum();
        assert_eq!(violations, 3.0);
        // An hour between the tiers is nothing by default.
        let mut f = site(Component::Ghi);
        for (k, v) in f.values.iter_mut().enumerate().skip(NOON).take(6) {
            let (possible, rare) = Component::Ghi.maxima(&pos(k));
            *v = (possible + rare) / 2.0;
        }
        assert!(default(&f).findings.is_empty());
        assert_eq!(run(&f).findings.len(), 1);
    }

    #[test]
    fn the_component_comes_from_the_parameter_then_the_metadata_then_ghi() {
        // Clear-sky DNI at low sun is far above what global irradiance can be.
        let dni = site(Component::Dni);
        let as_ghi = run(&dni);
        assert!(
            as_ghi.findings.iter().any(|x| x.evidence["rule"] == "possible_max"),
            "{:?}",
            as_ghi.findings
        );
        assert!(as_ghi.findings.iter().all(|x| x.evidence["component"] == "ghi"));
        // With the component in the metadata the same series passes, and has no clear-sky index.
        let mut said = dni.clone();
        said.meta.irradiance_component = Some(IrradianceComponent::Dni);
        let out = run(&said);
        assert!(out.findings.is_empty(), "{:?}", out.findings);
        assert!(out.metrics.iter().all(|m| m.name == "limit_violations"));
        // Its own limit is in the evidence.
        said.values[NOON] = 5000.0;
        let out = run(&said);
        assert_eq!(out.findings[0].evidence["component"], "dni");
        assert!(out.findings[0].summary.starts_with("DNI of 5000 W/m²"));
        // An explicit parameter wins over the metadata.
        let out = run_with(serde_json::json!({"component": "ghi"}), &said);
        assert!(out.findings.len() > 1 && out.findings.iter().all(|x| x.evidence["component"] == "ghi"));
        let mut ghi = site(Component::Ghi);
        ghi.meta.irradiance_component = Some(IrradianceComponent::Ghi);
        assert!(run(&ghi).findings.is_empty());
        let mut dhi = site(Component::Dhi);
        dhi.meta.irradiance_component = Some(IrradianceComponent::Dhi);
        dhi.values[NOON] = Component::Dhi.maxima(&pos(NOON)).0 + 1.0;
        assert_eq!(run(&dhi).findings[0].evidence["component"], "dhi");
        // A null parameter is the default: from the metadata.
        assert!(run_with(serde_json::json!({"component": null}), &site(Component::Ghi)).findings.is_empty());
    }

    #[test]
    fn a_plane_of_array_series_is_skipped_with_its_reason() {
        let mut f = site(Component::Ghi);
        f.values[NOON..NOON + 6].fill(5000.0);
        f.meta.irradiance_component = Some(IrradianceComponent::Poa);
        let ctx = CheckContext::from_frame(&f);
        let out = IrradianceLimits::default().run(&f, &ctx).unwrap();
        assert_eq!(out.skipped, vec![(ID.to_string(), PLANE_OF_ARRAY.to_string())]);
        assert!(out.findings.is_empty() && out.metrics.is_empty());
        // The reason is the plane, also without a location; the unit comes first.
        (f.meta.latitude, f.meta.longitude) = (None, None);
        assert_eq!(IrradianceLimits::default().run(&f, &ctx).unwrap().skipped[0].1, PLANE_OF_ARRAY);
        f.meta.unit = Some("kW".into());
        assert_eq!(IrradianceLimits::default().run(&f, &ctx).unwrap().skipped[0].1, NOT_IRRADIANCE);
        // Who names a component in the parameters has the series judged as that.
        let mut f = site(Component::Ghi);
        f.values[NOON..NOON + 6].fill(5000.0);
        f.meta.irradiance_component = Some(IrradianceComponent::Poa);
        let out = run_with(serde_json::json!({"component": "ghi"}), &f);
        assert_eq!(out.findings.len(), 1);
        assert!(out.skipped.is_empty());
    }

    #[test]
    fn the_unit_is_read_in_its_spellings() {
        for unit in ["W/m2", "W/m²", "W m-2", "W·m-2", "w/M2", " W/m^2 ", "W.m-2"] {
            assert!(is_irradiance_unit(Some(unit)), "{unit}");
        }
        for unit in ["W", "kW", "kW/m2", "Wh/m2", "m2", ""] {
            assert!(!is_irradiance_unit(Some(unit)), "{unit}");
        }
        assert!(!is_irradiance_unit(None));
    }

    #[test]
    fn episodes_follow_the_expected_interval_and_do_not_join_across_a_sample_that_passes() {
        let mut f = site(Component::Ghi);
        // Two runs of two samples with one clear-sky sample between them.
        for k in [NOON, NOON + 1, NOON + 3, NOON + 4] {
            f.values[k] = 3000.0;
        }
        let out = run(&f);
        let samples: Vec<&serde_json::Value> = out.findings.iter().map(|x| &x.evidence["samples"]).collect();
        assert_eq!(samples, vec![2, 2]);
        // With a minimum of 30 minutes neither run is long enough, and they are not joined.
        assert!(run_with(serde_json::json!({"min_duration": "30m"}), &f).findings.is_empty());
        assert_eq!(run_with(serde_json::json!({"min_duration": "20m"}), &f).findings.len(), 2);
        // A missing sample between two flagged ones ends the episode as well.
        let mut f = site(Component::Ghi);
        for k in [NOON, NOON + 1, NOON + 2] {
            f.values[k] = 3000.0;
        }
        f.values[NOON + 1] = f64::NAN;
        assert_eq!(run(&f).findings.len(), 2);
        let (ts, values): (Vec<i64>, Vec<f64>) =
            f.ts.iter().zip(&f.values).filter(|(_, v)| v.is_finite()).map(|(t, v)| (*t, *v)).unzip();
        let gapped = SeriesFrame::with_default_quality(f.meta.clone(), ts, values).unwrap();
        assert_eq!(run(&gapped).findings.len(), 2);
        // A sample of another rule ends it too: 3000, −50, 3000 are three findings.
        f.values[NOON + 1] = -50.0;
        let out = run(&f);
        let rules: Vec<&str> = out.findings.iter().map(|x| x.evidence["rule"].as_str().unwrap()).collect();
        assert_eq!(rules, vec!["possible_max", "possible_min", "possible_max"]);
    }

    #[test]
    fn samples_out_of_order_and_repeated_are_counted_once() {
        let mut f = site(Component::Ghi);
        f.values[NOON..NOON + 3].fill(3000.0);
        let expected = run(&f);
        f.ts.swap(NOON, NOON + 2);
        f.values.swap(NOON, NOON + 2);
        f.ts.push(f.ts[NOON + 1]);
        f.values.push(3000.0);
        f.quality.push(f.quality[0]);
        let out = run(&f);
        assert_eq!(out.findings, expected.findings);
        assert_eq!(out.findings[0].evidence["samples"], 3);
        assert_eq!(out.metrics, expected.metrics);
    }

    #[test]
    fn unusable_samples_are_not_judged() {
        let mut f = site(Component::Ghi);
        f.values[NOON] = 3000.0;
        f.quality[NOON] = crate::Quality::Bad;
        f.values[NOON + 1] = f64::INFINITY;
        assert!(run(&f).findings.is_empty());
        let empty = SeriesFrame::with_default_quality(f.meta.clone(), vec![], vec![]).unwrap();
        assert_eq!(run(&empty), CheckOutput::default());
        // Extreme timestamps do not overflow.
        let mut meta = f.meta.clone();
        meta.expected_interval_ns = Some(STEP);
        let far = SeriesFrame::with_default_quality(meta, vec![i64::MIN, 0, i64::MAX], vec![9e3; 3]).unwrap();
        assert_eq!(run(&far).findings.len(), 3);
    }

    #[test]
    fn the_affected_fraction_is_the_part_of_the_episode_inside_the_window() {
        // An hour above the limit; the run's window starts in its middle and is two hours long.
        let mut f = site(Component::Ghi);
        f.values[NOON..NOON + 6].fill(3000.0);
        let start = T0 + (NOON as i64 + 3) * STEP;
        let window = Window::new(start, start + 2 * NS_PER_HOUR);
        let ctx = CheckContext { now_ns: window.end, window, profile: None, shut_in: None };
        let out = IrradianceLimits::default().run(&f, &ctx).unwrap();
        assert_eq!(out.findings.len(), 1, "{:?}", out.findings);
        assert_eq!(out.findings[0].window.duration(), NS_PER_HOUR);
        // Half an hour of two, at the weight of a high finding (0.6).
        assert!((out.findings[0].score_impact - 0.6 * 0.25).abs() < 1e-9, "{}", out.findings[0].score_impact);
    }

    #[test]
    fn bad_params_are_invalid() {
        let f = site(Component::Ghi);
        let ctx = CheckContext::from_frame(&f);
        for (params, message) in [
            (serde_json::json!({"night_zenith": 200}), "night_zenith must be"),
            (serde_json::json!({"night_zenith": -1}), "night_zenith must be"),
            (serde_json::json!({"night_max": -1}), "night_max must be"),
            (serde_json::json!({"min_duration": "soon"}), "cannot parse duration"),
        ] {
            let check: IrradianceLimits = serde_json::from_value(params).unwrap();
            let err = check.run(&f, &ctx).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
        // An unknown component, or a wrong type, is refused when the check is built.
        for params in [serde_json::json!({"component": "poa"}), serde_json::json!({"rare": "yes"})] {
            let err = crate::Registry::build(ID, &params).err().unwrap();
            assert!(matches!(err, Error::InvalidParams { .. }), "{err}");
        }
    }
}

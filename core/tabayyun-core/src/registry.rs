//! Check registry: builds checks from `(id, params)` pairs and runs a configured set, on one
//! series ([`Registry::run`]) or on several series and their groups ([`Registry::run_multi`]).

use crate::checks::{self, Check, CheckContext, CheckOutput};
use crate::cross::{CrossCheck, GroupSkip, SeriesGroup};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Finding, Severity, Window};
use crate::frame::SeriesFrame;
use crate::modes::{Mode, Modes};
use crate::profile::Profile;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashMap};

/// One configured check: its id and JSON parameters (missing fields use defaults).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CheckConfig {
    pub id: String,
    #[serde(default)]
    pub params: serde_json::Value,
    #[serde(default = "default_true")]
    pub enabled: bool,
}

fn default_true() -> bool {
    true
}

pub struct Registry;

/// Whether a check judges one series or the members of a group.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum CheckScope {
    Series,
    Group,
}

/// Where a parameter without a fixed default takes its value from at run time.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AutoParam {
    /// `metadata` (the series' declared limits or resolution) or `baseline` (learned from data).
    pub source: String,
    pub note: String,
}

/// One built-in check as a client sees it (spec 027): its default parameters and which of
/// them are decided at run time.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CheckInfo {
    pub id: String,
    pub scope: CheckScope,
    /// The check's `Default`, serialised: an object of parameter name to value.
    pub defaults: serde_json::Value,
    pub auto: BTreeMap<String, AutoParam>,
    /// Whether the check judges the running samples only on a series with operating modes
    /// (spec 090).
    #[serde(default)]
    pub mode_aware: bool,
}

/// Id of the metrics the registry itself reports for a series with operating modes
/// (spec 090): `idle_fraction` and `maintenance_fraction`. It is no check.
pub const OPERATING_MODES_ID: &str = "tby.operating_modes";

/// The mode-aware checks (spec 090, ADR-0037): those that judge values against what is usual
/// for the series. On a series with operating modes they get the frame with every sample
/// that is not running as NaN, and the running profile as their baseline.
const MODE_AWARE: &[&str] = &[
    checks::flatline::ID,
    checks::operational_range::ID,
    checks::spikes::ID,
    checks::rate_of_change::ID,
    checks::resolution_loss::ID,
    checks::interpolation_artifacts::ID,
    checks::scale_shift::ID,
    checks::noise_level::ID,
    checks::level_drift::ID,
    checks::distribution_drift::ID,
    checks::changepoint::ID,
    checks::seasonality_break::ID,
];

/// Parameters whose default is "decide at run time", per check: `(check, param, source, note)`.
const AUTO_PARAMS: &[(&str, &str, &str, &str)] = &[
    (
        checks::flatline::ID,
        "atol",
        "metadata",
        "half the series' resolution (declared, or read from the data)",
    ),
    (
        checks::interpolation_artifacts::ID,
        "atol",
        "metadata",
        "half the series' resolution (declared, or read from the data)",
    ),
    (
        checks::non_negative::ID,
        "tolerance",
        "metadata",
        "the series' resolution (declared, or read from the data)",
    ),
    (
        checks::physical_range::ID,
        "min",
        "metadata",
        "the series' physical minimum, else the default of its unit",
    ),
    (
        checks::physical_range::ID,
        "max",
        "metadata",
        "the series' physical maximum, else the default of its unit",
    ),
    (
        checks::rate_of_change::ID,
        "max_rate",
        "baseline",
        "`factor` times the baseline's 99.9th percentile rate",
    ),
    (
        checks::spikes::ID,
        "min_scale",
        "baseline",
        "the series' resolution, or the baseline's noise floor when that is larger",
    ),
    (
        checks::irradiance_limits::ID,
        "component",
        "metadata",
        "the series' `irradiance_component`, else `ghi`",
    ),
    (
        checks::redundant_disagreement::ID,
        "tolerance",
        "baseline",
        "learned from the members' usual spread when neither tolerance is set",
    ),
    (
        checks::redundant_disagreement::ID,
        "sis_discrepancy",
        "baseline",
        "a discrepancy limit configured in the SIS is not in the data; when unset the learned tolerance applies",
    ),
    (
        checks::redundant_disagreement::ID,
        "tolerance_pct",
        "baseline",
        "learned from the members' usual spread when neither tolerance is set",
    ),
    (
        checks::redundant_disagreement::ID,
        "growth_min",
        "baseline",
        "a quarter of the effective tolerance per growth window",
    ),
];

/// Result of [`Registry::run_multi`]: one output per series id (cross-series findings land on
/// the member they name) and the groups that could not run.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct MultiOutput {
    pub per_series: BTreeMap<String, CheckOutput>,
    pub groups_skipped: Vec<GroupSkip>,
    /// The operating modes of the series that define some (spec 090), by series id: findings
    /// added after the run ([`MultiOutput::add_extra`]) say their mode like the run's own.
    modes: BTreeMap<String, Modes>,
}

/// Prefix of the ids of checks that run outside the core (spec 046).
pub const PLUGIN_PREFIX: &str = "plugin.";

/// A finding a plugin check produced outside the core (spec 046), before it has a score
/// impact: [`MultiOutput::add_extra`] builds the [`Finding`] like a built-in check would.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExtraFinding {
    pub check_id: String,
    pub dimension: Dimension,
    pub severity: Severity,
    pub window: Window,
    pub affected_fraction: f64,
    pub summary: String,
    #[serde(default)]
    pub evidence: serde_json::Value,
}

impl MultiOutput {
    /// Add plugin findings, keyed by series id, to the findings of their series.
    ///
    /// Refused: a `check_id` outside the `plugin.` namespace (a plugin cannot pose as a
    /// built-in check), a series this output has no entry for, an empty or reversed window
    /// and a fraction that is not a finite number in 0..=1. Nothing is added when one entry
    /// is refused.
    pub fn add_extra(&mut self, extra: &BTreeMap<String, Vec<ExtraFinding>>) -> Result<()> {
        let invalid = |check: &str, reason: String| Error::InvalidParams { check: check.to_string(), reason };
        for (series_id, findings) in extra {
            if !self.per_series.contains_key(series_id) {
                return Err(Error::InvalidFrame(format!(
                    "extra findings name series {series_id}, which is not in this run"
                )));
            }
            for f in findings {
                if !f.check_id.starts_with(PLUGIN_PREFIX) || f.check_id.len() == PLUGIN_PREFIX.len() {
                    let reason = format!("extra findings must come from a `{PLUGIN_PREFIX}` check");
                    return Err(invalid(&f.check_id, reason));
                }
                if f.window.start >= f.window.end {
                    return Err(invalid(&f.check_id, "window start is not before its end".into()));
                }
                if !(0.0..=1.0).contains(&f.affected_fraction) {
                    return Err(invalid(&f.check_id, "affected_fraction must be within 0..=1".into()));
                }
            }
        }
        for (series_id, findings) in extra {
            let Some(output) = self.per_series.get_mut(series_id) else { continue };
            output.findings.extend(findings.iter().map(|f| {
                Finding::new(
                    &f.check_id,
                    series_id,
                    f.dimension,
                    f.severity,
                    f.window,
                    f.affected_fraction,
                    f.summary.clone(),
                    f.evidence.clone(),
                )
            }));
            if let Some(modes) = self.modes.get(series_id) {
                tag_modes(&mut output.findings, modes);
            }
        }
        Ok(())
    }
}

impl Registry {
    /// All built-in check ids in catalogue order.
    pub fn builtin_ids() -> &'static [&'static str] {
        &[
            checks::completeness::ID,
            checks::staleness::ID,
            checks::timestamp_integrity::ID,
            checks::sampling_regularity::ID,
            checks::value_type::ID,
            checks::flatline::ID,
            checks::physical_range::ID,
            checks::non_negative::ID,
            checks::quality_flags::ID,
            checks::operational_range::ID,
            checks::spikes::ID,
            checks::rate_of_change::ID,
            checks::resolution_loss::ID,
            checks::interpolation_artifacts::ID,
            checks::latency::ID,
            checks::scale_shift::ID,
            checks::noise_level::ID,
            checks::level_drift::ID,
            checks::distribution_drift::ID,
            checks::changepoint::ID,
            checks::seasonality_break::ID,
            checks::usage_plausibility::ID,
            checks::irradiance_limits::ID,
            checks::time_shift::ID,
            checks::pv_clipping::ID,
            checks::clearsky::ID,
            checks::capacity_shift::ID,
            checks::wind_speed_limits::ID,
        ]
    }

    /// Instantiate a check from its id and parameters.
    pub fn build(id: &str, params: &serde_json::Value) -> Result<Box<dyn Check>> {
        fn parse<T: for<'de> Deserialize<'de> + Default + Check + 'static>(
            id: &str,
            p: &serde_json::Value,
        ) -> Result<Box<dyn Check>> {
            if p.is_null() {
                return Ok(Box::new(T::default()));
            }
            let t: T = serde_json::from_value(p.clone())
                .map_err(|e| Error::InvalidParams { check: id.to_string(), reason: e.to_string() })?;
            Ok(Box::new(t))
        }
        /// As `parse`, and then the check's own validation of its parameters.
        fn checked<T: for<'de> Deserialize<'de> + Default + Check + 'static>(
            id: &str,
            p: &serde_json::Value,
            validate: impl Fn(&T) -> Result<()>,
        ) -> Result<Box<dyn Check>> {
            let t: T = if p.is_null() {
                T::default()
            } else {
                serde_json::from_value(p.clone())
                    .map_err(|e| Error::InvalidParams { check: id.to_string(), reason: e.to_string() })?
            };
            validate(&t)?;
            Ok(Box::new(t))
        }
        match id {
            checks::completeness::ID => parse::<checks::completeness::Completeness>(id, params),
            checks::staleness::ID => parse::<checks::staleness::Staleness>(id, params),
            checks::timestamp_integrity::ID => {
                parse::<checks::timestamp_integrity::TimestampIntegrity>(id, params)
            }
            checks::sampling_regularity::ID => {
                checked(id, params, |c: &checks::sampling_regularity::SamplingRegularity| c.validate())
            }
            checks::value_type::ID => parse::<checks::value_type::ValueType>(id, params),
            checks::flatline::ID => parse::<checks::flatline::Flatline>(id, params),
            checks::physical_range::ID => parse::<checks::physical_range::PhysicalRange>(id, params),
            checks::non_negative::ID => parse::<checks::non_negative::NonNegative>(id, params),
            checks::quality_flags::ID => parse::<checks::quality_flags::QualityFlags>(id, params),
            checks::operational_range::ID => parse::<checks::operational_range::OperationalRange>(id, params),
            checks::spikes::ID => parse::<checks::spikes::Spikes>(id, params),
            checks::rate_of_change::ID => parse::<checks::rate_of_change::RateOfChange>(id, params),
            checks::resolution_loss::ID => parse::<checks::resolution_loss::ResolutionLoss>(id, params),
            checks::interpolation_artifacts::ID => {
                checked(id, params, |c: &checks::interpolation_artifacts::InterpolationArtifacts| {
                    c.validate()
                })
            }
            checks::latency::ID => parse::<checks::latency::Latency>(id, params),
            checks::scale_shift::ID => parse::<checks::scale_shift::ScaleShift>(id, params),
            checks::noise_level::ID => parse::<checks::noise_level::NoiseLevel>(id, params),
            checks::level_drift::ID => parse::<checks::level_drift::LevelDrift>(id, params),
            checks::distribution_drift::ID => {
                parse::<checks::distribution_drift::DistributionDrift>(id, params)
            }
            checks::changepoint::ID => parse::<checks::changepoint::Changepoint>(id, params),
            checks::seasonality_break::ID => parse::<checks::seasonality_break::SeasonalityBreak>(id, params),
            // The energy checks refuse some values that deserialize (a margin of 1, a quantile
            // of 0): they are refused here, when the check is built, and not at the first run.
            checks::usage_plausibility::ID => {
                checked(id, params, |c: &checks::usage_plausibility::UsagePlausibility| {
                    c.validate().map(drop)
                })
            }
            checks::irradiance_limits::ID => {
                checked(id, params, |c: &checks::irradiance_limits::IrradianceLimits| c.validate().map(drop))
            }
            checks::time_shift::ID => {
                checked(id, params, |c: &checks::time_shift::TimeShift| c.validate().map(drop))
            }
            checks::pv_clipping::ID => {
                checked(id, params, |c: &checks::pv_clipping::PvClipping| c.validate().map(drop))
            }
            checks::clearsky::ID => {
                checked(id, params, |c: &checks::clearsky::ClearSky| c.validate().map(drop))
            }
            checks::capacity_shift::ID => {
                checked(id, params, |c: &checks::capacity_shift::CapacityShift| c.validate())
            }
            checks::wind_speed_limits::ID => {
                checked(id, params, |c: &checks::wind_speed_limits::WindSpeedLimits| c.validate().map(drop))
            }
            other => Err(Error::UnknownCheck(other.to_string())),
        }
    }

    /// The default parameters of a built-in check as a JSON object, or `None` for an unknown id.
    pub fn defaults(id: &str) -> Option<serde_json::Value> {
        fn d<T: Default + Serialize>() -> Option<serde_json::Value> {
            serde_json::to_value(T::default()).ok()
        }
        match id {
            checks::completeness::ID => d::<checks::completeness::Completeness>(),
            checks::staleness::ID => d::<checks::staleness::Staleness>(),
            checks::timestamp_integrity::ID => d::<checks::timestamp_integrity::TimestampIntegrity>(),
            checks::sampling_regularity::ID => d::<checks::sampling_regularity::SamplingRegularity>(),
            checks::value_type::ID => d::<checks::value_type::ValueType>(),
            checks::flatline::ID => d::<checks::flatline::Flatline>(),
            checks::physical_range::ID => d::<checks::physical_range::PhysicalRange>(),
            checks::non_negative::ID => d::<checks::non_negative::NonNegative>(),
            checks::quality_flags::ID => d::<checks::quality_flags::QualityFlags>(),
            checks::operational_range::ID => d::<checks::operational_range::OperationalRange>(),
            checks::spikes::ID => d::<checks::spikes::Spikes>(),
            checks::rate_of_change::ID => d::<checks::rate_of_change::RateOfChange>(),
            checks::resolution_loss::ID => d::<checks::resolution_loss::ResolutionLoss>(),
            checks::interpolation_artifacts::ID => {
                d::<checks::interpolation_artifacts::InterpolationArtifacts>()
            }
            checks::latency::ID => d::<checks::latency::Latency>(),
            checks::scale_shift::ID => d::<checks::scale_shift::ScaleShift>(),
            checks::noise_level::ID => d::<checks::noise_level::NoiseLevel>(),
            checks::level_drift::ID => d::<checks::level_drift::LevelDrift>(),
            checks::distribution_drift::ID => d::<checks::distribution_drift::DistributionDrift>(),
            checks::changepoint::ID => d::<checks::changepoint::Changepoint>(),
            checks::seasonality_break::ID => d::<checks::seasonality_break::SeasonalityBreak>(),
            checks::correlation_break::ID => d::<checks::correlation_break::CorrelationBreak>(),
            checks::redundant_disagreement::ID => {
                d::<checks::redundant_disagreement::RedundantDisagreement>()
            }
            checks::balance_residual::ID => d::<checks::balance_residual::BalanceResidual>(),
            checks::usage_plausibility::ID => d::<checks::usage_plausibility::UsagePlausibility>(),
            checks::register_reconciliation::ID => {
                d::<checks::register_reconciliation::RegisterReconciliation>()
            }
            checks::reactive_without_active::ID => {
                d::<checks::reactive_without_active::ReactiveWithoutActive>()
            }
            checks::irradiance_limits::ID => d::<checks::irradiance_limits::IrradianceLimits>(),
            checks::irradiance_consistency::ID => {
                d::<checks::irradiance_consistency::IrradianceConsistency>()
            }
            checks::time_shift::ID => d::<checks::time_shift::TimeShift>(),
            checks::pv_clipping::ID => d::<checks::pv_clipping::PvClipping>(),
            checks::power_curve_outlier::ID => d::<checks::power_curve_outlier::PowerCurveOutlier>(),
            checks::clearsky::ID => d::<checks::clearsky::ClearSky>(),
            checks::capacity_shift::ID => d::<checks::capacity_shift::CapacityShift>(),
            checks::wind_speed_limits::ID => d::<checks::wind_speed_limits::WindSpeedLimits>(),
            checks::wind_icing::ID => d::<checks::wind_icing::WindIcing>(),
            checks::reference_ratio::ID => d::<checks::reference_ratio::ReferenceRatio>(),
            checks::performance_ratio::ID => d::<checks::performance_ratio::PerformanceRatio>(),
            checks::performance_trend::ID => d::<checks::performance_trend::PerformanceTrend>(),
            checks::statistics_channels::ID => d::<checks::statistics_channels::StatisticsChannels>(),
            checks::event_log::ID => d::<checks::event_log::WindEventLog>(),
            checks::choke_flow::ID => d::<checks::choke_flow::ChokeFlow>(),
            _ => None,
        }
    }

    /// Every built-in check with its default parameters, single-series checks first (spec 027).
    pub fn catalogue() -> Vec<CheckInfo> {
        let series = Self::builtin_ids().iter().map(|id| (*id, CheckScope::Series));
        let group = Self::cross_builtin_ids().iter().map(|id| (*id, CheckScope::Group));
        series
            .chain(group)
            .map(|(id, scope)| CheckInfo {
                id: id.to_string(),
                scope,
                defaults: Self::defaults(id).unwrap_or(serde_json::Value::Null),
                auto: AUTO_PARAMS
                    .iter()
                    .filter(|(check, ..)| *check == id)
                    .map(|(_, param, source, note)| {
                        (param.to_string(), AutoParam { source: source.to_string(), note: note.to_string() })
                    })
                    .collect(),
                mode_aware: Self::is_mode_aware(id),
            })
            .collect()
    }

    /// Whether a check judges the running samples only on a series with operating modes.
    pub fn is_mode_aware(id: &str) -> bool {
        MODE_AWARE.contains(&id)
    }

    /// Check that every configured check exists and accepts its parameters, without running it.
    pub fn validate(configs: &[CheckConfig]) -> Result<()> {
        for cfg in configs {
            if Self::cross_builtin_ids().contains(&cfg.id.as_str()) {
                Self::build_cross(&cfg.id, &cfg.params)?;
            } else {
                Self::build(&cfg.id, &cfg.params)?;
            }
        }
        Ok(())
    }

    /// Default configuration: every built-in check with default parameters.
    pub fn default_configs() -> Vec<CheckConfig> {
        Self::builtin_ids()
            .iter()
            .map(|id| CheckConfig { id: id.to_string(), params: serde_json::Value::Null, enabled: true })
            .collect()
    }

    /// Run the configured checks on one frame. Checks that need metadata the frame lacks
    /// are skipped and reported in `CheckOutput::skipped`.
    ///
    /// A series with operating modes (spec 090) is segmented once: the mode-aware checks get
    /// the frame with every sample that is not running as NaN and the baseline's `running`
    /// profile (none, or one of another definition: they profile the masked frame
    /// themselves), every finding says in which
    /// mode its window starts (`evidence.mode`), and the output carries the `idle_fraction`
    /// and `maintenance_fraction` metrics. Without modes nothing of this happens.
    pub fn run(configs: &[CheckConfig], frame: &SeriesFrame, ctx: &CheckContext) -> Result<CheckOutput> {
        Self::run_series(configs, frame, ctx).map(|(out, _)| out)
    }

    /// [`Registry::run`], and the modes it segmented the frame into.
    fn run_series(
        configs: &[CheckConfig],
        frame: &SeriesFrame,
        ctx: &CheckContext,
    ) -> Result<(CheckOutput, Option<Modes>)> {
        let modes = Modes::segment(frame);
        let running = modes.as_ref().zip(frame.meta.operating_modes()).map(|(m, spec)| {
            let profile = ctx.profile.as_ref().and_then(|p| p.running(spec)).cloned();
            (m.masked(frame, Mode::Running), CheckContext { profile, ..ctx.clone() })
        });
        let mut out = CheckOutput::default();
        for cfg in configs.iter().filter(|c| c.enabled) {
            let check = Self::build(&cfg.id, &cfg.params)?;
            let (frame, ctx) = match &running {
                Some((masked, masked_ctx)) if Self::is_mode_aware(&cfg.id) => (masked, masked_ctx),
                _ => (frame, ctx),
            };
            match check.run(frame, ctx) {
                Ok(o) => out.extend(o),
                Err(Error::MissingMetadata { check, field }) => out.skipped.push((check, field.to_string())),
                Err(e) => return Err(e),
            }
        }
        if let Some(modes) = &modes {
            tag_modes(&mut out.findings, modes);
            let shares = modes.shares();
            for (name, value) in
                [("idle_fraction", shares.idle), ("maintenance_fraction", shares.maintenance)]
            {
                out.metrics.push(checks::metric(OPERATING_MODES_ID, frame, name, ctx.window.end, value));
            }
        }
        Ok((out, modes))
    }

    /// Built-in cross-series check ids in catalogue order.
    pub fn cross_builtin_ids() -> &'static [&'static str] {
        &[
            checks::correlation_break::ID,
            checks::redundant_disagreement::ID,
            checks::balance_residual::ID,
            checks::register_reconciliation::ID,
            checks::reactive_without_active::ID,
            checks::irradiance_consistency::ID,
            checks::power_curve_outlier::ID,
            checks::wind_icing::ID,
            checks::reference_ratio::ID,
            checks::performance_ratio::ID,
            checks::performance_trend::ID,
            checks::statistics_channels::ID,
            checks::event_log::ID,
            checks::choke_flow::ID,
        ]
    }

    /// Instantiate a cross-series check from its id and parameters.
    pub fn build_cross(id: &str, params: &serde_json::Value) -> Result<Box<dyn CrossCheck>> {
        fn parse<T: for<'de> Deserialize<'de> + Default + CrossCheck + 'static>(
            id: &str,
            p: &serde_json::Value,
        ) -> Result<Box<dyn CrossCheck>> {
            if p.is_null() {
                return Ok(Box::new(T::default()));
            }
            let t: T = serde_json::from_value(p.clone())
                .map_err(|e| Error::InvalidParams { check: id.to_string(), reason: e.to_string() })?;
            Ok(Box::new(t))
        }
        /// As `parse`, and then the check's own validation of its parameters.
        fn checked<T: for<'de> Deserialize<'de> + Default + CrossCheck + 'static>(
            id: &str,
            p: &serde_json::Value,
            validate: impl Fn(&T) -> Result<()>,
        ) -> Result<Box<dyn CrossCheck>> {
            let t: T = if p.is_null() {
                T::default()
            } else {
                serde_json::from_value(p.clone())
                    .map_err(|e| Error::InvalidParams { check: id.to_string(), reason: e.to_string() })?
            };
            validate(&t)?;
            Ok(Box::new(t))
        }
        match id {
            checks::correlation_break::ID => parse::<checks::correlation_break::CorrelationBreak>(id, params),
            checks::redundant_disagreement::ID => {
                parse::<checks::redundant_disagreement::RedundantDisagreement>(id, params)
            }
            checks::balance_residual::ID => parse::<checks::balance_residual::BalanceResidual>(id, params),
            // The part of each energy check's validation that needs no group runs here, when
            // the check is built; a group's own params are checked when it runs.
            checks::register_reconciliation::ID => {
                type T = checks::register_reconciliation::RegisterReconciliation;
                checked(id, params, |c: &T| c.validate().map(drop))
            }
            checks::reactive_without_active::ID => {
                type T = checks::reactive_without_active::ReactiveWithoutActive;
                checked(id, params, |c: &T| c.validate().map(drop))
            }
            checks::irradiance_consistency::ID => {
                type T = checks::irradiance_consistency::IrradianceConsistency;
                checked(id, params, |c: &T| c.validate().map(drop))
            }
            checks::power_curve_outlier::ID => {
                type T = checks::power_curve_outlier::PowerCurveOutlier;
                checked(id, params, |c: &T| c.validate().map(drop))
            }
            checks::wind_icing::ID => {
                type T = checks::wind_icing::WindIcing;
                checked(id, params, |c: &T| c.validate().map(drop))
            }
            checks::reference_ratio::ID => {
                type T = checks::reference_ratio::ReferenceRatio;
                checked(id, params, |c: &T| c.validate())
            }
            checks::performance_ratio::ID => {
                type T = checks::performance_ratio::PerformanceRatio;
                checked(id, params, |c: &T| c.validate())
            }
            checks::performance_trend::ID => {
                type T = checks::performance_trend::PerformanceTrend;
                checked(id, params, |c: &T| c.validate())
            }
            checks::statistics_channels::ID => {
                type T = checks::statistics_channels::StatisticsChannels;
                checked(id, params, |c: &T| c.validate().map(drop))
            }
            checks::event_log::ID => {
                type T = checks::event_log::WindEventLog;
                checked(id, params, |c: &T| c.validate().map(drop))
            }
            checks::choke_flow::ID => {
                type T = checks::choke_flow::ChokeFlow;
                checked(id, params, |c: &T| c.validate().map(drop))
            }
            other => Err(Error::UnknownCheck(other.to_string())),
        }
    }

    /// Default configuration for multi-series runs: every single-series and cross check.
    pub fn default_multi_configs() -> Vec<CheckConfig> {
        let mut configs = Self::default_configs();
        configs.extend(Self::cross_builtin_ids().iter().map(|id| CheckConfig {
            id: id.to_string(),
            params: serde_json::Value::Null,
            enabled: true,
        }));
        configs
    }

    /// Run single-series checks on every frame and cross-series checks on every group whose
    /// members all have data. `configs` may mix single-series and cross-series check ids.
    ///
    /// Each frame is checked with `ctx` plus its entry in `profiles` (keyed by series id), so a
    /// series gets the same findings as a single-series run with that profile; frames without
    /// an entry use `ctx` as given.
    pub fn run_multi(
        configs: &[CheckConfig],
        frames: &[SeriesFrame],
        profiles: &BTreeMap<String, Profile>,
        groups: &[SeriesGroup],
        ctx: &CheckContext,
    ) -> Result<MultiOutput> {
        let cross_ids = Self::cross_builtin_ids();
        let (cross_configs, single): (Vec<CheckConfig>, Vec<CheckConfig>) =
            configs.iter().cloned().partition(|c| cross_ids.contains(&c.id.as_str()));
        let cross = cross_configs
            .iter()
            .filter(|c| c.enabled)
            .map(|c| Self::build_cross(&c.id, &c.params))
            .collect::<Result<Vec<_>>>()?;
        Self::run_multi_with(&single, &cross, frames, profiles, groups, ctx)
    }

    /// [`Registry::run_multi`] with configurations per series (spec 047): a series with an
    /// entry in `series_configs` (keyed by series id) runs the single-series checks of its
    /// entry instead of those in `configs`; an empty entry runs none. Cross-series checks
    /// always come from `configs`.
    ///
    /// Refused before any check runs: an entry for a series that has no frame, and an entry
    /// that names a cross-series check (enabled or not).
    pub fn run_multi_per_series(
        configs: &[CheckConfig],
        series_configs: &BTreeMap<String, Vec<CheckConfig>>,
        frames: &[SeriesFrame],
        profiles: &BTreeMap<String, Profile>,
        groups: &[SeriesGroup],
        ctx: &CheckContext,
    ) -> Result<MultiOutput> {
        let cross_ids = Self::cross_builtin_ids();
        for (series_id, entry) in series_configs {
            if !frames.iter().any(|f| &f.meta.id == series_id) {
                return Err(Error::InvalidFrame(format!(
                    "series_configs name series {series_id}, which is not in this run"
                )));
            }
            if let Some(c) = entry.iter().find(|c| cross_ids.contains(&c.id.as_str())) {
                return Err(Error::InvalidParams {
                    check: c.id.clone(),
                    reason: format!("a cross-series check cannot be configured per series ({series_id})"),
                });
            }
        }
        let (cross_configs, single): (Vec<CheckConfig>, Vec<CheckConfig>) =
            configs.iter().cloned().partition(|c| cross_ids.contains(&c.id.as_str()));
        let cross = cross_configs
            .iter()
            .filter(|c| c.enabled)
            .map(|c| Self::build_cross(&c.id, &c.params))
            .collect::<Result<Vec<_>>>()?;
        Self::run_multi_inner(&single, series_configs, &cross, frames, profiles, groups, ctx)
    }

    /// [`Registry::run_multi`] with the cross-series checks supplied by the caller.
    ///
    /// Frame ids must be unique. A group is skipped (and reported) when a required member has
    /// no frame or an empty one; otherwise every cross check whose kinds include the group's
    /// kind runs on the members in declaration order. A member that is optional in its kind
    /// ([`SeriesGroup::is_optional`]) and has no data is handed to the checks as an empty
    /// frame, and the rules that need it do not run. A cross check that lacks metadata is
    /// reported as skipped on the group's first member with data.
    pub fn run_multi_with(
        configs: &[CheckConfig],
        cross: &[Box<dyn CrossCheck>],
        frames: &[SeriesFrame],
        profiles: &BTreeMap<String, Profile>,
        groups: &[SeriesGroup],
        ctx: &CheckContext,
    ) -> Result<MultiOutput> {
        Self::run_multi_inner(configs, &BTreeMap::new(), cross, frames, profiles, groups, ctx)
    }

    /// The multi run: `per_series` replaces `configs` for the series it names.
    fn run_multi_inner(
        configs: &[CheckConfig],
        per_series: &BTreeMap<String, Vec<CheckConfig>>,
        cross: &[Box<dyn CrossCheck>],
        frames: &[SeriesFrame],
        profiles: &BTreeMap<String, Profile>,
        groups: &[SeriesGroup],
        ctx: &CheckContext,
    ) -> Result<MultiOutput> {
        let mut out = MultiOutput::default();
        let mut by_id: HashMap<&str, &SeriesFrame> = HashMap::with_capacity(frames.len());
        for frame in frames {
            if by_id.insert(frame.meta.id.as_str(), frame).is_some() {
                return Err(Error::InvalidFrame(format!("series {} appears twice", frame.meta.id)));
            }
        }
        // Well-state companion groups (spec 073) mask their signal series before the checks
        // run: a shut-in window comes from the group's state member, so the whole group has to
        // be known first. A group whose required members are not all in this run masks nothing.
        let masks = Self::shut_in_masks(groups, &by_id)?;
        let mut modes_of: BTreeMap<String, Modes> = BTreeMap::new();
        for frame in frames {
            let configs = per_series.get(&frame.meta.id).map_or(configs, Vec::as_slice);
            let mut frame_ctx = ctx.clone();
            if let Some(mask) = masks.get(frame.meta.id.as_str()) {
                frame_ctx = frame_ctx.with_shut_in(mask.clone());
            }
            let (output, modes) = match profiles.get(&frame.meta.id) {
                Some(p) => Self::run_series(configs, frame, &frame_ctx.with_profile(p.clone()))?,
                None => Self::run_series(configs, frame, &frame_ctx)?,
            };
            out.per_series.insert(frame.meta.id.clone(), output);
            if let Some(modes) = modes {
                modes_of.insert(frame.meta.id.clone(), modes);
            }
        }
        for group in groups {
            group.validate()?;
            let without_data = |id: &str| by_id.get(id).is_none_or(|f| f.is_empty());
            let missing: Vec<String> =
                group.member_ids().filter(|id| without_data(id)).map(str::to_string).collect();
            let required_missing =
                group.members.iter().any(|m| without_data(&m.series_id) && !group.is_optional(m.role));
            if required_missing {
                out.groups_skipped.push(GroupSkip {
                    group_id: group.id.clone(),
                    reason: "members without data".into(),
                    missing,
                });
                continue;
            }
            // Optional members without a frame get an empty one, so that every member has its
            // place in the list the checks read by position.
            let absent: HashMap<&str, SeriesFrame> = missing
                .iter()
                .filter(|id| !by_id.contains_key(id.as_str()))
                .map(|id| (id.as_str(), empty(id)))
                .collect();
            let members: Vec<&SeriesFrame> =
                group.member_ids().map(|id| by_id.get(id).copied().unwrap_or_else(|| &absent[id])).collect();
            let first = members.iter().find(|f| !f.is_empty()).map_or("", |f| f.meta.id.as_str());
            for check in cross.iter().filter(|c| c.kinds().contains(&group.kind)) {
                let result = match check.run(&members, group, ctx) {
                    Ok(result) => result,
                    Err(Error::MissingMetadata { check, field }) => {
                        CheckOutput { skipped: vec![(check, field.to_string())], ..Default::default() }
                    }
                    Err(e) => return Err(e),
                };
                route(&mut out.per_series, group, first, result)?;
            }
        }
        // The cross-series findings of a series with operating modes say their mode too.
        for (id, modes) in &modes_of {
            if let Some(output) = out.per_series.get_mut(id) {
                tag_modes(&mut output.findings, modes);
            }
        }
        out.modes = modes_of;
        Ok(out)
    }

    /// The shut-in mask of every signal member of the `well` groups whose state member is in
    /// this run (spec 073). A series that is a signal of two well groups gets the union of
    /// their windows. The group's params are validated here, before any check runs.
    fn shut_in_masks(
        groups: &[SeriesGroup],
        by_id: &HashMap<&str, &SeriesFrame>,
    ) -> Result<HashMap<String, crate::checks::ShutIn>> {
        let mut masks: HashMap<String, crate::checks::ShutIn> = HashMap::new();
        for group in groups.iter().filter(|g| g.kind == crate::cross::GroupKind::Well) {
            group.validate()?;
            let params = crate::cross::well_params(crate::cross::WELL_CHECK_ID, group)?;
            // A group is skipped as "members without data" only when a required member is
            // absent or empty (the same rule `run_multi` uses); an absent optional member
            // (a well's choke or flow, spec 077) does not stop the mask. A skipped group
            // masks nothing, so its signals keep their findings.
            let without_data =
                |m: &crate::cross::GroupMember| by_id.get(m.series_id.as_str()).is_none_or(|f| f.is_empty());
            if group.members.iter().any(|m| without_data(m) && !group.is_optional(m.role)) {
                continue;
            }
            let state_id = group
                .members
                .iter()
                .find(|m| m.role == crate::cross::MemberRole::State)
                .map(|m| m.series_id.as_str());
            let Some(state) = state_id.and_then(|id| by_id.get(id).copied()) else {
                continue;
            };
            let mask = crate::checks::ShutIn::from_state(state, params.state_max, params.hold_ns);
            for member in group.members.iter().filter(|m| m.role == crate::cross::MemberRole::Signal) {
                let entry = masks.entry(member.series_id.clone()).or_default();
                entry.merge(&mask);
            }
        }
        Ok(masks)
    }
}

/// Write the mode at the start of each finding's window into its evidence (`mode`), unless
/// it is there already (spec 090).
fn tag_modes(findings: &mut [Finding], modes: &Modes) {
    for finding in findings {
        if finding.evidence.is_null() {
            finding.evidence = serde_json::json!({});
        }
        if let Some(evidence) = finding.evidence.as_object_mut() {
            let mode = modes.mode_at(finding.window.start).as_str();
            evidence.entry("mode").or_insert_with(|| mode.into());
        }
    }
}

/// A frame without samples for series `id`.
fn empty(id: &str) -> SeriesFrame {
    SeriesFrame {
        meta: crate::frame::SeriesMeta::new(id),
        ts: Vec::new(),
        values: Vec::new(),
        quality: Vec::new(),
        ingest_ts: None,
        quality_code: None,
    }
}

/// File a cross check's output under the member series it names; skips go to `first`.
fn route(
    per_series: &mut BTreeMap<String, CheckOutput>,
    group: &SeriesGroup,
    first: &str,
    result: CheckOutput,
) -> Result<()> {
    let outside = |check: &str, series: &str| {
        Error::InvalidFrame(format!("{check} reported series {series}, which is not in group {}", group.id))
    };
    for finding in result.findings {
        let target = per_series
            .get_mut(&finding.series_id)
            .filter(|_| group.member_ids().any(|m| m == finding.series_id));
        target.ok_or_else(|| outside(&finding.check_id, &finding.series_id))?.findings.push(finding);
    }
    for metric in result.metrics {
        let target = per_series
            .get_mut(&metric.series_id)
            .filter(|_| group.member_ids().any(|m| m == metric.series_id));
        target.ok_or_else(|| outside(&metric.check_id, &metric.series_id))?.metrics.push(metric);
    }
    if let Some(first) = per_series.get_mut(first) {
        first.skipped.extend(result.skipped);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn catalogue_covers_every_builtin_check() {
        let catalogue = Registry::catalogue();
        let ids: Vec<&str> = catalogue.iter().map(|c| c.id.as_str()).collect();
        let expected: Vec<&str> =
            Registry::builtin_ids().iter().chain(Registry::cross_builtin_ids()).copied().collect();
        assert_eq!(ids, expected);
        assert_eq!(catalogue.len(), 42);
        assert_eq!((Registry::builtin_ids().len(), Registry::cross_builtin_ids().len()), (28, 14));
        for info in &catalogue {
            let group = Registry::cross_builtin_ids().contains(&info.id.as_str());
            assert_eq!(info.scope == CheckScope::Group, group, "{}", info.id);
            // The defaults are an object, and building the check from them gives the default.
            assert!(info.defaults.is_object(), "{}: {}", info.id, info.defaults);
            let config = CheckConfig { id: info.id.clone(), params: info.defaults.clone(), enabled: true };
            Registry::validate(&[config]).unwrap();
        }
    }

    #[test]
    fn catalogue_marks_every_auto_parameter() {
        for info in Registry::catalogue() {
            let defaults = info.defaults.as_object().unwrap();
            let null: Vec<&String> = defaults.iter().filter(|(_, v)| v.is_null()).map(|(k, _)| k).collect();
            let auto: Vec<&String> = info.auto.keys().collect();
            assert_eq!(null, auto, "{}: parameters with a null default and auto entries differ", info.id);
            for a in info.auto.values() {
                assert!(a.source == "metadata" || a.source == "baseline");
                assert!(!a.note.is_empty());
            }
        }
        // The table names no check or parameter that does not exist.
        for (check, param, ..) in AUTO_PARAMS {
            let defaults = Registry::defaults(check).unwrap_or_else(|| panic!("unknown check {check}"));
            assert!(defaults.get(param).is_some(), "{check} has no parameter {param}");
        }
    }

    #[test]
    fn validate_reports_unknown_checks_and_bad_params() {
        let cfg = |id: &str, params: serde_json::Value| CheckConfig { id: id.into(), params, enabled: true };
        Registry::validate(&[cfg("tby.spikes", serde_json::json!({"window": 21}))]).unwrap();
        Registry::validate(&[cfg("tby.balance_residual", serde_json::json!({"loss_max": 0.1}))]).unwrap();
        Registry::validate(&[cfg("tby.spikes", serde_json::Value::Null)]).unwrap();
        let err = Registry::validate(&[cfg("tby.nope", serde_json::Value::Null)]).unwrap_err();
        assert!(matches!(err, Error::UnknownCheck(ref id) if id == "tby.nope"), "{err}");
        let err =
            Registry::validate(&[cfg("tby.spikes", serde_json::json!({"window": "wide"}))]).unwrap_err();
        assert!(matches!(err, Error::InvalidParams { ref check, .. } if check == "tby.spikes"), "{err}");
        // A disabled check is validated too: it may be switched on later.
        let mut off = cfg("tby.flatline", serde_json::json!({"min_run": -1}));
        off.enabled = false;
        assert!(Registry::validate(&[off]).is_err());
    }

    #[test]
    fn unknown_timezone_is_invalid() {
        let cfg = |params: serde_json::Value| CheckConfig {
            id: checks::sampling_regularity::ID.into(),
            params,
            enabled: true,
        };
        Registry::validate(&[cfg(serde_json::json!({"timezone": "Europe/Berlin"}))]).unwrap();
        Registry::validate(&[cfg(serde_json::Value::Null)]).unwrap();
        let err = Registry::validate(&[cfg(serde_json::json!({"timezone": "Mars/Olympus"}))]).unwrap_err();
        assert!(
            matches!(err, Error::InvalidParams { ref check, ref reason } if check == checks::sampling_regularity::ID && reason.contains("unknown timezone")),
            "{err}"
        );
        let err = Registry::validate(&[cfg(serde_json::json!({"jitter_tol": -0.1}))]).unwrap_err();
        assert!(
            matches!(err, Error::InvalidParams { ref check, .. } if check == checks::sampling_regularity::ID),
            "{err}"
        );
    }

    #[test]
    fn interpolation_artifacts_refuses_bad_params() {
        let check = |params: serde_json::Value| CheckConfig {
            id: checks::interpolation_artifacts::ID.into(),
            params,
            enabled: true,
        };
        Registry::validate(&[check(serde_json::Value::Null)]).unwrap();
        Registry::validate(&[check(serde_json::json!({"merge_gap": "15m", "max_findings": 3}))]).unwrap();
        // A stored configuration from before spec 074 still builds; its dropped key has no effect.
        Registry::validate(&[check(serde_json::json!({"max_run_findings": 200}))]).unwrap();
        for bad in [
            serde_json::json!({"merge_gap": "soon"}),
            serde_json::json!({"max_findings": 0}),
            serde_json::json!({"max_listed": 0}),
            serde_json::json!({"max_share": 0.0}),
            serde_json::json!({"max_share": 1.5}),
            serde_json::json!({"window": 2}),
            serde_json::json!({"atol": -1.0}),
        ] {
            let err = Registry::validate(&[check(bad.clone())]).unwrap_err();
            assert!(
                matches!(err, Error::InvalidParams { ref check, .. } if check == checks::interpolation_artifacts::ID),
                "{bad}: {err}"
            );
        }
    }
    use crate::cross::{GroupKind, GroupMember, MemberRole};
    use crate::finding::{Dimension, Finding, Severity, Window};
    use crate::frame::SeriesMeta;

    const HOUR: i64 = 3_600_000_000_000;

    /// Emits one finding per group on the member named by `target` (default: first member).
    struct Fake {
        target: Option<&'static str>,
        needs_metadata: bool,
    }

    impl CrossCheck for Fake {
        fn id(&self) -> &'static str {
            "test.fake_cross"
        }
        fn dimension(&self) -> Dimension {
            Dimension::Consistency
        }
        fn default_severity(&self) -> Severity {
            Severity::Medium
        }
        fn kinds(&self) -> &'static [GroupKind] {
            &[GroupKind::Redundant]
        }
        fn run(
            &self,
            frames: &[&SeriesFrame],
            group: &SeriesGroup,
            _ctx: &CheckContext,
        ) -> Result<CheckOutput> {
            if self.needs_metadata {
                return Err(Error::MissingMetadata { check: self.id().into(), field: "unit" });
            }
            let series = self.target.unwrap_or(frames[0].meta.id.as_str());
            let evidence = serde_json::Value::Object(group.evidence_base());
            let window = Window::new(frames[0].ts[0], frames[0].ts[0] + HOUR);
            let finding = Finding::new(
                self.id(),
                series,
                self.dimension(),
                self.default_severity(),
                window,
                0.1,
                "fake",
                evidence,
            );
            Ok(CheckOutput { findings: vec![finding], ..Default::default() })
        }
    }

    fn frame(id: &str, n: i64) -> SeriesFrame {
        let ts: Vec<i64> = (0..n).map(|i| 1_700_000_000_000_000_000 / HOUR * HOUR + i * HOUR).collect();
        let values = (0..n).map(|i| 20.0 + (i % 24) as f64).collect();
        SeriesFrame::with_default_quality(SeriesMeta::new(id), ts, values).unwrap()
    }

    fn group(id: &str, kind: GroupKind, members: &[&str]) -> SeriesGroup {
        let role = |i: usize| match kind {
            GroupKind::Balance if i == 0 => MemberRole::Input,
            GroupKind::Balance => MemberRole::Output,
            GroupKind::Metering if i == 0 => MemberRole::Interval,
            GroupKind::Metering if i == 1 => MemberRole::Register,
            GroupKind::Metering => MemberRole::Reactive,
            GroupKind::Irradiance if i == 0 => MemberRole::Ghi,
            GroupKind::Irradiance if i == 1 => MemberRole::Dni,
            GroupKind::Irradiance => MemberRole::Dhi,
            GroupKind::Turbine if i == 0 => MemberRole::Power,
            GroupKind::Turbine => MemberRole::WindSpeed,
            _ => MemberRole::Member,
        };
        SeriesGroup {
            id: id.into(),
            name: id.to_uppercase(),
            kind,
            members: members
                .iter()
                .enumerate()
                .map(|(i, s)| GroupMember { series_id: s.to_string(), role: role(i) })
                .collect(),
            params: serde_json::Value::Null,
        }
    }

    fn none() -> BTreeMap<String, Profile> {
        BTreeMap::new()
    }

    fn cross(target: Option<&'static str>) -> Vec<Box<dyn CrossCheck>> {
        vec![Box::new(Fake { target, needs_metadata: false })]
    }

    #[test]
    fn run_multi_runs_single_checks_per_frame_and_cross_checks_per_matching_group() {
        let frames = vec![frame("a", 48), frame("b", 48), frame("c", 48)];
        let ctx = CheckContext::from_frame(&frames[0]);
        let groups = vec![
            group("g1", GroupKind::Redundant, &["a", "b"]),
            group("g2", GroupKind::Balance, &["b", "c"]),
        ];
        let configs = Registry::default_configs();
        let out = Registry::run_multi_with(&configs, &cross(None), &frames, &none(), &groups, &ctx).unwrap();
        assert_eq!(out.per_series.keys().collect::<Vec<_>>(), vec!["a", "b", "c"]);
        assert!(out.groups_skipped.is_empty());
        // The fake check applies to redundant groups only, and names the first member.
        let fake =
            |s: &str| out.per_series[s].findings.iter().filter(|f| f.check_id == "test.fake_cross").count();
        assert_eq!((fake("a"), fake("b"), fake("c")), (1, 0, 0));
        let evidence =
            &out.per_series["a"].findings.iter().find(|f| f.check_id == "test.fake_cross").unwrap().evidence;
        assert_eq!(evidence["group_id"], "g1");
        // Single-series checks ran on every frame, like Registry::run.
        let single = Registry::run(&configs, &frames[2], &ctx).unwrap();
        assert_eq!(out.per_series["c"], single);
    }

    #[test]
    fn run_multi_uses_each_series_profile_like_a_single_run() {
        let frames = vec![frame("a", 96), frame("b", 96)];
        let ctx = CheckContext::from_frame(&frames[0]);
        let profiles: BTreeMap<String, Profile> =
            frames.iter().map(|f| (f.meta.id.clone(), Profile::compute(f))).collect();
        let configs = Registry::default_configs();
        let out = Registry::run_multi(&configs, &frames, &profiles, &[], &ctx).unwrap();
        for f in &frames {
            let single = Registry::run(&configs, f, &ctx.clone().with_profile(profiles[&f.meta.id].clone()));
            assert_eq!(out.per_series[&f.meta.id], single.unwrap());
        }
    }

    #[test]
    fn a_well_group_masks_its_signal_series_before_the_checks_run() {
        let mut sig = frame("sig", 48);
        sig.meta.unit = Some("m3/h".into());
        sig.values[5..9].fill(-2.0); // negative while the well is closed
        let mut other = frame("other", 48);
        other.meta.unit = Some("m3/h".into());
        other.values[5..9].fill(-2.0); // the same negatives, but not a signal of the well
        let mut state = frame("state", 48);
        state
            .values
            .iter_mut()
            .enumerate()
            .for_each(|(i, v)| *v = if (4..=10).contains(&i) { 0.0 } else { 1.0 });
        let frames = vec![sig, other, state];
        let ctx = CheckContext::from_frame(&frames[0]);
        let configs = vec![CheckConfig {
            id: checks::non_negative::ID.into(),
            params: serde_json::Value::Null,
            enabled: true,
        }];
        let negatives = |out: &MultiOutput, id: &str| {
            out.per_series[id].findings.iter().filter(|f| f.check_id == checks::non_negative::ID).count()
        };
        let none: BTreeMap<String, Profile> = BTreeMap::new();
        // Without the group the negative samples are reported on both series.
        let out = Registry::run_multi(&configs, &frames, &none, &[], &ctx).unwrap();
        assert_eq!((negatives(&out, "sig"), negatives(&out, "other")), (1, 1));
        // A well group masks its signal from hour 4 to 10; the series outside it is untouched.
        let well = SeriesGroup {
            id: "well-1".into(),
            name: "Well 3W-1".into(),
            kind: GroupKind::Well,
            members: vec![
                GroupMember { series_id: "sig".into(), role: MemberRole::Signal },
                GroupMember { series_id: "state".into(), role: MemberRole::State },
            ],
            params: serde_json::json!({}),
        };
        let out = Registry::run_multi(&configs, &frames, &none, std::slice::from_ref(&well), &ctx).unwrap();
        assert_eq!((negatives(&out, "sig"), negatives(&out, "other")), (0, 1));
        let share =
            out.per_series["sig"].metrics.iter().find(|m| m.name == "shut_in_fraction").unwrap().value;
        assert!((share - 7.0 / 48.0).abs() < 1e-9, "{share}");
        assert!(out.per_series["other"].metrics.iter().all(|m| m.name != "shut_in_fraction"));
        assert!(out.per_series["state"].metrics.iter().all(|m| m.name != "shut_in_fraction"));
        // A well group with a member that has no data is skipped and masks nothing.
        let mut incomplete = well.clone();
        incomplete.members.push(GroupMember { series_id: "ghost".into(), role: MemberRole::Signal });
        let out = Registry::run_multi(&configs, &frames, &none, &[incomplete], &ctx).unwrap();
        assert_eq!(out.groups_skipped.len(), 1);
        assert_eq!((negatives(&out, "sig"), negatives(&out, "other")), (1, 1));
        assert!(out.per_series["sig"].metrics.iter().all(|m| m.name != "shut_in_fraction"));
        // An absent optional choke/flow member (spec 077) does not stop the mask: the group
        // runs on its required members and its signal is still masked.
        let mut with_choke = well.clone();
        with_choke.members.push(GroupMember { series_id: "choke".into(), role: MemberRole::Choke });
        let out = Registry::run_multi(&configs, &frames, &none, &[with_choke], &ctx).unwrap();
        assert!(out.groups_skipped.is_empty());
        assert_eq!((negatives(&out, "sig"), negatives(&out, "other")), (0, 1));
        let share =
            out.per_series["sig"].metrics.iter().find(|m| m.name == "shut_in_fraction").unwrap().value;
        assert!((share - 7.0 / 48.0).abs() < 1e-9, "{share}");
        // state_max 0.5 keeps the closed zeros as closed, as 0 does; bad params are refused
        // before any check runs, naming the group.
        let mut loose = well.clone();
        loose.params = serde_json::json!({"state_max": 0.5});
        let out = Registry::run_multi(&configs, &frames, &none, &[loose], &ctx).unwrap();
        assert_eq!((negatives(&out, "sig"), negatives(&out, "other")), (0, 1));
        let mut bad = well;
        bad.params = serde_json::json!({"hold": "soon"});
        let err = Registry::run_multi(&configs, &frames, &none, &[bad], &ctx).unwrap_err();
        assert!(matches!(err, Error::InvalidParams { .. }), "{err}");
        assert!(err.to_string().contains("group well-1"), "{err}");
    }

    #[test]
    fn choke_flow_runs_on_a_well_group_and_files_its_finding_on_the_choke() {
        let n = 24usize;
        let ts: Vec<i64> =
            (0..n as i64).map(|i| 1_700_000_000_000_000_000 / HOUR * HOUR + i * HOUR).collect();
        let mk = |id: &str, values: Vec<f64>| {
            SeriesFrame::with_default_quality(SeriesMeta::new(id), ts.clone(), values).unwrap()
        };
        let frames = vec![mk("choke", vec![30.0; n]), mk("flow", vec![0.0; n]), mk("state", vec![1.0; n])];
        let ctx = CheckContext::from_frame(&frames[0]);
        let well = SeriesGroup {
            id: "well-cf".into(),
            name: "Well 3W-1".into(),
            kind: GroupKind::Well,
            members: vec![
                GroupMember { series_id: "choke".into(), role: MemberRole::Choke },
                GroupMember { series_id: "flow".into(), role: MemberRole::Flow },
                GroupMember { series_id: "state".into(), role: MemberRole::State },
            ],
            params: serde_json::json!({}),
        };
        let configs = vec![CheckConfig {
            id: checks::choke_flow::ID.into(),
            params: serde_json::Value::Null,
            enabled: true,
        }];
        let out = Registry::run_multi(&configs, &frames, &none(), std::slice::from_ref(&well), &ctx).unwrap();
        assert_eq!(out.per_series["choke"].findings.len(), 1);
        let f = &out.per_series["choke"].findings[0];
        assert_eq!(f.check_id, checks::choke_flow::ID);
        assert_eq!(
            (f.evidence["group_id"].as_str(), f.evidence["rule"].as_str()),
            (Some("well-cf"), Some("choke_open_no_flow"))
        );
        assert!(out.per_series["flow"].findings.is_empty() && out.per_series["state"].findings.is_empty());
        // The choke and the flow are optional: a well group whose member series have no data
        // still runs (no group skip), and the check is silent on it.
        let mut optional = well.clone();
        optional.members = vec![
            GroupMember { series_id: "sig".into(), role: MemberRole::Signal },
            GroupMember { series_id: "state".into(), role: MemberRole::State },
            GroupMember { series_id: "choke".into(), role: MemberRole::Choke },
            GroupMember { series_id: "flow".into(), role: MemberRole::Flow },
        ];
        let two = vec![mk("sig", vec![1.0; n]), mk("state", vec![1.0; n])];
        let out = Registry::run_multi(&configs, &two, &none(), &[optional], &ctx).unwrap();
        assert!(out.groups_skipped.is_empty());
        assert!(out.per_series.values().all(|o| o.findings.is_empty() && o.skipped.is_empty()));
        // Bad params of the group are refused naming the group before any check runs.
        let mut bad = well;
        bad.params = serde_json::json!({"open_at": 0.0});
        let err = Registry::run_multi(&configs, &frames, &none(), &[bad], &ctx).unwrap_err();
        assert!(matches!(err, Error::InvalidParams { .. }), "{err}");
        assert!(err.to_string().contains("group well-cf"), "{err}");
    }

    #[test]
    fn run_multi_skips_and_reports_groups_with_members_lacking_data() {
        let frames = vec![frame("a", 24), frame("b", 24), frame("empty", 0)];
        let ctx = CheckContext::from_frame(&frames[0]);
        let groups = vec![
            group("g-absent", GroupKind::Redundant, &["a", "x", "y"]),
            group("g-empty", GroupKind::Redundant, &["empty", "b"]),
            group("g-ok", GroupKind::Redundant, &["b", "a"]),
        ];
        let out = Registry::run_multi_with(&[], &cross(None), &frames, &none(), &groups, &ctx).unwrap();
        let skipped: Vec<(&str, Vec<&str>)> = out
            .groups_skipped
            .iter()
            .map(|s| (s.group_id.as_str(), s.missing.iter().map(String::as_str).collect()))
            .collect();
        assert_eq!(skipped, vec![("g-absent", vec!["x", "y"]), ("g-empty", vec!["empty"])]);
        assert!(out.groups_skipped.iter().all(|s| s.reason == "members without data"));
        assert_eq!(out.per_series["b"].findings.len(), 1);
        assert!(out.per_series["a"].findings.is_empty());
    }

    #[test]
    fn run_multi_reports_missing_metadata_on_the_first_member() {
        let frames = vec![frame("a", 24), frame("b", 24)];
        let ctx = CheckContext::from_frame(&frames[0]);
        let checks: Vec<Box<dyn CrossCheck>> = vec![Box::new(Fake { target: None, needs_metadata: true })];
        let groups = vec![group("g", GroupKind::Redundant, &["b", "a"])];
        let out = Registry::run_multi_with(&[], &checks, &frames, &none(), &groups, &ctx).unwrap();
        assert_eq!(out.per_series["b"].skipped, vec![("test.fake_cross".to_string(), "unit".to_string())]);
        assert!(out.per_series["a"].skipped.is_empty());
    }

    #[test]
    fn run_multi_rejects_duplicates_invalid_groups_foreign_series_and_unknown_checks() {
        let ctx = CheckContext::from_frame(&frame("a", 24));
        let twice = vec![frame("a", 24), frame("a", 24)];
        let err = Registry::run_multi_with(&[], &[], &twice, &none(), &[], &ctx).unwrap_err();
        assert!(err.to_string().contains("appears twice"));

        let frames = vec![frame("a", 24), frame("b", 24), frame("c", 24)];
        let lonely = vec![group("g", GroupKind::Redundant, &["a"])];
        let err = Registry::run_multi_with(&[], &[], &frames, &none(), &lonely, &ctx).unwrap_err();
        assert!(matches!(err, Error::InvalidGroup { .. }));

        // A cross check may only name a member of the group it ran on.
        let groups = vec![group("g", GroupKind::Redundant, &["a", "b"])];
        let err =
            Registry::run_multi_with(&[], &cross(Some("c")), &frames, &none(), &groups, &ctx).unwrap_err();
        assert!(err.to_string().contains("not in group g"));

        let unknown =
            vec![CheckConfig { id: "tby.nope".into(), params: serde_json::Value::Null, enabled: true }];
        assert!(matches!(
            Registry::run_multi(&unknown, &frames, &none(), &groups, &ctx),
            Err(Error::UnknownCheck(_))
        ));
    }

    #[test]
    fn the_pv_checks_are_registered_and_irradiance_groups_run_only_their_check() {
        use crate::solar::testutil::sky;
        let (lat, lon) = (48.137, 11.575);
        let t0 = 1_718_841_600_000_000_000 / HOUR * HOUR; // 2024-06-20T00:00Z
        let ts: Vec<i64> = (0..3 * 144).map(|i| t0 + i * HOUR / 6).collect();
        let series = |id: &str, pick: fn((f64, f64, f64)) -> f64, scale: f64| {
            let mut meta = SeriesMeta::new(id);
            meta.unit = Some("W/m2".into());
            (meta.latitude, meta.longitude) = (Some(lat), Some(lon));
            let values = ts.iter().map(|&t| pick(sky(t, lat, lon, 0.4))).collect();
            let mut f = SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap();
            // Two hours before noon of the second day.
            for v in &mut f.values[144 + 54..144 + 66] {
                *v *= scale;
            }
            f
        };
        let frames =
            vec![series("ghi", |s| s.0, 1.0), series("dni", |s| s.1, 1.0), series("dhi", |s| s.2, 1.3)];
        let ctx = CheckContext::from_frame(&frames[0]);
        let groups = vec![
            group("site", GroupKind::Irradiance, &["ghi", "dni", "dhi"]),
            group("twins", GroupKind::Redundant, &["ghi", "dni"]),
            group("meter", GroupKind::Metering, &["ghi", "dni", "dhi"]),
        ];
        let only = |ids: &[&str]| -> Vec<CheckConfig> {
            Registry::default_multi_configs().into_iter().filter(|c| ids.contains(&c.id.as_str())).collect()
        };
        // The consistency check runs on the irradiance group only, and finds the scaled DHI.
        let consistency = checks::irradiance_consistency::ID;
        let out = Registry::run_multi(&only(&[consistency]), &frames, &none(), &groups, &ctx).unwrap();
        let found: Vec<(&str, &serde_json::Value)> = out
            .per_series
            .iter()
            .flat_map(|(id, o)| o.findings.iter().map(move |f| (id.as_str(), &f.evidence["group_id"])))
            .collect();
        assert_eq!(found, vec![("ghi", &serde_json::json!("site"))]);
        // No other cross check takes the kind.
        let others: Vec<&str> =
            Registry::cross_builtin_ids().iter().copied().filter(|id| *id != consistency).collect();
        for id in Registry::cross_builtin_ids() {
            let check = Registry::build_cross(id, &serde_json::Value::Null).unwrap();
            assert_eq!(check.kinds().contains(&GroupKind::Irradiance), *id == consistency, "{id}");
        }
        let out = Registry::run_multi(&only(&others), &frames, &none(), &groups[..1], &ctx).unwrap();
        assert!(out.per_series.values().all(|o| o.findings.is_empty() && o.skipped.is_empty()));
        // The two single-series checks are built by id, with dimension and severity.
        let limits = Registry::build(checks::irradiance_limits::ID, &serde_json::Value::Null).unwrap();
        let shift = Registry::build(checks::time_shift::ID, &serde_json::Value::Null).unwrap();
        use crate::finding::{Dimension, Severity};
        assert_eq!((limits.dimension(), limits.default_severity()), (Dimension::Validity, Severity::High));
        assert_eq!((shift.dimension(), shift.default_severity()), (Dimension::Integrity, Severity::Critical));
        let cross = Registry::build_cross(consistency, &serde_json::Value::Null).unwrap();
        assert_eq!((cross.dimension(), cross.default_severity()), (Dimension::Consistency, Severity::Medium));
        // A default run of a series that is neither reports both as skipped, with the reason.
        let out = Registry::run(&Registry::default_configs(), &frame("t", 48), &ctx).unwrap();
        let reason = |id: &str| out.skipped.iter().find(|s| s.0 == id).map(|s| s.1.as_str());
        assert_eq!(reason(checks::irradiance_limits::ID), Some("not an irradiance series"));
        assert_eq!(reason(checks::time_shift::ID), Some("not a PV or irradiance series"));
        // The defaults are the spec's.
        assert_eq!(
            Registry::defaults(checks::irradiance_limits::ID).unwrap(),
            serde_json::json!({
                "component": null, "night_zenith": 95.0, "night_max": 6.0, "rare": false,
                "min_duration": "30m", "severity": "high",
            })
        );
        assert_eq!(
            Registry::defaults(consistency).unwrap(),
            serde_json::json!({
                "sum_tolerance": 0.08, "sum_tolerance_low_sun": 0.15, "diffuse_ratio_max": 1.05,
                "diffuse_ratio_max_low_sun": 1.1, "min_irradiance": 50.0, "min_duration": "30m",
                "severity": "medium",
            })
        );
        assert_eq!(
            Registry::defaults(checks::time_shift::ID).unwrap(),
            serde_json::json!({
                "shift_min": "30m", "zscore_cutoff": 2.0, "threshold": 0.05, "min_days": 5,
                "penalty": 3.0, "severity": "critical",
            })
        );
    }

    #[test]
    fn the_plant_checks_are_registered_and_turbine_groups_run_only_their_check() {
        // A turbine on a cubic curve, with an hour without power at 8 m/s on the second day.
        let t0 = 1_704_067_200_000_000_000 / HOUR * HOUR; // 2024-01-01T00:00Z
        let ts: Vec<i64> = (0..6 * 144).map(|i| t0 + i * HOUR / 6).collect();
        let tau = std::f64::consts::TAU;
        let mut wind: Vec<f64> = (0..ts.len()).map(|i| 8.5 + 5.5 * (tau * i as f64 / 97.0).sin()).collect();
        wind[200..206].fill(8.0);
        let mut power: Vec<f64> =
            wind.iter().map(|w| 2000.0 * ((w - 3.0) / 9.0).clamp(0.0, 1.0).powi(3)).collect();
        power[200..206].fill(0.0);
        let series = |id: &str, unit: &str, values: Vec<f64>| {
            let mut meta = SeriesMeta::new(id);
            meta.unit = Some(unit.into());
            SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap()
        };
        let frames = vec![series("p", "kW", power), series("w", "m/s", wind)];
        let ctx = CheckContext::from_frame(&frames[0]);
        let groups = vec![
            group("wt", GroupKind::Turbine, &["p", "w"]),
            group("twins", GroupKind::Redundant, &["p", "w"]),
            group("pair", GroupKind::Related, &["p", "w"]),
        ];
        let only = |ids: &[&str]| -> Vec<CheckConfig> {
            Registry::default_multi_configs().into_iter().filter(|c| ids.contains(&c.id.as_str())).collect()
        };
        // The power-curve check runs on the turbine group only, and finds the stop.
        let curve = checks::power_curve_outlier::ID;
        let icing = checks::wind_icing::ID;
        let log = checks::event_log::ID;
        let out = Registry::run_multi(&only(&[curve]), &frames, &none(), &groups, &ctx).unwrap();
        let found: Vec<(&str, &serde_json::Value, &serde_json::Value)> = out
            .per_series
            .iter()
            .flat_map(|(id, o)| {
                o.findings.iter().map(move |f| (id.as_str(), &f.evidence["group_id"], &f.evidence["rule"]))
            })
            .collect();
        assert_eq!(found, vec![("p", &serde_json::json!("wt"), &serde_json::json!("stopped"))]);
        // Its metrics are filed under the power series.
        assert!(out.per_series["p"].metrics.iter().any(|m| m.name == "stopped_minutes" && m.value == 60.0));
        assert!(out.per_series["w"].metrics.is_empty());
        // No other cross check takes the kind, and these three take no other.
        let others: Vec<&str> = Registry::cross_builtin_ids()
            .iter()
            .copied()
            .filter(|id| *id != curve && *id != icing && *id != log)
            .collect();
        for id in Registry::cross_builtin_ids() {
            let check = Registry::build_cross(id, &serde_json::Value::Null).unwrap();
            assert_eq!(check.kinds().contains(&GroupKind::Turbine), [curve, icing, log].contains(id), "{id}");
        }
        let check = Registry::build_cross(curve, &serde_json::Value::Null).unwrap();
        assert_eq!(check.kinds(), &[GroupKind::Turbine]);
        let out = Registry::run_multi(&only(&others), &frames, &none(), &groups[..1], &ctx).unwrap();
        assert!(out.per_series.values().all(|o| o.findings.is_empty() && o.skipped.is_empty()));
        // The icing check needs the temperature member: a turbine group without one is skipped.
        let out = Registry::run_multi(&only(&[icing]), &frames, &none(), &groups, &ctx).unwrap();
        assert_eq!(
            out.per_series["p"].skipped,
            vec![(icing.to_string(), "no temperature series in the group".to_string())]
        );
        // Both members are required: without the wind speed the group is skipped and reported.
        let out = Registry::run_multi(&only(&[curve]), &frames[..1], &none(), &groups[..1], &ctx).unwrap();
        assert_eq!(out.groups_skipped.len(), 1);
        assert_eq!(out.groups_skipped[0].missing, vec!["w".to_string()]);
        // A member in another unit: the skip is filed under the group's first member.
        let mut other = frames.clone();
        other[1].meta.unit = Some("km/h".into());
        let out = Registry::run_multi(&only(&[curve]), &other, &none(), &groups[..1], &ctx).unwrap();
        assert_eq!(
            out.per_series["p"].skipped,
            vec![(curve.to_string(), "w is in km/h, not m/s".to_string())]
        );
        // Both checks are built by id, with dimension and severity.
        use crate::finding::{Dimension, Severity};
        let clipping = Registry::build(checks::pv_clipping::ID, &serde_json::Value::Null).unwrap();
        assert_eq!(
            (clipping.dimension(), clipping.default_severity()),
            (Dimension::Plausibility, Severity::Low)
        );
        assert_eq!(
            (check.dimension(), check.default_severity()),
            (Dimension::Plausibility, Severity::Medium)
        );
        // A default run reports the clipping check as skipped with its reason: on a series that
        // is no power series, and on a power series without a capacity.
        let out = Registry::run(&Registry::default_configs(), &frame("t", 48), &ctx).unwrap();
        let reason =
            |out: &CheckOutput, id: &str| out.skipped.iter().find(|s| s.0 == id).map(|s| s.1.clone());
        assert_eq!(reason(&out, checks::pv_clipping::ID).as_deref(), Some("not a power series"));
        let out = Registry::run(&Registry::default_configs(), &frames[0], &ctx).unwrap();
        assert_eq!(reason(&out, checks::pv_clipping::ID).as_deref(), Some("ac_capacity"));
        // The defaults.
        assert_eq!(
            Registry::defaults(checks::pv_clipping::ID).unwrap(),
            serde_json::json!({
                "slope_max": 0.0001, "power_min": 0.75, "power_quantile": 0.995, "min_flat": "1h",
                "margin": 0.01, "min_duration": "30m", "min_days": 10, "severity": "low",
            })
        );
        assert_eq!(
            Registry::defaults(curve).unwrap(),
            serde_json::json!({
                "k": 3.0, "bin_width": 0.5, "min_bin": 20, "zero_power": 0.01, "min_duration": "30m",
                "severity": "medium", "iec_filter": false, "ref_air_density": 1.225,
                "sector_centre": 0.0, "sector_width": 0.0, "status_ok": [0],
            })
        );
        // Spec 065: the wind-speed limits and the icing signature.
        assert_eq!(
            Registry::defaults(checks::wind_speed_limits::ID).unwrap(),
            serde_json::json!({"min": -0.5, "max": 60.0, "min_duration": "30m", "severity": "high"})
        );
        assert_eq!(
            Registry::defaults(icing).unwrap(),
            serde_json::json!({
                "temp_max": 0.0, "zero_power": 0.01, "derate": 0.25, "bin_width": 0.5,
                "min_bin": 20, "min_duration": "2h", "severity": "medium",
            })
        );
        let limits = Registry::build(checks::wind_speed_limits::ID, &serde_json::Value::Null).unwrap();
        assert_eq!((limits.dimension(), limits.default_severity()), (Dimension::Validity, Severity::High));
        let icing_check = Registry::build_cross(icing, &serde_json::Value::Null).unwrap();
        assert_eq!(
            (icing_check.dimension(), icing_check.default_severity()),
            (Dimension::Plausibility, Severity::Medium)
        );
    }

    #[test]
    fn statistics_groups_run_only_the_statistics_channels_check() {
        // Ten-minute wind speed with its minimum channel; on the second day the minimum is
        // above the mean for half an hour.
        let t0 = 1_704_067_200_000_000_000 / HOUR * HOUR;
        let step = HOUR / 6;
        let ts: Vec<i64> = (0..4 * 144).map(|i| t0 + i * step).collect();
        let mean: Vec<f64> =
            ts.iter().enumerate().map(|(i, _)| 7.0 + 2.0 * (i as f64 / 23.0).sin()).collect();
        let mut min: Vec<f64> = mean.iter().map(|m| m - 0.5).collect();
        for k in 300..303 {
            min[k] = mean[k] + 0.5;
        }
        let series = |id: &str, values: Vec<f64>| {
            let mut meta = SeriesMeta::new(id);
            meta.unit = Some("m/s".into());
            SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap()
        };
        let frames = vec![series("ws", mean), series("ws-min", min), series("other", vec![1.0; ts.len()])];
        let ctx = CheckContext::from_frame(&frames[0]);
        let stats_group = SeriesGroup {
            id: "stats".into(),
            name: "Statistics".into(),
            kind: GroupKind::Statistics,
            members: vec![
                GroupMember { series_id: "ws".into(), role: MemberRole::Mean },
                GroupMember { series_id: "ws-min".into(), role: MemberRole::Min },
            ],
            params: serde_json::Value::Null,
        };
        let related = SeriesGroup {
            id: "twins".into(),
            name: "Twins".into(),
            kind: GroupKind::Related,
            members: vec![
                GroupMember { series_id: "ws".into(), role: MemberRole::Member },
                GroupMember { series_id: "other".into(), role: MemberRole::Member },
            ],
            params: serde_json::Value::Null,
        };
        let groups = vec![stats_group.clone(), related];
        let only = |ids: &[&str]| -> Vec<CheckConfig> {
            Registry::default_multi_configs().into_iter().filter(|c| ids.contains(&c.id.as_str())).collect()
        };
        let stats = checks::statistics_channels::ID;
        // The check runs on the statistics group only, and files the finding on the min series.
        let out = Registry::run_multi(&only(&[stats]), &frames, &none(), &groups, &ctx).unwrap();
        let found: Vec<(&str, &serde_json::Value, &serde_json::Value)> = out
            .per_series
            .iter()
            .flat_map(|(id, o)| {
                o.findings.iter().map(move |f| (id.as_str(), &f.evidence["group_id"], &f.evidence["rule"]))
            })
            .collect();
        assert_eq!(
            found,
            vec![("ws-min", &serde_json::json!("stats"), &serde_json::json!("min_above_mean"))]
        );
        for id in Registry::cross_builtin_ids() {
            let check = Registry::build_cross(id, &serde_json::Value::Null).unwrap();
            assert_eq!(check.kinds().contains(&GroupKind::Statistics), *id == stats, "{id}");
        }
        let check = Registry::build_cross(stats, &serde_json::Value::Null).unwrap();
        assert_eq!(check.kinds(), &[GroupKind::Statistics]);
        assert_eq!(
            Registry::defaults(stats).unwrap(),
            serde_json::json!({"tolerance": 0.001, "min_duration": "", "severity": "medium"})
        );
        // The mean is required: a statistics group without its frame is skipped and reported.
        let out = Registry::run_multi(&only(&[stats]), &frames[1..], &none(), &groups[..1], &ctx).unwrap();
        assert_eq!(out.groups_skipped.len(), 1);
        assert_eq!(out.groups_skipped[0].missing, vec!["ws".to_string()]);
    }

    #[test]
    fn an_optional_member_without_data_does_not_stop_the_rules_that_do_not_need_it() {
        use crate::solar::testutil::sky;
        let (lat, lon) = (48.137, 11.575);
        let t0 = 1_718_841_600_000_000_000 / HOUR * HOUR; // 2024-06-20T00:00Z
        let ts: Vec<i64> = (0..3 * 144).map(|i| t0 + i * HOUR / 6).collect();
        let series = |id: &str, pick: fn((f64, f64, f64)) -> f64, scale: f64| {
            let mut meta = SeriesMeta::new(id);
            meta.unit = Some("W/m2".into());
            (meta.latitude, meta.longitude) = (Some(lat), Some(lon));
            let values = ts.iter().map(|&t| pick(sky(t, lat, lon, 0.9))).collect();
            let mut f = SeriesFrame::with_default_quality(meta, ts.clone(), values).unwrap();
            for v in &mut f.values[144 + 54..144 + 66] {
                *v *= scale;
            }
            f
        };
        let (ghi, dni, dhi) =
            (series("ghi", |s| s.0, 1.0), series("dni", |s| s.1, 1.0), series("dhi", |s| s.2, 1.3));
        let none_of =
            |f: &SeriesFrame| SeriesFrame::with_default_quality(f.meta.clone(), vec![], vec![]).unwrap();
        let site = vec![group("site", GroupKind::Irradiance, &["ghi", "dni", "dhi"])];
        let configs: Vec<CheckConfig> = Registry::default_multi_configs()
            .into_iter()
            .filter(|c| Registry::cross_builtin_ids().contains(&c.id.as_str()))
            .collect();
        let rules = |frames: &[SeriesFrame]| {
            let ctx = CheckContext::from_frame(&frames[0]);
            let out = Registry::run_multi(&configs, frames, &none(), &site, &ctx).unwrap();
            let found: Vec<String> = out
                .per_series
                .get("ghi")
                .map(|o| {
                    o.findings.iter().map(|f| f.evidence["rule"].as_str().unwrap().to_string()).collect()
                })
                .unwrap_or_default();
            (found, out.groups_skipped)
        };
        // All three with data: both rules.
        let (found, skipped) = rules(&[ghi.clone(), dni.clone(), dhi.clone()]);
        assert_eq!(
            (found, skipped.len()),
            (vec!["component_sum".to_string(), "diffuse_ratio".to_string()], 0)
        );
        // DNI declared and empty, or not among the frames at all: the diffuse rule runs, and
        // the group is not skipped.
        for frames in [vec![ghi.clone(), none_of(&dni), dhi.clone()], vec![ghi.clone(), dhi.clone()]] {
            let (found, skipped) = rules(&frames);
            assert_eq!((found, skipped.len()), (vec!["diffuse_ratio".to_string()], 0));
        }
        // DHI without data: the group runs and has nothing to compare.
        let (found, skipped) = rules(&[ghi.clone(), dni.clone(), none_of(&dhi)]);
        assert!(found.is_empty() && skipped.is_empty());
        // GHI is required: without it the group is skipped and reported as before, with every
        // member that lacks data.
        let (found, skipped) = rules(&[dni.clone(), dhi.clone()]);
        assert!(found.is_empty());
        assert_eq!(skipped.len(), 1);
        assert_eq!(
            (skipped[0].reason.as_str(), &skipped[0].missing),
            ("members without data", &vec!["ghi".to_string()])
        );
        let (_, skipped) = rules(&[none_of(&ghi), none_of(&dni), dhi.clone()]);
        assert_eq!(skipped[0].missing, vec!["ghi".to_string(), "dni".to_string()]);

        // A meter: the interval series is required, the register and the reactive series are not.
        let meter = vec![group("meter", GroupKind::Metering, &["kwh", "reg", "kvarh"])];
        let half_hours: Vec<i64> = (0..96).map(|i| t0 + i * HOUR / 2).collect();
        let energy = |id: &str, unit: &str, value: f64| {
            let mut meta = SeriesMeta::new(id);
            meta.unit = Some(unit.into());
            SeriesFrame::with_default_quality(meta, half_hours.clone(), vec![value; 96]).unwrap()
        };
        let (mut kwh, mut kvarh) = (energy("kwh", "kWh", 3.0), energy("kvarh", "kvarh", 1.0));
        (kwh.values[40], kvarh.values[40]) = (0.0, 9.0);
        let reactive = checks::reactive_without_active::ID;
        let run = |frames: &[SeriesFrame]| {
            let ctx = CheckContext::from_frame(&frames[0]);
            let out = Registry::run_multi(&configs, frames, &none(), &meter, &ctx).unwrap();
            let found: Vec<String> =
                out.per_series.values().flat_map(|o| &o.findings).map(|f| f.check_id.clone()).collect();
            (found, out.groups_skipped)
        };
        // No register (absent, or declared and empty): the reactive rule still runs.
        for frames in [
            vec![kwh.clone(), kvarh.clone()],
            vec![kwh.clone(), none_of(&energy("reg", "kWh", 0.0)), kvarh.clone()],
        ] {
            let (found, skipped) = run(&frames);
            assert_eq!((found, skipped.len()), (vec![reactive.to_string()], 0));
        }
        // Neither optional member: the group runs and reports nothing.
        let (found, skipped) = run(std::slice::from_ref(&kwh));
        assert!(found.is_empty() && skipped.is_empty());
        // No interval series: skipped.
        let (found, skipped) = run(std::slice::from_ref(&kvarh));
        assert!(found.is_empty());
        assert_eq!(skipped[0].missing, vec!["kwh".to_string(), "reg".to_string()]);

        // The other kinds need every member, as before.
        for kind in [GroupKind::Related, GroupKind::Redundant, GroupKind::Balance, GroupKind::Turbine] {
            let groups = vec![group("g", kind, &["a", "b"])];
            let frames = vec![frame("a", 48)];
            let ctx = CheckContext::from_frame(&frames[0]);
            let out = Registry::run_multi(&configs, &frames, &none(), &groups, &ctx).unwrap();
            assert_eq!(out.groups_skipped.len(), 1, "{kind:?}");
            assert_eq!(out.groups_skipped[0].missing, vec!["b".to_string()]);
        }
    }

    #[test]
    fn validate_refuses_the_values_the_energy_checks_refuse_at_run_time() {
        let cfg = |id: &str, params: serde_json::Value| CheckConfig { id: id.into(), params, enabled: true };
        // Values that deserialize and that each check refuses whatever the series or group.
        for (id, params, message) in [
            ("energy.pv.clipping", serde_json::json!({"margin": 1}), "margin must be"),
            ("energy.pv.clipping", serde_json::json!({"slope_max": 0}), "slope_max must be"),
            ("energy.pv.clipping", serde_json::json!({"min_flat": "soon"}), "cannot parse duration"),
            ("energy.pv.clipping", serde_json::json!({"min_days": 0}), "min_days must be"),
            ("energy.wind.power_curve_outlier", serde_json::json!({"k": 0}), "k must be"),
            ("energy.wind.power_curve_outlier", serde_json::json!({"bin_width": -1}), "bin_width must be"),
            ("energy.wind.power_curve_outlier", serde_json::json!({"min_bin": 0}), "min_bin must be"),
            ("energy.wind.power_curve_outlier", serde_json::json!({"zero_power": 1}), "zero_power must be"),
            (
                "energy.wind.power_curve_outlier",
                serde_json::json!({"min_duration": "soon"}),
                "cannot parse duration",
            ),
            (
                "energy.metering.usage_plausibility",
                serde_json::json!({"zeros_quantile": 0}),
                "zeros_quantile",
            ),
            ("energy.metering.usage_plausibility", serde_json::json!({"recent": "1h"}), "recent must be"),
            ("energy.metering.register_reconciliation", serde_json::json!({"pct": -1}), "pct must be"),
            ("energy.metering.register_reconciliation", serde_json::json!({"period": "x"}), "cannot parse"),
            (
                "energy.metering.reactive_without_active",
                serde_json::json!({"reactive_pulses": -1}),
                "reactive_pulses must be",
            ),
            (
                "energy.metering.reactive_without_active",
                serde_json::json!({"min_duration": "soon"}),
                "cannot parse duration",
            ),
            ("energy.pv.irradiance_limits", serde_json::json!({"night_zenith": 200}), "night_zenith must be"),
            ("energy.pv.irradiance_limits", serde_json::json!({"night_max": -1}), "night_max must be"),
            ("energy.pv.irradiance_consistency", serde_json::json!({"sum_tolerance": -0.1}), "sum_tolerance"),
            (
                "energy.pv.irradiance_consistency",
                serde_json::json!({"diffuse_ratio_max": 0}),
                "diffuse_ratio_max must be",
            ),
            ("energy.pv.time_shift", serde_json::json!({"threshold": 1}), "threshold must be"),
            ("energy.pv.time_shift", serde_json::json!({"shift_min": "0m"}), "shift_min must be"),
        ] {
            let err = Registry::validate(&[cfg(id, params.clone())]).unwrap_err();
            assert!(
                matches!(err, Error::InvalidParams { ref check, .. } if check == id)
                    && err.to_string().contains(message),
                "{id} {params}: {err}"
            );
            // Disabled, the check is validated all the same.
            let mut off = cfg(id, params);
            off.enabled = false;
            assert!(Registry::validate(&[off]).is_err());
        }
        // Values at the edge of what each check takes still build, as do null and empty params.
        for (id, params) in [
            ("energy.pv.clipping", serde_json::json!({"margin": 0.5})),
            ("energy.pv.clipping", serde_json::json!({"margin": 0, "power_quantile": 1, "min_duration": ""})),
            ("energy.wind.power_curve_outlier", serde_json::json!({"k": 0.1, "zero_power": 0, "min_bin": 1})),
            ("energy.wind.power_curve_outlier", serde_json::json!({"min_duration": ""})),
            ("energy.metering.usage_plausibility", serde_json::json!({"zeros_quantile": 1, "recent": "1d"})),
            ("energy.metering.register_reconciliation", serde_json::json!({"pct": 0, "period": ""})),
            ("energy.metering.reactive_without_active", serde_json::json!({"reactive_pulses": 0})),
            ("energy.pv.irradiance_limits", serde_json::json!({"night_zenith": 180, "min_duration": ""})),
            ("energy.pv.irradiance_consistency", serde_json::json!({"sum_tolerance": 0})),
            ("energy.pv.time_shift", serde_json::json!({"threshold": 0.5, "penalty": 0})),
            ("energy.pv.clipping", serde_json::Value::Null),
            ("energy.wind.power_curve_outlier", serde_json::json!({})),
        ] {
            Registry::validate(&[cfg(id, params.clone())]).unwrap_or_else(|e| panic!("{id} {params}: {e}"));
        }
        // A run with such a configuration fails as it did, before any frame is read.
        let frames = vec![frame("a", 24)];
        let ctx = CheckContext::from_frame(&frames[0]);
        let bad = [cfg("energy.pv.clipping", serde_json::json!({"margin": 1}))];
        assert!(matches!(Registry::run(&bad, &frames[0], &ctx), Err(Error::InvalidParams { .. })));
        let bad = [cfg("energy.wind.power_curve_outlier", serde_json::json!({"k": 0}))];
        assert!(matches!(
            Registry::run_multi(&bad, &frames, &none(), &[], &ctx),
            Err(Error::InvalidParams { .. })
        ));
    }

    #[test]
    fn series_configs_replace_the_single_series_checks_of_their_series() {
        let frames = vec![frame("a", 48), frame("b", 48), frame("c", 48)];
        let ctx = CheckContext::from_frame(&frames[0]);
        let cfg = |id: &str, params: serde_json::Value| CheckConfig { id: id.into(), params, enabled: true };
        // The frames' values run from 20 to 43: a limit of 30 is exceeded, one of 100 is not.
        let range = |max: f64| cfg(checks::physical_range::ID, serde_json::json!({"min": 0.0, "max": max}));
        let configs = vec![range(30.0)];
        let mut off = range(30.0);
        off.enabled = false;
        let per_series = BTreeMap::from([
            ("a".to_string(), vec![range(100.0)]),
            // A disabled check in an entry does not run, and the suite-wide one does not either.
            ("c".to_string(), vec![off]),
        ]);
        let run = |per: &BTreeMap<String, Vec<CheckConfig>>| {
            Registry::run_multi_per_series(&configs, per, &frames, &none(), &[], &ctx).unwrap()
        };
        let out = run(&per_series);
        let found = |s: &str| out.per_series[s].findings.len();
        assert_eq!(found("a"), 0);
        assert!(found("b") > 0);
        assert!(out.per_series["b"].findings.iter().all(|f| f.check_id == checks::physical_range::ID));
        assert_eq!(found("c"), 0);
        // An empty entry runs no single-series check.
        let nothing = run(&BTreeMap::from([("b".to_string(), vec![])]));
        assert_eq!(nothing.per_series["b"], CheckOutput::default());
        assert!(!nothing.per_series["a"].findings.is_empty());
        // `b` has no entry: it is checked as a run without entries checks it.
        let plain = Registry::run_multi(&configs, &frames, &none(), &[], &ctx).unwrap();
        assert_eq!(out.per_series["b"], plain.per_series["b"]);
        assert_eq!(run(&BTreeMap::new()), plain);
        // An entry is run like a single run with those checks.
        let single = Registry::run(&per_series["a"], &frames[0], &ctx).unwrap();
        assert_eq!(out.per_series["a"], single);

        // Cross-series checks come from `configs` whatever the entries say.
        let redundant = checks::redundant_disagreement::ID;
        let mut shifted = frame("b", 48);
        shifted.values.iter_mut().for_each(|v| *v += 50.0);
        let frames = vec![frame("a", 48), shifted];
        let groups = vec![group("g", GroupKind::Redundant, &["a", "b"])];
        let with_cross = vec![cfg(redundant, serde_json::json!({"tolerance": 1.0}))];
        let entries = BTreeMap::from([("a".to_string(), vec![]), ("b".to_string(), vec![])]);
        let out = Registry::run_multi_per_series(&with_cross, &entries, &frames, &none(), &groups, &ctx);
        let out = out.unwrap();
        let found: Vec<&str> =
            out.per_series.values().flat_map(|o| &o.findings).map(|f| f.check_id.as_str()).collect();
        assert!(!found.is_empty() && found.iter().all(|id| *id == redundant), "{found:?}");
    }

    #[test]
    fn series_configs_refuse_unknown_series_and_cross_checks() {
        let frames = vec![frame("a", 24), frame("b", 24)];
        let ctx = CheckContext::from_frame(&frames[0]);
        let cfg =
            |id: &str, enabled: bool| CheckConfig { id: id.into(), params: serde_json::Value::Null, enabled };
        let run = |per: BTreeMap<String, Vec<CheckConfig>>| {
            Registry::run_multi_per_series(&Registry::default_configs(), &per, &frames, &none(), &[], &ctx)
        };
        let err = run(BTreeMap::from([("z".to_string(), vec![cfg("tby.spikes", true)])])).unwrap_err();
        assert!(matches!(err, Error::InvalidFrame(_)), "{err}");
        assert!(err.to_string().contains("series z"), "{err}");
        // An empty entry for a series that was not given is refused too.
        assert!(run(BTreeMap::from([("z".to_string(), vec![])])).is_err());

        for enabled in [true, false] {
            for id in Registry::cross_builtin_ids() {
                let err = run(BTreeMap::from([("a".to_string(), vec![cfg(id, enabled)])])).unwrap_err();
                assert!(matches!(err, Error::InvalidParams { .. }), "{id}: {err}");
                assert!(err.to_string().contains("per series"), "{err}");
            }
        }
        // An unknown single-series check in an entry fails the run as one in `configs` does.
        let err = run(BTreeMap::from([("a".to_string(), vec![cfg("tby.nope", true)])])).unwrap_err();
        assert!(matches!(err, Error::UnknownCheck(_)), "{err}");
        assert!(run(BTreeMap::from([("a".to_string(), vec![cfg("tby.spikes", true)])])).is_ok());
    }

    #[test]
    fn default_multi_configs_cover_single_and_cross_checks() {
        let ids: Vec<String> = Registry::default_multi_configs().into_iter().map(|c| c.id).collect();
        let expected: Vec<&str> =
            Registry::builtin_ids().iter().chain(Registry::cross_builtin_ids()).copied().collect();
        assert_eq!(ids, expected);
    }

    fn extra(check_id: &str, fraction: f64, window: Window) -> ExtraFinding {
        ExtraFinding {
            check_id: check_id.into(),
            dimension: Dimension::Plausibility,
            severity: Severity::Medium,
            window,
            affected_fraction: fraction,
            summary: "from a plugin".into(),
            evidence: serde_json::json!({"share": fraction}),
        }
    }

    #[test]
    fn extra_findings_join_the_score() {
        let frames = vec![frame("a", 48), frame("b", 48)];
        let window = Window::new(frames[0].ts[0], frames[0].ts[47] + HOUR);
        let ctx = CheckContext { now_ns: window.end - 1, window, profile: None, shut_in: None };
        let mut out = Registry::run_multi(&[], &frames, &none(), &[], &ctx).unwrap();
        let scorer = crate::score::Scorer::default();
        let before = scorer.score_window("a", &out.per_series["a"].findings, window);
        assert_eq!(before.overall, 100.0);

        let given = BTreeMap::from([("a".to_string(), vec![extra("plugin.example.round", 0.5, window)])]);
        out.add_extra(&given).unwrap();
        let found = &out.per_series["a"].findings;
        assert_eq!(found.len(), 1);
        assert_eq!((found[0].check_id.as_str(), found[0].series_id.as_str()), ("plugin.example.round", "a"));
        // Built like a built-in finding: medium weighs 0.3, half the window is affected.
        assert!((found[0].score_impact - 0.15).abs() < 1e-12);
        assert_eq!(found[0].evidence["share"], 0.5);
        let after = scorer.score_window("a", found, window);
        assert_eq!(after.n_findings, 1);
        assert!((after.dimensions[&Dimension::Plausibility] - 85.0).abs() < 1e-9);
        assert!(after.overall < before.overall);
        // The other series is untouched.
        assert!(out.per_series["b"].findings.is_empty());
    }

    #[test]
    fn extra_findings_refuse_foreign_ids_and_series() {
        let frames = vec![frame("a", 48)];
        let window = Window::new(frames[0].ts[0], frames[0].ts[47] + HOUR);
        let ctx = CheckContext { now_ns: window.end - 1, window, profile: None, shut_in: None };
        let run = || Registry::run_multi(&[], &frames, &none(), &[], &ctx).unwrap();
        let one = |series: &str, f: ExtraFinding| BTreeMap::from([(series.to_string(), vec![f])]);

        for id in ["tby.spikes", "plugin.", "Plugin.x.y", ""] {
            let mut out = run();
            let err = out.add_extra(&one("a", extra(id, 0.5, window))).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }), "{id}: {err}");
            assert!(out.per_series["a"].findings.is_empty());
        }
        let mut out = run();
        let err = out.add_extra(&one("z", extra("plugin.p.c", 0.5, window))).unwrap_err();
        assert!(err.to_string().contains("not in this run"), "{err}");

        // A refused entry leaves the valid ones before it out as well.
        let mut out = run();
        let mixed = BTreeMap::from([(
            "a".to_string(),
            vec![extra("plugin.p.c", 0.5, window), extra("plugin.p.c", f64::NAN, window)],
        )]);
        assert!(out.add_extra(&mixed).is_err());
        assert!(out.per_series["a"].findings.is_empty());
        for bad in [extra("plugin.p.c", 1.5, window), extra("plugin.p.c", 0.5, Window::new(5, 5))] {
            assert!(run().add_extra(&one("a", bad)).is_err());
        }
    }
}

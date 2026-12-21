//! Repair operations (ADR-0010, spec 034): each takes a raw frame and a window and returns a
//! new frame plus the [`Lineage`] of what it changed. The raw frame is only read.
//!
//! An operation touches samples inside the half-open window only; everything outside comes
//! back as it was. A sample is a hole when its value is not finite or its quality is not
//! usable (bad or uncertain); the imputing operations fill holes and missing timestamps and
//! mark what they fill as estimated.

mod clear_sky;
mod fill;
mod kalman;
mod lineage;
mod ops;
mod power_curve;
mod reference;
mod seasonal;

pub use clear_sky::{MAX_LEVEL, MIN_CLEAR_SKY, MIN_DAY_SHARE};
pub use kalman::CONTEXT_STEPS;
pub use lineage::{Action, Lineage, LineageRange};

use crate::error::{Error, Result};
use crate::finding::Window;
use crate::frame::SeriesFrame;
use crate::quality::Quality;
use crate::time::NS_PER_DAY;
use serde::{Deserialize, Serialize};

/// Most samples one operation may add. A stray far timestamp would otherwise ask an imputer
/// for a sample every second across years. What cannot be estimated is not counted, and is
/// skipped without being visited.
pub const MAX_ADDED: usize = 5_000_000;

/// Which of several samples that share a timestamp `dedupe` keeps.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum Keep {
    /// The first in the order of the frame.
    #[default]
    First,
    /// The last in the order of the frame.
    Last,
    /// One sample with the mean of the usable, finite values.
    Mean,
}

fn default_days() -> usize {
    4
}

fn one_year() -> usize {
    1
}

/// Most years `impute.previous_year` looks back.
pub const MAX_YEARS: usize = 4;

/// Most steps one `impute.precedence` may have.
pub const MAX_STEPS: usize = 8;

fn default_periods() -> usize {
    4
}

fn default_period() -> i64 {
    NS_PER_DAY
}

fn default_bin_width() -> f64 {
    0.5
}

fn default_min_bin() -> usize {
    5
}

/// What an operation may need beyond the series itself. The default holds nothing.
#[derive(Debug, Clone, Copy, Default)]
pub struct Context<'a> {
    /// The wind speed at the turbine whose power is repaired, sorted by time
    /// (`impute.power_curve`).
    pub wind_speed: Option<&'a SeriesFrame>,
}

/// A repair operation with its parameters. In JSON the method is the tag:
/// `{"method": "clamp", "min": 0.0}`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields, tag = "method")]
pub enum Op {
    /// Every sample in the window becomes a null of bad quality.
    // A struct variant: serde ignores further fields of a unit variant, and an operation
    // refuses parameters it does not know.
    #[serde(rename = "mask")]
    Mask {},
    /// Values below `min` become `min`, values above `max` become `max`, as estimated. A
    /// bound that is not given is the series' physical limit.
    #[serde(rename = "clamp")]
    Clamp {
        #[serde(default)]
        min: Option<f64>,
        #[serde(default)]
        max: Option<f64>,
    },
    /// Of the samples that share a timestamp, one stays.
    #[serde(rename = "dedupe")]
    Dedupe {
        #[serde(default)]
        keep: Keep,
    },
    /// Holes and missing timestamps get the value on the line between the usable samples
    /// around them. With `max_gap_ns`, only when those two are at most that far apart.
    #[serde(rename = "impute.linear")]
    ImputeLinear {
        #[serde(default)]
        max_gap_ns: Option<i64>,
    },
    /// Holes and missing timestamps get the mean of the usable samples at the same time of
    /// day on up to `days` days before and after (the same weekday with `same_weekday`).
    #[serde(rename = "impute.like_day")]
    ImputeLikeDay {
        #[serde(default = "default_days")]
        days: usize,
        #[serde(default)]
        same_weekday: bool,
    },
    /// Holes and missing timestamps get the series' rhythm: the mean of the usable samples a
    /// whole number of `period_ns` away, up to `periods` before and after, shifted to the
    /// level the series has at the edges of the gap.
    #[serde(rename = "impute.seasonal")]
    ImputeSeasonal {
        #[serde(default = "default_period")]
        period_ns: i64,
        #[serde(default = "default_periods")]
        periods: usize,
    },
    /// Holes and missing timestamps between two usable samples get the level a Kalman
    /// smoother estimates from the samples around the window. With `period_ns` the rhythm is
    /// taken out first and added back (`periods` as for `impute.seasonal`); with `max_gap_ns`
    /// only between samples at most that far apart.
    #[serde(rename = "impute.kalman")]
    ImputeKalman {
        #[serde(default)]
        period_ns: Option<i64>,
        #[serde(default = "default_periods")]
        periods: usize,
        #[serde(default)]
        max_gap_ns: Option<i64>,
    },
    /// Holes and missing timestamps of a PV plant's power (or of an irradiance) get the
    /// clear-sky curve of the site, scaled by what the series gave at the same solar time on
    /// up to `days` days before and after and by what it gave on the rest of the same day
    /// (spec 066). The series needs a location.
    #[serde(rename = "impute.clear_sky")]
    ImputeClearSky {
        #[serde(default = "default_days")]
        days: usize,
    },
    /// Holes and missing timestamps of a turbine's power get the turbine's own power curve at
    /// the wind speed there: the median power per wind-speed bin of `bin_width` m/s that has
    /// at least `min_bin` pairs (spec 066). Needs [`Context::wind_speed`].
    #[serde(rename = "impute.power_curve")]
    ImputePowerCurve {
        #[serde(default = "default_bin_width")]
        bin_width: f64,
        #[serde(default = "default_min_bin")]
        min_bin: usize,
    },
    /// Holes and missing timestamps become zero.
    #[serde(rename = "impute.zero")]
    ImputeZero {},
    /// Holes and missing timestamps get the usable sample at the same time of day on the
    /// same date one to `years` calendar years earlier (29 February becomes 28 February in
    /// a year without one), or the mean of the years that have one.
    #[serde(rename = "impute.previous_year")]
    ImputePreviousYear {
        #[serde(default = "one_year")]
        years: usize,
    },
    /// The imputing operations in order: each fills the holes and missing timestamps the
    /// earlier ones left, and none builds on what an earlier one wrote.
    #[serde(rename = "impute.precedence")]
    ImputePrecedence { steps: Vec<Op> },
    /// The whole bins of `grid_ns` inside the window become one sample each, at the start of
    /// the bin, with the mean of the bin's usable, finite samples.
    #[serde(rename = "align.resample")]
    AlignResample { grid_ns: i64 },
    /// Every finite value `v` becomes `scale · v + offset`; qualities stay.
    #[serde(rename = "transform.affine")]
    TransformAffine {
        #[serde(default = "one")]
        scale: f64,
        #[serde(default)]
        offset: f64,
    },
}

fn one() -> f64 {
    1.0
}

impl Op {
    /// The method's name, as corrections store it.
    pub fn method(&self) -> &'static str {
        match self {
            Op::Mask {} => "mask",
            Op::Clamp { .. } => "clamp",
            Op::Dedupe { .. } => "dedupe",
            Op::ImputeLinear { .. } => "impute.linear",
            Op::ImputeLikeDay { .. } => "impute.like_day",
            Op::ImputeSeasonal { .. } => "impute.seasonal",
            Op::ImputeKalman { .. } => "impute.kalman",
            Op::ImputeClearSky { .. } => "impute.clear_sky",
            Op::ImputePowerCurve { .. } => "impute.power_curve",
            Op::ImputeZero {} => "impute.zero",
            Op::ImputePreviousYear { .. } => "impute.previous_year",
            Op::ImputePrecedence { .. } => "impute.precedence",
            Op::AlignResample { .. } => "align.resample",
            Op::TransformAffine { .. } => "transform.affine",
        }
    }

    /// Whether the operation fills holes and missing timestamps (and so may be a step of
    /// `impute.precedence`).
    pub fn is_imputing(&self) -> bool {
        matches!(
            self,
            Op::ImputeLinear { .. }
                | Op::ImputeLikeDay { .. }
                | Op::ImputeSeasonal { .. }
                | Op::ImputeKalman { .. }
                | Op::ImputeClearSky { .. }
                | Op::ImputePowerCurve { .. }
                | Op::ImputeZero {}
                | Op::ImputePreviousYear { .. }
        )
    }
}

/// The names of all methods, in the order of ADR-0010.
pub const METHODS: [&str; 14] = [
    "mask",
    "clamp",
    "dedupe",
    "impute.linear",
    "impute.like_day",
    "impute.seasonal",
    "impute.kalman",
    "impute.clear_sky",
    "impute.power_curve",
    "impute.zero",
    "impute.previous_year",
    "impute.precedence",
    "align.resample",
    "transform.affine",
];

/// What one step of an `impute.precedence` wrote.
#[derive(Debug, Clone, PartialEq)]
pub struct StepFill {
    /// The step's method.
    pub method: &'static str,
    /// How many samples the step wrote (changed or added). Zero when it filled nothing.
    pub filled: usize,
}

/// The result of a repair.
#[derive(Debug, Clone, PartialEq)]
pub struct Repaired {
    /// The method that ran.
    pub method: &'static str,
    /// The repaired series: the raw samples outside the window, the operation's inside.
    pub frame: SeriesFrame,
    /// Every sample that differs from the raw frame.
    pub lineage: Lineage,
    /// Holes and missing timestamps an imputing operation had to leave as they were: no
    /// usable neighbour, a gap above `max_gap_ns`, or no reference day or period.
    pub unrepaired: usize,
    /// For `impute.precedence`, what each step wrote, in the order of its steps; empty for
    /// every other operation.
    pub steps: Vec<StepFill>,
}

/// The samples an operation puts in place of the window's, and how many it could not repair.
#[derive(Debug, Default)]
pub(crate) struct Patch {
    pub ts: Vec<i64>,
    pub values: Vec<f64>,
    pub quality: Vec<Quality>,
    pub unrepaired: usize,
    /// Samples the operation adds (timestamps the frame did not have); rows it keeps or
    /// changes are not counted against [`MAX_ADDED`].
    pub added: usize,
}

impl Patch {
    pub(crate) fn push(&mut self, ts: i64, value: f64, quality: Quality) {
        self.ts.push(ts);
        self.values.push(value);
        self.quality.push(quality);
    }
}

pub(crate) fn invalid(reason: impl Into<String>) -> Error {
    Error::InvalidParams { check: "repair".into(), reason: reason.into() }
}

/// Whether a sample counts as a measurement an imputer may build on.
pub(crate) fn usable(value: f64, quality: Quality) -> bool {
    value.is_finite() && quality.is_usable()
}

/// Apply `op` to the samples of `raw` inside `window`, with nothing but the series itself:
/// [`repair_with`] and an empty [`Context`].
pub fn repair(raw: &SeriesFrame, window: Window, op: &Op) -> Result<Repaired> {
    repair_with(raw, window, op, &Context::default())
}

/// Apply `op` to the samples of `raw` inside `window`; `context` holds what the operation
/// needs beyond the series.
///
/// `raw` must be sorted by time (samples that share a timestamp keep their order) and is not
/// changed. The repaired frame carries no ingest times.
///
/// Errors: an unsorted frame, a window that does not end after its start, parameters the
/// operation cannot use, a context the operation needs and does not find, or an operation
/// that would add more than [`MAX_ADDED`] samples.
pub fn repair_with(raw: &SeriesFrame, window: Window, op: &Op, context: &Context) -> Result<Repaired> {
    if !raw.is_sorted() {
        return Err(invalid("the frame must be sorted by time"));
    }
    if window.end <= window.start {
        return Err(invalid("the window must end after it starts"));
    }
    if let Op::ImputePrecedence { steps } = op {
        return precedence(raw, window, steps, context);
    }
    let lo = raw.ts.partition_point(|&t| t < window.start);
    let hi = raw.ts.partition_point(|&t| t < window.end);
    let known = fill::Usable::of(raw);
    let patch = match op {
        Op::Mask {} => ops::mask(raw, lo, hi),
        Op::Clamp { min, max } => ops::clamp(raw, lo, hi, *min, *max)?,
        Op::Dedupe { keep } => ops::dedupe(raw, lo, hi, *keep),
        Op::TransformAffine { scale, offset } => ops::affine(raw, lo, hi, *scale, *offset)?,
        Op::AlignResample { grid_ns } => ops::resample(raw, lo, hi, window, *grid_ns)?,
        imputing => step(raw, lo, hi, window, imputing, &known, context)?,
    };
    joined(raw, lo, hi, op.method(), patch, Vec::new())
}

/// The patch one imputing operation makes on `raw` inside the window, building on the usable
/// samples of `known` only.
fn step(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    window: Window,
    op: &Op,
    known: &fill::Usable,
    context: &Context,
) -> Result<Patch> {
    match op {
        Op::ImputeLinear { max_gap_ns } => fill::linear(raw, lo, hi, window, *max_gap_ns, known),
        Op::ImputeLikeDay { days, same_weekday } => {
            fill::like_day(raw, lo, hi, window, *days, *same_weekday, known)
        }
        Op::ImputeSeasonal { period_ns, periods } => {
            seasonal::seasonal(raw, lo, hi, window, *period_ns, *periods, known)
        }
        Op::ImputeKalman { period_ns, periods, max_gap_ns } => {
            let params = kalman::Params { period_ns: *period_ns, periods: *periods, max_gap_ns: *max_gap_ns };
            kalman::kalman(raw, lo, hi, window, params, known)
        }
        Op::ImputeClearSky { days } => clear_sky::clear_sky(raw, lo, hi, window, *days, known),
        Op::ImputePowerCurve { bin_width, min_bin } => {
            let params = power_curve::Params { bin_width: *bin_width, min_bin: *min_bin };
            power_curve::power_curve(raw, lo, hi, window, params, known, context.wind_speed)
        }
        Op::ImputeZero {} => fill::zero(raw, lo, hi, window),
        Op::ImputePreviousYear { years } => fill::previous_year(raw, lo, hi, window, *years, known),
        other => Err(invalid(format!("{} is not an imputing operation", other.method()))),
    }
}

/// `raw` with the samples of `[lo, hi)` replaced by the patch, its lineage against `raw`.
fn joined(
    raw: &SeriesFrame,
    lo: usize,
    hi: usize,
    method: &'static str,
    patch: Patch,
    steps: Vec<StepFill>,
) -> Result<Repaired> {
    let ts = [&raw.ts[..lo], &patch.ts, &raw.ts[hi..]].concat();
    let values = [&raw.values[..lo], &patch.values[..], &raw.values[hi..]].concat();
    let quality = [&raw.quality[..lo], &patch.quality[..], &raw.quality[hi..]].concat();
    let frame = SeriesFrame::new(raw.meta.clone(), ts, values, quality)?;
    let lineage = Lineage::diff(raw, &frame);
    Ok(Repaired { method, frame, lineage, unrepaired: patch.unrepaired, steps })
}

/// The steps in order: each fills the holes and missing timestamps the earlier ones left.
/// What a step may build on is the usable samples of the frame as it came in, never what an
/// earlier step wrote ("never estimate from estimates").
fn precedence(raw: &SeriesFrame, window: Window, steps: &[Op], context: &Context) -> Result<Repaired> {
    if steps.is_empty() {
        return Err(invalid("impute.precedence: at least one step is required"));
    }
    if steps.len() > MAX_STEPS {
        return Err(invalid(format!("impute.precedence: at most {MAX_STEPS} steps")));
    }
    if let Some(bad) = steps.iter().find(|s| !s.is_imputing()) {
        return Err(invalid(format!("impute.precedence: {} is not an imputing operation", bad.method())));
    }
    let known = fill::Usable::of(raw);
    let mut current = raw.clone();
    let mut filled = Vec::with_capacity(steps.len());
    let mut added = 0usize;
    for op in steps {
        let lo = current.ts.partition_point(|&t| t < window.start);
        let hi = current.ts.partition_point(|&t| t < window.end);
        let patch = step(&current, lo, hi, window, op, &known, context)?;
        let next = joined(&current, lo, hi, op.method(), patch, Vec::new())?;
        // `MAX_ADDED` bounds the samples one operation adds, not one step of a precedence.
        added = added.saturating_add(next.lineage.count(Action::Added));
        if added > MAX_ADDED {
            return Err(invalid(format!("the operation would add more than {MAX_ADDED} samples")));
        }
        filled.push(StepFill { method: op.method(), filled: next.lineage.len() });
        current = next.frame;
    }
    let lo = current.ts.partition_point(|&t| t < window.start);
    let hi = current.ts.partition_point(|&t| t < window.end);
    let unrepaired = fill::unrepaired_left(&current, lo, hi, window)?;
    let lineage = Lineage::diff(raw, &current);
    Ok(Repaired { method: "impute.precedence", frame: current, lineage, unrepaired, steps: filled })
}

#[cfg(test)]
mod tests;

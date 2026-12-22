//! Series groups and cross-series checks (spec 008).
//!
//! A [`SeriesGroup`] names series that belong together and how: `related` (they usually move
//! together), `redundant` (they measure the same quantity), `balance` (inputs minus outputs
//! should close within a loss band), `metering` (the interval, register and reactive series
//! of one meter; ADR-0021), `irradiance` (the global, direct and diffuse irradiance of one
//! site; ADR-0022), `turbine` (the power of a wind turbine and the wind speed at it;
//! ADR-0023), `reference` (a plant's irradiance sensor and a reference measurement of the
//! same quantity; spec 067) or `statistics` (the mean of a signal and its minimum, maximum
//! and standard deviation channels; spec 071, ADR-0028). A [`CrossCheck`] runs on the frames
//! of one group; the
//! registry runs every cross check whose [`CrossCheck::kinds`] include the group's kind.
//!
//! Cross-series findings are attached to one member series (the suspect when the check can
//! tell, otherwise the group's first member) and always carry `group_id`, `group_name` and
//! `members` in their evidence, so the stored finding shape stays stable (ADR-0013).

use crate::checks::{CheckContext, CheckOutput};
use crate::error::{Error, Result};
use crate::finding::{Dimension, Severity, Window};
use crate::frame::SeriesFrame;
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use std::collections::HashSet;

/// Smallest and largest number of members a group may have.
pub const MIN_MEMBERS: usize = 2;
pub const MAX_MEMBERS: usize = 32;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum GroupKind {
    Related,
    Redundant,
    Balance,
    Metering,
    Irradiance,
    Turbine,
    Reference,
    /// The mean of a signal and its minimum, maximum and standard deviation channels
    /// (spec 071, ADR-0028).
    Statistics,
    /// The signals of one well and the state series that says whether it is shut in
    /// (spec 073, ADR-0030).
    Well,
    /// A meter's proving history: the meter factor of each proving and, optionally, the
    /// lowest and highest factor of the proving's runs (spec 082, ADR-0032).
    Proving,
    /// The alarm state series of one operator area: each member one alarm point, active
    /// above a threshold (spec 082, ADR-0032).
    Alarm,
}

impl GroupKind {
    pub fn as_str(self) -> &'static str {
        match self {
            GroupKind::Related => "related",
            GroupKind::Redundant => "redundant",
            GroupKind::Balance => "balance",
            GroupKind::Metering => "metering",
            GroupKind::Irradiance => "irradiance",
            GroupKind::Turbine => "turbine",
            GroupKind::Reference => "reference",
            GroupKind::Statistics => "statistics",
            GroupKind::Well => "well",
            GroupKind::Proving => "proving",
            GroupKind::Alarm => "alarm",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum MemberRole {
    #[default]
    Member,
    Input,
    Output,
    /// Energy per interval of a meter (`metering` groups).
    Interval,
    /// Cumulative register reads of a meter.
    Register,
    /// Reactive energy per interval of a meter.
    Reactive,
    /// Global horizontal irradiance of a site (`irradiance` groups).
    Ghi,
    /// Direct normal irradiance of a site.
    Dni,
    /// Diffuse horizontal irradiance of a site.
    Dhi,
    /// Active power of a wind turbine (`turbine` groups), or of a PV plant (`reference`
    /// groups, optional, spec 068).
    Power,
    /// Wind speed at the turbine.
    #[serde(rename = "wind_speed")]
    WindSpeed,
    /// Ambient temperature at the turbine, in °C (optional, spec 065).
    Temperature,
    /// Air pressure at the turbine, optional (`turbine` groups, spec 069).
    #[serde(rename = "air_pressure")]
    AirPressure,
    /// Wind direction at the turbine, degrees from north, optional (spec 069).
    #[serde(rename = "wind_direction")]
    WindDirection,
    /// Status code of the turbine's samples, optional (spec 069).
    Status,
    /// The turbine controller's event log: sparse event codes at their own timestamps,
    /// optional (spec 072).
    #[serde(rename = "event_log")]
    EventLog,
    /// The plant's own irradiance sensor (`reference` groups, spec 067).
    Plant,
    /// The reference irradiance measurement of the same quantity (`reference` groups).
    Reference,
    /// The mean of a signal (`statistics` groups; spec 071).
    Mean,
    /// The minimum of each interval of the mean (`statistics` groups).
    Min,
    /// The maximum of each interval of the mean (`statistics` groups).
    Max,
    /// The standard deviation of each interval of the mean (`statistics` groups).
    Std,
    /// A measured signal of a well that the state companion masks (`well` groups, spec 073).
    Signal,
    /// The shut-in state of a well: 0 is closed, 1 open (`well` groups, spec 073).
    State,
    /// The opening of a well's choke, in % (`well` groups, optional, spec 077).
    Choke,
    /// The flow a well's choke controls, gas-lift or production flow (`well` groups,
    /// optional, spec 077).
    Flow,
    /// The meter factor of one proving (`proving` groups, spec 082).
    Factor,
}

impl MemberRole {
    pub fn as_str(self) -> &'static str {
        match self {
            MemberRole::Member => "member",
            MemberRole::Input => "input",
            MemberRole::Output => "output",
            MemberRole::Interval => "interval",
            MemberRole::Register => "register",
            MemberRole::Reactive => "reactive",
            MemberRole::Ghi => "ghi",
            MemberRole::Dni => "dni",
            MemberRole::Dhi => "dhi",
            MemberRole::Power => "power",
            MemberRole::WindSpeed => "wind_speed",
            MemberRole::Temperature => "temperature",
            MemberRole::AirPressure => "air_pressure",
            MemberRole::WindDirection => "wind_direction",
            MemberRole::Status => "status",
            MemberRole::EventLog => "event_log",
            MemberRole::Plant => "plant",
            MemberRole::Reference => "reference",
            MemberRole::Mean => "mean",
            MemberRole::Min => "min",
            MemberRole::Max => "max",
            MemberRole::Std => "std",
            MemberRole::Signal => "signal",
            MemberRole::State => "state",
            MemberRole::Choke => "choke",
            MemberRole::Flow => "flow",
            MemberRole::Factor => "factor",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GroupMember {
    pub series_id: String,
    #[serde(default)]
    pub role: MemberRole,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SeriesGroup {
    pub id: String,
    pub name: String,
    pub kind: GroupKind,
    pub members: Vec<GroupMember>,
    /// Check parameters for this group (e.g. a balance's loss band); an object or null.
    #[serde(default)]
    pub params: serde_json::Value,
}

impl SeriesGroup {
    /// Member series ids in declaration order.
    pub fn member_ids(&self) -> impl Iterator<Item = &str> {
        self.members.iter().map(|m| m.series_id.as_str())
    }

    /// Structural rules shared by the API, the bindings and the CLI: 2–32 distinct members;
    /// `related` and `redundant` members all have role `member`; a `balance` has at least one
    /// input and one output and no other role; a `metering` group has exactly one `interval`,
    /// at most one `register` and at most one `reactive` and no other role; an `irradiance`
    /// group has exactly one `ghi`, at most one `dni` and at most one `dhi` and no other role;
    /// a `turbine` group has exactly one `power`, one `wind_speed` and at most one each of
    /// `temperature`, `air_pressure`, `wind_direction`, `status` and `event_log` and no other
    /// role; a `reference` group has exactly one `plant` and one `reference` and at most one
    /// `power` and no other role; a `statistics` group has exactly one `mean` and at most one
    /// each of `min`, `max` and `std`, at least one of them, and no other role; a `well` group
    /// has exactly one `state`, any number of `signal`s and at most one `choke` and one `flow`
    /// and no other role; `params` is an
    /// object or null.
    pub fn validate(&self) -> Result<()> {
        let bad = |reason: String| Err(Error::InvalidGroup { group: self.id.clone(), reason });
        let n = self.members.len();
        if !(MIN_MEMBERS..=MAX_MEMBERS).contains(&n) {
            return bad(format!("needs {MIN_MEMBERS} to {MAX_MEMBERS} members, has {n}"));
        }
        let mut seen = HashSet::new();
        if let Some(dup) = self.members.iter().find(|m| !seen.insert(m.series_id.as_str())) {
            return bad(format!("series {} is listed twice", dup.series_id));
        }
        let count = |role: MemberRole| self.members.iter().filter(|m| m.role == role).count();
        match self.kind {
            GroupKind::Related | GroupKind::Redundant if count(MemberRole::Member) != n => {
                return bad(format!("{} groups take role `member` only", self.kind.as_str()));
            }
            GroupKind::Balance if count(MemberRole::Input) + count(MemberRole::Output) != n => {
                return bad("balance groups take roles `input` and `output` only".into());
            }
            GroupKind::Balance if count(MemberRole::Input) == 0 || count(MemberRole::Output) == 0 => {
                return bad("balance groups need at least one input and one output".into());
            }
            GroupKind::Metering
                if count(MemberRole::Interval)
                    + count(MemberRole::Register)
                    + count(MemberRole::Reactive)
                    != n =>
            {
                return bad("metering groups take roles `interval`, `register` and `reactive` only".into());
            }
            GroupKind::Metering if count(MemberRole::Interval) != 1 => {
                return bad("metering groups need exactly one interval series".into());
            }
            GroupKind::Metering if count(MemberRole::Register) > 1 || count(MemberRole::Reactive) > 1 => {
                return bad("metering groups take at most one register and one reactive series".into());
            }
            GroupKind::Irradiance
                if count(MemberRole::Ghi) + count(MemberRole::Dni) + count(MemberRole::Dhi) != n =>
            {
                return bad("irradiance groups take roles `ghi`, `dni` and `dhi` only".into());
            }
            GroupKind::Irradiance if count(MemberRole::Ghi) != 1 => {
                return bad("irradiance groups need exactly one ghi series".into());
            }
            GroupKind::Irradiance if count(MemberRole::Dni) > 1 || count(MemberRole::Dhi) > 1 => {
                return bad("irradiance groups take at most one dni and one dhi series".into());
            }
            GroupKind::Turbine
                if count(MemberRole::Power)
                    + count(MemberRole::WindSpeed)
                    + count(MemberRole::Temperature)
                    + count(MemberRole::AirPressure)
                    + count(MemberRole::WindDirection)
                    + count(MemberRole::Status)
                    + count(MemberRole::EventLog)
                    != n =>
            {
                return bad(
                    "turbine groups take roles `power`, `wind_speed`, `temperature`, `air_pressure`, \
                     `wind_direction`, `status` and `event_log` only"
                        .into(),
                );
            }
            GroupKind::Turbine if count(MemberRole::Power) != 1 || count(MemberRole::WindSpeed) != 1 => {
                return bad("turbine groups need exactly one power and one wind_speed series".into());
            }
            GroupKind::Turbine => {
                for role in [
                    MemberRole::Temperature,
                    MemberRole::AirPressure,
                    MemberRole::WindDirection,
                    MemberRole::Status,
                    MemberRole::EventLog,
                ] {
                    if count(role) > 1 {
                        return bad(format!("turbine groups take at most one {} series", role.as_str()));
                    }
                }
            }
            GroupKind::Reference
                if count(MemberRole::Plant) + count(MemberRole::Reference) + count(MemberRole::Power)
                    != n =>
            {
                return bad("reference groups take roles `plant`, `reference` and `power` only".into());
            }
            GroupKind::Reference if count(MemberRole::Plant) != 1 || count(MemberRole::Reference) != 1 => {
                return bad("reference groups need exactly one plant and one reference series".into());
            }
            GroupKind::Reference if count(MemberRole::Power) > 1 => {
                return bad("reference groups take at most one power series".into());
            }
            GroupKind::Statistics
                if count(MemberRole::Mean)
                    + count(MemberRole::Min)
                    + count(MemberRole::Max)
                    + count(MemberRole::Std)
                    != n =>
            {
                return bad("statistics groups take roles `mean`, `min`, `max` and `std` only".into());
            }
            GroupKind::Statistics if count(MemberRole::Mean) != 1 => {
                return bad("statistics groups need exactly one mean series".into());
            }
            GroupKind::Statistics
                if count(MemberRole::Min) > 1 || count(MemberRole::Max) > 1 || count(MemberRole::Std) > 1 =>
            {
                return bad("statistics groups take at most one min, one max and one std series".into());
            }
            GroupKind::Well
                if count(MemberRole::Signal)
                    + count(MemberRole::State)
                    + count(MemberRole::Choke)
                    + count(MemberRole::Flow)
                    != n =>
            {
                return bad("well groups take roles `signal`, `state`, `choke` and `flow` only".into());
            }
            GroupKind::Well if count(MemberRole::State) != 1 => {
                return bad("well groups need exactly one state series".into());
            }
            GroupKind::Well if count(MemberRole::Choke) > 1 || count(MemberRole::Flow) > 1 => {
                return bad("well groups take at most one choke and one flow series".into());
            }
            GroupKind::Proving
                if count(MemberRole::Factor) + count(MemberRole::Min) + count(MemberRole::Max) != n =>
            {
                return bad("proving groups take roles `factor`, `min` and `max` only".into());
            }
            GroupKind::Proving
                if count(MemberRole::Factor) != 1
                    || count(MemberRole::Min) != 1
                    || count(MemberRole::Max) != 1 =>
            {
                return bad("proving groups need exactly one factor, one min and one max series".into());
            }
            GroupKind::Alarm if count(MemberRole::Member) != n => {
                return bad("alarm groups take role `member` only".into());
            }
            _ => {}
        }
        if !(self.params.is_null() || self.params.is_object()) {
            return bad("params must be a JSON object".into());
        }
        Ok(())
    }

    /// Whether a member with `role` is optional in this kind of group: the group is judged
    /// also when such a member has no data, by the rules that do not need it. A meter's
    /// register and reactive series are, a site's direct and diffuse irradiance, a turbine's
    /// ambient temperature, air pressure, wind direction and status and its event log, a
    /// reference group's power and a well's choke and flow; every member of the other kinds
    /// is required, a turbine's
    /// power and wind speed among them.
    pub fn is_optional(&self, role: MemberRole) -> bool {
        matches!(
            (self.kind, role),
            (GroupKind::Metering, MemberRole::Register | MemberRole::Reactive)
                | (GroupKind::Irradiance, MemberRole::Dni | MemberRole::Dhi)
                | (
                    GroupKind::Turbine,
                    MemberRole::Temperature
                        | MemberRole::AirPressure
                        | MemberRole::WindDirection
                        | MemberRole::Status
                        | MemberRole::EventLog
                )
                | (GroupKind::Reference, MemberRole::Power)
                | (GroupKind::Statistics, MemberRole::Min | MemberRole::Max | MemberRole::Std)
                | (GroupKind::Well, MemberRole::Choke | MemberRole::Flow)
        )
    }

    /// The evidence keys every cross-series finding carries (spec 008).
    pub fn evidence_base(&self) -> serde_json::Map<String, serde_json::Value> {
        let mut m = serde_json::Map::new();
        m.insert("group_id".into(), self.id.clone().into());
        m.insert("group_name".into(), self.name.clone().into());
        m.insert("members".into(), self.member_ids().collect::<Vec<_>>().into());
        m
    }
}

/// A cross check's params with the group's `params` on top, key by key. Keys the check does
/// not know (another check's params) are ignored; a value of the wrong type is
/// `InvalidParams` naming the group.
pub fn with_group_params<T: Serialize + DeserializeOwned>(
    check: &T,
    id: &str,
    group: &SeriesGroup,
) -> Result<T> {
    let mut merged = serde_json::to_value(check)?;
    if let (Some(base), Some(over)) = (merged.as_object_mut(), group.params.as_object()) {
        for (k, v) in over {
            if base.contains_key(k) {
                base.insert(k.clone(), v.clone());
            }
        }
    }
    serde_json::from_value(merged)
        .map_err(|e| Error::InvalidParams { check: id.into(), reason: format!("group {}: {e}", group.id) })
}

/// An `InvalidParams` error of a check's own validation, naming the group whose params (on
/// top of the check's) were refused. Other errors pass unchanged.
pub fn in_group(group: &SeriesGroup) -> impl Fn(Error) -> Error + '_ {
    move |e| match e {
        Error::InvalidParams { check, reason } => {
            Error::InvalidParams { check, reason: format!("group {}: {reason}", group.id) }
        }
        other => other,
    }
}

/// A metering group's own parameters (ADR-0021): `multiplier` (register units × multiplier =
/// the interval series' unit, default 1) and `rollover` (the value at which the register
/// starts again at 0, default none). Both must be numbers above 0.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct MeterParams {
    pub multiplier: f64,
    pub rollover: Option<f64>,
}

/// Read [`MeterParams`] from a group's `params`; a value out of range is `InvalidParams`.
pub fn meter_params(id: &str, group: &SeriesGroup) -> Result<MeterParams> {
    let invalid = |reason: &str| Error::InvalidParams {
        check: id.into(),
        reason: format!("group {}: {reason}", group.id),
    };
    let positive = |key: &str| -> Result<Option<f64>> {
        match group.params.get(key) {
            None | Some(serde_json::Value::Null) => Ok(None),
            Some(v) => match v.as_f64().filter(|x| x.is_finite() && *x > 0.0) {
                Some(x) => Ok(Some(x)),
                None => Err(invalid(&format!("{key} must be a number above 0"))),
            },
        }
    };
    Ok(MeterParams { multiplier: positive("multiplier")?.unwrap_or(1.0), rollover: positive("rollover")? })
}

/// A turbine group's own parameters (ADR-0023): `rated_power` in the power series' unit
/// (default: the largest usable power in the frame), and the wind speeds between which the
/// turbine produces, `cut_in` (default 3 m/s) and `cut_out` (default 25 m/s).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct TurbineParams {
    pub rated_power: Option<f64>,
    pub cut_in: f64,
    pub cut_out: f64,
}

/// Read [`TurbineParams`] from a group's `params`: `rated_power` must be a number above 0,
/// `cut_in` one of 0 or more and `cut_out` one above `cut_in`; else `InvalidParams`.
pub fn turbine_params(id: &str, group: &SeriesGroup) -> Result<TurbineParams> {
    let invalid = |reason: String| Error::InvalidParams {
        check: id.into(),
        reason: format!("group {}: {reason}", group.id),
    };
    let number = |key: &str, above_zero: bool| -> Result<Option<f64>> {
        match group.params.get(key) {
            None | Some(serde_json::Value::Null) => Ok(None),
            Some(v) => match v.as_f64().filter(|x| x.is_finite() && (*x > 0.0 || (!above_zero && *x == 0.0)))
            {
                Some(x) => Ok(Some(x)),
                None if above_zero => Err(invalid(format!("{key} must be a number above 0"))),
                None => Err(invalid(format!("{key} must be a number of 0 or more"))),
            },
        }
    };
    let params = TurbineParams {
        rated_power: number("rated_power", true)?,
        cut_in: number("cut_in", false)?.unwrap_or(3.0),
        cut_out: number("cut_out", false)?.unwrap_or(25.0),
    };
    if params.cut_out <= params.cut_in {
        return Err(invalid("cut_out must be above cut_in".into()));
    }
    Ok(params)
}

/// The check name of a well group's own parameter errors (spec 073).
pub const WELL_CHECK_ID: &str = "well_state";

/// A well group's own parameters (ADR-0030, spec 073): `state_max`, the state value at or
/// below which the well is closed in (default 0), and `hold`, how long one state sample holds
/// when the state series stops reporting (default 5m). A state sample at or below `state_max`
/// masks the group's signals until the next usable state sample or the end of `hold`,
/// whichever comes first.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct WellParams {
    pub state_max: f64,
    pub hold_ns: i64,
}

/// Read [`WellParams`] from a group's `params`: `state_max` a finite number, `hold` a
/// positive duration; else `InvalidParams` naming the group.
pub fn well_params(id: &str, group: &SeriesGroup) -> Result<WellParams> {
    let invalid = |reason: String| Error::InvalidParams {
        check: id.into(),
        reason: format!("group {}: {reason}", group.id),
    };
    let state_max = match group.params.get("state_max") {
        None | Some(serde_json::Value::Null) => 0.0,
        Some(v) => v
            .as_f64()
            .filter(|x| x.is_finite())
            .ok_or_else(|| invalid("state_max must be a finite number".into()))?,
    };
    let hold_ns = match group.params.get("hold") {
        None | Some(serde_json::Value::Null) => 5 * 60 * 1_000_000_000,
        Some(serde_json::Value::String(s)) => {
            crate::time::parse_duration(s).filter(|ns| *ns > 0).ok_or_else(|| {
                invalid(format!("hold: cannot parse duration `{s}` (use e.g. 90s, 15m, 2h, 1d)"))
            })?
        }
        Some(_) => return Err(invalid("hold: cannot parse duration (use e.g. 90s, 15m, 2h, 1d)".into())),
    };
    Ok(WellParams { state_max, hold_ns })
}

/// The frame of the first member with `role`, if the group has one with data. `frames` holds
/// the group's members in declaration order. An optional member ([`SeriesGroup::is_optional`])
/// without a row that could count (a finite value whose quality is not bad) is absent: the
/// registry hands such a member without data to the checks as an empty frame. A required
/// member is returned as it is, also when none of its rows could count.
pub fn member_with_role<'a>(
    frames: &[&'a SeriesFrame],
    group: &SeriesGroup,
    role: MemberRole,
) -> Option<&'a SeriesFrame> {
    let has_rows = |f: &&SeriesFrame| {
        f.values.iter().zip(&f.quality).any(|(v, q)| v.is_finite() && *q != crate::quality::Quality::Bad)
    };
    let frame = group.members.iter().position(|m| m.role == role).and_then(|i| frames.get(i).copied());
    if group.is_optional(role) {
        frame.filter(has_rows)
    } else {
        frame
    }
}

/// A group the registry did not run, and why (feeds `stats.groups_skipped`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GroupSkip {
    pub group_id: String,
    pub reason: String,
    /// Member series without data in the window.
    pub missing: Vec<String>,
}

/// A check over the aligned members of one group. Like [`crate::Check`] it is pure.
pub trait CrossCheck: Send + Sync {
    fn id(&self) -> &'static str;
    fn dimension(&self) -> Dimension;
    fn default_severity(&self) -> Severity;
    /// Group kinds this check applies to.
    fn kinds(&self) -> &'static [GroupKind];
    /// `frames` holds the group's members in declaration order, each with data.
    fn run(&self, frames: &[&SeriesFrame], group: &SeriesGroup, ctx: &CheckContext) -> Result<CheckOutput>;
}

/// A member's display name: its metadata name, else its id.
pub fn member_name(f: &SeriesFrame) -> &str {
    f.meta.name.as_deref().unwrap_or(&f.meta.id)
}

/// A number for a summary: three significant digits, no trailing zeros.
pub fn num(x: f64) -> String {
    if x == 0.0 || !x.is_finite() {
        return format!("{x}"); // log10 of 0 is -inf and would overflow the digit count
    }
    let digits = (2 - x.abs().log10().floor() as i32).clamp(0, 6) as usize;
    let s = format!("{x:.digits$}");
    if s.contains('.') {
        s.trim_end_matches('0').trim_end_matches('.').to_string()
    } else {
        s
    }
}

/// One episode of flagged bins: its window and the indices of the flagged bins it covers.
#[derive(Debug, Clone, PartialEq)]
pub struct Episode {
    pub window: Window,
    pub bins: Vec<usize>,
}

/// Episodes from per-bin flags on an alignment grid. `ts` holds the start of each bin that
/// counted (sorted; bins that did not count are absent, which breaks a run). Runs of
/// consecutive flagged bins shorter than `min_duration` are dropped first, then the remaining
/// runs merge when the gap between them is shorter than `min_duration`.
pub fn episodes(ts: &[i64], flagged: &[bool], grid_ns: i64, min_duration: i64) -> Vec<Episode> {
    let mut runs: Vec<(usize, usize)> = Vec::new(); // [s, e) into `ts`
    let mut i = 0;
    while i < ts.len() {
        if !flagged[i] {
            i += 1;
            continue;
        }
        let s = i;
        while i + 1 < ts.len() && flagged[i + 1] && ts[i + 1].saturating_sub(ts[i]) == grid_ns {
            i += 1;
        }
        runs.push((s, i + 1));
        i += 1;
    }
    let span = |(s, e): (usize, usize)| Window::new(ts[s], ts[e - 1].saturating_add(grid_ns));
    let mut out: Vec<Episode> = Vec::new();
    for run in runs.into_iter().filter(|&r| span(r).duration() >= min_duration) {
        let w = span(run);
        match out.last_mut() {
            Some(ep) if w.start.saturating_sub(ep.window.end) < min_duration => {
                ep.window = Window::new(ep.window.start, w.end);
                ep.bins.extend(run.0..run.1);
            }
            _ => out.push(Episode { window: w, bins: (run.0..run.1).collect() }),
        }
    }
    out
}

/// Runs of flagged bins that follow each other on the grid, each at least `min_duration`
/// long. Unlike [`episodes`], runs are never joined: a bin that is not flagged, or that did
/// not count (absent from `ts`), ends a run for good.
pub fn runs(ts: &[i64], flagged: &[bool], grid_ns: i64, min_duration: i64) -> Vec<Episode> {
    let mut out = Vec::new();
    let mut i = 0;
    while i < ts.len() {
        if !flagged[i] {
            i += 1;
            continue;
        }
        let s = i;
        while i + 1 < ts.len()
            && flagged[i + 1]
            && i128::from(ts[i + 1]) - i128::from(ts[i]) == i128::from(grid_ns)
        {
            i += 1;
        }
        let window = Window::new(ts[s], ts[i].saturating_add(grid_ns));
        if window.duration() >= min_duration {
            out.push(Episode { window, bins: (s..=i).collect() });
        }
        i += 1;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn group(kind: GroupKind, members: &[(&str, MemberRole)]) -> SeriesGroup {
        SeriesGroup {
            id: "g1".into(),
            name: "G1".into(),
            kind,
            members: members
                .iter()
                .map(|(id, role)| GroupMember { series_id: id.to_string(), role: *role })
                .collect(),
            params: serde_json::Value::Null,
        }
    }

    #[test]
    fn validates_member_count_duplicates_and_roles() {
        use MemberRole::*;
        assert!(group(GroupKind::Redundant, &[("a", Member), ("b", Member)]).validate().is_ok());
        assert!(group(GroupKind::Balance, &[("a", Input), ("b", Output)]).validate().is_ok());
        let err = |g: SeriesGroup| g.validate().unwrap_err().to_string();
        assert!(err(group(GroupKind::Related, &[("a", Member)])).contains("2 to 32"));
        assert!(err(group(GroupKind::Related, &[("a", Member), ("a", Member)])).contains("twice"));
        assert!(err(group(GroupKind::Redundant, &[("a", Member), ("b", Input)])).contains("role `member`"));
        assert!(err(group(GroupKind::Balance, &[("a", Input), ("b", Member)])).contains("input` and `output"));
        assert!(err(group(GroupKind::Balance, &[("a", Input), ("b", Input)])).contains("one output"));
        assert!(
            err(group(GroupKind::Balance, &[("a", Input), ("b", Register)])).contains("input` and `output")
        );
        assert!(err(group(GroupKind::Related, &[("a", Member), ("b", Interval)])).contains("role `member`"));
        let many: Vec<(String, MemberRole)> = (0..33).map(|i| (format!("s{i}"), Member)).collect();
        let many: Vec<(&str, MemberRole)> = many.iter().map(|(s, r)| (s.as_str(), *r)).collect();
        assert!(err(group(GroupKind::Related, &many)).contains("has 33"));
        let mut g = group(GroupKind::Related, &[("a", Member), ("b", Member)]);
        g.params = json!([1]);
        assert!(err(g).contains("object"));
    }

    #[test]
    fn group_validation_counts_and_roles_of_metering() {
        use MemberRole::*;
        let ok = |members: &[(&str, MemberRole)]| group(GroupKind::Metering, members).validate().is_ok();
        assert!(ok(&[("i", Interval), ("r", Register)]));
        assert!(ok(&[("i", Interval), ("q", Reactive)]));
        assert!(ok(&[("r", Register), ("i", Interval), ("q", Reactive)]));
        let err = |members: &[(&str, MemberRole)]| {
            group(GroupKind::Metering, members).validate().unwrap_err().to_string()
        };
        assert!(err(&[("i", Interval)]).contains("2 to 32"));
        assert!(err(&[("i", Interval), ("m", Member)]).contains("`interval`, `register` and `reactive`"));
        assert!(err(&[("i", Interval), ("m", Input)]).contains("`interval`, `register` and `reactive`"));
        assert!(err(&[("r", Register), ("q", Reactive)]).contains("exactly one interval"));
        assert!(err(&[("i", Interval), ("j", Interval)]).contains("exactly one interval"));
        assert!(err(&[("i", Interval), ("r", Register), ("s", Register)]).contains("at most one"));
        assert!(err(&[("i", Interval), ("q", Reactive), ("p", Reactive)]).contains("at most one"));
        // The kind and the roles read and write as lower-case words.
        let g: SeriesGroup = serde_json::from_value(json!({
            "id": "m", "name": "Meter 7", "kind": "metering", "params": {"multiplier": 40, "rollover": 100000},
            "members": [{"series_id": "i", "role": "interval"}, {"series_id": "r", "role": "register"},
                        {"series_id": "q", "role": "reactive"}]
        }))
        .unwrap();
        g.validate().unwrap();
        assert_eq!(g.kind.as_str(), "metering");
        assert_eq!(
            meter_params("x", &g).unwrap(),
            MeterParams { multiplier: 40.0, rollover: Some(100_000.0) }
        );
        let mut plain = g.clone();
        plain.params = serde_json::Value::Null;
        assert_eq!(meter_params("x", &plain).unwrap(), MeterParams { multiplier: 1.0, rollover: None });
        for bad in [json!({"multiplier": 0}), json!({"multiplier": "x"}), json!({"rollover": -5})] {
            let mut g = g.clone();
            g.params = bad;
            assert!(matches!(meter_params("x", &g), Err(Error::InvalidParams { .. })));
        }
    }

    #[test]
    fn group_validation_counts_and_roles_of_irradiance() {
        use MemberRole::*;
        let ok = |members: &[(&str, MemberRole)]| group(GroupKind::Irradiance, members).validate().is_ok();
        assert!(ok(&[("g", Ghi), ("d", Dhi)]));
        assert!(ok(&[("g", Ghi), ("b", Dni)]));
        assert!(ok(&[("b", Dni), ("g", Ghi), ("d", Dhi)]));
        let err = |members: &[(&str, MemberRole)]| {
            group(GroupKind::Irradiance, members).validate().unwrap_err().to_string()
        };
        assert!(err(&[("g", Ghi)]).contains("2 to 32"));
        assert!(err(&[("g", Ghi), ("m", Member)]).contains("`ghi`, `dni` and `dhi`"));
        assert!(err(&[("g", Ghi), ("i", Interval)]).contains("`ghi`, `dni` and `dhi`"));
        assert!(err(&[("b", Dni), ("d", Dhi)]).contains("exactly one ghi"));
        assert!(err(&[("g", Ghi), ("h", Ghi)]).contains("exactly one ghi"));
        assert!(err(&[("g", Ghi), ("b", Dni), ("c", Dni)]).contains("at most one"));
        assert!(err(&[("g", Ghi), ("d", Dhi), ("e", Dhi)]).contains("at most one"));
        // The other kinds do not take the irradiance roles.
        let other = |kind, members: &[(&str, MemberRole)]| group(kind, members).validate().is_err();
        assert!(other(GroupKind::Related, &[("a", Member), ("g", Ghi)]));
        assert!(other(GroupKind::Balance, &[("a", Input), ("g", Dni)]));
        assert!(other(GroupKind::Metering, &[("a", Interval), ("g", Dhi)]));
        // The kind and the roles read and write as lower-case words.
        let g: SeriesGroup = serde_json::from_value(json!({
            "id": "s", "name": "Site 3", "kind": "irradiance",
            "members": [{"series_id": "g", "role": "ghi"}, {"series_id": "b", "role": "dni"},
                        {"series_id": "d", "role": "dhi"}]
        }))
        .unwrap();
        g.validate().unwrap();
        assert_eq!(g.kind.as_str(), "irradiance");
        assert_eq!(serde_json::to_value(&g.members[2]).unwrap(), json!({"series_id": "d", "role": "dhi"}));
    }

    #[test]
    fn group_validation_counts_and_roles_of_turbine() {
        use MemberRole::*;
        let ok = |members: &[(&str, MemberRole)]| group(GroupKind::Turbine, members).validate().is_ok();
        assert!(ok(&[("p", Power), ("w", WindSpeed)]));
        assert!(ok(&[("w", WindSpeed), ("p", Power)]));
        assert!(ok(&[("p", Power), ("w", WindSpeed), ("t", Temperature)]));
        assert!(ok(&[
            ("p", Power),
            ("w", WindSpeed),
            ("t", Temperature),
            ("a", AirPressure),
            ("d", WindDirection),
            ("s", Status),
            ("e", EventLog)
        ]));
        let err = |members: &[(&str, MemberRole)]| {
            group(GroupKind::Turbine, members).validate().unwrap_err().to_string()
        };
        assert!(err(&[("p", Power)]).contains("2 to 32"));
        assert!(err(&[("p", Power), ("m", Member)])
            .contains("`power`, `wind_speed`, `temperature`, `air_pressure`"));
        assert!(
            err(&[("p", Power), ("g", Ghi)]).contains("`power`, `wind_speed`, `temperature`, `air_pressure`")
        );
        assert!(err(&[("p", Power), ("q", Power)]).contains("exactly one power and one wind_speed"));
        assert!(err(&[("w", WindSpeed), ("v", WindSpeed)]).contains("exactly one power and one wind_speed"));
        assert!(err(&[("p", Power), ("w", WindSpeed), ("v", WindSpeed)]).contains("exactly one power"));
        assert!(err(&[("p", Power), ("w", WindSpeed), ("t", Temperature), ("u", Temperature)])
            .contains("at most one temperature"));
        for (role, name) in [
            (AirPressure, "air_pressure"),
            (WindDirection, "wind_direction"),
            (Status, "status"),
            (EventLog, "event_log"),
        ] {
            let e = err(&[("p", Power), ("w", WindSpeed), ("a", role), ("b", role)]);
            assert!(e.contains(&format!("at most one {name}")), "{e}");
        }
        // The other kinds do not take the turbine roles.
        let other = |kind, members: &[(&str, MemberRole)]| group(kind, members).validate().is_err();
        assert!(other(GroupKind::Related, &[("a", Member), ("p", Power)]));
        assert!(other(GroupKind::Redundant, &[("a", Member), ("w", WindSpeed)]));
        assert!(other(GroupKind::Balance, &[("a", Input), ("p", Power)]));
        assert!(other(GroupKind::Metering, &[("a", Interval), ("w", WindSpeed)]));
        assert!(other(GroupKind::Irradiance, &[("a", Ghi), ("p", Power)]));
        assert!(other(GroupKind::Related, &[("a", Member), ("t", Temperature)]));
        assert!(other(GroupKind::Related, &[("a", Member), ("a", AirPressure)]));
        assert!(other(GroupKind::Related, &[("a", Member), ("d", WindDirection)]));
        assert!(other(GroupKind::Related, &[("a", Member), ("s", Status)]));
        assert!(other(GroupKind::Related, &[("a", Member), ("e", EventLog)]));
        // The kind and the roles read and write as lower-case words, `wind_speed` with its
        // underscore.
        let g: SeriesGroup = serde_json::from_value(json!({
            "id": "t", "name": "WT 1", "kind": "turbine", "params": {"rated_power": 2050, "cut_in": 3.5},
            "members": [{"series_id": "p", "role": "power"}, {"series_id": "w", "role": "wind_speed"}]
        }))
        .unwrap();
        g.validate().unwrap();
        assert_eq!(g.kind.as_str(), "turbine");
        assert_eq!(serde_json::to_value(g.kind).unwrap(), json!("turbine"));
        assert_eq!(
            serde_json::to_value(&g.members[1]).unwrap(),
            json!({"series_id": "w", "role": "wind_speed"})
        );
        assert!(serde_json::from_value::<MemberRole>(json!("windspeed")).is_err());
        // Its params: rated power, cut-in and cut-out, with defaults.
        assert_eq!(
            turbine_params("x", &g).unwrap(),
            TurbineParams { rated_power: Some(2050.0), cut_in: 3.5, cut_out: 25.0 }
        );
        let mut plain = g.clone();
        plain.params = serde_json::Value::Null;
        assert_eq!(
            turbine_params("x", &plain).unwrap(),
            TurbineParams { rated_power: None, cut_in: 3.0, cut_out: 25.0 }
        );
        plain.params = json!({"cut_in": 0, "rated_power": null});
        assert_eq!(turbine_params("x", &plain).unwrap().cut_in, 0.0);
        for (bad, message) in [
            (json!({"rated_power": 0}), "rated_power must be a number above 0"),
            (json!({"rated_power": "big"}), "rated_power must be a number above 0"),
            (json!({"cut_in": -1}), "cut_in must be a number of 0 or more"),
            (json!({"cut_out": "high"}), "cut_out must be a number of 0 or more"),
            (json!({"cut_in": 25}), "cut_out must be above cut_in"),
            (json!({"cut_in": 4, "cut_out": 3}), "cut_out must be above cut_in"),
            (json!({"cut_out": 0}), "cut_out must be above cut_in"),
        ] {
            let mut g = g.clone();
            g.params = bad;
            let err = turbine_params("x", &g).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }) && err.to_string().contains(message), "{err}");
        }
    }

    #[test]
    fn group_validation_counts_and_roles_of_reference() {
        use MemberRole::*;
        let ok = |members: &[(&str, MemberRole)]| group(GroupKind::Reference, members).validate().is_ok();
        assert!(ok(&[("p", Plant), ("r", Reference)]));
        assert!(ok(&[("r", Reference), ("p", Plant)]));
        assert!(ok(&[("p", Plant), ("r", Reference), ("w", Power)]));
        let err = |members: &[(&str, MemberRole)]| {
            group(GroupKind::Reference, members).validate().unwrap_err().to_string()
        };
        assert!(err(&[("p", Plant)]).contains("2 to 32"));
        assert!(err(&[("p", Plant), ("m", Member)]).contains("`plant`, `reference` and `power` only"));
        assert!(err(&[("p", Plant), ("q", Plant)]).contains("exactly one plant and one reference"));
        assert!(err(&[("r", Reference), ("s", Reference)]).contains("exactly one plant and one reference"));
        assert!(err(&[("p", Plant), ("r", Reference), ("w", Power), ("x", Power)])
            .contains("at most one power series"));
        // The other kinds do not take the reference roles.
        let other = |kind, members: &[(&str, MemberRole)]| group(kind, members).validate().is_err();
        assert!(other(GroupKind::Related, &[("a", Member), ("p", Plant)]));
        assert!(other(GroupKind::Irradiance, &[("a", Ghi), ("p", Plant)]));
        assert!(other(GroupKind::Turbine, &[("a", Power), ("r", Reference)]));
        assert!(other(GroupKind::Reference, &[("a", Ghi), ("r", Reference)]));
        // The kind and the roles read and write as lower-case words.
        let g: SeriesGroup = serde_json::from_value(json!({
            "id": "ref", "name": "Plant vs reference", "kind": "reference",
            "members": [{"series_id": "p", "role": "plant"}, {"series_id": "r", "role": "reference"}]
        }))
        .unwrap();
        g.validate().unwrap();
        assert_eq!(g.kind.as_str(), "reference");
        assert_eq!(serde_json::to_value(g.kind).unwrap(), json!("reference"));
        assert_eq!(serde_json::to_value(&g.members[0]).unwrap(), json!({"series_id": "p", "role": "plant"}));
        assert_eq!(
            serde_json::to_value(&g.members[1]).unwrap(),
            json!({"series_id": "r", "role": "reference"})
        );
        // `plant` and `reference` are required; `power` is optional by kind (spec 068).
        assert!(!g.is_optional(MemberRole::Plant) && !g.is_optional(MemberRole::Reference));
        assert!(g.is_optional(MemberRole::Power));
    }

    #[test]
    fn group_validation_counts_and_roles_of_well() {
        use MemberRole::*;
        let ok = |members: &[(&str, MemberRole)]| group(GroupKind::Well, members).validate().is_ok();
        assert!(ok(&[("p", Signal), ("s", State)]));
        assert!(ok(&[("s", State), ("p", Signal), ("q", Signal)]));
        let err = |members: &[(&str, MemberRole)]| {
            group(GroupKind::Well, members).validate().unwrap_err().to_string()
        };
        assert!(err(&[("s", State)]).contains("2 to 32"));
        assert!(err(&[("p", Signal), ("m", Member)]).contains("`signal`, `state`, `choke` and `flow` only"));
        assert!(err(&[("p", Signal), ("q", Power)]).contains("`signal`, `state`, `choke` and `flow` only"));
        assert!(err(&[("p", Signal), ("q", Signal)]).contains("exactly one state series"));
        assert!(err(&[("s", State), ("t", State)]).contains("exactly one state series"));
        // Spec 077: at most one choke and one flow, both optional members.
        assert!(ok(&[("s", State), ("c", Choke), ("f", Flow)]));
        assert!(ok(&[("s", State), ("p", Signal), ("c", Choke), ("f", Flow)]));
        assert!(err(&[("s", State), ("c", Choke), ("c2", Choke)])
            .contains("at most one choke and one flow series"));
        assert!(
            err(&[("s", State), ("f", Flow), ("f2", Flow)]).contains("at most one choke and one flow series")
        );
        assert!(group(GroupKind::Well, &[("s", State), ("c", Choke)]).is_optional(Choke));
        assert!(group(GroupKind::Well, &[("s", State), ("c", Choke)]).is_optional(Flow));
        // The other kinds do not take the well roles.
        let other = |kind, members: &[(&str, MemberRole)]| group(kind, members).validate().is_err();
        assert!(other(GroupKind::Related, &[("a", Member), ("s", State)]));
        assert!(other(GroupKind::Statistics, &[("a", Mean), ("s", State)]));
        assert!(other(GroupKind::Well, &[("a", Signal), ("s", Ghi)]));
        assert!(other(GroupKind::Related, &[("a", Member), ("c", Choke)]));
        assert!(other(GroupKind::Turbine, &[("p", Power), ("w", WindSpeed), ("c", Choke)]));
        // The kind and the roles read and write as lower-case words.
        let g: SeriesGroup = serde_json::from_value(json!({
            "id": "w", "name": "Well 3W-1", "kind": "well",
            "members": [{"series_id": "p", "role": "signal"}, {"series_id": "s", "role": "state"},
                        {"series_id": "c", "role": "choke"}, {"series_id": "q", "role": "flow"}]
        }))
        .unwrap();
        g.validate().unwrap();
        assert_eq!(g.kind.as_str(), "well");
        assert_eq!(serde_json::to_value(g.kind).unwrap(), json!("well"));
        assert_eq!(serde_json::to_value(&g.members[2]).unwrap(), json!({"series_id": "c", "role": "choke"}));
        assert_eq!(serde_json::to_value(&g.members[3]).unwrap(), json!({"series_id": "q", "role": "flow"}));
        assert_eq!(serde_json::to_value(&g.members[1]).unwrap(), json!({"series_id": "s", "role": "state"}));
        // `signal` and `state` are required; `choke` and `flow` are optional (spec 077).
        assert!(!g.is_optional(Signal) && !g.is_optional(State));
        assert!(g.is_optional(Choke) && g.is_optional(Flow));
    }

    #[test]
    fn group_validation_counts_and_roles_of_proving_and_alarm() {
        use MemberRole::*;
        let ok = |kind, members: &[(&str, MemberRole)]| group(kind, members).validate().is_ok();
        assert!(ok(GroupKind::Proving, &[("f", Factor), ("lo", Min), ("hi", Max)]));
        assert!(ok(GroupKind::Alarm, &[("a", Member), ("b", Member)]));
        let err =
            |kind, members: &[(&str, MemberRole)]| group(kind, members).validate().unwrap_err().to_string();
        // A proving group needs its factor, its lowest and its highest run.
        assert!(err(GroupKind::Proving, &[("f", Factor), ("lo", Min)])
            .contains("exactly one factor, one min and one max"));
        assert!(err(GroupKind::Proving, &[("f", Factor), ("m", Member)])
            .contains("`factor`, `min` and `max` only"));
        assert!(err(GroupKind::Proving, &[("f", Factor), ("lo", Min), ("m", Member)])
            .contains("`factor`, `min` and `max` only"));
        assert!(err(GroupKind::Proving, &[("f", Factor), ("lo", Min), ("hi", Min)])
            .contains("exactly one factor, one min and one max"));
        assert!(err(GroupKind::Proving, &[("f", Factor), ("f2", Factor), ("hi", Max)])
            .contains("exactly one factor, one min and one max"));
        // An alarm group takes `member` only and never the proving roles.
        assert!(err(GroupKind::Alarm, &[("a", Member), ("f", Factor)]).contains("role `member` only"));
        assert!(err(GroupKind::Proving, &[("a", Member), ("b", Member)])
            .contains("`factor`, `min` and `max` only"));
        assert!(err(GroupKind::Related, &[("a", Member), ("f", Factor)]).contains("role `member` only"));
        assert!(err(GroupKind::Statistics, &[("a", Mean), ("f", Factor)])
            .contains("`mean`, `min`, `max` and `std`"));
        // The kinds and the factor role read and write as lower-case words; no role is optional.
        let g: SeriesGroup = serde_json::from_value(json!({
            "id": "p", "name": "Meter 7", "kind": "proving",
            "members": [{"series_id": "f", "role": "factor"}, {"series_id": "lo", "role": "min"},
                        {"series_id": "hi", "role": "max"}]
        }))
        .unwrap();
        g.validate().unwrap();
        assert_eq!(g.kind.as_str(), "proving");
        assert_eq!(serde_json::to_value(g.kind).unwrap(), json!("proving"));
        assert_eq!(serde_json::to_value(&g.members[0]).unwrap(), json!({"series_id": "f", "role": "factor"}));
        for m in &g.members {
            assert!(!g.is_optional(m.role));
        }
        let a: SeriesGroup = serde_json::from_value(json!({
            "id": "a", "name": "Area 1", "kind": "alarm",
            "members": [{"series_id": "x", "role": "member"}, {"series_id": "y", "role": "member"}]
        }))
        .unwrap();
        a.validate().unwrap();
        assert_eq!(a.kind.as_str(), "alarm");
        assert_eq!(serde_json::to_value(a.kind).unwrap(), json!("alarm"));
    }

    #[test]
    fn well_params_defaults_and_validation() {
        let g = |params: serde_json::Value| {
            let mut g = group(GroupKind::Well, &[("p", MemberRole::Signal), ("s", MemberRole::State)]);
            g.params = params;
            g
        };
        let defaults = well_params(WELL_CHECK_ID, &g(json!({}))).unwrap();
        assert_eq!((defaults.state_max, defaults.hold_ns), (0.0, 5 * 60 * 1_000_000_000));
        let set = well_params(WELL_CHECK_ID, &g(json!({"state_max": 0.5, "hold": "90s"}))).unwrap();
        assert_eq!((set.state_max, set.hold_ns), (0.5, 90 * 1_000_000_000));
        for (bad, message) in [
            (json!({"state_max": "closed"}), "state_max must be a finite number"),
            (json!({"hold": "later"}), "hold: cannot parse duration"),
            (json!({"hold": 90}), "hold: cannot parse duration"),
            (json!({"hold": "0s"}), "hold: cannot parse duration"),
        ] {
            let err = well_params(WELL_CHECK_ID, &g(bad)).unwrap_err();
            assert!(matches!(err, Error::InvalidParams { .. }), "{err}");
            assert!(err.to_string().contains(message), "{err}");
            assert!(err.to_string().contains("group g1"), "{err}");
        }
    }

    #[test]
    fn optional_roles_by_kind_and_members_without_rows() {
        use MemberRole::*;
        let optional = |kind, role| group(kind, &[("a", Member), ("b", Member)]).is_optional(role);
        for (kind, roles) in [
            (GroupKind::Metering, vec![Register, Reactive]),
            (GroupKind::Irradiance, vec![Dni, Dhi]),
            (GroupKind::Turbine, vec![Temperature, AirPressure, WindDirection, Status, EventLog]),
            (GroupKind::Related, vec![]),
            (GroupKind::Redundant, vec![]),
            (GroupKind::Balance, vec![]),
            (GroupKind::Turbine, vec![Temperature]),
        ] {
            for role in [
                Member,
                Input,
                Output,
                Interval,
                Register,
                Reactive,
                Ghi,
                Dni,
                Dhi,
                Power,
                WindSpeed,
                Temperature,
            ] {
                assert_eq!(optional(kind, role), roles.contains(&role), "{kind:?} {role:?}");
            }
        }
        // The IEC filter roles and the event log are optional in a turbine group too.
        let turbine = group(GroupKind::Turbine, &[("p", Power), ("w", WindSpeed)]);
        for role in [AirPressure, WindDirection, Status, EventLog] {
            assert!(turbine.is_optional(role), "{role:?}");
        }
        assert!(!turbine.is_optional(Power) && !turbine.is_optional(WindSpeed));
        // A member without a row that could count is absent to the checks.
        let frame = |id: &str, values: Vec<f64>| {
            let ts = (0..values.len() as i64).collect();
            SeriesFrame::with_default_quality(crate::frame::SeriesMeta::new(id), ts, values).unwrap()
        };
        let g = group(GroupKind::Irradiance, &[("g", Ghi), ("b", Dni), ("d", Dhi)]);
        let (ghi, nan, empty) =
            (frame("g", vec![1.0, 2.0]), frame("b", vec![f64::NAN; 2]), frame("d", vec![]));
        let frames = [&ghi, &nan, &empty];
        assert_eq!(member_with_role(&frames, &g, Ghi).map(|f| f.meta.id.as_str()), Some("g"));
        assert!(member_with_role(&frames, &g, Dni).is_none());
        assert!(member_with_role(&frames, &g, Dhi).is_none());
        assert!(member_with_role(&frames, &g, Member).is_none());
        let mut bad = frame("b", vec![5.0, 6.0]);
        bad.quality.fill(crate::quality::Quality::Bad);
        assert!(member_with_role(&[&ghi, &bad, &empty], &g, Dni).is_none());
        bad.quality[1] = crate::quality::Quality::Uncertain;
        assert!(member_with_role(&[&ghi, &bad, &empty], &g, Dni).is_some());
    }

    #[test]
    fn runs_are_never_joined() {
        let ts: Vec<i64> = (0..10).map(|i| i * 10).collect();
        let flags = |on: &[usize]| (0..10).map(|i| on.contains(&i)).collect::<Vec<_>>();
        // A gap of one bin between two runs: `episodes` would join them, `runs` does not.
        let found = runs(&ts, &flags(&[2, 3, 5, 6]), 10, 20);
        assert_eq!(
            found,
            vec![
                Episode { window: Window::new(20, 40), bins: vec![2, 3] },
                Episode { window: Window::new(50, 70), bins: vec![5, 6] }
            ]
        );
        // A run shorter than the minimum is dropped; a bin that did not count ends a run.
        assert_eq!(runs(&ts, &flags(&[2, 5, 6]), 10, 20).len(), 1);
        assert_eq!(runs(&[0, 10, 30, 40], &[true; 4], 10, 0).len(), 2);
        // Timestamps at the ends of the range neither overflow nor look adjacent.
        assert_eq!(runs(&[i64::MIN, i64::MAX], &[true; 2], 10, 0).len(), 2);
    }

    #[test]
    fn episodes_drop_short_runs_then_merge() {
        let flags = |on: &[usize], n: usize| (0..n).map(|i| on.contains(&i)).collect::<Vec<_>>();
        let ts: Vec<i64> = (0..20).map(|i| i * 10).collect();
        // Runs [2,4) and [6,9), 20 and 30 long, minimum 20: both stay, and the gap of 20 is
        // not below the minimum, so they stay apart.
        let eps = episodes(&ts, &flags(&[2, 3, 6, 7, 8], 20), 10, 20);
        assert_eq!(eps.len(), 2);
        assert_eq!(eps[0], Episode { window: Window::new(20, 40), bins: vec![2, 3] });
        // With a minimum of 30 the first run is dropped before merging.
        let eps = episodes(&ts, &flags(&[2, 3, 6, 7, 8], 20), 10, 30);
        assert_eq!(eps, vec![Episode { window: Window::new(60, 90), bins: vec![6, 7, 8] }]);
        // A gap of 10 below a minimum of 20 merges.
        let eps = episodes(&ts, &flags(&[2, 3, 5, 6], 20), 10, 20);
        assert_eq!(eps, vec![Episode { window: Window::new(20, 70), bins: vec![2, 3, 5, 6] }]);
        // A missing bin (absent timestamp) breaks a run; with a minimum of 10 the gap of 10
        // does not merge the two runs again.
        let ts2 = [0, 10, 30, 40];
        assert_eq!(episodes(&ts2, &[true; 4], 10, 10).len(), 2);
    }

    #[test]
    fn numbers_read_well() {
        assert_eq!(num(0.0), "0");
        assert_eq!(num(f64::NAN), "NaN");
        assert_eq!(num(4.23456), "4.23");
        assert_eq!(num(1.0), "1");
        assert_eq!(num(0.012345), "0.0123");
        assert_eq!(num(1234.6), "1235");
    }

    #[test]
    fn deserialises_with_default_role_and_params() {
        let g: SeriesGroup = serde_json::from_value(json!({
            "id": "g", "name": "PT-101", "kind": "redundant",
            "members": [{"series_id": "a"}, {"series_id": "b"}]
        }))
        .unwrap();
        assert_eq!(g.members[1].role, MemberRole::Member);
        assert!(g.params.is_null());
        assert_eq!(
            serde_json::Value::Object(g.evidence_base()),
            json!({"group_id": "g", "group_name": "PT-101", "members": ["a", "b"]})
        );
    }
}

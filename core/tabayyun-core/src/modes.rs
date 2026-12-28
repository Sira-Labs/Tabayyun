//! Operating modes of a series (spec 090, ADR-0037): when its asset is idle (a threshold on
//! the series' own value) and when it is in maintenance (listed windows). Everything else is
//! running.
//!
//! The definition travels in [`SeriesMeta::operating_modes`](crate::frame::SeriesMeta);
//! [`Modes::segment`] turns it and a frame into the windows of that frame. The mode-aware
//! checks then see every sample that is not running as NaN ([`Modes::masked`]).

use crate::frame::SeriesFrame;
use crate::time::NS_PER_MIN;
use serde::{Deserialize, Serialize};

/// Most maintenance windows one series may list.
pub const MAX_MAINTENANCE_WINDOWS: usize = 200;

/// The mode of one sample.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Mode {
    Running,
    Idle,
    Maintenance,
}

impl Mode {
    /// The name used in evidence, profiles and the API: `running`, `idle`, `maintenance`.
    pub fn as_str(self) -> &'static str {
        match self {
            Mode::Running => "running",
            Mode::Idle => "idle",
            Mode::Maintenance => "maintenance",
        }
    }
}

fn default_min_duration_ns() -> i64 {
    10 * NS_PER_MIN
}

/// When the asset is idle: its value is at or below `below`, or at or above `above` (exactly
/// one of them), for at least `min_duration_ns` from the first to the last such sample.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct IdleSpec {
    #[serde(default)]
    pub below: Option<f64>,
    #[serde(default)]
    pub above: Option<f64>,
    /// Shortest stretch that is idle, in ns; a shorter one is a dip and stays running.
    #[serde(default = "default_min_duration_ns")]
    pub min_duration_ns: i64,
}

impl Default for IdleSpec {
    fn default() -> Self {
        Self { below: None, above: None, min_duration_ns: default_min_duration_ns() }
    }
}

impl IdleSpec {
    /// Whether a value is on the idle side of the threshold.
    fn holds(&self, v: f64) -> bool {
        match (self.below, self.above) {
            (Some(b), None) => v <= b,
            (None, Some(a)) => v >= a,
            _ => false,
        }
    }
}

/// One maintenance window `[from_ns, to_ns)`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct MaintenanceWindow {
    pub from_ns: i64,
    pub to_ns: i64,
}

/// A series' mode definition. Empty (no idle rule, no window) means no modes at all.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
pub struct ModeSpec {
    #[serde(default)]
    pub idle: Option<IdleSpec>,
    #[serde(default)]
    pub maintenance: Vec<MaintenanceWindow>,
}

impl ModeSpec {
    /// Whether the definition defines nothing: the series then behaves as without modes.
    pub fn is_empty(&self) -> bool {
        self.idle.is_none() && self.maintenance.is_empty()
    }

    /// Whether `other` is the same definition. Thresholds are compared to a relative 1e-12,
    /// with no absolute allowance near zero: a definition stored in a profile comes back
    /// through JSON text, which may move a float by its last digit and no further.
    pub fn same_as(&self, other: &ModeSpec) -> bool {
        let close = |a: Option<f64>, b: Option<f64>| match (a, b) {
            (None, None) => true,
            (Some(a), Some(b)) => (a - b).abs() <= 1e-12 * a.abs().max(b.abs()),
            _ => false,
        };
        let idle = match (&self.idle, &other.idle) {
            (None, None) => true,
            (Some(a), Some(b)) => {
                close(a.below, b.below) && close(a.above, b.above) && a.min_duration_ns == b.min_duration_ns
            }
            _ => false,
        };
        idle && self.maintenance == other.maintenance
    }

    /// What a definition must hold: exactly one finite threshold and a duration above 0 for
    /// idle; at most [`MAX_MAINTENANCE_WINDOWS`] windows, each with `from_ns < to_ns`.
    pub fn validate(&self) -> std::result::Result<(), String> {
        if let Some(idle) = &self.idle {
            match (idle.below, idle.above) {
                (Some(v), None) | (None, Some(v)) if v.is_finite() => {}
                (Some(_), Some(_)) => {
                    return Err("operating_modes.idle takes one of below and above, not both".into())
                }
                (None, None) => return Err("operating_modes.idle needs below or above".into()),
                _ => return Err("operating_modes.idle: the threshold must be a finite number".into()),
            }
            if idle.min_duration_ns <= 0 {
                return Err("operating_modes.idle.min_duration_ns must be above 0".into());
            }
        }
        if self.maintenance.len() > MAX_MAINTENANCE_WINDOWS {
            return Err(format!(
                "operating_modes.maintenance holds at most {MAX_MAINTENANCE_WINDOWS} windows"
            ));
        }
        if self.maintenance.iter().any(|w| w.from_ns >= w.to_ns) {
            return Err("operating_modes.maintenance: a window's from must be before its to".into());
        }
        Ok(())
    }
}

/// Share of a frame's samples in each mode. They sum to 1 for a frame with samples and are
/// all 0 for an empty one.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize, Default)]
pub struct ModeShares {
    pub running: f64,
    pub idle: f64,
    pub maintenance: f64,
}

/// The modes of one frame: the sorted, disjoint windows `[start, end)` in ns in which the
/// asset is idle and in which it is in maintenance. Maintenance wins over idle, so the two
/// lists never overlap. Any instant in neither is running.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct Modes {
    idle: Vec<(i64, i64)>,
    maintenance: Vec<(i64, i64)>,
    shares: ModeShares,
}

impl Modes {
    /// The modes of `frame` from its `meta.operating_modes`; `None` when the series defines
    /// none (or a definition that does not validate, which the boundary refuses anyway).
    ///
    /// Idle is decided on the samples of this frame alone: a stretch that began before the
    /// frame counts from the frame's first sample. A sample is idle when it is finite, of
    /// usable quality and on the idle side of the threshold, inside a stretch of such samples
    /// that lasts at least the minimum duration from its first to its last sample. A NaN or
    /// unusable sample inside a stretch neither ends nor extends it; a usable sample on the
    /// other side of the threshold ends it, and so does a gap of more than three expected
    /// intervals. The maintenance windows are those of the definition, merged, whether the
    /// frame has samples in them or not.
    pub fn segment(frame: &SeriesFrame) -> Option<Self> {
        let spec = frame.meta.operating_modes()?;
        let (f, _) = frame.normalized();
        let maintenance = merge(spec.maintenance.iter().map(|w| (w.from_ns, w.to_ns)).collect());
        let idle = spec.idle.as_ref().map_or_else(Vec::new, |idle| idle_windows(&f, idle));
        let idle = subtract(&idle, &maintenance);
        let mut modes = Self { idle, maintenance, shares: ModeShares::default() };
        let n = f.len();
        if n > 0 {
            let count = |mode: Mode| f.ts.iter().filter(|&&t| modes.mode_at(t) == mode).count() as f64;
            let (idle, maintenance) = (count(Mode::Idle) / n as f64, count(Mode::Maintenance) / n as f64);
            modes.shares = ModeShares { running: (1.0 - idle - maintenance).max(0.0), idle, maintenance };
        }
        Some(modes)
    }

    /// The idle windows, sorted and disjoint, with the maintenance windows cut out.
    pub fn idle(&self) -> &[(i64, i64)] {
        &self.idle
    }

    /// The maintenance windows, sorted and disjoint.
    pub fn maintenance(&self) -> &[(i64, i64)] {
        &self.maintenance
    }

    /// Share of the frame's samples in each mode.
    pub fn shares(&self) -> ModeShares {
        self.shares
    }

    /// The mode at instant `ts`.
    pub fn mode_at(&self, ts: i64) -> Mode {
        if contains(&self.maintenance, ts) {
            Mode::Maintenance
        } else if contains(&self.idle, ts) {
            Mode::Idle
        } else {
            Mode::Running
        }
    }

    /// Every idle and maintenance window as `(mode, start, end)`, sorted by start.
    pub fn windows(&self) -> Vec<(Mode, i64, i64)> {
        let mut all: Vec<(Mode, i64, i64)> = self
            .idle
            .iter()
            .map(|&(s, e)| (Mode::Idle, s, e))
            .chain(self.maintenance.iter().map(|&(s, e)| (Mode::Maintenance, s, e)))
            .collect();
        all.sort_unstable_by_key(|&(_, s, e)| (s, e));
        all
    }

    /// A copy of `frame` in which every sample that is not in mode `keep` is NaN (the idiom
    /// of spec 054), and whose meta defines no modes: what a mode-aware check and the profile
    /// of one mode read. Timestamps and quality stay, so timing is that of the whole frame.
    pub fn masked(&self, frame: &SeriesFrame, keep: Mode) -> SeriesFrame {
        let mut out = frame.clone();
        out.meta.operating_modes = None;
        for (v, &t) in out.values.iter_mut().zip(&frame.ts) {
            if self.mode_at(t) != keep {
                *v = f64::NAN;
            }
        }
        out
    }
}

/// Whether `ts` lies in one of the sorted, disjoint `windows`. A window that ends at the
/// last instant an `i64` holds includes it: its exclusive end could not be written.
fn contains(windows: &[(i64, i64)], ts: i64) -> bool {
    let k = windows.partition_point(|&(s, _)| s <= ts);
    k > 0 && (ts < windows[k - 1].1 || windows[k - 1].1 == i64::MAX)
}

/// Sort windows and merge those that overlap or touch.
fn merge(mut windows: Vec<(i64, i64)>) -> Vec<(i64, i64)> {
    windows.retain(|&(s, e)| s < e);
    windows.sort_unstable();
    let mut merged: Vec<(i64, i64)> = Vec::with_capacity(windows.len());
    for (s, e) in windows {
        match merged.last_mut() {
            Some(last) if s <= last.1 => last.1 = last.1.max(e),
            _ => merged.push((s, e)),
        }
    }
    merged
}

/// `windows` without the parts that lie in `cut`; both sorted and disjoint.
fn subtract(windows: &[(i64, i64)], cut: &[(i64, i64)]) -> Vec<(i64, i64)> {
    let mut out = Vec::with_capacity(windows.len());
    for &(start, end) in windows {
        let mut s = start;
        for &(cs, ce) in cut.iter().filter(|&&(cs, ce)| ce > start && cs < end) {
            if cs > s {
                out.push((s, cs));
            }
            s = s.max(ce);
        }
        if s < end {
            out.push((s, end));
        }
    }
    out
}

/// The idle stretches of a normalised frame as windows. A window ends at the sample after
/// the stretch's last one, or one expected interval after it when the frame or the data ends
/// there.
fn idle_windows(f: &SeriesFrame, idle: &IdleSpec) -> Vec<(i64, i64)> {
    let n = f.len();
    let interval = f.meta.expected_interval_ns.or_else(|| f.expected_interval_ns()).filter(|i| *i > 0);
    let gap_cut = interval.map_or(i64::MAX, |i| i.saturating_mul(3));
    let step = |i: usize| f.ts[i].saturating_sub(f.ts[i - 1]);
    let mut windows = Vec::new();
    let mut close = |first: usize, last: usize| {
        if f.ts[last].saturating_sub(f.ts[first]) < idle.min_duration_ns {
            return;
        }
        let after = f.ts[last].saturating_add(interval.unwrap_or(1));
        let end = if last + 1 < n && step(last + 1) <= gap_cut { f.ts[last + 1] } else { after };
        windows.push((f.ts[first], end.max(f.ts[last].saturating_add(1))));
    };
    let mut stretch: Option<(usize, usize)> = None;
    for i in 0..n {
        if i > 0 && step(i) > gap_cut {
            if let Some((first, last)) = stretch.take() {
                close(first, last);
            }
        }
        let v = f.values[i];
        if !v.is_finite() || !f.quality[i].is_usable() {
            continue;
        }
        if idle.holds(v) {
            stretch = Some((stretch.map_or(i, |(first, _)| first), i));
        } else if let Some((first, last)) = stretch.take() {
            close(first, last);
        }
    }
    if let Some((first, last)) = stretch {
        close(first, last);
    }
    // Stretches are found in time order and never overlap, but a stretch that ends at a
    // duplicate timestamp can touch the next one.
    merge(windows)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::frame::SeriesMeta;
    use crate::quality::Quality;

    const MIN: i64 = NS_PER_MIN;

    fn below(threshold: f64, minutes: i64) -> ModeSpec {
        ModeSpec {
            idle: Some(IdleSpec { below: Some(threshold), above: None, min_duration_ns: minutes * MIN }),
            maintenance: Vec::new(),
        }
    }

    fn window(from: i64, to: i64) -> MaintenanceWindow {
        MaintenanceWindow { from_ns: from * MIN, to_ns: to * MIN }
    }

    /// One sample a minute with the given values.
    fn frame(values: &[f64], spec: ModeSpec) -> SeriesFrame {
        let meta = SeriesMeta {
            expected_interval_ns: Some(MIN),
            operating_modes: Some(spec),
            ..SeriesMeta::new("pump")
        };
        let ts = (0..values.len() as i64).map(|i| i * MIN).collect();
        SeriesFrame::with_default_quality(meta, ts, values.to_vec()).unwrap()
    }

    #[test]
    fn same_as_allows_a_round_trip_and_nothing_near_zero() {
        let a = below(0.0, 10);
        assert!(a.same_as(&below(0.0, 10)));
        assert!(!a.same_as(&below(5e-10, 10)));
        assert!(below(0.1 + 0.2, 10).same_as(&below(0.30000000000000004, 10)));
        assert!(!below(0.5, 10).same_as(&below(0.5, 11)));
    }

    #[test]
    fn a_window_that_ends_at_the_last_instant_includes_it() {
        assert!(contains(&[(i64::MAX - 2, i64::MAX)], i64::MAX));
        assert!(!contains(&[(0, 10)], 10));
    }

    /// 10 running, 20 idle, 10 running.
    fn pump() -> Vec<f64> {
        let mut v = vec![5.0; 40];
        v[10..30].fill(0.1);
        v
    }

    #[test]
    fn no_definition_means_no_modes() {
        let mut f = frame(&pump(), ModeSpec::default());
        assert_eq!(Modes::segment(&f), None);
        f.meta.operating_modes = None;
        assert_eq!(Modes::segment(&f), None);
        // A definition that does not validate defines nothing either.
        f.meta.operating_modes = Some(ModeSpec {
            idle: Some(IdleSpec { below: Some(1.0), above: Some(2.0), ..Default::default() }),
            maintenance: Vec::new(),
        });
        assert_eq!(Modes::segment(&f), None);
    }

    #[test]
    fn idle_below_a_threshold_for_the_minimum_duration() {
        let m = Modes::segment(&frame(&pump(), below(0.5, 10))).unwrap();
        // First idle sample at minute 10, last at 29: the window ends at the next sample.
        assert_eq!(m.idle(), [(10 * MIN, 30 * MIN)]);
        assert!(m.maintenance().is_empty());
        assert_eq!(m.mode_at(9 * MIN), Mode::Running);
        assert_eq!(m.mode_at(10 * MIN), Mode::Idle);
        assert_eq!(m.mode_at(30 * MIN - 1), Mode::Idle);
        assert_eq!(m.mode_at(30 * MIN), Mode::Running);
        let s = m.shares();
        assert_eq!((s.running, s.idle, s.maintenance), (0.5, 0.5, 0.0));
        // At the threshold counts; 19 minutes from first to last is at least 19, not 20.
        assert_eq!(Modes::segment(&frame(&pump(), below(0.1, 19))).unwrap().idle().len(), 1);
        assert!(Modes::segment(&frame(&pump(), below(0.1, 20))).unwrap().idle().is_empty());
        assert!(Modes::segment(&frame(&pump(), below(0.05, 10))).unwrap().idle().is_empty());
    }

    #[test]
    fn idle_above_a_threshold() {
        // A valve that is idle when fully open.
        let mut v = vec![20.0; 40];
        v[5..25].fill(100.0);
        let spec = ModeSpec {
            idle: Some(IdleSpec { below: None, above: Some(99.0), min_duration_ns: 10 * MIN }),
            maintenance: Vec::new(),
        };
        let m = Modes::segment(&frame(&v, spec)).unwrap();
        assert_eq!(m.idle(), [(5 * MIN, 25 * MIN)]);
    }

    #[test]
    fn a_dip_shorter_than_the_minimum_stays_running() {
        let mut v = pump();
        v[33..37].fill(0.0); // four minutes at zero
        let m = Modes::segment(&frame(&v, below(0.5, 10))).unwrap();
        assert_eq!(m.idle(), [(10 * MIN, 30 * MIN)]);
        assert_eq!(m.mode_at(34 * MIN), Mode::Running);
    }

    #[test]
    fn a_stretch_that_reaches_the_end_of_the_frame_ends_one_interval_later() {
        let mut v = vec![5.0; 30];
        v[10..].fill(0.0);
        let m = Modes::segment(&frame(&v, below(0.5, 10))).unwrap();
        assert_eq!(m.idle(), [(10 * MIN, 30 * MIN)]);
        // A stretch that began before the frame counts from the frame's first sample.
        let m = Modes::segment(&frame(&[0.0; 15], below(0.5, 10))).unwrap();
        assert_eq!(m.idle(), [(0, 15 * MIN)]);
        assert_eq!(m.shares().idle, 1.0);
    }

    #[test]
    fn a_gap_ends_a_stretch() {
        // Idle from minute 10; the samples of minutes 20 to 39 are missing (a gap of 21
        // intervals), then idle again for five minutes: two stretches, the second too short.
        let mut f = frame(&[0.0; 45], below(0.5, 8));
        f.values[..10].fill(5.0);
        crate::synth::inject::gap(&mut f, 20, 20);
        let m = Modes::segment(&f).unwrap();
        assert_eq!(m.idle(), [(10 * MIN, 20 * MIN)]);
        // A gap of three intervals does not end it.
        let mut f = frame(&[0.0; 45], below(0.5, 8));
        crate::synth::inject::gap(&mut f, 20, 2);
        assert_eq!(Modes::segment(&f).unwrap().idle(), [(0, 45 * MIN)]);
    }

    #[test]
    fn nan_and_unusable_samples_neither_end_nor_extend_a_stretch() {
        let mut f = frame(&pump(), below(0.5, 10));
        f.values[15] = f64::NAN;
        f.values[16] = 9.0; // a bad sample that reads as running
        f.quality[16] = Quality::Bad;
        f.quality[17] = Quality::Uncertain;
        let m = Modes::segment(&f).unwrap();
        assert_eq!(m.idle(), [(10 * MIN, 30 * MIN)]);
        // They lie inside the window, so they are idle too and masked with it.
        assert!(m.masked(&f, Mode::Running).values[16].is_nan());
        // Unusable samples at the edges do not extend the stretch: with the first and the
        // last two idle samples bad, it runs from minute 11 to 27 and ends at the next sample.
        let mut f = frame(&pump(), below(0.5, 10));
        f.quality[10] = Quality::Bad;
        f.quality[28] = Quality::Bad;
        f.values[29] = f64::NAN;
        let m = Modes::segment(&f).unwrap();
        assert_eq!(m.idle(), [(11 * MIN, 28 * MIN)]);
        // An estimated sample is usable and speaks: one above the threshold ends the stretch.
        let mut f = frame(&pump(), below(0.5, 10));
        f.values[20] = 9.0;
        f.quality[20] = Quality::Estimated;
        assert!(Modes::segment(&f).unwrap().idle().is_empty());
    }

    #[test]
    fn maintenance_windows_merge_and_win_over_idle() {
        let mut spec = below(0.5, 10);
        spec.maintenance = vec![window(25, 35), window(2, 4), window(3, 6), window(6, 7)];
        let f = frame(&pump(), spec);
        let m = Modes::segment(&f).unwrap();
        assert_eq!(m.maintenance(), [(2 * MIN, 7 * MIN), (25 * MIN, 35 * MIN)]);
        assert_eq!(m.idle(), [(10 * MIN, 25 * MIN)]);
        assert_eq!(m.mode_at(27 * MIN), Mode::Maintenance);
        assert_eq!(m.mode_at(24 * MIN), Mode::Idle);
        assert_eq!(
            m.windows(),
            [
                (Mode::Maintenance, 2 * MIN, 7 * MIN),
                (Mode::Idle, 10 * MIN, 25 * MIN),
                (Mode::Maintenance, 25 * MIN, 35 * MIN)
            ]
        );
        let s = m.shares();
        assert_eq!((s.idle, s.maintenance, s.running), (15.0 / 40.0, 15.0 / 40.0, 10.0 / 40.0));
        // A window in the middle of an idle stretch splits it.
        let mut spec = below(0.5, 10);
        spec.maintenance = vec![window(15, 20)];
        let m = Modes::segment(&frame(&pump(), spec)).unwrap();
        assert_eq!(m.idle(), [(10 * MIN, 15 * MIN), (20 * MIN, 30 * MIN)]);
    }

    #[test]
    fn maintenance_alone_and_an_empty_frame() {
        let spec = ModeSpec { idle: None, maintenance: vec![window(0, 10)] };
        let m = Modes::segment(&frame(&pump(), spec.clone())).unwrap();
        assert!(m.idle().is_empty());
        assert_eq!(m.shares().maintenance, 0.25);
        let m = Modes::segment(&frame(&[], spec)).unwrap();
        assert_eq!(m.maintenance(), [(0, 10 * MIN)]);
        assert_eq!(m.shares(), ModeShares::default());
    }

    #[test]
    fn masking_keeps_one_mode_and_drops_the_definition() {
        let mut spec = below(0.5, 10);
        spec.maintenance = vec![window(0, 5)];
        let f = frame(&pump(), spec);
        let m = Modes::segment(&f).unwrap();
        let running = m.masked(&f, Mode::Running);
        assert_eq!(running.meta.operating_modes, None);
        assert_eq!(running.ts, f.ts);
        let finite = |fr: &SeriesFrame| -> Vec<usize> {
            (0..fr.len()).filter(|&i| fr.values[i].is_finite()).collect()
        };
        assert_eq!(finite(&running), (5..10).chain(30..40).collect::<Vec<_>>());
        assert_eq!(finite(&m.masked(&f, Mode::Idle)), (10..30).collect::<Vec<_>>());
    }

    #[test]
    fn an_unsorted_frame_is_segmented_by_time() {
        let mut f = frame(&pump(), below(0.5, 10));
        crate::synth::inject::swap(&mut f, 3, 20);
        let m = Modes::segment(&f).unwrap();
        assert_eq!(m.idle(), [(10 * MIN, 30 * MIN)]);
        let masked = m.masked(&f, Mode::Running);
        assert!(masked.values[3].is_nan() && masked.values[20].is_finite());
    }

    #[test]
    fn validation_names_what_is_wrong() {
        let idle = |below: Option<f64>, above: Option<f64>, min: i64| ModeSpec {
            idle: Some(IdleSpec { below, above, min_duration_ns: min }),
            maintenance: Vec::new(),
        };
        assert!(idle(Some(0.5), None, MIN).validate().is_ok());
        assert!(idle(None, Some(0.5), MIN).validate().is_ok());
        assert!(idle(Some(0.5), Some(1.0), MIN).validate().unwrap_err().contains("not both"));
        assert!(idle(None, None, MIN).validate().unwrap_err().contains("below or above"));
        assert!(idle(Some(f64::NAN), None, MIN).validate().unwrap_err().contains("finite"));
        assert!(idle(Some(0.5), None, 0).validate().unwrap_err().contains("above 0"));
        let windows = |w: Vec<MaintenanceWindow>| ModeSpec { idle: None, maintenance: w };
        assert!(windows(vec![window(5, 5)]).validate().unwrap_err().contains("before"));
        assert!(windows(vec![window(0, 1); MAX_MAINTENANCE_WINDOWS]).validate().is_ok());
        assert!(windows(vec![window(0, 1); MAX_MAINTENANCE_WINDOWS + 1]).validate().is_err());
        assert!(ModeSpec::default().is_empty() && ModeSpec::default().validate().is_ok());
        // The same definition, whatever a float's last digit.
        let a = idle(Some(0.1 + 0.2), None, MIN);
        assert!(a.same_as(&idle(Some(0.3), None, MIN)) && a.same_as(&a));
        assert!(!a.same_as(&idle(Some(0.31), None, MIN)) && !a.same_as(&idle(Some(0.3), None, 2 * MIN)));
        assert!(!a.same_as(&idle(None, Some(0.3), MIN)) && !a.same_as(&ModeSpec::default()));
        assert!(!windows(vec![window(0, 1)]).same_as(&windows(vec![window(0, 2)])));
        // The default minimum duration is ten minutes.
        let spec: ModeSpec = serde_json::from_str(r#"{"idle": {"below": 0.5}}"#).unwrap();
        assert_eq!(spec.idle.unwrap().min_duration_ns, 10 * MIN);
    }
}

//! Deterministic synthetic series with injected faults.
//!
//! The generator is a tiny xorshift64* PRNG so that Rust and Python fixtures can be made
//! identical without depending on a random-number crate's version.

use crate::frame::{SeriesFrame, SeriesMeta};
use crate::quality::Quality;
use crate::time::NS_PER_SEC;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone)]
pub struct Rng(u64);

impl Rng {
    pub fn new(seed: u64) -> Self {
        Self(seed.max(1))
    }

    pub fn next_u64(&mut self) -> u64 {
        let mut x = self.0;
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        self.0 = x;
        x.wrapping_mul(0x2545_F491_4F6C_DD1D)
    }

    /// Uniform in [0, 1).
    pub fn uniform(&mut self) -> f64 {
        (self.next_u64() >> 11) as f64 / (1u64 << 53) as f64
    }

    /// Standard normal via Box–Muller.
    pub fn normal(&mut self) -> f64 {
        let u1 = self.uniform().max(1e-12);
        let u2 = self.uniform();
        (-2.0 * u1.ln()).sqrt() * (2.0 * std::f64::consts::PI * u2).cos()
    }

    pub fn below(&mut self, n: usize) -> usize {
        (self.uniform() * n as f64) as usize
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SynthSpec {
    pub series_id: String,
    pub start_ns: i64,
    pub n: usize,
    pub interval_ns: i64,
    pub base: f64,
    pub amplitude: f64,
    /// Period of the sinusoid in samples.
    pub period: f64,
    pub noise_sd: f64,
    pub seed: u64,
}

impl Default for SynthSpec {
    fn default() -> Self {
        Self {
            series_id: "synthetic".into(),
            start_ns: 1_700_000_000 * NS_PER_SEC,
            n: 24 * 60,
            interval_ns: 60 * NS_PER_SEC,
            base: 50.0,
            amplitude: 10.0,
            period: 24.0 * 60.0,
            noise_sd: 0.5,
            seed: 42,
        }
    }
}

/// Clean base signal: sinusoid + Gaussian noise, regular sampling, all Good quality.
pub fn generate(spec: &SynthSpec) -> SeriesFrame {
    let mut rng = Rng::new(spec.seed);
    let ts: Vec<i64> = (0..spec.n as i64).map(|i| spec.start_ns + i * spec.interval_ns).collect();
    let values: Vec<f64> = (0..spec.n)
        .map(|i| {
            spec.base
                + spec.amplitude * (2.0 * std::f64::consts::PI * i as f64 / spec.period).sin()
                + spec.noise_sd * rng.normal()
        })
        .collect();
    let meta =
        SeriesMeta { expected_interval_ns: Some(spec.interval_ns), ..SeriesMeta::new(&spec.series_id) };
    SeriesFrame::with_default_quality(meta, ts, values).expect("generated lengths match")
}

/// Fault injectors. Each mutates the frame in place and returns the affected index range or
/// indices so tests can assert on detection.
pub mod inject {
    use super::*;

    /// Remove samples `[from, from+len)` (a gap).
    pub fn gap(f: &mut SeriesFrame, from: usize, len: usize) -> (i64, i64) {
        let to = (from + len).min(f.len());
        let start = f.ts[from];
        let end = f.ts[to.min(f.len() - 1)];
        f.ts.drain(from..to);
        f.values.drain(from..to);
        f.quality.drain(from..to);
        if let Some(ingest) = &mut f.ingest_ts {
            ingest.drain(from..to);
        }
        (start, end)
    }

    /// Hold the value constant over `[from, from+len)`.
    pub fn flatline(f: &mut SeriesFrame, from: usize, len: usize) -> (usize, usize) {
        let to = (from + len).min(f.len());
        let v = f.values[from];
        for x in &mut f.values[from..to] {
            *x = v;
        }
        (from, to)
    }

    /// Add spikes of `magnitude` at `count` pseudo-random positions.
    pub fn spikes(f: &mut SeriesFrame, rng: &mut Rng, count: usize, magnitude: f64) -> Vec<usize> {
        let mut idx = Vec::with_capacity(count);
        for _ in 0..count {
            let i = rng.below(f.len());
            f.values[i] += if rng.uniform() < 0.5 { magnitude } else { -magnitude };
            idx.push(i);
        }
        idx
    }

    /// Replace values in `[from, from+len)` with NaN.
    pub fn nans(f: &mut SeriesFrame, from: usize, len: usize) -> (usize, usize) {
        let to = (from + len).min(f.len());
        for x in &mut f.values[from..to] {
            *x = f64::NAN;
        }
        (from, to)
    }

    /// Set values in `[from, from+len)` to `value` (e.g. out of physical range or negative).
    pub fn set(f: &mut SeriesFrame, from: usize, len: usize, value: f64) -> (usize, usize) {
        let to = (from + len).min(f.len());
        for x in &mut f.values[from..to] {
            *x = value;
        }
        (from, to)
    }

    /// Mark quality over `[from, from+len)`.
    pub fn quality(f: &mut SeriesFrame, from: usize, len: usize, q: Quality) -> (usize, usize) {
        let to = (from + len).min(f.len());
        for x in &mut f.quality[from..to] {
            *x = q;
        }
        (from, to)
    }

    /// Duplicate sample `i` (exact copy) `times` times, appended at the end (unsorted).
    pub fn duplicate(f: &mut SeriesFrame, i: usize, times: usize) {
        for _ in 0..times {
            f.ts.push(f.ts[i]);
            f.values.push(f.values[i]);
            f.quality.push(f.quality[i]);
            if let Some(ingest) = &mut f.ingest_ts {
                ingest.push(ingest[i]);
            }
        }
    }

    /// Duplicate timestamp `i` with a different value (conflict).
    pub fn conflicting_duplicate(f: &mut SeriesFrame, i: usize, delta: f64) {
        f.ts.push(f.ts[i]);
        f.values.push(f.values[i] + delta);
        f.quality.push(f.quality[i]);
        if let Some(ingest) = &mut f.ingest_ts {
            ingest.push(ingest[i]);
        }
    }

    /// Swap samples `i` and `j` so timestamps arrive out of order.
    pub fn swap(f: &mut SeriesFrame, i: usize, j: usize) {
        f.ts.swap(i, j);
        f.values.swap(i, j);
        f.quality.swap(i, j);
        if let Some(ingest) = &mut f.ingest_ts {
            ingest.swap(i, j);
        }
    }

    /// Fewest samples [`typical`] can place its faults in.
    pub const TYPICAL_MIN_SAMPLES: usize = 200;

    /// The fault mix of the performance run and the kernel benchmarks (spec 050): a flatline
    /// of a twentieth of the series from its middle, a run of NaNs of a hundredth at three
    /// quarters, five spikes of `spike_magnitude`, a gap of a fiftieth at one quarter, and one
    /// sample duplicated at the end (so the series arrives out of order). Returns `false`
    /// and changes nothing when the series is shorter than [`TYPICAL_MIN_SAMPLES`].
    pub fn typical(f: &mut SeriesFrame, rng: &mut Rng, spike_magnitude: f64) -> bool {
        let n = f.len();
        if n < TYPICAL_MIN_SAMPLES {
            return false;
        }
        // Flatline and NaNs first: their positions are those of the full series; the gap then
        // removes samples before them.
        flatline(f, n / 2, n / 20);
        nans(f, (3 * n) / 4, n / 100);
        spikes(f, rng, 5, spike_magnitude);
        gap(f, n / 4, n / 50);
        duplicate(f, n / 3, 1);
        true
    }

    /// Keep the points a historian's archive would keep (spec 075): swinging-door compression
    /// with deviation `comp_dev`, and a point at least every `comp_max_ns` (not above 0: no
    /// such limit) wherever the samples themselves are that close. Every dropped
    /// sample lies within `comp_dev` of the line between its kept neighbours. The first and
    /// the last sample are kept, as is every sample that is not finite or not usable (the
    /// archive stores a change of status). Expects a frame sorted by time; returns the indices
    /// (into the frame as it was) of the kept samples.
    pub fn compress(f: &mut SeriesFrame, comp_dev: f64, comp_max_ns: i64) -> Vec<usize> {
        let n = f.len();
        let comp_dev = if comp_dev.is_finite() { comp_dev.max(0.0) } else { 0.0 };
        let plain = |i: usize| f.values[i].is_finite() && f.quality[i].is_usable();
        // The elapsed time in whole nanoseconds; a span of the whole i64 range does not
        // overflow. It becomes a float only for a slope: two spans a nanosecond apart can
        // round to the same float, and CompMax is compared exactly.
        let elapsed_ns = |from: usize, to: usize| i128::from(f.ts[to]) - i128::from(f.ts[from]);
        let mut kept: Vec<usize> = Vec::new();
        // The door: the slopes from the last kept point that stay within `comp_dev` of every
        // sample since. A sample outside it closes the door: the sample before it is kept.
        let (mut low, mut high) = (f64::NEG_INFINITY, f64::INFINITY);
        let mut i = 0usize;
        while i < n {
            let Some(&last) = kept.last() else {
                kept.push(i);
                i += 1;
                continue;
            };
            let apart = elapsed_ns(last, i);
            let dt = apart as f64;
            if !plain(i) || !plain(last) || apart <= 0 {
                // No line to or from a sample without a value, or between two at one instant.
                if i - 1 > last && plain(i - 1) {
                    kept.push(i - 1);
                }
                kept.push(i);
                (low, high) = (f64::NEG_INFINITY, f64::INFINITY);
                i += 1;
                continue;
            }
            let slope = (f.values[i] - f.values[last]) / dt;
            let overdue = comp_max_ns > 0 && apart > i128::from(comp_max_ns);
            if (slope < low || slope > high || overdue) && i - 1 > last {
                // Start again from the sample before, and judge this one from there.
                kept.push(i - 1);
                (low, high) = (f64::NEG_INFINITY, f64::INFINITY);
                continue;
            }
            low = low.max((f.values[i] - comp_dev - f.values[last]) / dt);
            high = high.min((f.values[i] + comp_dev - f.values[last]) / dt);
            i += 1;
        }
        if kept.last().is_some_and(|&last| last + 1 < n) {
            kept.push(n - 1);
        }
        let pick_ts = |xs: &[i64]| kept.iter().map(|&k| xs[k]).collect::<Vec<_>>();
        let ingest_ts = f.ingest_ts.as_deref().map(pick_ts);
        f.values = kept.iter().map(|&k| f.values[k]).collect();
        f.quality = kept.iter().map(|&k| f.quality[k]).collect();
        f.ts = pick_ts(&f.ts);
        f.ingest_ts = ingest_ts;
        kept
    }

    /// Replace the samples with the regular grid a client retrieves from an archive (spec
    /// 075): one sample every `step_ns` from the first timestamp to the last, each on the line
    /// between the stored points around it (a grid instant that is a stored point has its
    /// value) and with the quality of the point before it. The expected interval becomes
    /// `step_ns` and ingest timestamps are dropped: a retrieved sample has none. Expects a
    /// frame sorted by time; changes nothing when `step_ns` is not above 0 or the frame is
    /// empty.
    pub fn interpolate(f: &mut SeriesFrame, step_ns: i64) {
        let (Some(&first), Some(&last)) = (f.ts.first(), f.ts.last()) else {
            return;
        };
        if step_ns <= 0 {
            return;
        }
        // In i128: the span may be the whole i64 range.
        let (start, step) = (i128::from(first), i128::from(step_ns));
        let count = ((i128::from(last) - start) / step) as usize + 1;
        let (mut ts, mut values, mut quality) =
            (Vec::with_capacity(count), Vec::with_capacity(count), Vec::with_capacity(count));
        // `after` is the first stored point later than the grid instant; `after - 1` is the
        // stored point at or before it.
        let mut after = 1usize;
        for k in 0..count {
            let t = (start + k as i128 * step) as i64;
            while after < f.len() && f.ts[after] <= t {
                after += 1;
            }
            let before = after - 1;
            let value = if after < f.len() && f.ts[before] < t {
                let span = (i128::from(f.ts[after]) - i128::from(f.ts[before])) as f64;
                let done = (i128::from(t) - i128::from(f.ts[before])) as f64;
                let share = done / span;
                // The difference of two huge values of opposite sign is not a number any
                // more; the weighted form of the same line always is.
                let direct = f.values[before] + (f.values[after] - f.values[before]) * share;
                if direct.is_finite() {
                    direct
                } else {
                    f.values[before] * (1.0 - share) + f.values[after] * share
                }
            } else {
                f.values[before]
            };
            ts.push(t);
            values.push(value);
            quality.push(f.quality[before]);
        }
        (f.ts, f.values, f.quality) = (ts, values, quality);
        f.ingest_ts = None;
        f.meta.expected_interval_ns = Some(step_ns);
    }

    /// Multiply values in `[from, from+len)` by `factor` (unit/scale error).
    pub fn scale(f: &mut SeriesFrame, from: usize, len: usize, factor: f64) -> (usize, usize) {
        let to = (from + len).min(f.len());
        for x in &mut f.values[from..to] {
            *x *= factor;
        }
        (from, to)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deterministic() {
        let a = generate(&SynthSpec::default());
        let b = generate(&SynthSpec::default());
        assert_eq!(a, b);
        assert_eq!(a.len(), 1440);
    }

    #[test]
    fn faults_keep_ingest_timestamps_with_their_samples() {
        let spec = SynthSpec { n: 1000, ..SynthSpec::default() };
        let plain = generate(&spec);
        // An ingest time that names its sample: the event time plus one.
        let ingest: Vec<i64> = plain.ts.iter().map(|t| t + 1).collect();
        let mut f = plain.with_ingest_ts(ingest).expect("same length");
        assert!(inject::typical(&mut f, &mut Rng::new(7), 50.0));
        inject::conflicting_duplicate(&mut f, 10, 1.0);
        inject::swap(&mut f, 3, 4);
        let ingest = f.ingest_ts.as_ref().expect("kept");
        assert_eq!(ingest.len(), f.len());
        assert!(f.ts.iter().zip(ingest).all(|(t, i)| *i == t + 1));
        // Without ingest timestamps nothing is added.
        let mut bare = generate(&spec);
        assert!(inject::typical(&mut bare, &mut Rng::new(7), 50.0));
        assert!(bare.ingest_ts.is_none() && bare.len() == f.len() - 1);
    }

    #[test]
    fn typical_faults_are_deterministic_and_refuse_a_short_series() {
        let make = || {
            let mut f = generate(&SynthSpec { n: 1000, ..SynthSpec::default() });
            assert!(inject::typical(&mut f, &mut Rng::new(3), 80.0));
            f
        };
        let (a, b) = (make(), make());
        let bits = |f: &SeriesFrame| f.values.iter().map(|v| v.to_bits()).collect::<Vec<_>>();
        assert_eq!((&a.ts, bits(&a)), (&b.ts, bits(&b)));
        // The gap takes 20 samples, the duplicate adds one at the end, out of order.
        assert_eq!(a.len(), 1000 - 20 + 1);
        assert!(!a.is_sorted());
        assert_eq!(a.values.iter().filter(|v| v.is_nan()).count(), 10);
        let mut short = generate(&SynthSpec { n: inject::TYPICAL_MIN_SAMPLES - 1, ..SynthSpec::default() });
        let before = short.clone();
        assert!(!inject::typical(&mut short, &mut Rng::new(3), 80.0));
        assert_eq!(short, before);
    }

    #[test]
    fn compress_keeps_the_points_a_swinging_door_keeps() {
        // A day at 1 s: noisy for a third, then quieter than the deviation, then a slow curve.
        let n = 86_400usize;
        let mut rng = Rng::new(5);
        let ts: Vec<i64> = (0..n as i64).map(|i| i * NS_PER_SEC).collect();
        let values: Vec<f64> = (0..n)
            .map(|i| match i {
                0..28_800 => 100.0 + 0.5 * rng.normal(),
                28_800..57_600 => 100.0 + 0.02 * rng.normal(),
                _ => 100.0 + 3.0 * ((i - 57_600) as f64 / 28_800.0).powi(2) + 0.02 * rng.normal(),
            })
            .collect();
        let truth = SeriesFrame::with_default_quality(SeriesMeta::new("p"), ts, values).unwrap();
        let (comp_dev, comp_max_ns) = (0.2, 2 * 3600 * NS_PER_SEC);
        let mut archive = truth.clone();
        let kept = inject::compress(&mut archive, comp_dev, comp_max_ns);
        assert_eq!((kept.first(), kept.last()), (Some(&0), Some(&(n - 1))));
        assert!(kept.windows(2).all(|w| w[0] < w[1]));
        assert_eq!(archive.len(), kept.len());
        assert!(kept.iter().zip(&archive.ts).all(|(&k, &t)| t == truth.ts[k]));
        assert!(kept.iter().zip(&archive.values).all(|(&k, &v)| v == truth.values[k]));
        // It compresses: the noisy third keeps most of its samples, the rest few.
        let in_first_third = kept.iter().filter(|&&k| k < 28_800).count();
        assert!(in_first_third > 10_000, "{in_first_third}");
        assert!(kept.len() - in_first_third < 200, "{}", kept.len() - in_first_third);
        for pair in kept.windows(2) {
            let (a, b) = (pair[0], pair[1]);
            // A point at least every CompMax.
            assert!(truth.ts[b] - truth.ts[a] <= comp_max_ns, "{a}..{b}");
            // Every dropped point is within the deviation of the line between its kept neighbours.
            let slope = (truth.values[b] - truth.values[a]) / (truth.ts[b] - truth.ts[a]) as f64;
            for (t, v) in truth.ts[a + 1..b].iter().zip(&truth.values[a + 1..b]) {
                let line = truth.values[a] + slope * (t - truth.ts[a]) as f64;
                assert!((v - line).abs() <= comp_dev + 1e-9, "sample at {t}: {v} against {line}");
            }
        }
        // The quiet third is held by CompMax alone: a point every two hours.
        let quiet: Vec<usize> = kept.iter().copied().filter(|k| (30_000..57_000).contains(k)).collect();
        assert!((3..=4).contains(&quiet.len()), "{quiet:?}");
        // Deterministic, and a deviation of 0 keeps every sample that is off a line.
        let mut again = truth.clone();
        assert_eq!(inject::compress(&mut again, comp_dev, comp_max_ns), kept);
        let mut exact = truth.clone();
        assert!(inject::compress(&mut exact, 0.0, comp_max_ns).len() > n / 2);
    }

    #[test]
    fn compress_keeps_what_is_no_plain_sample_and_survives_the_edges() {
        let meta = SeriesMeta::new("p");
        let ts: Vec<i64> = (0..10).map(|i| i * NS_PER_SEC).collect();
        let mut f = SeriesFrame::with_default_quality(meta.clone(), ts.clone(), vec![1.0; 10]).unwrap();
        f.values[4] = f64::NAN;
        f.quality[7] = Quality::Bad;
        f.ingest_ts = Some(ts.iter().map(|t| t + 5).collect());
        // Constant, so only the ends, the two samples without a plain value and their
        // neighbours remain.
        assert_eq!(inject::compress(&mut f, 0.1, 0), [0, 3, 4, 5, 6, 7, 8, 9]);
        assert!(f.values[2].is_nan() && f.quality[5] == Quality::Bad);
        assert_eq!(f.ingest_ts.as_ref().unwrap()[..3], [5, 3 * NS_PER_SEC + 5, 4 * NS_PER_SEC + 5]);
        // Nothing, one sample, and a span of the whole i64 range.
        let mut empty = SeriesFrame::with_default_quality(meta.clone(), Vec::new(), Vec::new()).unwrap();
        assert!(inject::compress(&mut empty, 0.1, 1).is_empty());
        let mut one = SeriesFrame::with_default_quality(meta.clone(), vec![7], vec![1.0]).unwrap();
        assert_eq!(inject::compress(&mut one, 0.1, 1), [0]);
        let mut wide =
            SeriesFrame::with_default_quality(meta, vec![i64::MIN, 0, i64::MAX], vec![1.0, 1.0, 1.0])
                .unwrap();
        // The two halves of the range are each within the longest CompMax; the whole is not.
        assert_eq!(inject::compress(&mut wide.clone(), 0.1, i64::MAX), [0, 1, 2]);
        assert_eq!(inject::compress(&mut wide, 0.1, 0), [0, 2]);
        inject::interpolate(&mut wide, i64::MAX);
        assert_eq!(
            (wide.ts.as_slice(), wide.values.as_slice()),
            (&[i64::MIN, -1, i64::MAX - 1][..], &[1.0, 1.0, 1.0][..])
        );
    }

    #[test]
    fn compress_compares_comp_max_in_whole_nanoseconds() {
        // Two spans a nanosecond apart round to the same float: the middle sample is the one
        // that keeps the archive within CompMax, and it is kept.
        let limit = 9_007_199_254_740_992i64;
        let mut f = SeriesFrame::with_default_quality(
            crate::frame::SeriesMeta::new("s"),
            vec![0, limit, limit + 1],
            vec![5.0; 3],
        )
        .unwrap();
        assert_eq!(inject::compress(&mut f, 1.0, limit), vec![0, 1, 2]);
        assert_eq!(f.ts, vec![0, limit, limit + 1]);
    }

    #[test]
    fn interpolate_stays_finite_between_huge_values_of_opposite_sign() {
        let mut f = SeriesFrame::with_default_quality(
            crate::frame::SeriesMeta::new("s"),
            vec![0, 2],
            vec![-1e308, 1e308],
        )
        .unwrap();
        inject::interpolate(&mut f, 1);
        assert_eq!(f.ts, vec![0, 1, 2]);
        assert_eq!(f.values, vec![-1e308, 0.0, 1e308]);
    }

    #[test]
    fn interpolate_draws_lines_between_the_stored_points() {
        let meta = SeriesMeta { expected_interval_ns: Some(1), ..SeriesMeta::new("p") };
        let mut f = SeriesFrame::new(
            meta,
            vec![0, 40, 100, 130],
            vec![0.0, 4.0, 4.0, 1.0],
            vec![Quality::Good, Quality::Uncertain, Quality::Good, Quality::Good],
        )
        .unwrap();
        f.ingest_ts = Some(vec![1, 41, 101, 131]);
        inject::interpolate(&mut f, 20);
        assert_eq!(f.ts, [0, 20, 40, 60, 80, 100, 120]);
        // Between two equal points the line is exactly flat.
        assert_eq!(f.values, [0.0, 2.0, 4.0, 4.0, 4.0, 4.0, 2.0]);
        use Quality::{Good, Uncertain};
        assert_eq!(f.quality, [Good, Good, Uncertain, Uncertain, Uncertain, Good, Good]);
        assert_eq!((f.ingest_ts.as_ref(), f.meta.expected_interval_ns), (None, Some(20)));
        // A step that is not above 0 changes nothing; a value that is not finite stays so.
        let before = f.clone();
        inject::interpolate(&mut f, 0);
        assert_eq!(f, before);
        f.values[1] = f64::NAN;
        inject::interpolate(&mut f, 10);
        assert_eq!(f.len(), 13);
        assert!(f.values[1].is_nan() && f.values[2].is_nan() && f.values[3].is_nan() && f.values[4] == 4.0);
    }
}

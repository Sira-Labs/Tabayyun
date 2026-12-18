//! `tabayyun bench run` (spec 050): the core's work on many synthetic series, timed by stage.
//!
//! What runs per series is what a run does in the core: profile, every built-in single-series
//! check with its default parameters, and the score; with `--cache` the series first goes
//! through the Parquet cache. The API, the job queue and the database are not part of it.

use clap::{Args, ValueEnum};
use serde::Serialize;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::{Duration, Instant};
use tabayyun_core::cache::{Cache, StoreConfig};
use tabayyun_core::synth::{self, inject, Rng, SynthSpec};
use tabayyun_core::time::NS_PER_SEC;
use tabayyun_core::{Check, CheckContext, Error, Finding, Profile, Registry, Scorer, SeriesFrame};

/// The exit criterion the projection is made for: 100 000 series on 8 cores.
pub const TARGET_SERIES: usize = 100_000;
pub const TARGET_CORES: usize = 8;

/// 2026-01-01T00:00:00Z: a year of samples from here fills twelve whole UTC months.
const START_NS: i64 = 1_767_225_600 * NS_PER_SEC;
/// Fewest samples per series the typical fault mix can be placed in.
const MIN_SAMPLES_FOR_FAULTS: usize = inject::TYPICAL_MIN_SAMPLES;
/// Most samples one series may hold: two years at a 1 s interval. A sample takes 17 bytes in
/// the frame (i64 timestamp, f64 value, one-byte quality), so a frame this long is about
/// 1 GiB per thread, and the checks' copies make the peak about 4.7 GiB per thread (80 bytes per
/// sample, see `docs/performance.md`). The earlier guard `n > 1 << 33` could
/// never fire: the i64 timestamp span below rejects anything over about 7.4 billion samples
/// first, which would be 120 GiB per thread.
const MAX_SAMPLES_PER_SERIES: u64 = 2 * 366 * 86_400;
/// Cache layer and (shared) source the benchmark writes under.
const LAYER: &str = "raw";
const SHARED_SOURCE: &str = "bench";

#[derive(Clone, Copy, Debug, PartialEq, Eq, ValueEnum, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Faults {
    /// Clean series: a daily sinusoid with noise.
    None,
    /// A gap, a flatline, five spikes, a run of NaNs and one duplicated sample per series.
    Typical,
}

#[derive(Args, Clone, Debug)]
pub struct BenchRunArgs {
    /// Number of synthetic series.
    #[arg(long, default_value_t = 1000)]
    pub series: usize,
    /// Days of data per series.
    #[arg(long, default_value_t = 365)]
    pub days: u64,
    /// Seconds between two samples.
    #[arg(long = "interval-s", default_value_t = 900)]
    pub interval_s: u64,
    /// Worker threads; one series at a time per thread. Default: the number of cores.
    #[arg(long)]
    pub threads: Option<usize>,
    /// Series `i` is generated from `seed + i`.
    #[arg(long, default_value_t = 42)]
    pub seed: u64,
    #[arg(long, value_enum, default_value_t = Faults::Typical)]
    pub faults: Faults,
    /// Write each series to a Parquet cache in this directory and read it back before the
    /// checks. The directory must be empty or absent; it is left in place afterwards.
    #[arg(long)]
    pub cache: Option<PathBuf>,
    /// With --cache: put every series under one source, as one connector does, instead of a
    /// source per series. A read then also fetches the files of the other series in the same
    /// bucket and month, so its cost grows with the number of series written.
    #[arg(long, requires = "cache")]
    pub cache_shared_source: bool,
    /// Print one JSON object instead of text.
    #[arg(long)]
    pub json: bool,
}

/// Time spent in one stage, summed over all threads.
#[derive(Debug, Clone, Serialize)]
pub struct StageTime {
    /// `generate`, `cache_write`, `cache_read`, `profile`, a check id, or `score`.
    pub stage: String,
    pub seconds: f64,
    /// Share of the summed stage time, 0..=1.
    pub share: f64,
    pub us_per_series: f64,
    /// Findings of a check; absent for the other stages.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub findings: Option<u64>,
    /// Series on which a check did not run for lack of metadata; absent for the other stages.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub skipped: Option<u64>,
}

#[derive(Debug, Clone, Serialize)]
pub struct CacheUse {
    pub dir: String,
    pub shared_source: bool,
    pub files: u64,
    pub bytes: u64,
}

/// Wall time for [`TARGET_SERIES`] on [`TARGET_CORES`] at the measured core-seconds per series.
#[derive(Debug, Clone, Serialize)]
pub struct Projection {
    pub series: usize,
    pub cores: usize,
    pub wall_s: f64,
    /// False only when this run was itself 100 000 series on 8 threads on a machine with at
    /// least 8 usable cores.
    pub is_projection: bool,
    pub basis: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct BenchReport {
    pub series: usize,
    pub days: u64,
    pub interval_s: u64,
    pub samples_per_series: usize,
    /// Samples the checks saw, over all series (after the injected gap and duplicate).
    pub samples: u64,
    pub threads: usize,
    pub seed: u64,
    pub faults: Faults,
    pub cache: Option<CacheUse>,
    pub wall_s: f64,
    pub series_per_s: f64,
    pub samples_per_s: f64,
    /// Time one core is taken by one series: the summed stage time over all threads (the
    /// core-seconds they were actually busy) ÷ series.
    pub core_s_per_series: f64,
    /// Peak resident memory of the process (Linux `VmHWM`); `null` where the OS does not say.
    pub peak_rss_bytes: Option<u64>,
    pub findings: u64,
    /// Check runs that were skipped for lack of metadata, over all series.
    pub checks_skipped: u64,
    pub stages: Vec<StageTime>,
    pub projection: Projection,
}

/// What one thread accumulated.
struct Tally {
    stage_time: Vec<Duration>,
    check_findings: Vec<u64>,
    check_skipped: Vec<u64>,
    samples: u64,
    cache_files: u64,
}

/// Indexes of the fixed stages in `Tally::stage_time`; the checks follow, then the score.
const GENERATE: usize = 0;
const CACHE_WRITE: usize = 1;
const CACHE_READ: usize = 2;
const PROFILE: usize = 3;
const FIRST_CHECK: usize = 4;

fn samples_per_series(days: u64, interval_s: u64) -> Result<usize, String> {
    if days == 0 {
        return Err("--days must be at least 1".into());
    }
    if interval_s == 0 {
        return Err("--interval-s must be at least 1 second".into());
    }
    let n = days.checked_mul(86_400).map(|s| s / interval_s).unwrap_or(u64::MAX);
    if n == 0 {
        return Err(format!("an interval of {interval_s} s gives no sample in {days} day(s)"));
    }
    // The last timestamp must fit in i64 nanoseconds, and the buffers in memory at all.
    let span_ns = i64::try_from(n).ok().and_then(|n| {
        i64::try_from(interval_s).ok()?.checked_mul(NS_PER_SEC)?.checked_mul(n)?.checked_add(START_NS)
    });
    if span_ns.is_none() {
        return Err(format!("{days} days at {interval_s} s is more than one series can hold"));
    }
    if n > MAX_SAMPLES_PER_SERIES {
        return Err(format!(
            "{days} days at {interval_s} s is {n} samples per series; the benchmark allows at most \
             {MAX_SAMPLES_PER_SERIES} (peak memory is about 80 bytes per sample per thread) — use fewer days or a longer interval"
        ));
    }
    usize::try_from(n).map_err(|_| format!("{n} samples per series do not fit this machine's address space"))
}

/// The cache directory must be absent or an empty directory: the run reads back what it
/// wrote and must find nothing else there.
fn check_cache_dir(dir: &Path) -> Result<(), String> {
    match std::fs::read_dir(dir) {
        Ok(mut entries) => match entries.next() {
            None => Ok(()),
            Some(_) => Err(format!(
                "cache directory {} is not empty; name an empty or absent directory (nothing is removed)",
                dir.display()
            )),
        },
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(format!("cannot use {} as the cache directory: {e}", dir.display())),
    }
}

/// Series `index` of the run: deterministic in `(seed, index)` and the shape arguments.
pub fn make_series(args: &BenchRunArgs, n: usize, index: usize) -> SeriesFrame {
    let seed = args.seed.wrapping_add(index as u64);
    let spec = SynthSpec {
        series_id: format!("bench-{index:06}"),
        start_ns: START_NS,
        n,
        interval_ns: args.interval_s as i64 * NS_PER_SEC,
        // One cycle per day, whatever the cadence.
        period: 86_400.0 / args.interval_s as f64,
        seed,
        ..SynthSpec::default()
    };
    let mut f = synth::generate(&spec);
    if args.faults == Faults::Typical {
        // `run` refuses a series too short for the mix, so this always applies.
        inject::typical(&mut f, &mut Rng::new(seed ^ 0xABCD), 8.0 * spec.amplitude);
    }
    f
}

/// Run the benchmark. Errors are sentences for the user.
pub fn run(args: &BenchRunArgs) -> Result<BenchReport, String> {
    if args.series == 0 {
        return Err("--series must be at least 1".into());
    }
    let available = std::thread::available_parallelism().map(usize::from).unwrap_or(1);
    let threads = match args.threads {
        Some(0) => return Err("--threads must be at least 1".into()),
        // Never more threads than series: a thread with nothing to do only adds to the wall
        // time and would make the core-seconds per series look larger than they are.
        Some(t) => t.min(args.series),
        None => available.min(args.series),
    };
    let n = samples_per_series(args.days, args.interval_s)?;
    if args.faults == Faults::Typical && n < MIN_SAMPLES_FOR_FAULTS {
        return Err(format!(
            "--faults typical needs at least {MIN_SAMPLES_FOR_FAULTS} samples per series, this is {n}; \
             use more days, a shorter interval or --faults none"
        ));
    }
    if let Some(dir) = &args.cache {
        check_cache_dir(dir)?;
    }
    let check_ids = Registry::builtin_ids();
    let n_stages = FIRST_CHECK + check_ids.len() + 1;
    let score_stage = n_stages - 1;

    let next = AtomicUsize::new(0);
    let stop = AtomicBool::new(false);
    let t0 = Instant::now();
    let results: Vec<Result<Tally, String>> = std::thread::scope(|scope| {
        let mut handles = Vec::with_capacity(threads);
        let mut spawn_error = None;
        for _ in 0..threads {
            let spawned = std::thread::Builder::new().name("bench".into()).spawn_scoped(scope, || {
                // A panicking worker must stop the others; a plain join would leave them
                // working through every series for nothing.
                match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    worker(args, n, check_ids, &next, &stop)
                })) {
                    Ok(Ok(tally)) => Ok(tally),
                    Ok(Err(e)) => {
                        stop.store(true, Ordering::Relaxed);
                        Err(e)
                    }
                    Err(_) => {
                        stop.store(true, Ordering::Relaxed);
                        Err("a benchmark thread panicked".to_string())
                    }
                }
            });
            match spawned {
                Ok(h) => handles.push(h),
                Err(e) => {
                    stop.store(true, Ordering::Relaxed);
                    spawn_error = Some(format!("cannot start a benchmark thread: {e}"));
                    break;
                }
            }
        }
        let mut results: Vec<Result<Tally, String>> = handles
            .into_iter()
            .map(|h| h.join().unwrap_or_else(|_| Err("a benchmark thread panicked".to_string())))
            .collect();
        if let Some(e) = spawn_error {
            results.insert(0, Err(e));
        }
        results
    });
    let wall_s = t0.elapsed().as_secs_f64();

    let mut total = Tally::new(n_stages, check_ids.len());
    for r in results {
        total.add(&r?);
    }
    let busy: f64 = total.stage_time.iter().map(Duration::as_secs_f64).sum();
    let mut names: Vec<String> =
        ["generate", "cache_write", "cache_read", "profile"].iter().map(|s| s.to_string()).collect();
    names.extend(check_ids.iter().map(|s| s.to_string()));
    names.push("score".into());
    let stages: Vec<StageTime> = names
        .into_iter()
        .enumerate()
        .filter(|(i, _)| args.cache.is_some() || (*i != CACHE_WRITE && *i != CACHE_READ))
        .map(|(i, stage)| {
            let seconds = total.stage_time[i].as_secs_f64();
            let check = (FIRST_CHECK..score_stage).contains(&i).then(|| i - FIRST_CHECK);
            StageTime {
                stage,
                seconds,
                share: if busy > 0.0 { seconds / busy } else { 0.0 },
                us_per_series: seconds * 1e6 / args.series as f64,
                findings: check.map(|c| total.check_findings[c]),
                skipped: check.map(|c| total.check_skipped[c]),
            }
        })
        .collect();

    let cache = match &args.cache {
        Some(dir) => Some(CacheUse {
            dir: dir.display().to_string(),
            shared_source: args.cache_shared_source,
            files: total.cache_files,
            bytes: dir_bytes(dir).map_err(|e| format!("cannot size the cache in {}: {e}", dir.display()))?,
        }),
        None => None,
    };
    // Core-seconds actually spent in the stages, not wall time × threads: with more threads
    // than work (or lopsided waves) the latter overstates the cost per series.
    let core_s_per_series = busy / args.series as f64;
    // A run is only its own measurement when it is the target run on a machine that has the
    // target's cores: 8 threads on 4 cores are 4 cores of work, not 8.
    let is_projection = projection_flag(args.series, threads, available);
    Ok(BenchReport {
        series: args.series,
        days: args.days,
        interval_s: args.interval_s,
        samples_per_series: n,
        samples: total.samples,
        threads,
        seed: args.seed,
        faults: args.faults,
        cache,
        wall_s,
        series_per_s: args.series as f64 / wall_s,
        samples_per_s: total.samples as f64 / wall_s,
        core_s_per_series,
        peak_rss_bytes: peak_rss_bytes(),
        findings: total.check_findings.iter().sum(),
        checks_skipped: total.check_skipped.iter().sum(),
        stages,
        projection: Projection {
            series: TARGET_SERIES,
            cores: TARGET_CORES,
            wall_s: core_s_per_series * TARGET_SERIES as f64 / TARGET_CORES as f64,
            is_projection,
            basis: format!(
                "{core_s_per_series:.4} core-seconds per series, measured on {} series with {threads} thread(s), \
                 times {TARGET_SERIES} series, divided by {TARGET_CORES} cores",
                args.series
            ),
        },
    })
}

impl Tally {
    fn new(n_stages: usize, n_checks: usize) -> Self {
        Tally {
            stage_time: vec![Duration::ZERO; n_stages],
            check_findings: vec![0; n_checks],
            check_skipped: vec![0; n_checks],
            samples: 0,
            cache_files: 0,
        }
    }

    fn add(&mut self, other: &Tally) {
        for (a, b) in self.stage_time.iter_mut().zip(&other.stage_time) {
            *a += *b;
        }
        for (a, b) in self.check_findings.iter_mut().zip(&other.check_findings) {
            *a += b;
        }
        for (a, b) in self.check_skipped.iter_mut().zip(&other.check_skipped) {
            *a += b;
        }
        self.samples += other.samples;
        self.cache_files += other.cache_files;
    }
}

/// One thread: take the next series index until none is left or another thread failed.
fn worker(
    args: &BenchRunArgs,
    n: usize,
    check_ids: &[&str],
    next: &AtomicUsize,
    stop: &AtomicBool,
) -> Result<Tally, String> {
    let checks: Vec<Box<dyn Check>> = check_ids
        .iter()
        .map(|id| Registry::build(id, &serde_json::Value::Null).map_err(|e| e.to_string()))
        .collect::<Result<_, _>>()?;
    // A cache handle per thread: each has its own small I/O runtime, so threads do not queue
    // behind one another's file operations.
    let cache = match &args.cache {
        Some(dir) => {
            let url = dir.to_str().ok_or("the cache directory is not valid UTF-8")?.to_string();
            Some(Cache::open(&StoreConfig { url, ..StoreConfig::default() }).map_err(|e| e.to_string())?)
        }
        None => None,
    };
    let scorer = Scorer::default();
    let score_stage = FIRST_CHECK + checks.len();
    let mut tally = Tally::new(score_stage + 1, checks.len());
    let mut findings: Vec<Finding> = Vec::new();
    loop {
        let index = next.fetch_add(1, Ordering::Relaxed);
        if index >= args.series || stop.load(Ordering::Relaxed) {
            return Ok(tally);
        }
        let t = Instant::now();
        let mut frame = make_series(args, n, index);
        tally.stage_time[GENERATE] += t.elapsed();

        if let Some(cache) = &cache {
            frame = through_cache(cache, frame, args.cache_shared_source, &mut tally)?;
        }
        tally.samples += frame.len() as u64;

        let t = Instant::now();
        let profile = Profile::compute(&frame);
        tally.stage_time[PROFILE] += t.elapsed();
        let ctx = CheckContext::from_frame(&frame).with_profile(profile);

        findings.clear();
        for (c, check) in checks.iter().enumerate() {
            let t = Instant::now();
            let out = check.run(&frame, &ctx);
            tally.stage_time[FIRST_CHECK + c] += t.elapsed();
            match out {
                Ok(o) => {
                    tally.check_findings[c] += o.findings.len() as u64;
                    // A check can also report itself skipped without an error (not its kind
                    // of series).
                    tally.check_skipped[c] += u64::from(!o.skipped.is_empty());
                    findings.extend(o.findings);
                }
                Err(Error::MissingMetadata { .. }) => tally.check_skipped[c] += 1,
                Err(e) => return Err(format!("{} failed on series {}: {e}", check.id(), frame.meta.id)),
            }
        }

        let t = Instant::now();
        let score = scorer.score_window(&frame.meta.id, &findings, ctx.window);
        tally.stage_time[score_stage] += t.elapsed();
        std::hint::black_box(score);
        // `frame` is dropped here, before the next series is made.
    }
}

/// Write `frame` to the cache, read it back and return what the cache holds for it.
fn through_cache(
    cache: &Cache,
    frame: SeriesFrame,
    shared_source: bool,
    tally: &mut Tally,
) -> Result<SeriesFrame, String> {
    let id = frame.meta.id.clone();
    let source = if shared_source { SHARED_SOURCE } else { id.as_str() };
    let t = Instant::now();
    let written = cache.write(LAYER, source, &frame).map_err(|e| e.to_string())?;
    tally.stage_time[CACHE_WRITE] += t.elapsed();
    tally.cache_files += written.files.len() as u64;
    let meta = frame.meta.clone();
    drop(frame);

    let t = Instant::now();
    let mut read = cache
        .read(LAYER, source, &[id.as_str()], written.start_ns, written.end_ns)
        .map_err(|e| e.to_string())?
        .pop()
        .ok_or_else(|| format!("the cache returned no frame for series {id}"))?;
    tally.stage_time[CACHE_READ] += t.elapsed();
    if read.len() != written.rows {
        return Err(format!(
            "the cache returned {} rows of series {id}, {} were written",
            read.len(),
            written.rows
        ));
    }
    // The cache stores observations; a series' metadata comes from the catalogue.
    read.meta = meta;
    Ok(read)
}

/// Bytes of all files under `dir`.
fn dir_bytes(dir: &Path) -> std::io::Result<u64> {
    let mut total = 0u64;
    let mut pending = vec![dir.to_path_buf()];
    while let Some(d) = pending.pop() {
        for entry in std::fs::read_dir(&d)? {
            let entry = entry?;
            let meta = entry.metadata()?;
            if meta.is_dir() {
                pending.push(entry.path());
            } else {
                total += meta.len();
            }
        }
    }
    Ok(total)
}

/// Peak resident set size from `/proc/self/status` (`VmHWM`, in kB); `None` where that file
/// or line does not exist (not Linux). Never estimated.
fn peak_rss_bytes() -> Option<u64> {
    let status = std::fs::read_to_string("/proc/self/status").ok()?;
    let line = status.lines().find(|l| l.starts_with("VmHWM:"))?;
    let kb: u64 = line.split_whitespace().nth(1)?.parse().ok()?;
    Some(kb * 1024)
}

/// Whether a run with `series` series on `threads` threads of a machine with `available`
/// cores has to be labelled a projection of the target run.
fn projection_flag(series: usize, threads: usize, available: usize) -> bool {
    series != TARGET_SERIES || threads != TARGET_CORES || available < TARGET_CORES
}

fn human_duration(s: f64) -> String {
    if s >= 3600.0 {
        format!("{:.2} h", s / 3600.0)
    } else if s >= 60.0 {
        format!("{:.1} min", s / 60.0)
    } else {
        format!("{s:.2} s")
    }
}

impl BenchReport {
    pub fn text(&self) -> String {
        use std::fmt::Write;
        let mut o = String::new();
        // Writing to a String cannot fail.
        let _ = writeln!(
            o,
            "series            {} × {} days at {} s ({} samples each, {} in total, faults: {})",
            self.series,
            self.days,
            self.interval_s,
            self.samples_per_series,
            self.samples,
            match self.faults {
                Faults::None => "none",
                Faults::Typical => "typical",
            }
        );
        let _ = writeln!(o, "threads           {}", self.threads);
        let _ = writeln!(o, "wall time         {}", human_duration(self.wall_s));
        let _ = writeln!(o, "series/s          {:.1}", self.series_per_s);
        let _ = writeln!(o, "samples/s         {:.0}", self.samples_per_s);
        let _ = writeln!(o, "core-s per series {:.5}", self.core_s_per_series);
        let _ = match self.peak_rss_bytes {
            Some(b) => writeln!(o, "peak memory       {:.1} MiB", b as f64 / (1024.0 * 1024.0)),
            None => writeln!(o, "peak memory       not available on this system"),
        };
        let _ =
            writeln!(o, "findings          {} ({} check runs skipped)", self.findings, self.checks_skipped);
        if let Some(c) = &self.cache {
            let _ = writeln!(
                o,
                "cache             {} files, {:.1} MiB in {} ({})",
                c.files,
                c.bytes as f64 / (1024.0 * 1024.0),
                c.dir,
                if c.shared_source { "one source" } else { "one source per series" }
            );
        }
        let _ = writeln!(o, "\n{:<36} {:>10} {:>7} {:>12}", "stage", "seconds", "share", "µs/series");
        for s in &self.stages {
            let _ = writeln!(
                o,
                "{:<36} {:>10.3} {:>6.1}% {:>12.1}",
                s.stage,
                s.seconds,
                s.share * 100.0,
                s.us_per_series
            );
        }
        let p = &self.projection;
        let _ = writeln!(
            o,
            "\n{} {} series on {} cores: {} ({})",
            if p.is_projection { "projection for" } else { "measured for" },
            p.series,
            p.cores,
            human_duration(p.wall_s),
            p.basis
        );
        o
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(series: usize, days: u64) -> BenchRunArgs {
        BenchRunArgs {
            series,
            days,
            interval_s: 900,
            threads: Some(2),
            seed: 42,
            faults: Faults::Typical,
            cache: None,
            cache_shared_source: false,
            json: false,
        }
    }

    /// A directory under the system's temporary directory, removed when dropped.
    struct TempDir(PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let nanos = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            let p = std::env::temp_dir().join(format!("tabayyun-bench-{tag}-{}-{nanos}", std::process::id()));
            std::fs::create_dir_all(&p).unwrap();
            TempDir(p)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn bench_run_defaults_small() {
        let r = run(&args(8, 30)).unwrap();
        assert_eq!((r.series, r.samples_per_series, r.threads), (8, 30 * 96, 2));
        // The gap takes n/50 samples of each series and the duplicate adds one.
        assert_eq!(r.samples, 8 * (2880 - 57 + 1));
        assert!(r.wall_s > 0.0 && r.series_per_s > 0.0 && r.samples_per_s > 0.0);
        // Core-seconds are the stage times summed over the threads, divided by the series.
        let busy: f64 = r.stages.iter().map(|s| s.seconds).sum();
        assert!((r.core_s_per_series - busy / 8.0).abs() < 1e-12);
        assert!(r.core_s_per_series <= r.wall_s * 2.0 / 8.0 + 1e-9);
        assert!(r.findings > 0, "the typical faults give findings");
        // Every stage but the cache's: generate, profile, each built-in check, score.
        let names: Vec<&str> = r.stages.iter().map(|s| s.stage.as_str()).collect();
        let mut expected = vec!["generate", "profile"];
        expected.extend(Registry::builtin_ids());
        expected.push("score");
        assert_eq!(names, expected);
        assert!((r.stages.iter().map(|s| s.share).sum::<f64>() - 1.0).abs() < 1e-9);
        // Checks that need metadata the synthetic series lacks are counted as skipped.
        let skipped = |id: &str| r.stages.iter().find(|s| s.stage == id).unwrap().skipped;
        assert_eq!(skipped("tby.latency"), Some(8));
        assert_eq!(skipped("tby.completeness"), Some(0));
        assert_eq!(r.checks_skipped, r.stages.iter().filter_map(|s| s.skipped).sum::<u64>());
        // 8 series on 2 threads is not the target, so the 8-core number is a projection.
        assert!(r.projection.is_projection);
        assert_eq!((r.projection.series, r.projection.cores), (100_000, 8));
        assert!((r.projection.wall_s - r.core_s_per_series * 100_000.0 / 8.0).abs() < 1e-9);
        if cfg!(target_os = "linux") {
            assert!(r.peak_rss_bytes.is_some_and(|b| b > 0));
        }
        let text = r.text();
        for word in ["wall time", "series/s", "samples/s", "core-s per series", "peak memory", "projection"] {
            assert!(text.contains(word), "{word} missing in:\n{text}");
        }
    }

    #[test]
    fn bench_json_is_one_object_with_the_named_fields() {
        let r = run(&args(4, 30)).unwrap();
        let v: serde_json::Value = serde_json::from_str(&serde_json::to_string(&r).unwrap()).unwrap();
        let o = v.as_object().expect("one JSON object");
        for field in [
            "series",
            "samples",
            "threads",
            "wall_s",
            "series_per_s",
            "samples_per_s",
            "core_s_per_series",
            "peak_rss_bytes",
            "findings",
            "stages",
            "projection",
        ] {
            assert!(o.contains_key(field), "{field} missing");
        }
        let stage = &v["stages"][0];
        assert_eq!(stage["stage"], "generate");
        assert!(stage["seconds"].is_number() && stage["share"].is_number());
        assert_eq!(v["projection"]["is_projection"], true);
        assert!(v["projection"]["wall_s"].is_number());
        assert!(v["cache"].is_null());
    }

    #[test]
    fn bench_is_deterministic_in_findings() {
        let (a, b) = (run(&args(6, 30)).unwrap(), run(&args(6, 30)).unwrap());
        assert_eq!((a.findings, a.samples, a.checks_skipped), (b.findings, b.samples, b.checks_skipped));
        // Bit patterns, since the injected NaNs are not equal to themselves.
        let bits = |a: &BenchRunArgs, i: usize| {
            let f = make_series(a, 2880, i);
            (f.ts, f.values.iter().map(|v| v.to_bits()).collect::<Vec<_>>())
        };
        assert_eq!(bits(&args(6, 30), 3), bits(&args(6, 30), 3));
        assert_ne!(bits(&args(6, 30), 3).1, bits(&args(6, 30), 4).1);
        // Another seed gives other series.
        assert_ne!(bits(&BenchRunArgs { seed: 7, ..args(6, 30) }, 3).1, bits(&args(6, 30), 3).1);
    }

    #[test]
    fn bench_threads_are_capped_at_the_number_of_series() {
        // 8 threads for 2 series: two threads work, six would only wait. The report says so
        // and the core-seconds stay those of the two series.
        let r = run(&BenchRunArgs { threads: Some(8), ..args(2, 30) }).unwrap();
        assert_eq!(r.threads, 2);
        let busy: f64 = r.stages.iter().map(|s| s.seconds).sum();
        assert!((r.core_s_per_series - busy / 2.0).abs() < 1e-12);
        assert!(r.core_s_per_series <= r.wall_s + 1e-9, "one thread works at a time here");
    }

    #[test]
    fn bench_projects_unless_the_target_run_ran_on_enough_cores() {
        assert!(!projection_flag(TARGET_SERIES, TARGET_CORES, TARGET_CORES));
        assert!(!projection_flag(TARGET_SERIES, TARGET_CORES, 16));
        // 8 threads on 4 cores are a projection, whatever the series count.
        assert!(projection_flag(TARGET_SERIES, TARGET_CORES, 4));
        assert!(projection_flag(TARGET_SERIES, 4, 16));
        assert!(projection_flag(TARGET_SERIES - 1, TARGET_CORES, 16));
    }

    #[test]
    fn bench_rejects_more_samples_than_one_series_may_hold() {
        // 1000 days at 1 s is 86.4 million samples: rejected with a sentence, not built.
        let err = run(&BenchRunArgs { interval_s: 1, ..args(4, 1000) }).unwrap_err();
        assert!(err.contains("at most") && err.contains("samples per series"), "{err}");
        assert!(err.contains("80 bytes per sample per thread"), "{err}");
    }

    #[test]
    fn bench_threads_do_not_change_findings() {
        let one = run(&BenchRunArgs { threads: Some(1), ..args(9, 30) }).unwrap();
        let four = run(&BenchRunArgs { threads: Some(4), ..args(9, 30) }).unwrap();
        assert_eq!((one.findings, one.samples), (four.findings, four.samples));
        let per_check = |r: &BenchReport| r.stages.iter().map(|s| s.findings).collect::<Vec<_>>();
        assert_eq!(per_check(&one), per_check(&four));
    }

    #[test]
    fn bench_cache_round_trip_and_refuses_non_empty_dir() {
        for shared in [false, true] {
            let tmp = TempDir::new("cache");
            let dir = tmp.0.join("store"); // absent: the run creates it
            let a = BenchRunArgs { cache: Some(dir.clone()), cache_shared_source: shared, ..args(5, 62) };
            let r = run(&a).unwrap();
            let c = r.cache.as_ref().expect("cache use is reported");
            // 62 days from 1 January: January, February and two days of March, per series.
            assert_eq!((c.files, c.shared_source), (15, shared));
            assert!(c.bytes > 0);
            // The cache holds the series sorted and without the duplicate: one sample less
            // per series than without the cache.
            let plain = run(&args(5, 62)).unwrap();
            assert_eq!(r.samples, plain.samples - 5);
            let names: Vec<&str> = r.stages.iter().map(|s| s.stage.as_str()).collect();
            assert_eq!(names[..4], ["generate", "cache_write", "cache_read", "profile"]);
            assert!(r.stages[1].seconds > 0.0 && r.stages[2].seconds > 0.0);
            assert!(r.findings > 0);

            // The directory now holds the run's files: a second run refuses it and removes nothing.
            let err = run(&a).unwrap_err();
            assert!(err.contains("not empty"), "{err}");
            assert_eq!(dir_bytes(&dir).unwrap(), c.bytes);
        }
        // An existing empty directory is accepted.
        let tmp = TempDir::new("empty");
        run(&BenchRunArgs { cache: Some(tmp.0.clone()), ..args(2, 30) }).unwrap();
    }

    #[test]
    fn bench_rejects_zero_series_threads_interval() {
        let err = |a: BenchRunArgs| run(&a).unwrap_err();
        assert!(err(args(0, 30)).contains("--series"));
        assert!(err(BenchRunArgs { threads: Some(0), ..args(4, 30) }).contains("--threads"));
        assert!(err(BenchRunArgs { interval_s: 0, ..args(4, 30) }).contains("--interval-s"));
        assert!(err(args(4, 0)).contains("--days"));
        // An interval longer than the span, a span too short for the faults, and a span no
        // series can hold are sentences too, not panics.
        assert!(err(BenchRunArgs { interval_s: 90_000, ..args(4, 1) }).contains("no sample"));
        assert!(err(args(4, 1)).contains("--faults typical needs"));
        assert!(err(BenchRunArgs { interval_s: 1, ..args(4, u64::MAX / 2) }).contains("more than one series"));
        run(&BenchRunArgs { faults: Faults::None, ..args(4, 1) }).unwrap();
    }
}

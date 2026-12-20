# Performance of the core

How long the core takes for many series, how to measure it on your own hardware, and what was
measured for the R0 exit criterion "100k series profiled in under one hour on 8 cores"
(spec 050).

**What is measured is the core only:** generating a synthetic series, optionally writing it
to the Parquet cache and reading it back, the profile, every built-in single-series check
with its default parameters, and the score. The API, the job queue, the connectors and the
database writes of findings and scores are **not** part of any number on this page; the
end-to-end number is a staging measurement that has not been made yet.

## Result

| | Measured on 4 cores | Projected to 8 cores |
|---|---|---|
| 100 000 series × 1 year at 15 minutes, without the cache | **9.2 min** (551.7 s) | 4.6 min |
| the same through the Parquet cache (measured on 45 000 series, see below) | 5.4 min for 45 000; 12.0 min for 100 000 by projection | 6.0 min |

The exit criterion is **met for the core, by a wide margin, and for 8 cores by projection
only**: this machine has 4 cores, and on those the full run took 9.2 minutes, a sixth of the
hour allowed. The 8-core figure is the measured core-seconds per series times 100 000
divided by 8; it is not a measurement. Whether a whole installation (API, queue, database)
does it in an hour is not known from this run; two findings below say where that would fail
today.

## Run it yourself

```sh
cd core && cargo build --release

# The default: 1 000 series of one year at 15 minutes on all cores (a few seconds).
target/release/tabayyun bench run

# The run of record: 100 000 series (about 10 minutes on 4 cores, 21 MiB of memory).
target/release/tabayyun bench run --series 100000 --json > run.json

# Through the Parquet cache (0.56 MiB of files per series-year at 15 minutes; DIR must be
# empty or absent and is left in place: remove it yourself).
target/release/tabayyun bench run --series 10000 --cache /var/tmp/tabayyun-bench
```

```
tabayyun bench run [--series N] [--days D] [--interval-s S] [--threads T] [--seed X]
                   [--faults none|typical] [--cache DIR [--cache-shared-source]] [--json]
```

- Series `i` is generated from `seed + i`: a daily sinusoid with Gaussian noise, starting on
  2026-01-01 UTC. With `--faults typical` (the default) each series also gets a flatline of
  a twentieth of its length, a run of NaNs of a hundredth, five spikes, a gap of a fiftieth
  and one sample duplicated at the end, so that it arrives out of order.
- `T` threads each take one series at a time and drop it before the next
  ([ADR-0027](adr/0027-out-of-core-is-one-series-at-a-time.md)).
- Checks that need metadata the synthetic series does not have (physical limits, a
  non-negative unit, arrival times, a site, a capacity, an energy unit) are counted as
  skipped, as in a real run: 7 of the 25 single-series checks. Cross-series checks need
  groups and are not part of this run; the criterion benchmarks below cover them.
- With `--cache DIR` each series is written to a cache in `DIR` and read back before the
  checks. Each series is its own source there, so that a read costs what the series' own
  twelve monthly files cost. `--cache-shared-source` puts all series under one source, as
  one connector does; see "Reads from a shared source" for what that shows.
- The same arguments give the same series and the same number of findings, with any number
  of threads; only the times differ.

### Reading the output

| Field | Meaning |
|---|---|
| `wall_s`, `series_per_s`, `samples_per_s` | Elapsed time and throughput of the whole run. `samples` counts what the checks saw. |
| `core_s_per_series` | The stage times summed over all threads, divided by series: the core-seconds the threads were actually busy, one series' share. Not `wall_s × threads ÷ series`, which counts threads that had nothing to do when there are more threads than series or uneven waves. It is the number to plan with. |
| `peak_rss_bytes` | Peak resident memory of the process, from `/proc/self/status` (`VmHWM`); `null` (text: "not available") on systems without it. |
| `findings`, `checks_skipped` | Findings over all series, and check runs skipped for lack of metadata. |
| `stages` | Time per stage summed over the threads, its share of that sum, and microseconds per series; for a check also its findings and skips. |
| `projection` | `core_s_per_series × 100 000 ÷ 8`: the wall time of 100 000 series on 8 cores. `is_projection` is false only when the run itself was 100 000 series on 8 threads on a machine with at least 8 usable cores; 8 threads on 4 cores are a projection too. |

**How to read the projection.** It assumes that the time per series does not depend on how
many series there are, and that 8 cores do twice the work of 4. The first holds by
construction (series are independent; the 100 000-series run and a 2 000-series run gave
the same 0.022 core-seconds per series). The second was measured only up to the 4 cores of
this machine, where it holds (table below); memory bandwidth, shared caches and
hyper-threads can make cores 5 to 8 worth less than cores 1 to 4, and this run cannot say by
how much. For your own planning: `hours = series × core_s_per_series ÷ cores ÷ 3600`, with
`core_s_per_series` taken from a run at your cadence and history length on your machine.

## Measurements

Machine: 4 vCPUs (Intel Xeon, family 6 model 173, 2.3 GHz, KVM guest, one thread per core),
15.7 GiB of memory, Ubuntu 24.04, Linux 6.18, rustc 1.97.0, `cargo build --release` (thin
LTO, one codegen unit). Date: 2026-12-15. Code: the spec 050 branch as merged (`dd72377`;
the benchmark itself came in `a43cc76`, after the spec-only commit). Seed 42,
`--faults typical`, 365 days. Raw JSON of every run was kept with the session; the commands
are complete below.

| Run | Command (`tabayyun bench run …`) | Series × samples | Threads | Wall | Series/s | Samples/s | Core-s per series | Peak memory | 100 000 on 8 cores (projection) |
|---|---|---|---|---|---|---|---|---|---|
| Full run, 15 min | `--series 100000 --days 365 --interval-s 900 --threads 4` | 100 000 × 35 040 | 4 | 551.7 s | 181.3 | 6.22 M | 0.0221 | 21 MiB | 276 s (4.6 min) |
| Through the cache, 15 min | `--series 45000 --days 365 --interval-s 900 --threads 4 --cache DIR` | 45 000 × 35 040 | 4 | 324.5 s | 138.7 | 4.76 M | 0.0288 | 136 MiB | 361 s (6.0 min) |
| 60 s cadence | `--series 2000 --days 365 --interval-s 60 --threads 4` | 2 000 × 525 600 | 4 | 189.2 s | 10.6 | 5.45 M | 0.378 | 166 MiB | 4 730 s (1.31 h) |
| 1 s cadence | `--series 4 --days 365 --interval-s 1 --threads 2` | 4 × 31 536 000 | 2 | 72.5 s | 0.055 | 1.71 M | 36.2 | 4 428 MiB | 126 h |
| 1 s cadence, one thread | `--series 2 --days 365 --interval-s 1 --threads 1` | 2 × 31 536 000 | 1 | 68.6 s | 0.029 | 0.90 M | 34.3 | 2 332 MiB | 119 h |

Notes on these runs:

- **Samples.** The "Series × samples" column is the generated count per series. `Samples/s`
  and `core-s per series` count the samples the checks saw: the typical faults remove a
  fiftieth as a gap and add one duplicate, so 35 040 generated are 34 341 seen (6.22 M/s ×
  551.7 s ÷ 100 000). Core-seconds are the stage times summed over the threads, not wall
  time × threads; for the full run the two agree to within a percent (21.9 ms of stages per
  series against 22.1 ms of wall time × 4 threads), because all four threads were busy
  throughout.
- **Findings.** The full run gave 3 509 968 findings (35.1 per series) and 700 000 skipped
  check runs (7 per series). Two runs with the same arguments, and runs with 1 and 4
  threads, give the same count (tests `bench_is_deterministic_in_findings`,
  `bench_threads_do_not_change_findings`; the 2 000-series runs below all gave 70 130).
- **The cache run has 45 000 series, not 100 000**, because the files of 100 000 would not
  fit on this machine's disk: 45 000 series took 26.5 GB of Parquet (0.562 MiB per
  series-year, 16.9 bytes per sample; random noise does not compress) and 30.2 GB on ext4
  with its directories. 100 000 series need about 59 GB of files (67 GB on disk). On 4 cores
  100 000 series through the cache take 12.0 minutes by projection from the 45 000.
  The cache holds a series sorted and without its duplicate, so the checks find 2 000 fewer
  findings per 2 000 series there (the out-of-order finding of each).
- **The 1 s run used 2 threads**, not 4: one series of a year at 1 s peaks at 2.3 GiB, and
  four at once would have taken 9.3 of this machine's 15.7 GiB. Per series it costs the same
  with one thread and with two.
- **CPU time** as the shell's `time` reports it (user + system) agrees with
  `wall × threads` within 1 % for the runs without the cache (full run: 2 205 s against
  2 207 s) and within 1 % with it (the cache's two I/O threads per worker do little work).

### Scaling with threads

2 000 series, 15 minutes, `--threads T`:

| Threads | Wall | Series/s | Core-s per series | Speed-up | Peak memory |
|---|---|---|---|---|---|
| 1 | 44.6 s | 44.8 | 0.02231 | 1.00 | 12.1 MiB |
| 2 | 22.3 s | 89.6 | 0.02231 | 2.00 | 15.1 MiB |
| 3 | 14.8 s | 134.9 | 0.02224 | 3.01 | 17.9 MiB |
| 4 | 11.1 s | 179.4 | 0.02230 | 4.00 | 21.1 MiB |

Linear up to the 4 cores there are; each thread adds 3 MiB. Asking for 8 threads on these
4 cores gives no more throughput (155 series/s in an earlier run of the same 2 000 series).

### Scaling with cadence, and memory per series

One thread, 365 days, so that the peak memory is that of one series at a time:

| Cadence | Samples per series | Core-s per series | ns per sample | Peak memory | Peak memory through the cache |
|---|---|---|---|---|---|
| 15 min | 35 040 | 0.0241 | 702 | 10.8 MiB | 26.2 MiB |
| 60 s | 525 600 | 0.363 | 706 | 49.5 MiB | 120.5 MiB |
| 1 s | 31 536 000 | 34.3 | 1 109 | 2 332 MiB | 2 811 MiB |

The cost per sample is flat from 15 minutes to 60 seconds and 1.6 times higher at 1 s,
where a series no longer fits any CPU cache and the sorts of the robust statistics are
n log n. The peak is about 80 bytes per sample of the series being worked on (the frame
itself is 17 bytes per sample: the rest is the copy each check normalises, and the profile's
sorted copies); the process itself takes about 8 MiB.

**Sizing rule.** Memory ≈ 10 MiB + threads × 80 bytes × samples of the longest series in the
window. Reading the series from the cache raises its part to 94 bytes per sample (1 s) and
240 (60 s) in total; for 15-minute data the cache run's peak is 10 MiB + threads × 32 MiB
(26 MiB for one thread against 11 MiB, 136 MiB for the four threads of the cache run). CPU ≈
0.7 µs per
sample and core up to one-minute data, 1.1 µs at one-second data; add 0.3 µs per sample for
the cache's write and read.

## Per-stage and per-check costs

Milliseconds per series and share of the summed stage time, from the runs in the first
table. Findings and skips are those of the full run.

| Stage | Full run, 15 min | Through the cache, 15 min | 60 s | 1 s | Findings (full run) | Skipped |
|---|---|---|---|---|---|---|
| `generate` | 1.128 (5.1 %) | 1.124 (3.9 %) | 17.1 (4.6 %) | 1 173 (3.3 %) | | |
| `cache_write` | | 6.469 (22.6 %) | | | | |
| `cache_read` | | 4.467 (15.6 %) | | | | |
| `profile` | 4.854 (22.1 %) | 4.457 (15.5 %) | 93.8 (25.0 %) | 8 905 (25.0 %) | | |
| `tby.completeness` | 0.395 (1.8 %) | 0.176 (0.6 %) | 8.8 (2.4 %) | 981 (2.8 %) | 200 000 | 0 |
| `tby.staleness` | 0.027 (0.1 %) | 0.031 (0.1 %) | 0.7 (0.2 %) | 52 (0.1 %) | 0 | 0 |
| `tby.timestamp_integrity` | 0.158 (0.7 %) | 0.026 (0.1 %) | 3.0 (0.8 %) | 338 (1.0 %) | 100 000 | 0 |
| `tby.sampling_regularity` | 0.552 (2.5 %) | 0.339 (1.2 %) | 10.3 (2.8 %) | 1 207 (3.4 %) | 0 | 0 |
| `tby.value_type` | 0.292 (1.3 %) | 0.081 (0.3 %) | 7.4 (2.0 %) | 746 (2.1 %) | 100 000 | 0 |
| `tby.flatline` | 0.582 (2.7 %) | 0.379 (1.3 %) | 11.5 (3.1 %) | 1 358 (3.8 %) | 124 525 | 0 |
| `tby.physical_range` | 0.000 | 0.001 | 0.001 | 0.002 | 0 | 100 000 |
| `tby.non_negative` | 0.000 | 0.000 | 0.001 | 0.001 | 0 | 100 000 |
| `tby.quality_flags` | 0.276 (1.3 %) | 0.060 (0.2 %) | 5.2 (1.4 %) | 695 (2.0 %) | 0 | 0 |
| `tby.operational_range` | 0.277 (1.3 %) | 0.065 (0.2 %) | 5.4 (1.5 %) | 754 (2.1 %) | 0 | 0 |
| `tby.spikes` | 3.779 (17.2 %) | 3.534 (12.3 %) | 66.1 (17.6 %) | 4 331 (12.2 %) | 501 327 | 0 |
| `tby.rate_of_change` | 0.352 (1.6 %) | 0.141 (0.5 %) | 8.4 (2.3 %) | 942 (2.6 %) | 584 116 | 0 |
| `tby.resolution_loss` | 1.026 (4.7 %) | 0.830 (2.9 %) | 20.1 (5.4 %) | 1 999 (5.6 %) | 1 700 000 | 0 |
| `tby.interpolation_artifacts` | 0.361 (1.6 %) | 0.146 (0.5 %) | 7.7 (2.0 %) | 960 (2.7 %) | 0 | 0 |
| `tby.latency` | 0.000 | 0.000 | 0.001 | 0.001 | 0 | 100 000 |
| `tby.scale_shift` | 1.260 (5.7 %) | 1.045 (3.6 %) | 20.7 (5.5 %) | 2 125 (6.0 %) | 0 | 0 |
| `tby.noise_level` | 1.313 (6.0 %) | 1.095 (3.8 %) | 21.0 (5.6 %) | 2 002 (5.6 %) | 100 000 | 0 |
| `tby.level_drift` | 3.134 (14.3 %) | 2.711 (9.5 %) | 22.8 (6.1 %) | 2 104 (5.9 %) | 0 | 0 |
| `tby.distribution_drift` | 0.524 (2.4 %) | 0.273 (1.0 %) | 18.4 (4.9 %) | 1 909 (5.4 %) | 0 | 0 |
| `tby.changepoint` | 0.918 (4.2 %) | 0.711 (2.5 %) | 18.1 (4.8 %) | 2 065 (5.8 %) | 0 | 0 |
| `tby.seasonality_break` | 0.714 (3.3 %) | 0.508 (1.8 %) | 7.9 (2.1 %) | 919 (2.6 %) | 100 000 | 0 |
| `energy.metering.usage_plausibility` | 0.001 | 0.001 | 0.002 | 0.006 | 0 | 100 000 |
| `energy.pv.irradiance_limits` | 0.001 | 0.001 | 0.001 | 0.002 | 0 | 100 000 |
| `energy.pv.time_shift` | 0.000 | 0.001 | 0.001 | 0.001 | 0 | 100 000 |
| `energy.pv.clipping` | 0.001 | 0.001 | 0.001 | 0.002 | 0 | 100 000 |
| `score` | 0.007 | 0.008 | 0.013 | 0.016 | | |
| **All stages** | **21.9** | **28.7** | **375** | **35 565** | 3 509 968 | 700 000 |

What the table says:

- **Three stages are half of a run**: the profile (22 %), `tby.spikes` (17 %) and
  `tby.level_drift` (14 %). Each has a reason in what it computes. The profile sorts the
  values and their differences several times for its quantiles and robust scales. The
  spikes check keeps a sorted window of 21 samples around every sample. The level drift
  takes the median slope over all pairs of daily medians (Theil–Sen): 66 000 slopes for a
  year, whatever the cadence, which is why its share falls from 14 % to 6 % at 60 s.
- **The checks are faster on series from the cache** (0.06 to 0.4 ms instead of 0.28 to
  0.6 ms for the simple ones): such a series is sorted and has no duplicates, so the
  normalisation every check starts with is a copy. The run without the cache feeds each
  series as generated, with a duplicate at its end, and each check sorts it again: about
  0.25 ms per check and series. A real run reads from the cache.
- **The cache costs as much as half of the checks**: 6.5 ms to encode and write and 4.5 ms
  to read and decode a series-year, against 16.6 ms for profile, checks and score.
- **No stage grows quadratically in the samples after the fixes below.** Per sample, 1 s
  data costs between 0.75 and 3.0 times what 15-minute data costs
  (`tby.distribution_drift` 4.0 times, from 15 to 60 ns, its segments each sorting more
  values); the rest is cache effects (1 s of data no longer fits any CPU cache) and the
  n log n sorts of the robust statistics. `tby.timestamp_integrity` is the one rewritten
  path that sorts: its index when the input is out of order, which the generated series
  always is because of the duplicate at the end; a series in order is one pass.
- `tby.resolution_loss` gives 17 findings on every one of these series, whose values are
  full-precision floating-point noise. That looks like a false alarm of the check on this
  kind of series and is noted here for the detection benchmark (S13-6); it is not a
  performance matter and nothing was changed.

## What the run found, and what was fixed

Every fix leaves results unchanged: all existing tests and golden fixtures pass as they
were, the findings of the benchmark are the same before and after (70 130 on 2 000 series
without the cache, 68 130 through it), and the two rewritten kernels (spikes, duplicate
timestamps) each have a test that compares them, bit for bit, with the code they replace.
Times are milliseconds per series from `--series 2000 --threads 4`, before and after, on the
same series.

| Fix | Where | Before | After |
|---|---|---|---|
| The Hampel filter sorted the 21-sample window of every sample and then its deviations, allocating for each. It now keeps the window sorted while it moves (one insertion, one removal) and merges the median deviation outward from the median. | `checks/spikes.rs` | 11.47 | 3.94 (2.9×) |
| Duplicate timestamps were found with a hash map from every timestamp to its first index: a cache miss per sample and a table of 1.1 GB (computed) for a year at 1 s; its time per sample grew seven-fold from 15-minute to 1 s data (23 → 173 ns). Now one pass when the series is in order, a sorted index otherwise. | `checks/timestamp_integrity.rs` | 0.82; 0.92 through the cache; 5 465 at 1 s | 0.17; 0.03 through the cache; 322 at 1 s |
| Every check normalises its input (sort by time, drop exact duplicates). For a series whose timestamps strictly increase, which is every series read from the cache, that is now a copy instead of an index sort and a sample-by-sample rebuild. | `frame.rs` (`normalized`) | through the cache: `tby.value_type` 0.190, `tby.quality_flags` 0.176 | 0.083 and 0.063; the copy alone is 0.03 (`kernel/normalize_sorted` below) |
| A cache read copied a series' rows twice more than needed (once to hand them over, once to drop overwritten timestamps). | `cache.rs` (read) | 5.58; 4 771 MiB peak for a year at 1 s | 4.39; 2 811 MiB |

Together, per series (core-seconds, same 2 000 series):

| | Before | After | |
|---|---|---|---|
| 15 min, without the cache | 0.0305 | 0.0230 | 1.33× |
| 15 min, through the cache | 0.0414 | 0.0293 | 1.41× |
| 1 s, without the cache (2 series, 1 thread) | 46.5 | 34.3 | 1.36× |
| 1 s, through the cache (2 series, 1 thread) | 53.7 | 35.6 | 1.51× |

The full run of 100 000 series took 601.6 s with the first two fixes (spikes and the copy
path) and 551.7 s with all four; it was not run on the code before any fix, whose
0.0305 core-seconds per series give 762 s.

### Found and not fixed

- **Reads from a shared source grow with the number of series in it.** The cache keeps one
  directory per source, bucket (64 per source) and month; a read of one series lists that
  directory and fetches every file in it, then drops the files of other series by their
  footer statistics. With every series written on its own, as the API writes them, a
  directory holds one file per series of the bucket, so reading one series costs time in
  proportion to the series of the source:

  | Series in one source (`--cache-shared-source`) | Read, ms per series (mean over the run) | Core-s per series |
  |---|---|---|
  | each its own source | 4.4 | 0.0293 |
  | 400 | 6.3 | 0.0325 |
  | 1 600 | 12.3 | 0.0423 |
  | 6 400 | 38.1 | 0.0685 |

  The run fills the source as it goes, so on average half of its series are present at a
  read: that is about 10 µs per series present. Extrapolated (not measured), a read from a
  source that holds 100 000 series costs about a second, and reading all of them one at a
  time about 29 hours of core time, against 0.6 hours for everything else. This cannot be
  fixed without changing what is stored where (the key does not name the series), which
  ADR-0003 and spec 006 decide, so it is left for a decision; ADR-0027 lists the options.
- **A dataset run reads all its series in one call** (`services/dataset_runs.py`, `_read`),
  and the cache's read holds 48 bytes per row while it assembles them. For 100 000 series of
  a year at 15 minutes that is about 170 GB (computed from the row size, not measured). The
  core is fast enough for the exit criterion; the run executor cannot do such a run today.
  ADR-0027 decides how it should.
- **Headroom that was left alone** because nothing there is out of proportion: the
  profile's five full sorts could be selections where only one quantile is read (about 2 of
  its 4.9 ms; estimated, not measured), and normalising a series that is out of order costs
  0.25 ms per check because each check does it again.

## Kernel benchmarks (criterion)

```sh
cd core
cargo bench -p tabayyun-core              # all, about five minutes
cargo bench -p tabayyun-core -- spikes    # one, by a part of its name
```

`core/tabayyun-core/benches/kernels.rs` has one benchmark per built-in check, taken from the
registry, and one each for the profile, the score, the normalisation, the M4 downsample, the
alignment of two series and the cache's encode and decode. A new single-series check is
benchmarked without a line there. A check that cannot run on a fixture must be listed with
the reason in `NOT_BENCHMARKED` (`benches/support/fixture.rs`); the test
`every_check_is_benchmarked_or_listed` fails when a check is neither benchmarked nor listed,
or when it skips its fixture. The list is empty today: all 34 checks are benchmarked.

Fixtures: one year at 15 minutes (35 040 samples) with the typical faults and the metadata
the range and latency checks need; the energy and cross-series checks run on series shaped
for them (irradiance and PV power following a daily sun, energy per interval with its
register, a turbine's power against wind speed, pairs of series for the groups). They show
what a check costs, not what it detects. Throughput counts the samples of all series a
check is given.

CI compiles the benchmarks (clippy's `--all-targets`) and does not run them: shared runners
give no stable numbers. Criterion keeps the last run under `core/target/criterion/` and
prints the change against it, so a slowdown shows when you run the same benchmark before
and after a change on the same machine.

Measured on the machine above, 2026-12-16: criterion's estimate of the time per run with
its 95 % interval. `kernel/score` scores the findings of the fixture, so its samples per
second say nothing; `normalize_sorted` is the copy path a series from the cache takes.

| Benchmark | Time | 95 % interval | Samples per second |
|---|---|---|---|
| `check/tby.completeness` | 383.08 µs | 382.88 – 383.34 µs | 89.6 M |
| `check/tby.staleness` | 17.235 µs | 17.197 – 17.269 µs | 1 992.5 M |
| `check/tby.timestamp_integrity` | 143.27 µs | 142.64 – 144.07 µs | 239.7 M |
| `check/tby.sampling_regularity` | 544.76 µs | 544.49 – 545.05 µs | 63.0 M |
| `check/tby.value_type` | 307.57 µs | 306.71 – 308.37 µs | 111.7 M |
| `check/tby.flatline` | 614.00 µs | 613.59 – 614.44 µs | 55.9 M |
| `check/tby.physical_range` | 332.19 µs | 331.98 – 332.46 µs | 103.4 M |
| `check/tby.non_negative` | 344.96 µs | 343.84 – 346.62 µs | 99.6 M |
| `check/tby.quality_flags` | 308.35 µs | 307.99 – 308.77 µs | 111.4 M |
| `check/tby.operational_range` | 313.10 µs | 312.17 – 313.97 µs | 109.7 M |
| `check/tby.spikes` | 3.8575 ms | 3.8415 – 3.8767 ms | 8.9 M |
| `check/tby.rate_of_change` | 364.23 µs | 363.25 – 365.41 µs | 94.3 M |
| `check/tby.resolution_loss` | 1.0207 ms | 1.0194 – 1.0219 ms | 33.6 M |
| `check/tby.interpolation_artifacts` | 386.81 µs | 386.40 – 387.14 µs | 88.8 M |
| `check/tby.latency` | 60.396 µs | 60.365 – 60.429 µs | 568.6 M |
| `check/tby.scale_shift` | 1.2304 ms | 1.2289 – 1.2324 ms | 27.9 M |
| `check/tby.noise_level` | 1.3217 ms | 1.3203 – 1.3236 ms | 26.0 M |
| `check/tby.level_drift` | 2.9656 ms | 2.9538 – 2.9788 ms | 11.6 M |
| `check/tby.distribution_drift` | 453.55 µs | 451.48 – 455.62 µs | 75.7 M |
| `check/tby.changepoint` | 851.55 µs | 848.98 – 854.83 µs | 40.3 M |
| `check/tby.seasonality_break` | 687.09 µs | 686.55 – 687.66 µs | 50.0 M |
| `check/energy.metering.usage_plausibility` | 980.43 µs | 971.74 – 989.72 µs | 35.7 M |
| `check/energy.pv.irradiance_limits` | 6.9014 ms | 6.8838 – 6.9218 ms | 5.1 M |
| `check/energy.pv.time_shift` | 553.90 µs | 553.08 – 554.97 µs | 63.3 M |
| `check/energy.pv.clipping` | 1.2120 ms | 1.2096 – 1.2162 ms | 28.9 M |
| `check/tby.correlation_break` | 5.2144 ms | 5.2043 – 5.2243 ms | 13.2 M |
| `check/tby.redundant_disagreement` | 3.7323 ms | 3.7188 – 3.7433 ms | 18.4 M |
| `check/tby.balance_residual` | 2.7998 ms | 2.7972 – 2.8031 ms | 24.5 M |
| `check/energy.metering.register_reconciliation` | 5.9165 ms | 5.8657 – 6.0041 ms | 11.8 M |
| `check/energy.metering.reactive_without_active` | 5.7506 ms | 5.7305 – 5.7736 ms | 12.2 M |
| `check/energy.pv.irradiance_consistency` | 5.1596 ms | 5.1456 – 5.1762 ms | 20.4 M |
| `check/energy.wind.power_curve_outlier` | 3.6451 ms | 3.6427 – 3.6476 ms | 19.2 M |
| `kernel/profile` | 4.5836 ms | 4.5705 – 4.5969 ms | 7.5 M |
| `kernel/normalize_unsorted` | 259.84 µs | 259.47 – 260.37 µs | 132.2 M |
| `kernel/normalize_sorted` | 30.506 µs | 30.461 – 30.551 µs | 1 125.7 M |
| `kernel/score` | 1.4689 µs | 1.4639 – 1.4749 µs | 23 379.0 M |
| `kernel/downsample_m4` | 146.30 µs | 146.10 – 146.52 µs | 234.7 M |
| `kernel/align_two_series` | 628.12 µs | 626.69 – 629.85 µs | 109.3 M |
| `kernel/cache_encode` | 5.8988 ms | 5.8764 – 5.9194 ms | 5.8 M |
| `kernel/cache_decode` | 3.7333 ms | 3.7289 – 3.7389 ms | 9.2 M |

## What was not measured

- Anything outside the core: API, queue, connectors, database writes, S3. The cache numbers
  are for a local disk with the files still in the page cache when they are read back.
- 8 cores. Scaling was measured from 1 to 4 threads only.
- A cache run of 100 000 series (45 000 fitted on the disk), and a shared-source cache run
  beyond 6 400 series.
- More than two series in memory at once at 1 s cadence.
- Cross-series checks at scale (they are in the criterion benchmarks only), and real data:
  every series here is a sinusoid with noise and a fixed set of faults.

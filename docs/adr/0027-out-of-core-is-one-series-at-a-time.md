# ADR-0027: Out-of-core is one series at a time; no streaming engine

- **Status:** Accepted
- **Date:** 2026-12-16
- **Deciders:** maintainers (standing decision on technical design)

## Context

ADR-0015 made the checks Rust kernels over `SeriesFrame` buffers and left one question to
the performance run of S13-3: how a run executes when its data does not fit in memory
("100k series × one year"), between streaming batches through the existing kernels,
DataFusion and Polars.

The run was made (spec 050, [`docs/performance.md`](../performance.md)); on 4 cores:

| Series of one year | Samples | Core-seconds per series | Peak memory, one series at a time | The same, read from the cache |
|---|---|---|---|---|
| 15 minutes | 35 040 | 0.022 | 3 MiB per thread (process: 11 MiB) | 26 MiB |
| 60 seconds | 525 600 | 0.36 | 50 MiB | 121 MiB |
| 1 second | 31 536 000 | 34 | 2 332 MiB | 2 811 MiB |

- 100 000 series of a year at 15 minutes were profiled, checked and scored in 9.2 minutes
  with a peak of 21 MiB for the whole process, because each of the four threads held one
  series and dropped it before the next. The data as a whole (3.5 × 10⁹ samples, 60 GB as
  frames) was never in memory and did not need to be.
- Memory is about 80 bytes per sample of the series being worked on, per thread. The frame
  is 17 of them; the rest are the copies the kernels make (each check normalises its input,
  the profile sorts copies for its quantiles).
- A year at 1 s is the largest series the roadmap names. It fits: 2.3 GiB per thread,
  2.8 GiB when it comes from the cache. It does not fit comfortably eight at a time on a
  small server (8 threads × 2.8 GiB = 22 GiB).
- Every single-series check needs the whole window of its series at once (robust statistics
  over all values, segments compared with each other, a seasonal profile); none works on a
  stream of batches without being rewritten. A cross-series check needs the members of its
  group together, at most 32 series, and `align` already refuses more than 20 million cells.

So the unit that has to fit in memory is one series (or one group) over the run's window,
not the dataset. What does not fit is only what the run executor does today, outside the
kernels: a dataset run asks the cache for all its series in one call
(`services/dataset_runs.py`), and the cache holds 48 bytes per row while it assembles them,
which is about 170 GB for 100 000 series of a year at 15 minutes (computed, not measured).

## Decision

- **A run works on one series at a time per worker thread**: read the series' window, make
  its profile, run its checks, score it, hand the results on, drop it. A group of a
  cross-series check is read and dropped as one unit. No part of a run holds the series of a
  dataset together. `tabayyun bench run` is built this way and is the reference for it.
- **No streaming or out-of-core engine in the core.** The kernels stay as ADR-0015 made
  them; neither Polars nor DataFusion enters the check path. DataFusion stays planned for
  the SQL explorer and SQL checks only.
- **Memory is planned per series**: 10 MiB + threads × 80 bytes × samples of the longest
  series in the window (94 bytes per sample at 1 s and 240 at 60 s when it is read from the
  cache; at 15 minutes through the cache it is 10 MiB + threads × 32 MiB (26 MiB measured
  for one thread, 136 MiB for the four threads of the documented run; the table in
  `docs/performance.md`).
  A deployment whose series are too long for that at the wanted number of threads shortens
  the run's window (a month of 1 s data is 2.7 million samples, 0.2 GiB) or lowers the
  threads for that dataset; the core does not split a series.
- **The run executor is brought in line** (not part of spec 050): it reads and checks
  series in batches whose total samples are bounded, not a dataset at once.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| Stream record batches through the kernels | Bounded memory for a series of any length | Every kernel that uses a quantile, a median, segments or a seasonal profile must be rewritten as a streaming or two-pass algorithm, with approximate quantiles and so other results | The largest series named fits in 2.8 GiB; the rewrite buys nothing that was measured as missing |
| DataFusion for check execution | Out-of-core operators, SQL surface | Rolling windows and per-series logic are clumsy in it (ADR-0002, ADR-0015); a second execution path beside the kernels | No measured need; it remains for the explorer and SQL checks |
| Polars (lazy, streaming) | Streaming engine, composable plans | A second Arrow stack to pin, several-fold compile time and a larger wheel (ADR-0015); the checks would be rewritten as plans | Same cost as when ADR-0015 declined it, and still no need |
| Keep reading a whole dataset per run | Nothing to change | 170 GB for the exit criterion's dataset | It is the one thing that does not fit |
| Split a long series into chunks inside the core | Lower peak for 1 s data | Checks see chunk borders: segments, baselines and seasonal profiles change, and so do findings | The run's window already does this where the user chooses it |

## Consequences

- The exit criterion's workload needs no new engine and no new dependency: 9.2 minutes on
  4 cores and 21 MiB for the core's part, 4.6 minutes on 8 cores by projection.
- Throughput scales with cores as long as memory does: threads × the longest series. The
  API's worker settings need a bound on the samples in flight, not only on the number of
  series. Follow-up for the run executor, with its own spec.
- **The cache's layout does not yet serve one-series-at-a-time reads from a large source.**
  A read fetches every file of the series' bucket and month and drops other series' files by
  their statistics; with one file per series and write, as the API writes, reading one
  series costs about 10 µs per series present in the source (measured up to 6 400: 38 ms per
  read against 4.4 ms alone). At 100 000 series in one source that is about a second per
  read and about 29 core-hours for all of them, by extrapolation. The options, none taken
  here because each changes ADR-0003's layout or spec 006's contract:

  | Option | Effect | Cost |
  |---|---|---|
  | Read a bucket at a time (all series of one of the 64 buckets, then check them one by one) | One pass over each file; no layout change | Memory is a bucket, not a series: 1 560 series × 35 040 samples × 48 bytes = 2.6 GB per worker for the exit criterion's dataset; more for faster data |
  | Put the series in the key (a directory or a file-name prefix per series) | A read lists and fetches only its own files | New layout version; existing caches must be rewritten or read both ways; many small directories on S3 listings |
  | Compact a bucket-month into one file sorted by series, with row-group statistics | Few files, pruning works as designed | A compaction job and its failure modes; files are no longer immutable per write |
  | More buckets | Divides the cost by a constant | Still linear in the series of a source |

  This needs a decision before the pilot's nightly run is sized.
- Series longer than the memory rule allows are a configuration matter (window, threads),
  documented in `docs/performance.md`; if a pilot shows series that cannot be windowed, this
  ADR is revisited with that case.
- ADR-0015's "revisit at S13-3 if memory or throughput targets are missed" is closed: they
  were not missed in the core.

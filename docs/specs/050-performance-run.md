# Spec 050 — Performance run: 100 000 series of one year, kernel benchmarks

Sprint 13, story S13-3. Depends on:
- spec 003 and 005 (profile, checks, score: the kernels), spec 006 (the Parquet cache),
  spec 004 (the synthetic generator);
- ADR-0015, which left the question of out-of-core execution to this run; ADR-0027 answers
  it with the measurements made here.

Packages: `core/tabayyun-core` (`benches/`, fixes of what the run finds), `core/tabayyun-cli`
(`tabayyun bench`), `.github/workflows/ci.yml` (the benchmarks must compile),
`docs/roadmap/roadmap.md`, `docs/performance.md`, `docs/adr/0027-…`.

## Goal

The roadmap's exit criterion for R0 is "100k series profiled in under one hour on 8 cores".
This spec makes that a command that anyone can run, runs it, writes down what it measured,
fixes what the measurement shows to be needlessly slow, and gives every kernel a criterion
benchmark so that a later slowdown has a number to be compared with.

## User story

As an operator who plans an installation (persona 5) I read how long a nightly run over my
100 000 tags takes on a server of a given size, and I can repeat the measurement on my own
hardware with one command before I buy it.

## Interface

### `tabayyun bench run`

```
tabayyun bench run [--series N] [--days D] [--interval-s S] [--threads T] [--seed X]
                   [--faults none|typical] [--cache DIR] [--json]
```

- Generates `N` synthetic series (default 1 000) of `D` days (default 365) at one sample per
  `S` seconds (default 900), each from `seed + index`, with `--faults typical` (default) a
  fixed mix of injected faults (a gap, a flatline, spikes, NaNs, a duplicate) so that checks
  find something and the finding paths are exercised.
- For each series: profile, every built-in single-series check with its default parameters
  (those that need metadata the synthetic series does not have are counted as skipped, as in
  a real run), and the score. Series are worked on by `T` threads (default: the number of
  cores), one series at a time per thread; a series is dropped before the next is made.
- With `--cache DIR` each series is first written to a Parquet cache in `DIR` and read back
  from it, so that the run includes the cache's encode, decode and file I/O. `DIR` must be
  empty or absent; the command removes nothing it did not write.
- Output (text, or one JSON object with `--json`): series, samples, threads, wall time,
  series per second, samples per second, core-seconds per series, peak resident memory,
  findings, the time per stage (generate, cache write, cache read, profile, each check,
  score) summed over threads and as a share, and **the projection**: the wall time for
  100 000 series on 8 cores at the measured core-seconds per series, labelled as a projection
  when `N` or `T` differ from it.
- Exit code 0 when it ran; the command judges nothing. Invalid arguments (0 series, 0
  threads, an interval of 0, a non-empty cache directory) are an error with a sentence.

No new dependency for the threads (`std::thread::scope` and an atomic counter).

### Criterion benchmarks

`core/tabayyun-core/benches/kernels.rs` (dev-dependency `criterion`), run with
`cargo bench -p tabayyun-core`:

- one benchmark per built-in check, taken from the registry, so that a new check has one
  without a line here; a check that cannot run on the fixture is listed by name in the bench
  file with the reason, and a test fails when a check is neither benchmarked nor listed;
- `profile`, `score`, the M4 downsample, the alignment of two series, cache encode and decode;
- each on a fixed synthetic series of one year at 15 minutes (35 040 samples) with the
  typical faults; throughput in samples per second.

CI does not run the benchmarks (shared runners give no stable numbers); it compiles them
(`cargo bench --no-run`, already covered by clippy's `--all-targets`, stated in `ci.yml` by a
comment or an explicit step).

### Documents

- `docs/performance.md`: how to run both, what the numbers mean, the measured table (machine,
  cores, date, commit, command, result), the per-check costs, and how to read the projection.
- `docs/roadmap/roadmap.md`: the exit criterion with the measured numbers and a link.
- `docs/adr/0027-out-of-core-is-one-series-at-a-time.md`: the decision ADR-0015 left open.

## Behaviour

1. **What is measured** is the core: generate, optionally cache, profile, checks, score. It
   does not include the API, the job queue or the database writes of findings and scores;
   `docs/performance.md` says so in its first paragraph.
2. **The run here** is on the machine at hand (4 cores). The full 100 000 series are run once
   at 15 minutes without the cache, and through the cache for the 45 000 series whose files
   fit on its disk (changed during implementation, see the acceptance criteria); the 8-core
   number is a projection from it and is called that everywhere. One run each at 60 s (fewer
   series) and at 1 s (a handful) gives the scaling with cadence and the memory per series.
3. **Fixes.** A stage or check whose cost is out of proportion (super-linear in the samples,
   or several times the cost of comparable checks without a reason in what it computes) is
   fixed in this spec when the fix does not change results: every existing test and golden
   fixture must pass unchanged. A fix that would change a result is not made; it is written
   down in `docs/performance.md` with its number.
4. **Determinism.** The same arguments give the same series and the same findings count; the
   times differ.
5. **Memory.** Peak resident memory is read from the OS (`/proc/self/status` `VmHWM` on
   Linux; "not available" elsewhere, never a guess).

## Acceptance criteria

- [x] `tabayyun bench run` runs with its defaults and prints the numbers of "Interface";
      `--json` gives one parseable object; invalid arguments are errors with a sentence.
- [x] The same arguments give the same findings count twice; `--threads 1` and `--threads 4`
      give the same findings count.
- [x] `--cache DIR` round-trips every series through the cache and refuses a non-empty `DIR`.
- [x] `cargo bench -p tabayyun-core --no-run` compiles; every built-in check is benchmarked or
      listed with a reason, and a test holds that.
- [x] The full run of 100 000 series of one year at 15 minutes was made on this machine
      without the cache, and with the cache for the 45 000 series whose files fit on its disk
      (100 000 need about 59 GB; changed from "with and without" for that reason); its numbers, the 8-core projection, the runs at 60 s and 1 s and
      the per-check costs are in `docs/performance.md`, and the roadmap names the result
      against "under one hour on 8 cores" as met, not met, or met by projection only.
- [x] Every fix made has its before and after number in `docs/performance.md`; no existing
      test or golden fixture changed.
- [x] ADR-0027 records the out-of-core decision with the measured memory per series.
- [x] `make lint` and `make test` pass, in the parts that ran: the Rust and the API parts
      locally (without the database tests), the web part before the merge and the database
      tests in CI on the pull request (the list is under "Not verified").

## Test cases

Unit (`core/tabayyun-cli` tests or `tests/`): `bench_run_defaults_small` (N=8, D=30),
`bench_json_is_one_object_with_the_named_fields`, `bench_is_deterministic_in_findings`,
`bench_threads_do_not_change_findings`, `bench_cache_round_trip_and_refuses_non_empty_dir`,
`bench_rejects_zero_series_threads_interval`. Core: `every_check_is_benchmarked_or_listed`.

## Out of scope

- The end-to-end number through API, queue and database (a staging measurement; with S13-7,
  the pilot install).
- A benchmark gate in CI and tracking numbers over time.
- The detection benchmark (S13-6).

## Implementation notes

### What was built

- `core/tabayyun-cli/src/bench.rs`: `tabayyun bench run` as in "Interface" (`bench` is a
  subcommand group in `main.rs`; `cache bench` is untouched). Threads are
  `std::thread::scope` with an atomic counter; per stage the time is summed over the
  threads. The six tests of "Test cases" are unit tests in that file.
- `core/tabayyun-core/benches/kernels.rs` with criterion 0.8.2 (workspace dev-dependency,
  default features off, `cargo_bench_support` only: no plotters, no rayon), its fixtures and
  the list `NOT_BENCHMARKED` in `benches/support/fixture.rs`, and
  `tests/kernel_bench_coverage.rs` (`every_check_is_benchmarked_or_listed`). All 32 built-in
  checks are benchmarked, the 7 cross-series ones on groups built for them; the list is
  empty.
- In the core, beside the fixes: `synth::inject::typical` (the fault mix, used by the
  command and by the benchmark fixture) and `cache::encode` / `cache::decode` (the cache's
  Parquet encode and decode without a store, for the benchmark; `write` and `read` now share
  their two helpers `month_ranges` and `frame_of_rows` with them).
- `docs/performance.md`, ADR-0027, the roadmap's exit criterion, two rows and a rule in the
  architecture document, a pointer in ADR-0015, a comment in `ci.yml`.

### Deviations from this spec, with reasons

1. **`--cache-shared-source` is a flag this spec does not name.** By default each series is
   its own cache source, so that `--cache` measures what the spec asks for (encode, decode
   and file I/O of a series). With all series in one source a read also fetches the files of
   every other series of its bucket and month, and the run would have measured that instead,
   growing with N; the flag keeps that measurable (it is one of the findings).
2. **The cache run has 45 000 series, not 100 000.** 100 000 need about 59 GB of files; the
   disk had 54 GB free. The 100 000-series figure through the cache is a projection from it.
3. **The 1 s run used 2 threads and 4 series**, because four series of a year at 1 s at once
   would have taken 9.3 of the machine's 15.7 GiB.
4. **The list of checks without a benchmark is in `benches/support/fixture.rs`**, which
   `benches/kernels.rs` includes, not in `kernels.rs` itself: the test has to read the same
   list and fixtures, and a test cannot include a file that defines the benchmark's `main`.
5. **`--faults typical` needs at least 200 samples per series** (an error with a sentence
   below that), and `--days 0` is an error as well; the spec names neither.
6. **`ci.yml` states the compilation by a comment**, not by a `cargo bench --no-run` step:
   clippy's `--all-targets` already compiles and lints the benchmarks, and a release build
   of them would add minutes to every CI run.
7. **`core_s_per_series` is wall time × threads ÷ series**, not CPU time read from the OS;
   the shell's `time` agreed with it within 1 % on every run. (After the code review of
   2026-12-17 it is the summed stage times ÷ series, the core-seconds the threads were
   busy: wall time × threads counts idle threads when there are more threads than series or
   uneven waves. The numbers of this spec were taken with the old formula, which agrees
   with the new one to about 1 % on these runs.)
8. **`Cargo.lock`**: adding criterion also made cargo pick `windows-sys 0.61.2` where
   `0.52.0` was locked for five packages, `getrandom 0.4.3` for `tempfile`, and a second
   `itertools`. No package the Linux build uses changed version except through those.

### Fixes (behaviour 3)

Four, all without a change in results; before and after are in `docs/performance.md`:
the spikes check's rolling median (11.5 → 3.9 ms per series-year), the duplicate search of
`tby.timestamp_integrity` (the one stage that was super-linear: 23 → 173 ns per sample from
15-minute to 1 s data, now 5 → 10), the copy path of `SeriesFrame::normalized` for series in
strict order, and two needless copies of the rows in a cache read (peak for a year at 1 s:
4.8 → 2.8 GiB). No existing test or fixture was changed. New tests compare the two
rewritten kernels with the code they replace (`sliding_window_matches_sorting_every_window`,
`duplicates_match_the_map_they_replace`).

Found and not fixed, because the fix would change the cache's layout or the run executor:
a cache read slows with the number of series in its source, and a dataset run reads all its
series at once. Both are in `docs/performance.md` and ADR-0027.

### Runs (4 vCPUs, 15.7 GiB, 2026-12-15; `tabayyun bench run …`, seed 42, typical faults)

| Command | Result |
|---|---|
| `--series 100000 --days 365 --interval-s 900 --threads 4` | 551.7 s, 181.3 series/s, 0.0221 core-s per series, peak 21 MiB, 3 509 968 findings; 8 cores by projection: 276 s |
| `--series 45000 --days 365 --interval-s 900 --threads 4 --cache DIR` | 324.5 s, 138.7 series/s, 0.0288 core-s per series, peak 136 MiB, 26.5 GB in 540 000 files; 100 000 on 8 cores by projection: 361 s |
| `--series 2000 --days 365 --interval-s 60 --threads 4` | 189.2 s, 0.378 core-s per series, peak 166 MiB |
| `--series 4 --days 365 --interval-s 1 --threads 2` | 72.5 s, 36.2 core-s per series, peak 4 428 MiB |
| `--series 2 --days 365 --interval-s 1 --threads 1` (and with `--cache`) | 34.3 core-s per series, peak 2 332 MiB (2 811 MiB) |
| `--series 2000 --threads 1`, `2`, `3`, `4` | 44.8, 89.6, 134.9, 179.4 series/s |
| `--series 400`, `1600`, `6400` with `--cache DIR --cache-shared-source` | read 6.3, 12.3, 38.1 ms per series |
| `cargo bench -p tabayyun-core` | 40 benchmarks, table in `docs/performance.md` |

### Not verified

- 8 cores: the criterion is met by projection only; scaling was measured up to 4 threads.
- Nothing outside the core (API, queue, database, S3); the cache was on a local disk with
  its files still in the page cache at the read.
- `make lint` and `make test` as a whole: the Rust and API parts were run
  (`cargo fmt --check`, `cargo clippy --locked --all-targets -- -D warnings`, `cargo test`,
  `cargo bench --no-run`, the binding tests, the API tests without `tests/db`); the web
  part (`pnpm lint`, `pnpm test`, `pnpm build`) was run before the merge, and the database
  tests ran in CI on the pull request (`python api`), not locally. Nothing there changed.
- `cargo audit` on the new lock file (not installed here; CI runs it).
- The full run on the code before the fixes (762 s by its core-seconds per series).

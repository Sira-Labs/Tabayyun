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
   at 15 minutes with and without the cache; the 8-core number is a projection from it and is
   called that everywhere. One run each at 60 s (fewer series) and at 1 s (a handful) gives
   the scaling with cadence and the memory per series.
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

- [ ] `tabayyun bench run` runs with its defaults and prints the numbers of "Interface";
      `--json` gives one parseable object; invalid arguments are errors with a sentence.
- [ ] The same arguments give the same findings count twice; `--threads 1` and `--threads 4`
      give the same findings count.
- [ ] `--cache DIR` round-trips every series through the cache and refuses a non-empty `DIR`.
- [ ] `cargo bench -p tabayyun-core --no-run` compiles; every built-in check is benchmarked or
      listed with a reason, and a test holds that.
- [ ] The full run of 100 000 series of one year at 15 minutes was made on this machine, with
      and without the cache; its numbers, the 8-core projection, the runs at 60 s and 1 s and
      the per-check costs are in `docs/performance.md`, and the roadmap names the result
      against "under one hour on 8 cores" as met, not met, or met by projection only.
- [ ] Every fix made has its before and after number in `docs/performance.md`; no existing
      test or golden fixture changed.
- [ ] ADR-0027 records the out-of-core decision with the measured memory per series.
- [ ] `make lint` and `make test` pass.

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

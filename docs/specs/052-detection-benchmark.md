# Spec 052 — Detection benchmark: injected faults, detection and false-positive rates per check

Sprint 13, story S13-6. Depends on spec 004 (the synthetic generator and its injectors),
spec 050 (`tabayyun bench`, the `bench run` shape and the reading of a result as a table).
Packages: `core/tabayyun-cli` (`tabayyun bench detect`), `docs/detection-benchmark.md`,
`TASKS.md`, `docs/roadmap/roadmap.md`.

## Goal

The R1 exit criterion is "≥95 % of injected faults detected with ≤2 % false positives per
check". This spec makes that measurable: one command generates a synthetic series with one
injected fault of the kind a check exists for, runs that check, and counts how often the
fault is found; the same command runs the check on clean series of the same shape and
counts how often it fires there. The rates per check are printed as a table, and the table
of the run made for this spec is published in `docs/detection-benchmark.md`.

## User story

As the owner of a pilot installation (persona 5) I want to know which checks find the
faults they are named for and how often they cry wolf, from a table I can read before I
switch a check on for my tags.

## Interface

### `tabayyun bench detect`

```
tabayyun bench detect [--series N] [--seed X] [--check ID] [--format text|markdown|json]
```

- `--series N` (default 100): synthetic series per scenario — `N` with the injected fault and
  `N` clean. Series `i` is generated from `seed + i`; the same clean series is the baseline
  twin of faulted series `i`. 100 clean series make the 2 % bound mean 0–2 false alarms.
- `--seed X` (default 42): the seed base.
- `--check ID`: run only the scenario of this check id (for iterating on one row). An id
  that has no scenario is an error with the list of ids that have one.
- `--format`: `text` (default) a fixed-width table, `markdown` the same table as Markdown
  for `docs/detection-benchmark.md`, `json` one JSON object per run. `--json` stays as an
  alias of `--format json`.
- For every scenario the command prints: check id, the fault injected, injected series,
  detected, detection rate, clean series, false positives, false-positive rate and whether
  both criteria are met (≥95 % detection, ≤2 % false positives).
- After the covered rows it prints the built-in checks that have no scenario in this pass
  with "not covered" and the reason, so that a reader is not left with a partial list
  taken for all checks.
- Exit code 0 when every covered scenario meets both criteria, 1 when one does not (the
  table is printed either way). Invalid arguments (0 series, unknown check id) are an error
  with a sentence and exit code 2.

### A scenario

A scenario is a table entry: the check id, a short name of the fault, and a builder
`fn(seed, faulted) -> (frame, mark)`. The mark is the window the fault occupies (the
timestamps of the injected gap, the day that was multiplied, …). Faults use the existing
`synth::inject` helpers (gap, flatline, spikes, nans, set, quality, duplicate, swap,
scale) and the small builders in `detect.rs`: `late` (ingest timestamps of a run late),
`thin` (drop samples so the interval changes), `quantize` (round values to a step), and
inline loops for the straight-line run (interpolation artifacts), the extra noise (noise
level), the trend (level drift), the level shift (distribution drift, changepoint) and the
flat week of the hourly seasonality series.

A scenario injects one fault per series in the faulted half; the clean half is the same
series without the injection and is what the false-positive rate counts.

### Rates

- **Detection**: a faulted series is detected when the check emits at least one finding
  whose window overlaps the scenario's mark. Detection rate = detected / injected series.
- **False positive**: a clean series is a false positive when the check emits any finding
  on it. False-positive rate = clean series with a finding / clean series.
- The baseline profile of a check that uses one (`ctx.profile`) is `Profile::compute` of
  the clean twin for both halves: it stands for the baseline learned before the fault.
  `ctx.now_ns` and `ctx.window` are `CheckContext::from_frame` of the frame under test,
  except for staleness, where `now` is moved 2 h past the last sample of both halves, and
  latency, where the clean half has on-time ingest timestamps.
- A check that is skipped for lack of metadata in any series is an error of the scenario,
  not a silent zero: the report names the check and the missing field.

## Behaviour

1. `tabayyun bench detect` walks the scenario table (in `Registry::builtin_ids()` order of
   the covered checks), builds and profiles the clean twin, then runs the scenario's check
   on the faulted frame and on the clean frame with that profile.
2. A run is independent of thread scheduling and of earlier scenarios: the seed of series
   `i` is `seed + i` for every scenario, and every frame is generated fresh.
3. The command prints the table, then the not-covered list, then a line with the seeds and
   the criterion. `--format markdown` prints only the table and the not-covered list as
   Markdown (for the doc).
4. Exit code 1 when any covered row misses a criterion; the caller can read which row in
   the text or JSON.

## Acceptance criteria

- [x] `tabayyun bench detect --format json` prints one JSON object with a `scenarios`
      array, one entry per covered check, each with `check`, `fault`, `series`, `injected`,
      `detected`, `detection_rate`, `clean_series`, `false_positives`, `findings_on_clean`,
      `false_positive_rate`, `meets_criterion`.
- [x] `--check tby.flatline` prints only that row; an unknown id exits 2 and names the
      ids that have a scenario.
- [x] `docs/detection-benchmark.md` carries the table of the published run (`--series`
      and `--seed` named) and the list of checks the pass does not cover, with the reason.
- [x] The harness has unit tests: a known-good scenario (flatline) detects and does not
      fire on clean series; a scenario whose check cannot see its fault reports detection
      0 and misses the criterion; a skipped check is an error.
- [x] The table of the published run is what the command prints today (no stale numbers).

## Test cases

Unit (`core/tabayyun-cli`, `detect.rs`):
- `flatline_scenario_detects_and_is_clean_on_clean_series` — 5 series, `--check
  tby.flatline`: detection 1.0, false positives 0.
- `scenario_without_a_fault_detects_nothing` — a scenario whose mark is outside what the
  check looks at (e.g. completeness mark at the very end) reports 0 detected.
- `a_skipped_check_is_an_error` — a non_negative frame without unit is reported as
  skipped, not as clean.
- `unknown_check_is_an_error` — lists the ids with a scenario.
- `table_has_a_row_per_covered_check_and_lists_the_rest` — every built-in id is either a
  row or in the not-covered list.

Integration: none outside the CLI.

## Out of scope

- The group checks (`tby.correlation_break`, `tby.redundant_disagreement`,
  `tby.balance_residual`, `energy.metering.register_reconciliation`,
  `energy.metering.reactive_without_active`, `energy.pv.irradiance_consistency`,
  `energy.wind.power_curve_outlier`) and the domain single-series checks
  (`energy.metering.usage_plausibility`, `energy.pv.irradiance_limits`,
  `energy.pv.time_shift`, `energy.pv.clipping`) need a group or domain metadata; they are
  follow-ups named in `TASKS.md`.
- Labelled public corpora (OPSD, PVDAQ, Kelmarsh) and a published CC-BY corpus: R2.
- Tuning a check that misses the criterion: its own fix, named in `TASKS.md` from this
  table, not here.

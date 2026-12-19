# Spec 061 — Seasonal and Kalman imputation in the repair module

Sprint 14, story S14-5. Depends on spec 034 (the repair module) and ADR-0010. Packages:
`core/tabayyun-core` (`repair/seasonal.rs`, `repair/kalman.rs`, `repair/mod.rs`,
`repair/fill.rs`, `repair/tests.rs`), `api/` (`services/corrections.py` read margin and its
test), `docs/`, `TASKS.md`.

## Goal

The repair module has the two imputers of ADR-0010 that estimate a series with a repeating
cycle: `impute.seasonal` and `impute.kalman`. Both build a **seasonal index** — the mean of
the usable samples at the same phase of the period on the periods around — and differ in how
they put the level back between the index: `impute.seasonal` draws a line between the usable
samples around the gap (as `impute.linear` does, on the series with the seasonal index
removed); `impute.kalman` fits a local linear trend to that seasonally adjusted series with a
Kalman filter and a Rauch–Tung–Striebel smoother. On a daily-cycle series an injected gap is
recovered within 5 % RMSE (of the series' peak-to-peak range).

## User story

As a metering analyst I have a quarter-hourly load with a strong daily cycle and a gap of a
few hours, and I want the gap filled so that the daily shape and the level of the day are
both right — not a straight line through the gap (`impute.linear`) and not only the average of
the other days (`impute.like_day`), which misses a level that has drifted.

## Interface

`tabayyun_core::repair::Op` gains two variants; in JSON the method is the tag (spec 034):

| Method | Parameters | What it does inside the window |
|---|---|---|
| `impute.seasonal` | `period_ns` (default one day: 86 400 × 10⁹ ns), `cycles` (1 to 60, default 7), `max_gap_ns` (default: no limit) | holes and missing timestamps get the seasonal index of their phase plus the level interpolated between the usable samples around them, when those are at most `max_gap_ns` apart |
| `impute.kalman` | `period_ns`, `cycles` (same defaults) | holes and missing timestamps get the seasonal index of their phase plus the local linear trend of the seasonally adjusted series, smoothed by a Kalman filter and a Rauch–Tung–Striebel smoother |

`{"method": "impute.seasonal"}` and `{"method": "impute.kalman"}` take the defaults. Both
names join `METHODS` after `impute.like_day`:

`mask`, `clamp`, `dedupe`, `impute.linear`, `impute.like_day`, `impute.seasonal`,
`impute.kalman`, `impute.zero`, `impute.previous_year`, `impute.precedence`, `align.resample`,
`transform.affine`.

### The seasonal index

`period_ns` must be a positive multiple of the sampling interval (the series' metadata, else
the modal interval of the data) and at least two intervals; `cycles` must be 1 to 60, and
`max_gap_ns`, when given, positive. An operation without a sampling interval, with a period
that is not such a multiple, or with `cycles` outside 1 to 60 (or a `max_gap_ns` of 0 or less)
is `InvalidParams`, like the other imputers.

The phase of a time `t` is `t mod period_ns`. The **seasonal index** `s(t)` is the mean of
the usable samples within half a sampling interval of `t ± k · period_ns` for
`k = 1 … cycles`; there is none when no such sample exists. The mean is summed so that huge
values stay finite (like `impute.like_day`).

## Behaviour

1. **Window, raw, holes, missing timestamps, quality.** As for every imputer (spec 034,
   behaviour 1 to 6): only the window changes, the raw frame is only read, missing
   timestamps inside the window on the series' rhythm are added, what is written is
   `estimated`, and what cannot be estimated stays as it is and is counted in `unrepaired`.
2. **`impute.seasonal`.** An estimate at `t` exists when `s(t)` exists. Let `(t0, v0)` be
   the last usable sample before `t` and `(t1, v1)` the first after it (the usable samples of
   the frame, as in `impute.linear`). When `t1 − t0` is at most `max_gap_ns` (no limit
   without it) and `s(t0)` and `s(t1)` exist too, the level is the line between the seasonally
   adjusted values `v0 − s(t0)` and `v1 − s(t1)` at `t`; otherwise the level is 0. The
   estimate is `s(t) + level`. A correction's read margin (behaviour 5) is what bounds the
   samples the line reaches: its default `max_gap_ns` is `cycles · period_ns`.
3. **`impute.kalman`.** Every usable sample whose phase has a seasonal index gives the
   observation `d = v − s(t)`; a sample without an index is not an observation. Observations
   sit on the sampling grid (the grid step nearest to their timestamp; several on one step
   are averaged). The model is a local linear trend: state `(level, slope)`,
   `level' = level + slope`, `slope' = slope`, observation `d = level + noise`, with the
   observation variance `r` estimated from the data (median absolute deviation of the
   differences of successive observations, halved; when there are fewer than four
   differences, a twentieth of the largest adjusted value, squared), level process variance
   `r / 100` and slope process variance `r / 10⁶` per step. A step without an observation is
   a prediction only. The Rauch–Tung–Striebel smoother gives the smoothed level `ℓ(k)`, and
   the estimate is `s(t) + ℓ(k(t))`. The smoother runs over the window widened by
   `cycles · period_ns` on both sides, shortened when that would exceed 500 000 grid steps
   of the sampling interval (a quarter-hourly year is 35 040); a window that holds more than
   500 000 grid positions is `InvalidParams` (exactly 500 000 works). The residuals are
   divided by their largest magnitude before the model runs — squares and products of huge
   values leave the numbers — and `ℓ` is multiplied by that factor in the estimate, so a
   scale factor on the series scales the estimate by it. Without any observation nothing is
   estimated and every hole is `unrepaired`; with observations every timestamp of the window
   is visited and only those whose phase has a seasonal index are estimated.
4. **Skip ahead.** `impute.seasonal` looks ahead the way `impute.like_day` does: the missing
   timestamps before the next time with a seasonal index are counted as `unrepaired` without
   being visited, so a gap of years costs only what can be filled in it. `impute.kalman`
   visits every timestamp of the window when there is an observation — estimating those that
   have a seasonal index — and none when there is not.
5. **API read margin.** `context_margin_ns` (spec 035, behaviour 2) gives:
   - `impute.seasonal`: `max_gap_ns` (default `cycles · period_ns`) plus `cycles · period_ns`,
     plus one interval — the samples the level line reaches and their seasonal references;
   - `impute.kalman`: twice `cycles · period_ns` plus one interval — its smoother runs
     `cycles` periods past the window and the observations there look one period further
     for their references.
   With those margins the API's result is the one a frame of the whole history gives. The
   others keep the margin they had.
6. **Errors.** A parameter the operation cannot use and a window past the step limit of
   behaviour 3 are `InvalidParams`; nothing is returned.
7. **Precedence.** Both are imputing operations (`Op::is_imputing`): they may be steps of
   `impute.precedence` (spec 057), and like the other steps build on the usable samples of
   the frame as it came in, never on what an earlier step wrote.

## Acceptance criteria

- [x] Both operations fill holes and missing timestamps inside the window, write only
      finite, `estimated` values, remove no sample and count what they leave in `unrepaired`.
- [x] An injected gap on a daily-cycle series is recovered within 5 % RMSE (of the series'
      peak-to-peak range) by `impute.seasonal` and by `impute.kalman`.
- [x] `impute.seasonal` reproduces the seasonal index of a pure daily cycle and the level of
      a linear trend, and draws the level line only when the samples around the gap are within
      `max_gap_ns`; `impute.kalman` smooths the level of a noisy series across a gap and a
      scale factor on the series scales its estimates by that factor.
- [x] Parameters the operations cannot use are errors: `period_ns` not a multiple of the
      interval, shorter than two intervals, `cycles` 0 or above 60, `max_gap_ns` 0, a frame
      without an interval, a window of more than 500 000 grid positions (exactly 500 000
      works).
- [x] The property tests `raw_never_changes` and `imputers_only_estimate` cover both
      operations, and both work as steps of `impute.precedence`.
- [x] The API read margin is `max_gap_ns` (default `cycles · period_ns`) plus
      `cycles · period_ns` plus one interval for `impute.seasonal`, and twice
      `cycles · period_ns` plus one interval for `impute.kalman` — the frame each operation
      uses is inside the read, so the API's result is the one of the whole history.

## Test cases

Unit (`core/tabayyun-core/src/repair/tests.rs`):

- `impute_seasonal_fills_from_the_same_phase_of_other_days` — a pure hourly daily cycle over
  five days with missing timestamps and a bad sample: the exact values of the phase, the
  added and changed rows of the lineage, the estimated quality, `unrepaired` 0.
- `impute_seasonal_corrects_the_level_of_a_trend` — a linear trend (`10 · day + hour`) with a
  gap on the last day, whose references all lie before it: the level line between the usable
  samples around the gap gives the true values.
- `impute_seasonal_draws_the_level_line_only_within_max_gap_ns` — the same trend with
  `max_gap_ns` at the gap's width (the true values), below it (the seasonal index alone) and
  without a limit (the true values).
- `impute_seasonal_and_kalman_recover_an_injected_gap_within_five_percent` — fourteen hourly
  days of `100 + 30 sin(2π h / 24) + 2 · day` with daily cycle, trend and a little noise; a
  gap of half a day is filled by both operations and the RMSE over the gap is at most 5 % of
  the series' peak-to-peak range.
- `impute_kalman_smooths_the_level_of_a_noisy_series` — a constant level with noise that does
  not repeat with the day and a six-hour gap: the estimates stay within 0.3 of the level,
  closer than the seasonal index of the phase alone; and a frame without a reference at any
  phase estimates nothing and counts every hole.
- `impute_kalman_keeps_huge_residuals_finite` — the same shape at 1 and at 10¹⁶⁰: the
  estimates of the huge series are those of the small one times 10¹⁶⁰.
- `seasonal_and_kalman_refuse_parameters_they_cannot_use` — period not a multiple of the
  interval, period of one interval, `cycles` 0 and 61, `max_gap_ns` 0, and a frame without an
  interval (the last for `impute.seasonal`); a window of more than 500 000 grid positions and
  an empty frame with such a window for `impute.kalman`, and exactly 500 000 positions
  accepted.
- `seasonal_and_kalman_are_steps_of_a_precedence` — a precedence of either operation and
  `impute.zero` fills as the operation alone does, and `zero` fills nothing behind it.
- `operations_read_from_json_and_name_their_method` — both JSON forms with and without
  parameters, and defaults filled in.

Property (same file, 600 cases each): `raw_never_changes` with both operations in its
operation strategy, and `imputers_only_estimate` with either operation.

Integration (`api/tests/test_corrections_service.py`): `test_context_margin_per_operation`
with both methods.

## Out of scope

- `impute.seasonal` and `impute.kalman` in the published estimation presets of spec 057: a
  follow-up (they are already steps of `impute.precedence`).
- Maximum-likelihood estimation of the noise variances, and parameters for them (`r`, level,
  slope).
- Smoothing a window longer than 500 000 intervals in chunks.
- A seasonal operation for group checks.
- The corrections web form's method list.

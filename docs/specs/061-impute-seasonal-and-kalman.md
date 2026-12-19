# Spec 061 — Core: `impute.seasonal` and `impute.kalman`

Sprint 14, story S14-5. Depends on: spec 034 (the repair module, whose `fill` walks the
window's holes and missing timestamps), spec 035 (the corrections API, which previews and
applies an operation on the window plus a margin), ADR-0010 (the initial set of operations
names both). Packages: `core/tabayyun-core` (module `repair`), `core/tabayyun-py` (tests),
`api/` (the margin and the parameter checks of a correction), `web/` (the correction form),
`docs/`.

## Goal

The repair module has two more imputing operations. `impute.seasonal` fills holes and
missing timestamps with the series' own rhythm, shifted to the level the series has at the
edges of the gap. `impute.kalman` does the same with a level that a Kalman smoother
estimates from the samples around the gap, and without a period it is a smoother alone, for
short gaps in signals without a rhythm. Both mark what they fill as estimated and return
lineage like every other operation, and both can be proposed, previewed and applied as a
correction.

## User story

As a data engineer, I fill a six-hour gap in a load curve whose level has drifted over the
last days, and the estimate follows the daily shape at today's level instead of the mean of
the neighbouring days.

## Interface

Two more variants of `tabayyun_core::repair::Op`; in JSON:

```json
{"method": "impute.seasonal", "period_ns": 86400000000000, "periods": 4}
{"method": "impute.kalman", "period_ns": 86400000000000, "periods": 4, "max_gap_ns": 21600000000000}
```

| Parameter | Operation | Default | Meaning |
|---|---|---|---|
| `period_ns` | seasonal | one day | The length of the rhythm. Positive, at least two sampling intervals. |
| `period_ns` | kalman | none | With it, the rhythm is taken out before the smoother runs and added back. Without it there is no seasonal part. |
| `periods` | both | 4 | Reference periods before and after a timestamp, 1 to 60. Ignored by kalman without `period_ns`. |
| `max_gap_ns` | kalman | none | Estimate only between two usable samples at most this far apart. Positive. |

`repair::METHODS` has twelve names, the two new ones after `impute.like_day` (the order of
ADR-0010). (Edited during implementation: it said nine. Spec 057 merged first and added
`impute.zero`, `impute.previous_year` and `impute.precedence`, which follow the two.)
Both are imputing operations (`Op::is_imputing`), so both can be steps of an
`impute.precedence`; as a step each builds on the usable samples of the frame as it came in,
never on what an earlier step wrote. The Python binding takes the operation as JSON and needs no change.

`POST /api/series/{id}/corrections/preview` and `POST /api/series/{id}/corrections` take both
methods with these parameters. The web's correction form offers both.

## Behaviour

Both operations need the series' sampling interval (as `impute.like_day` does) and refuse a
series without one. A hole and a missing timestamp are what spec 034 says; "usable" is a
finite value of good or estimated quality. Only usable samples of the raw frame are built on:
an estimate never builds on another estimate of the same operation.

**The seasonal profile** `P(t)`: the mean of the usable samples within half an interval of
`t ± k · period_ns` for `k = 1 … periods`. It exists when at least one such sample does. It is
the like-day mean of spec 034 with a free period, held between its smallest and largest
reference.

**`impute.seasonal`**

1. For a timestamp `t` to estimate, let `a` be the last usable sample before `t` and `b` the
   first after it (anywhere in the frame). The offset of an edge is its value minus the
   profile at its time, when the profile exists there.
2. The estimate is `P(t)` plus the offset at `t`: on the line between the two edges' offsets
   when both exist, the one offset when only one does, zero when neither does.
3. Without `P(t)` the timestamp stays as it is and counts as unrepaired.

**`impute.kalman`**

1. The observations are the usable samples of the frame within `CONTEXT_STEPS` (288)
   sampling intervals before the window's start and after its end, and inside it. With
   `period_ns`, an observation is the sample minus the profile at its time, and a sample
   without a profile is no observation; without `period_ns` it is the sample.
   (Edited during implementation: a difference that is not a number is no observation
   either, and a smoother whose levels leave the numbers gives no estimate anywhere.)
2. The model is a local level: the level is a random walk whose variance grows with the
   time between observations, observed with noise. The ratio of the two variances is the
   one of a fixed grid (`1e-4 … 1e2`, one step per factor of ten) with the highest
   likelihood of the observations; ties take the smaller ratio. Fewer than three
   observations give no estimate anywhere.
3. A forward filter and a backward smoother give the level at every observation. Between
   two observations the smoothed level is the line between theirs, which is what the model
   says for the times it did not observe.
4. The estimate at `t` is that level plus `P(t)` (with `period_ns`). It needs an observation
   on both sides of `t`, at most `max_gap_ns` apart when given, and `P(t)` when a period is
   given; otherwise the timestamp stays and counts as unrepaired. Nothing is extrapolated.

**Both**

5. Estimates are of estimated quality. A value that would not be finite is not written;
   the timestamp counts as unrepaired.
6. Errors (`InvalidParams`): no sampling interval; `periods` outside 1 to 60; `period_ns`
   not positive or below two intervals; `max_gap_ns` not positive.
7. The work for a gap is bounded as in spec 034: timestamps that cannot be estimated are
   counted without being visited, and `MAX_ADDED` holds.
8. **API margin** (`context_margin_ns`): seasonal `(periods + 1) · period_ns` plus one
   interval; kalman `(periods + 1) · period_ns` (zero without a period) plus 289 intervals.
   As with `impute.like_day`, the result of a correction is the result on the window plus
   this margin; samples further away do not enter.
   (Edited during implementation: a series without a stored interval gives the interval part
   nothing to multiply. For seasonal it is then left out, as for `impute.like_day`. For
   kalman that would leave the smoother without any sample around a window that marks
   exactly the gap, which is the window a finding gives; its margin is then one day instead
   of the 289 intervals, as `impute.linear` reads without `max_gap_ns`.)
9. **API parameter checks** follow the core's: a correction with parameters the core refuses
   answers 422 with the core's reason, as for the existing methods.
   (Edited during implementation: "`period_ns` below two intervals" depends on the series'
   interval. The API's check runs before the rows are read, on the stored interval or, without
   one, on one minute; a period the data's own interval then refuses fails the correction
   with the core's reason, and a preview of it answers 422, as spec 035 does for every
   refusal that needs the rows.)

## Decisions

- **No detection of the period inside the operation.** The corrections API hands the core
  the window and a margin, not the series; a period detected on that cut would change with
  the window. The period is a parameter, a day by default for seasonal.
- **Local level, no slope.** A slope state extrapolates across a long gap; the smoothed
  level between two observations is a line anyway, and the rhythm is the profile's job.
- **The variance ratio comes from a fixed grid**, not from an optimiser: the result is the
  same on every machine, and the likelihood is flat between neighbouring ratios.
- **`impute.kalman` does not extrapolate**; `impute.seasonal` does (the profile at the level
  of the one edge it has), which is what a gap at the end of a series needs.
- **The reference lookup is not shared with `impute.like_day` yet**: spec 057 rewrote that
  function while this spec was implemented (edited during implementation: it said "open as
  #168"; it has merged). The new operations have their own in `repair/reference.rs`;
  folding `like_day` onto it is a follow-up in `TASKS.md`.
- The smoother's variance at an estimate is not returned: lineage has no column for it.

## Acceptance criteria

- [ ] On a synthetic series with a daily cycle, noise and a level that drifts (15 minutes,
      14 days), `impute.seasonal` fills an injected gap of 6 hours and one of 24 hours with a
      root mean square error of at most 5 % of the series' range, and so does `impute.kalman`
      with a period of a day; `impute.like_day` on the same series is worse than both (the
      test asserts the order).
- [ ] `impute.kalman` without a period fills a gap of one hour in a smooth noisy signal
      within 5 % of its range, and leaves a gap above `max_gap_ns` alone.
- [ ] Both keep the properties of spec 034's imputers under the existing property tests:
      nothing outside the window changes, usable samples keep their values, everything
      written is finite and estimated, the lineage reverts to the raw frame, a second run
      changes nothing the first wrote.
      (Edited during implementation: it said "a second run changes nothing more". That does
      not hold for an imputer with references, `impute.like_day` included: estimates are
      usable samples, so a second run can take them as references or edges and fill what the
      first had to leave. What holds, and is tested, is that it never touches a usable
      sample, the first run's estimates among them, and leaves no more unrepaired.)
- [ ] Every error of behaviour 6 is refused with `InvalidParams` and a reason that names the
      parameter.
- [ ] `METHODS` lists twelve (edited during implementation: nine before spec 057 merged); the
      binding's test runs both operations from JSON.
- [ ] The corrections API previews and applies both; the margin is the one of behaviour 8;
      the web form creates both and shows a stored one.
- [ ] `docs/checks/catalogue.md` (repair table), spec 034's out-of-scope list and
      `CHANGELOG.md` say that the two exist.
- [ ] `make lint` and `make test` pass.

## Test cases

Unit (`tabayyun-core`, `repair/tests.rs` or a module beside it):

- `seasonal_recovers_a_gap_on_a_drifting_daily_cycle`, `kalman_recovers_…` (6 h and 24 h,
  fixed seeds), `both_beat_like_day_when_the_level_drifts`.
- `kalman_without_a_period_fills_a_short_gap`, `kalman_respects_max_gap`,
  `kalman_does_not_extrapolate`, `seasonal_fills_a_gap_at_the_end_from_one_edge`.
- `the_profile_needs_a_reference`: a gap whose reference periods are all missing stays
  unrepaired and is counted.
- `estimates_do_not_build_on_holes`: a bad sample at the edge of the gap is no edge.
- `a_constant_series_is_filled_with_the_constant` (the variance ratio grid with no noise).
- Parameter errors, one per case of behaviour 6.
- The property tests of spec 034 with the two operations in their generator.
- `a_far_gap_costs_only_what_can_be_filled` for both (years between two samples).

Binding (`core/tabayyun-py/tests`): both operations through `repair` from JSON.

API (`api/tests`): `context_margin_ns` for both; preview and apply of each on a stored
series (database tests); a refused parameter answers 422.

Web (`web/src/__tests__`): the form's validation and the request body for both methods; a
stored correction of each renders its summary.

## Out of scope

- Detecting the period for the user (the profile of spec 012 knows it; the form could
  propose it): follow-up in `TASKS.md`.
- A slope or a second seasonal period in the Kalman model; the smoother's variance as an
  uncertainty band.
- Estimation presets and substitution codes for the two methods: spec 057 (S14-2). Its UBP
  and AEMO presets do not use them.
- RepairFlow blocks that use them: spec 059 (S14-4) takes any method of the corrections API.

## Implementation notes

What was built:

- Merged with spec 057 (main, d07f9c5): both operations are arms of `repair`'s `step`, take
  the usable samples (`known`) from the caller and pass no `tail` to `fill`. Inside an
  `impute.precedence` the profile, the seasonal edges and the smoother's observations are
  therefore the frame's measurements only; `both_are_steps_of_a_precedence` and
  `as_a_step_they_do_not_build_on_what_an_earlier_step_wrote` test it. The API's margin of a
  precedence is the widest of its steps, the two included. `kalman` takes its three
  parameters as one `kalman::Params`, to stay within seven arguments.
- `repair/reference.rs` holds the profile (`Profile::at`, and `Profile::hope` for the first
  time from a timestamp on at which it exists), `repair/seasonal.rs` and `repair/kalman.rs`
  the two operations. `fill.rs` changed in visibility only (the fields of `Usable`, `around`,
  `near`, `interval`, `fill`); `impute.like_day` keeps its own
  lookup. `repair::CONTEXT_STEPS` is public.
- `hope` of both operations answers with a time at which the estimate succeeds, also where
  a profile exists but the sum with the offset or the level is not a number: the search
  then goes on to the gap's next timestamp. That takes one step per timestamp that has a
  profile (at most two per reference period and usable sample), never one per timestamp
  of the gap.
- The smoother runs once per call. Time between observations is counted in sampling
  intervals, the noise variance is the unit, and the first observation starts the level
  with that variance. The likelihood is the one with the noise variance at its best value.
  Nothing divides by a variance that can be zero: a constant series has a likelihood
  without bound for every ratio alike and takes the smallest.
- Observations that share a timestamp are separate observations with no time between them.
- An existing sample that is a hole is estimated like a missing timestamp; "on both sides"
  means strictly before and strictly after its time.
- `impute.kalman` checks `periods` only with `period_ns`, as the parameter table says it is
  ignored without.
- The seasonal offset at an edge is kept for the gap, so a gap of many timestamps reads the
  profile at its edges once.
- API: `context_margin_ns` only; the parameter checks are the core's through
  `validate_repair`, which needed no change. Parameters are stored as sent (`period_ns` as a
  number, returned as a string, like every `*_ns`).
- Web: the form offers nine methods, these two added to spec 037's seven; spec 057's three
  are still its follow-up. One "Period of the rhythm" field (a duration) and "Periods before and after" for
  both. An empty period is sent as no `period_ns`: one day for seasonal by the API's
  default, no rhythm for kalman, which then sends no `periods` either. The summary of a
  stored seasonal correction without `period_ns` says "period 1d".
- Tests: `repair/tests/seasonal_kalman.rs` (a module of `repair/tests.rs`), the generator
  and `imputers_only_estimate` of `repair/tests.rs` extended to the two operations, two
  property tests that compare what is added with a plain search (with a period) and with
  `impute.linear` (without), `test_bindings.py`, `test_corrections_service.py`,
  `tests/db/test_corrections_api.py` and `test_corrections_preview.py`,
  `corrections.model.test.ts` and `series.corrections.test.tsx`.
- Measured on the acceptance series (two seeds; 6 h and 24 h gap each, error as a share of
  the range): seasonal 1.8 %, 2.0 %, 1.4 %, 1.9 %; kalman with a period of a day 1.1 %,
  1.8 %, 1.4 %, 1.7 %; like-day 20.2 %, 9.1 %, 21.8 %, 10.6 %. The level of that series
  swings over nine days besides wandering: a level that drifts on a straight line cancels
  in like-day's mean of the days before and after, and would not show the difference.
  Kalman without a period on a one-hour gap of the smooth signal: 1.4 %, 1.8 %, 1.4 %
  (`impute.linear` on the same gaps: 1.5 %, 1.7 %, 1.2 %).

Not verified:

- No real series was repaired; every number above is from synthetic data.
- The web form was exercised by its tests, not looked at in a browser.
- The margin on a series with a stored interval is covered by the unit test of
  `context_margin_ns`; the database tests run on a series without one.

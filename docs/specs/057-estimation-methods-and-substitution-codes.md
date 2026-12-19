# Spec 057 — Estimation methods and substitution codes

Sprint 14, story S14-2. Depends on spec 034 (the repair operations), spec 035 (the corrections
API and its jobs) and spec 056 (rule presets: the preset table and how a suite form picks one).
Packages: `core/tabayyun-core` (`repair`), `core/tabayyun-py` (the `repair` answer),
`api/` (`services/estimation.py`, `services/corrections.py`, `routers/corrections.py`,
migration 0030, tests), `docs/`, `TASKS.md`.

## Goal

The estimation methods the metering standards call *substitution* are repair operations of
the core: linear interpolation up to two hours, like-day, average like-day, previous-year
like-day and zero. A standard's published precedence — AEMO Metrology Procedure Part B's
numbered substitution types, UBP's estimation guideline — is one **estimation preset**: a
correction proposed with it tries the standard's methods in order, each filling what the
earlier ones left. And a correction carries the substitution code of the estimation it used,
so a settlement auditor can see what kind of estimate a corrected version holds.

## User story

As a metering analyst I propose a correction of a day of a meter's series with the AEMO
preset. The short gaps are linearly interpolated (type 17), the two long ones come from the
average like-day (type 15); the correction says `{"preset": "aemo", "codes": ["17", "15"]}`,
so later I can say which estimation methods that version used. The codes belong to the
correction as a whole, one per method that wrote samples: the filled samples themselves are
marked `estimated` (spec 034), not attributed to a step.

## Interface

### Core — `tabayyun_core::repair`

Three operations join the seven of spec 034. In JSON the method is the tag, as there.

| Method | Parameters | What it does inside the window |
|---|---|---|
| `impute.zero` | none | every hole and missing timestamp becomes `0.0`, as estimated |
| `impute.previous_year` | `years`: 1 to 4, default 1 | holes and missing timestamps get the usable sample at the same time of day on the same date one to `years` calendar years earlier, within half a sampling interval; the mean when several of those years have one |
| `impute.precedence` | `steps`: 1 to 8 imputing operations | the steps in order: each fills the holes and missing timestamps the earlier ones left |

- `impute.zero` needs no interval and no reference: without an interval it fills the holes
  it finds and adds no missing timestamp. With one it also fills the missing timestamps from
  the window's start up to the first sample the frame has and from its last sample up to the
  window's end, on that sample's rhythm — so a window inside a gap wider than the read
  margin is filled to its own bounds. A frame with no sample at all (an outage wider than the
  read margin on both sides) has no sample to anchor the grid on: with an interval the
  window's own start anchors it and the whole window's grid is filled; without one there is
  nothing to tell which timestamps are missing and nothing is written. It never writes
  outside the window.
  `impute.previous_year` needs the sampling interval, as `impute.like_day` does.
  29 February becomes 28 February in a year that has no 29th (2024-02-29 looks at
  2023-02-28 with `years` 1 and at 2020-02-29 with `years` 4).
- `impute.previous_year` skips a gap it has no reference for, as `impute.like_day` skips
  ahead (spec 034): the timestamps before the next reference comes into reach are counted as
  unrepaired without being walked, so a gap of years costs only what can be filled in it.
- A step of `impute.precedence` is one of `impute.linear`, `impute.like_day`, `impute.zero`,
  `impute.previous_year`; anything else, an empty list, more than 8 steps or a step inside a
  step is an error. Each step's parameters are validated as when it runs alone.
- **A step never builds on what an earlier step wrote.** Its references are the usable
  samples of the frame as the correction received it (spec 034's "usable": good or estimated
  quality, finite), never a sample an earlier step filled. That is UBP's "never estimate from
  estimates" (research 02): a like-day step after a linear step does not average with the
  linear estimates.

`Repaired` gains `steps: Vec<StepFill>` (`pub struct StepFill { pub method: &'static str,
pub filled: usize }`), empty for every other operation. For `impute.precedence` it has one
entry per step in the order of the steps: `filled` is the number of samples the step wrote
(changed or added). `unrepaired` is what the window has left after the last step: holes and
missing timestamps as spec 034 counts them. The `method` of the result is `impute.precedence`.

`tabayyun_core.repair` returns the same list as `steps`: `[{"method": "impute.linear",
"filled": 3}, …]`, empty for the other operations.

### The presets — `api/src/tabayyun/services/estimation.py`

One built-in table, `PRESETS`, a tuple of `Preset(id, name, standard, summary, steps)` with
one `Step(method, params, code, source)` per method.

| id | name | standard | steps (method, parameters, code) |
|---|---|---|---|
| `ubp` | UBP | NAESB UBP (Unbundled Metering) guideline, estimation | `impute.linear` `max_gap_ns` 2 h — `estimated`; `impute.like_day` `days` 52, `same_weekday` true — `estimated` |
| `aemo` | AEMO | AEMO Metrology Procedure Part B §10.4 (substitution types) | `impute.linear` `max_gap_ns` 2 h — `17`; `impute.like_day` `days` 4, `same_weekday` true — `14`; `impute.like_day` `days` 4 — `15`; `impute.previous_year` `years` 1 — `51`; `impute.zero` — `19` |

- The five AEMO steps are its substitution types in their published order: 17 linear
  interpolation ≤ 2 h, 14 like-day, 15 average like-day, 51 previous-year like day, 19 zero
  (research 02, "Estimation methods"). Type 14 is a like-day *table* the product does not
  have; the preset uses the same weekday as the closest built-in equivalent and its `source`
  says so.
- UBP publishes no numbers: both steps carry the code `estimated`, and the preset's summary
  says that.
- UBP's "up to one year of history" is `days` 52 with `same_weekday` (52 weeks).
- Elexon/MHHS has no preset: its order (research 02) starts with methods Tabayyun does not
  have yet — a copy from the check meter, register-advance apportionment, profile-class
  defaults. `TASKS.md` keeps the follow-up.
- As with a suite's rule preset (spec 056), a preset is a template: the stored correction
  keeps the expanded steps and no link to the table, so editing a preset never changes a
  stored correction.

### `GET /api/corrections/presets`

Any role that reads the workspace. The presets in the table's order:

```json
{"items": [
  {"id": "aemo",
   "name": "AEMO",
   "standard": "AEMO Metrology Procedure Part B §10.4 (substitution types)",
   "summary": "Type 17 linear interpolation up to 2 hours, 14 like-day, 15 average like-day, 51 previous-year like day, 19 zero.",
   "steps": [
     {"method": "impute.linear",
      "params": {"max_gap_ns": "7200000000000"},
      "code": "17",
      "source": "AEMO Metrology Part B: substitution type 17, linear interpolation ≤ 2 h"},
     "..."]}
]}
```

`params` carries the step's parameters with `*_ns` values as decimal strings, as everywhere.

### `POST /api/series/{id}/corrections` and `/preview` with `preset`

Both bodies take `preset: string | null` beside `method` and `params`.

1. `preset` alone: the operation is `impute.precedence` with the preset's steps as `params`
   (`{"steps": [{"method": "impute.linear", "max_gap_ns": 7200000000000}, …]}`), validated by
   the core like any other operation. The correction is stored with that method and those
   parameters, and `substitution` `{"preset": "aemo", "codes": [], "step_codes": [...]}`:
   `codes` is empty until it is computed, and `step_codes` keeps the preset's step codes as
   they stand at proposal time, so editing the preset table later changes no stored
   correction's codes (`substitution` in the answer carries only `preset` and `codes`).
2. `preset` with `method` or with non-empty `params`: 422, "give a preset or a method, not
   both". Unknown `preset`: 422, "unknown preset; known presets: ubp, aemo". Neither:
   422, "method is required".
3. The preview (spec 037) takes a preset the same way and answers `"substitution"` too:
   `{"preset": …, "codes": […]}` as the computation would store it, or null without a preset.
4. A correction proposed with `method` and `params` (no preset) keeps `substitution: null`,
   whatever it estimates: without a regulator named there is no code. A client that wants
   the steps and keeps its own order may send `method: "impute.precedence"` itself.

### Substitution on a correction (migration 0030)

`corrections.substitution` (jsonb, null): null for a correction proposed without a preset;
otherwise `{"preset": <id>, "codes": [...], "step_codes": [...]}`. At proposal `codes` is
empty and `step_codes` holds the codes of the preset's steps in its order as they stood then
(the preset is a template: an edit of the table afterwards changes neither the steps nor the
codes of this correction). When the correction is computed, `codes` lists the codes of those
stored steps that wrote samples, in the preset's order, each once (a step that filled nothing
contributes no code). The API's correction object gains `"substitution"` beside `"params"`,
`{"preset": <id>, "codes": [...]}` — `step_codes` is internal and not part of the answer.

### Read margin (spec 035, behaviour 2)

`impute.zero` reads one day around its window — or two sampling intervals when the series is
sparser than that (a weekly series), so that a window inside a gap still sees an anchor
sample; `impute.previous_year` `years` × 366 days plus one interval; `impute.precedence` the
widest margin of its steps. `params_in` and `params_out` convert `*_ns` keys inside `steps`
too.

## Behaviour

5. **What is estimated, and how.** Every imputing operation of this spec fills only holes
   (non-finite value or quality not usable) and missing timestamps inside its window, as
   spec 034 defines them, and writes finite values of quality `estimated`; it never removes
   or adds samples outside the window. `impute.zero` writes `0.0` and needs no reference: it
   fills holes and bridges between the frame's samples as `fill` does, and additionally the
   window's grid from its start to the first sample and from the last sample to its end.
   `impute.previous_year` looks at the same time of day one to `years` calendar years before
   in UTC, accepts a usable sample within half an interval of that instant, and averages the
   years that have one. What none of the steps could estimate stays as it was and is counted.
6. **The precedence.** Steps run over the same window in order; the second fills what the
   first left, and so on. Each step sees the frame with the earlier steps' samples in it as
   *targets*, but only the frame as it came in as *references* (rule above). The lineage of
   the result is the difference between the input frame and the frame after the last step;
   `steps[i].filled` is that step's own difference (changed + added). `unrepaired` is every
   hole and missing timestamp the window has after the last step.
7. **Presets are valid by construction.** A unit test holds the table to the core:
   each preset as one `impute.precedence` passes `validate_repair`, every step names a code
   and a publication, and the AEMO codes and order are 17, 14, 15, 51, 19.
8. **Codes follow what was written.** A step that filled no sample (no hole of the right
   size, no reference) leaves no code: a correction that only needed linear shows `["17"]`;
   one whose linear step filled nothing shows the next code only. The order is the preset's.
9. **The stored correction is self-contained.** Its `method` is `impute.precedence`, its
   `params.steps` are the expanded steps (with `*_ns` as strings in the API), and
   `substitution` names the preset it came from and keeps that preset's step codes. Changing
   the table later changes no stored correction, neither its steps nor its codes.
10. **No database test for the table is needed.** The preset table is pure and tested
    without a database; the API test proposes with a preset on the 48-hour series of the
    corrections tests (hours 10–12 of the first day missing, hourly): the AEMO preset cannot
    bridge the 4-hour gap linearly, fills it from the same hours of the second day with the
    average like-day, and reports `{"preset": "aemo", "codes": ["15"]}`.

## Acceptance criteria

- [x] `impute.zero`, `impute.previous_year` and `impute.precedence` exist in the core with
      their errors, and their results, lineage and `steps` are tested.
- [x] A precedence step never uses a sample an earlier step wrote; a test pins the value.
- [x] The Python `repair` returns `steps`, and `validate_repair` accepts the presets.
- [x] `GET /api/corrections/presets` returns the table with codes and citations; a
      correction proposed with `preset` stores the precedence operation and, computed,
      carries the codes of the steps that wrote samples; conflicts and unknown presets are
      422 with their message; the preview reports the same codes.
- [x] Migration 0030 adds `corrections.substitution` (null); a plain correction keeps null.
- [x] The read margin covers the new operations, and `*_ns` conversion reaches into steps.
- [x] `docs/`, `TASKS.md` and `CHANGELOG.md` are updated.

## Test cases

Core (`core/tabayyun-core/src/repair/tests.rs`): `impute_zero_fills_holes_and_missing_timestamps_with_zero`,
`impute_zero_fills_the_windows_end_without_a_following_sample`,
`impute_zero_fills_a_window_that_ends_before_the_first_sample`,
`impute_zero_fills_an_empty_frame_to_the_windows_bounds`,
`impute_zero_counts_only_the_timestamps_it_adds`,
`impute_previous_year_takes_the_same_date_a_year_earlier`,
`impute_previous_year_holds_a_leap_day_with_the_days_around_it`,
`impute_previous_year_reaches_a_leap_day_through_a_sample_before_the_search`,
`impute_previous_year_fills_every_leap_day_hour_a_partial_reference_day_reaches`,
`impute_previous_year_reaches_a_leap_day_through_a_sample_before_its_reference_day`,
`impute_previous_year_skips_a_gap_without_references`,
`impute_precedence_applies_the_steps_in_order`,
`impute_precedence_counts_the_added_samples_across_its_steps`,
`a_precedence_step_never_builds_on_what_an_earlier_step_wrote`,
`invalid_precedence_steps_are_errors`; the property tests of spec 034 (`raw_never_changes`,
`imputers_only_estimate`) run over the new operations too, and
`previous_year_adds_every_timestamp_that_has_a_reference` holds the skip against the estimator
over hourly frames around the leap days of 2026 to 2028, with samples just inside, on and just
outside half an interval; `time.rs`:
`civil_dates_round_trip_and_years_go_back_calendar_years`.

API without a database (`api/tests/test_estimation_presets.py`):
`test_every_preset_is_a_valid_operation_of_the_core`,
`test_the_aemo_preset_tries_the_published_substitution_types_in_order`,
`test_only_the_steps_that_wrote_samples_carry_a_code`,
`test_presets_serialise_ns_parameters_as_strings`,
`test_a_proposal_names_a_preset_or_a_method_not_both`,
`test_ns_parameters_inside_steps_are_converted_too`,
`test_the_new_imputers_read_around_their_window`,
`test_a_preset_correction_reports_the_steps_that_filled_samples`,
`test_the_codes_travel_with_the_correction_not_the_table`.

API with the database (`api/tests/db/test_corrections_api.py`):
`test_a_preset_proposes_a_precedence_operation_and_records_its_codes`,
`test_impute_zero_fills_a_window_inside_a_long_outage`.

## Implementation notes

- `impute.previous_year` skips ahead like `impute.like_day`: for each year it takes the first
  usable sample at or after the time the year earlier of `t` looks at, and answers with the
  same date that many years later than half an interval before it (`years_after`, the right
  inverse of `years_before`). A gap with no reference anywhere near it (the 6 000 001-second
  gap of spec 034's test) is counted without being walked. A 29 February ahead of `t` looks
  at 28 February `k` years earlier, and every usable sample of that 28 February reaches its
  own hour of the 29th: the skip takes the first usable sample from half an interval before
  28 February 00:00 on (`leap_reach`), whether or not a sample lies at or after the search
  time. A sample within half an interval before 28 February 00:00 reaches 29 February 00:00,
  because the reference of 29 February 00:00 is 28 February 00:00; without that, a series
  with early-stamped or jittered samples skipped the midnight of the 29th depending on where
  the window started. A leap day reachable through any sample at or within half an interval
  before 28 February is therefore filled, not skipped over.
- `MAX_ADDED` counts the samples an operation adds, not the rows of its patch: `Patch.added`
  sums the timestamps a fill adds (the interior and tail of `fill`, the lead of
  `impute.zero`), so a window of many existing samples is not refused for the one timestamp
  missing before them. A precedence sums what its steps added and refuses once the total
  passes `MAX_ADDED`, never per step alone.
- `fill` takes a `tail`: the time after the frame's last sample a bridge may reach. Only
  `impute.zero` passes one (the window's end plus one interval), because it needs no sample
  after the window to know what is missing; the other imputers keep spec 034's "nothing
  after the frame's last sample", whose guesses would be unjustified.
- `impute.zero` also fills the timestamps before the frame's first sample that lie inside the
  window (only when the frame has no sample before the window): the first sample's rhythm
  anchors them. `MAX_ADDED` bounds both the fill and that leading part. The read margin
  follows the series' interval (two of them when the series is sparser than one day), so a
  window inside a gap of a weekly series still sees an anchor sample.
- Calendar arithmetic is in `time.rs` without a dependency: `civil_from_days`,
  `days_from_civil`, `is_leap_year`, `years_before`, `years_after` (the last two in `i128`,
  for the ends of the timestamp range). `format_utc` now shares `civil_from_days`.
- In `repair`, the single-operation path and the steps of a precedence go through the same
  `step()`; `joined()` builds the frame of a patch and its lineage. `fill::Usable` is
  computed once from the input frame and handed to every step.
- `unrepaired` of a precedence is counted by one more `fill` with an estimator that never
  answers and a `hope` that promises nothing: every hole and every missing timestamp the
  grid implies comes back counted, nothing is written.
- `_resolve` in the corrections service turns method-or-preset into one operation and is the
  only place that refuses the combinations; the stored correction's preset is read from
  `substitution` on compute, so a worker needs no other column. The preset's step codes are
  stored with the correction at proposal (`substitution.step_codes`, internal); `codes_for`
  zips them with the core's `steps` list, `codes_used` is the fallback for a correction
  stored before they were kept, and `substitution_out` is what the API shows (`preset` and
  `codes`).
- The precedence's `params.steps` in API answers keep their `method` keys; `params_in` and
  `params_out` descend into lists and mappings and only convert keys ending in `_ns`.

## Out of scope

- **Web.** The corrections form of spec 037 still offers its seven methods; the preset
  select, the two new methods and showing `substitution` on a correction are a follow-up in
  `TASKS.md`. The API is complete without them.
- Elexon/MHHS estimation precedence (copy from the check meter, register-advance
  apportionment, profile-class defaults): needs those operations first.
- A like-day table (AEMO type 14's designation of like days) as its own data; the preset
  approximates it with same-weekday like-day.
- Estimated-share reporting per meter per month and the DST interval-count rule: S14-3.
- `impute.seasonal`, `impute.kalman`, chained RepairFlows: later stories (ADR-0010).

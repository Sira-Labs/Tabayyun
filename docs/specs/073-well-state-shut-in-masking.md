# Spec 073 — A well's state companion: shut-in masking for flatline, non-negative and range findings

Sprint 16, story S16-1 (first part of the oil and gas pack). Depends on: spec 008 (series
groups), spec 072 (the turbine group's optional roles), research 05 §1 ("Shut-in awareness")
and ADR-0030. Packages: `core/tabayyun-core` (`cross.rs`, `checks/mod.rs`, `checks/flatline.rs`,
`checks/non_negative.rs`, `checks/physical_range.rs`, `registry.rs`), `core/tabayyun-py`,
`api/` (group kind `well`, roles `signal` and `state`, migration 0037), `docs/`.

## Goal

A well that is shut in reads flat, zero or off its range *because it is closed in*, not
because a sensor failed: 3W instance class 2 (spurious DHSV closure) has a 1 h 30 m flatline
on P-TPT at 18.85 MPa that is the event itself, and research 05 names shut-in awareness as the
second oil-and-gas check. This spec gives a well a **state companion series**: a `well` group
names the well's measured signals and the state series (a valve state: 0 closed, 0.5 half open,
1 open; or a choke opening in %) whose shut-in periods mask `tby.flatline`, `tby.non_negative`
and `tby.physical_range` on those signals. No new check id: the three checks gain a mask.

## User story

As a production engineer I give the well its valve-state series so that the flat pressure and
zero flow while the well is shut in are not reported as stuck tags or negative values, while a
stuck tag outside a shut-in period is still reported.

## Interface

### Group kind `well` (migration 0037)

A `well` group has exactly one member with role `state` and at least one with role `signal`,
and no other role. Both roles are required (a well group whose state series has no data is
skipped as "members without data", as any group with a missing required member is). The group
has no cross check of its own; its only effect is the mask.

- `state` — the state series: a usable sample at or below `state_max` says the well is closed
  in. A unit is not required.
- `signal` — a measured series of the well that the shut-in windows mask (flatline,
  non-negative and physical-range findings). Several signals share the one state series.
- `params` (optional, validated by the core before any check runs; `InvalidParams` naming the
  group otherwise):
  - `state_max` — finite number, default `0`: at or below it is closed in. `0.5` also counts a
    half-open valve as closed.
  - `hold` — positive duration, default `"5m"`: how long one state sample holds when the state
    series stops reporting.

### The mask

From the state series' usable (good or estimated) finite samples, sorted by time: a sample at
or below `state_max` holds from its own timestamp to the next usable state sample's timestamp,
at most `hold`; a gap longer than `hold` is unknown, not closed. Windows that touch or overlap
are merged. A sample of a `signal` series is **masked** when its timestamp lies in a window
(`start <= ts < end`). A series that is a `signal` of two well groups gets the union of their
windows; the state series itself and series outside the group are not masked.

The registry builds the masks from the `well` groups whose members are all in the run and have
data, before any single-series check runs (`Registry::run_multi`, `run_multi_per_series`,
`run_multi_with`). A group with a member that has no data is skipped as "members without data"
like any group and masks nothing. A run that does not include the state series (e.g. a dataset
selecting only the signals) has no group and no mask.

### The masked checks

`tby.flatline`, `tby.non_negative` and `tby.physical_range` skip masked samples: a masked
sample is no part of a run, breaks a run (like an unusable sample) and is never reported. A
run that starts before a shut-in window is reported for its open part only. `tby.flatline`'s
frozen-frame rule counts only unmasked usable samples (a frame frozen only inside a shut-in
window is not frozen; a frame with fewer than `min_run` unmasked samples gives no finding), and
its finding's window covers the unmasked usable samples (first to last) when a mask is set —
without a mask it spans the frame as before.
Each of the three adds one metric `shut_in_fraction` (masked samples over all samples of the
frame) when the series has a mask, so the report says how much of it was masked (`flatline`
reports it before its `min_run` return, so a short frame says so too; an empty frame reports
no metric); the other
metrics (`flat_fraction`, `negative_ratio`, `out_of_range_ratio`) keep their meaning over all
samples or the unmasked findings as before. The check parameters and evidence are unchanged.

## Behaviour

1. A `well` group with roles other than `signal` and `state`, without a `state` or with more
   than one is `InvalidGroup` in the core and 422 in the API, with the messages of the kinds
   beside them.
2. `state_max` that is not a finite number, or `hold` that is not a positive duration (a
   number, an unknown duration or `"0s"`), is refused with `InvalidParams` naming the group
   (`WELL_CHECK_ID` = `well_state`); the refusal happens before any check of the run executes.
3. A state sample of quality bad or uncertain does not speak for the state: it is neither a
   closed state nor the next sample that ends a window; an estimated one counts.
4. A closed sample at the end of the state series masks up to `hold` after it; a closed
   sample followed by a gap longer than `hold` masks only up to `hold`.
5. `state_max` 0 masks only closed samples (valve 0, choke 0 %); `state_max` 0.5 masks the
   half-open valve states too; a state above `state_max` ends the window at its timestamp.
6. The mask applies to the three checks only. `tby.operational_range`, `tby.spikes`,
   `tby.changepoint` and every check an `estimated`-quality rule concerns keep their meaning;
   an `estimated` sample inside a window is still masked (it would only end runs otherwise).
7. A state series is normally `kind` `status`: flatline skips setpoint and status series, so
   the state series is not judged as stuck itself; it is not a signal and is never masked.

## Acceptance criteria

- [x] A `well` group masks its signal series: a flat zero of a closed-in well gives no
      `tby.flatline` finding, a negative inside a shut-in window gives no `tby.non_negative`
      finding, an out-of-range value inside one gives no `tby.physical_range` finding; the same
      values without the group (or outside the window, or on a series outside the group) are
      reported.
- [x] A stuck run that begins before the shut-in is reported for its open part (115 samples
      for a 4 h stuck run with the last 2 h 5 m closed), and the flat run inside the window is
      left out; a frame frozen only inside a shut-in window is not frozen, a frozen frame with
      a mask has its finding window over the unmasked usable samples only, and a short frame
      still reports its `shut_in_fraction` (no metric for an empty frame).
- [x] A `well` group with a member that has no data is skipped and masks nothing; `ShutIn`
      lookup is a binary search over the sorted windows.
- [x] The windows: closed samples merge to the first closed timestamp through the open sample
      after the last closed one; `state_max` 0.5 also masks the half-open valve state; a hold
      shorter than the gap ends the window; quality bad or uncertain does not end a window and
      does not start one; an estimated state sample counts; no usable sample gives no window.
- [x] A series that is a signal of two well groups gets the union of their windows.
- [x] `state_max` that is not a finite number and a `hold` that is not a positive duration are
      `InvalidParams` naming the group, before any check runs; the API stores params as given
      and the core validates them when the group runs.
- [x] The API accepts a `well` group with `signal` and `state` members, refuses other roles,
      no state and two states; migration 0037 lets kind `well` and roles `signal` and `state`
      through, refuses an unknown kind, and refuses to downgrade while a well group or such a
      member exists.
- [x] `cargo test -p tabayyun-core`, `cargo clippy --all-targets -D warnings`, `cargo fmt
      --check`, the Python bindings' `run_checks_multi` with a `well` group, the API's
      `test_groups_api.py`, `test_migrations.py` and the catalogue tests (41 ids, unchanged)
      pass; `uv run ruff check`, `uv run ruff format --check` and `uv run mypy` clean.

## Test cases

Unit (`core/tabayyun-core`): `checks::shut_in_tests` (`closed_samples_mask_until_the_next_sample_or_the_hold`,
`unusable_state_samples_do_not_speak_and_gaps_are_unknown`,
`a_series_in_two_well_groups_gets_the_union_of_their_windows`); `flatline::tests`
(`a_flat_run_inside_a_shut_in_window_is_left_out`,
`a_flat_run_that_starts_before_the_shut_in_is_reported_for_its_open_part`,
`a_frame_frozen_only_inside_the_shut_in_is_not_frozen`,
`a_short_frame_still_reports_the_masked_share`); `non_negative::tests`
(`a_negative_inside_a_shut_in_window_is_left_out`); `physical_range::tests`
(`an_excursion_inside_a_shut_in_window_is_left_out`); `cross::tests`
(`group_validation_counts_and_roles_of_well`, `well_params_defaults_and_validation`);
`registry::tests` (`a_well_group_masks_its_signal_series_before_the_checks_run`).

Bindings (`core/tabayyun-py/tests/test_bindings.py`):
`test_run_checks_multi_masks_a_well_signal_during_shut_in`.

Integration (`api/tests/db/test_groups_api.py`, `test_migrations.py`):
`test_well_group_create_read_and_patch`, the 422 cases of `test_member_rules_422`, and
`test_0037_takes_the_well_state_group_kind_and_roles` (up, downgrade refused with the counts,
downgrade to 0036 after the rows are changed, unknown kind refused, back to head).

## Out of scope

- Masking `tby.operational_range`, spikes, changepoints or any other check (the story names
  flatline, non-negative and range findings).
- Selecting a companion series automatically (a dataset run must include the state series for
  the group to exist).
- Combining shut-in state from several valves (master, wing, DHSV) or deriving it from a choke
  opening beyond thresholding the one `state` series directly: one `state` series per well
  group (a valve state, or a choke opening in %, thresholded at `state_max`), so a combined
  state is a derived series the uploader makes and uploads as the state.
- Compression-aware linear runs (S16-2), event-shaped signatures from research 05 §1, and the
  console (no web change; the core and the API surface only).

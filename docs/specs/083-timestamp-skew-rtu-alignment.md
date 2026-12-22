# Spec 083 — `tby.timestamp_skew`: RTU clock skew before balance checks

Sprint 17, story S17-5 (prio C). Depends on: spec 008 (alignment), spec 011
(`tby.balance_residual`). Packages: `core/tabayyun-core/src/skew.rs`,
`core/tabayyun-core/src/checks/timestamp_skew.rs`,
`core/tabayyun-core/src/checks/balance_residual.rs` (one option), `registry.rs`, `docs/checks/catalogue.md`.
No API, migration or binding change beyond the catalogue list: the new check has no group
kind of its own and the option travels in the balance group's `params`.

## Goal

An RTU whose clock runs ahead or behind its peers stamps its samples at the wrong instants:
its values lag (or lead) the rest of the group. On a balance group whose load moves, that
offset leaves a residual that is not a real imbalance. The new check `tby.timestamp_skew`
estimates each member's clock offset against the first member from the values themselves
and reports a member whose offset exceeds the tolerance. `tby.balance_residual` gains
`compensate_skew`, which moves each member's aligned column by its estimated offset before
the residual is formed, so a skew makes no phantom imbalance.

## User story

As a pipeline engineer whose inlet and outlet RTUs differ by 30 s of clock, I see one
medium finding naming the outlet meter and its offset; with `compensate_skew` on the
balance group the balance closes again on my tight loss band instead of reporting an
imbalance that no meter explains.

## Interface

### `tby.timestamp_skew` (catalogue #41)

`CrossCheck` for kind `balance`; `Dimension::Integrity`, default severity medium. The first
input of the balance is the **reference** (else the first member). Params:

| Param | Default | Meaning |
|---|---|---|
| `tolerance` | `5s` | largest clock offset that is not reported; a duration, `0s` reports any |
| `max_skew` | `5m` | largest offset searched, a duration above 0 |
| `min_points` | 24 | reference samples the correlation must rest on (at least 3) |
| `min_correlation` | 0.5 | Pearson correlation the member must reach at its best offset (0 to 1) |
| `severity` | `medium` | |

Estimator (`skew::estimate`): both series are aligned on the grid first and compared bin by
bin. For a candidate offset of `δ` bins with fraction `f`, the reference is read at bin
`i + (1 − f)/2` and the member at bin `i + (1 − f)/2 + δ`, linearly interpolated; the two
interpolation fractions are complementary, so both sides are smoothed by the same amount and
the correlation does not prefer a fractional offset through noise smoothing. The offset is
searched coarsely over whole grid steps inside the range (at most 200 lags, the step widened
when the range holds more) and finely inside the winning step by a 40-step ternary search,
so a sub-bin offset is resolved; the result is never outside `±max_skew`. The estimate is
the member's clock offset: positive means the member's clock runs **ahead** (it stamps late,
its values lag).

Evidence: the group's base keys, `reference`, `skew_ns`, `skew_seconds` (signed, 3
decimals), `tolerance_ns`, `max_skew_ns`, `correlation`, `correlation_at_zero` (3
decimals), `points`. Summary: "`<member>` timestamps run 30s ahead of `<reference>` (tolerance
5s) — a clock offset between the RTUs skews every balance this group closes" (`behind` for
a negative offset).

A member with no estimate (too few overlapping points, a constant series), a correlation
below `min_correlation`, or an offset within `tolerance` is not reported. A skew beyond
`max_skew` is reported at the edge of the search range.

### `tby.balance_residual` option

| Param | Default | Meaning |
|---|---|---|
| `compensate_skew` | `false` | move each member's aligned column by its clock offset against the first input (else the first member) before the residual is formed (spec 083) |
| `max_skew` | `5m` | largest offset compensated; a duration above 0 |

With `compensate_skew` the check estimates every other member's offset against the first
input on the alignment grid; when the estimate reaches correlation 0.5 over at least 24
points and `0 < |offset| ≤ max_skew`, the member's column is resampled at `i + offset /
grid` (linear interpolation between neighbouring bins, `skew::shift_column`; NaN where a
neighbour is missing or the result falls outside the column). Everything else (bins, band,
episodes, suspect, evidence, summary) is unchanged; `max_skew` is validated for every run.

## Behaviour

1. The offset is estimated from the values, not from the timestamps: an RTU that stamps on
   its own schedule while sampling on clock time looks aligned in its timestamps and is
   still found.
2. A skew the meters can see only through the movement of the load is reported once per
   member over the evaluated window, on that member's series.
3. With `compensate_skew` the same 30 s offset on a balance whose band is tight and whose
   meters are precise no longer flags: the resampled column lines up with the reference
   within the interpolation error of the grid.
4. Constant or unrelated members (correlation below `min_correlation`) are not judged; a
   parameter error is `InvalidParams` naming the group.

## Acceptance criteria

- [x] Two members on one schedule, the second stamped 30 s late with the first's values:
      `tby.timestamp_skew` reports one finding on the second, `skew_seconds` 30, correlation
      above 0.9; aligned members give none (also not with 2 % noise on both, where the
      complementary interpolation keeps a fractional offset from being preferred); with the
      output declared first the first input stays the reference.
- [x] A member 20 s behind reads `behind`; a skew beyond `max_skew` is reported at the edge
      and never outside `±max_skew` (also with a range that is not a multiple of the grid);
      a correlation below `min_correlation` or an offset within `tolerance` is silent.
- [x] A flat or unrelated member is not judged; bad `tolerance`, `max_skew`, `min_points`,
      `min_correlation` are `InvalidParams` naming the group.
- [x] `tby.balance_residual` with default parameters leaves an exact balance whose outlet
      clock runs 30 s ahead silent inside its default band; with a tight band
      (`loss_max` 0.02 %, `uncertainty` 0.001 %) the offset leaves a phantom imbalance, and
      `compensate_skew: true` removes it.
- [x] The catalogue has 43 ids (28 series, 15 group): `registry`, bindings, API catalogue
      and rescoring tests updated; the benchmark fixture gives the check a balance group.
- [x] `docs/checks/catalogue.md` row 41 and its section describe the check and the option.

## Test cases

Unit (`skew::tests`): `aligned_series_have_no_skew`,
`aligned_series_with_heavy_noise_are_not_pushed_to_an_offset`,
`a_member_stamped_thirty_seconds_late_is_estimated_ahead`,
`a_member_stamped_behind_is_negative`,
`a_skew_beyond_the_search_range_is_capped_at_the_range`,
`a_grid_step_need_not_divide_the_range`, `constant_or_short_series_have_no_estimate`,
`shift_column_moves_values_forward_and_keeps_the_edges_nan`.
Unit (`checks::timestamp_skew::tests`): `aligned_members_are_silent`,
`a_thirty_second_skew_is_reported_on_the_member`, `a_member_behind_reads_behind`,
`tolerance_and_group_params_are_honoured`, `unrelated_members_are_not_judged`,
`bad_params_are_invalid`, `registry_runs_it_on_balance_groups_only`,
`the_first_input_is_the_reference_even_when_an_output_is_declared_first`.
Unit (`checks::balance_residual::tests`): `skew_compensation_removes_the_phantom_imbalance`,
`bad_params_are_invalid` (`max_skew`).

## Out of scope

- Correcting the stored series or the cache; the compensation is a read-time resampling
  inside the balance check.
- Skew detection on kinds other than `balance` (related or redundant pairs).
- Per-sample clock drift (a clock changing rate); the estimate is one offset per window.
- A repair operation that writes a time-corrected layer (the `align.shift` repair stays as
  it is).

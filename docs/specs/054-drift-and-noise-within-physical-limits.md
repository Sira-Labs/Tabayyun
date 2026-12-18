# Spec 054 — Drift and noise checks skip values outside the physical limits

Backlog follow-up of spec 019 (`TASKS.md`, public example series). Depends on: catalogue
checks 15 and 19, `SeriesMeta::physical_limits`. Packages: `core/tabayyun-core`.

## Goal

`tby.distribution_drift` and `tby.noise_level` ignore values outside a series' physical
limits (explicit `physical_min`/`physical_max`, or the unit's defaults). Such values are
`tby.physical_range`'s findings, mostly fault codes like `-9999`; today a few of them reach
the baseline's 0 % quantile or the first differences and turn every day into drift or noise.
On Jena's wind speed (eight years, `physical_min = 0`) that was 103 drift findings.

## User story

As a data engineer, I see a fault code once, as a range violation, so that the drift and
noise findings of the same series still mean drift and noise.

## Interface

No new parameter. Evidence of both checks gains `outside_physical_limits` (count of masked
samples in the window) and the `baseline` label may read `self_within_limits`.

## Behaviour

1. Each check normalises the frame, then sets every finite value below the lower or above
   the upper physical limit to NaN. A series without limits is unchanged.
2. Baseline: the run's profile when its `min`/`max` lie within the limits (or the series has
   none); otherwise the profile of the masked frame, labelled `self_within_limits`, because
   the run's profile was computed with the masked values. Without a run profile the masked
   frame's own profile (`self`), as before.
3. Segments are judged on the masked frame; NaN samples are not usable, so a segment with too
   few remaining samples is skipped as today (`min_samples`). For `tby.noise_level` a masked
   sample stays in place as NaN, so no first difference spans it, the same rule
   `Profile::compute` applies to the baseline (review of #165). Other gaps (NaN, unusable
   quality) are bridged as before.
4. Nothing else changes: `tby.physical_range` still reports the values, and `Profile::compute`
   (used by all other checks and stored baselines) is untouched.

## Acceptance criteria

- [x] Sentinels below `physical_min` on three of ten days give drift findings without limits
      and no medium drift finding with them, with and without a run profile.
- [x] A real one-day shift next to the same sentinels is still one medium finding, with
      `outside_physical_limits` and `baseline: self_within_limits` in its evidence.
- [x] Half a day of alternating sentinels is a noise finding without limits and none with
      them, with and without a run profile.
- [x] A clean run profile stays the baseline; one holding masked values is replaced.
- [x] No noise difference spans a masked sample (a repeating ±1 / ±100 pattern around
      sentinels gives no finding).

## Test cases

Unit (`core/tabayyun-core`):
- `checks::distribution_drift::tests::values_outside_the_physical_limits_are_skipped`
- `checks::distribution_drift::tests::a_real_shift_is_still_found_next_to_sentinels`
- `checks::noise_level::tests::values_outside_the_physical_limits_are_skipped`
- `checks::noise_level::tests::no_difference_spans_a_masked_sample` (review of #165)
- `checks::testutil::masking_outside_the_physical_limits` (lower, upper, none; baseline choice)

## Out of scope

- Other statistical checks (`level_drift`, `scale_shift`, `changepoint`, `seasonality_break`,
  `correlation_break`): each needs its own look; `scale_shift` already ignores fault codes
  with bad quality. Listed in `TASKS.md`.
- Excluding out-of-limit values from `Profile::compute` itself: it changes every adaptive
  check and stored baselines (spec 028) and needs its own spec.
- Re-running `deploy/examples/public.py` on Jena: needs the network and the full data; the
  owner's staging run (`TASKS.md`) will show the new count.

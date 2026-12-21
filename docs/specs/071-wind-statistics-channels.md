# Spec 071 — Check 38: `tby.statistics_channels`, a signal's statistics against its mean

Sprint 15, story S15-2 (the statistics rule of the wind catalogue, after spec 069 and
the PR trend of spec 070). Depends on: spec 008 (series groups, alignment), spec 065 (checks
33 and 34, which name the rule as not built) and ADR-0023. Packages: `core/tabayyun-core` (`checks/statistics_channels.rs`,
`cross.rs`, `registry.rs`), `core/tabayyun-cli`, `core/tabayyun-py`, `api/` (group kind
`statistics`, migration 0035), `docs/`.

## Goal

The catalogue's statistics rule: a 10-minute average whose minimum is above the mean, whose
maximum is below it, or whose standard deviation is below zero cannot have come from a
sound aggregation. Check 30 and check 33 name the rule and leave it out (ADR-0023), because a
signal's channels are series of their own. This spec builds the channel model: a `statistics`
group with the mean and its `min`, `max` and `std` channels, and check 38
`tby.statistics_channels` that judges each channel against the mean.

## User story

As an engineer who receives a series with its interval statistics channels, I see the
intervals whose recorded minimum is above their mean (or whose maximum is below it, or whose
standard deviation is negative), so that I do not compute KPIs from a broken aggregation.

## Interface

### Group kind `statistics`

A `statistics` group names the mean of a signal and the channels its source records beside
it: `mean` (exactly one), and at least one of `min`, `max`, `std` (at most one of each). No
other role. API kind `statistics`, roles `mean`, `min`, `max` and `std` (migration 0035);
which roles a kind takes, and how many of each, is checked by the service and the core as
for the other kinds. `min`, `max` and `std` are optional members: a channel without data is
absent and its rule does not run; the mean is required.

### `tby.statistics_channels` (check 38; cross check, kind `statistics`; plausibility, medium)

| Param | Default | Meaning |
|---|---|---|
| `tolerance` | `0.001` | allowed violation of the relation, as a share of \|mean\| (0.001 = 0.1 %) |
| `min_duration` | `""` | shortest episode; empty: one bin |
| `severity` | `medium` | |

All members must carry the mean's unit (trimmed, compared without regard to case: `m/s`,
`°C`, `kW` …); otherwise the check is skipped for the group, naming the member and its
unit (`WT 1 wind speed max is in km/h, not m/s`, `WT 1 wind speed has no unit`).

Bins: the members aligned on the common grid of spec 008 (the coarsest expected interval
among them; the members are normalized first). A bin counts for a channel when the mean
and that channel both have a finite, usable value in it. With `m` the bin's mean, `v` the
channel's value and `a = tolerance × |m|`, the bin violates its channel's rule when:

- `min_above_mean` (`min`): `v − m > a`;
- `max_below_mean` (`max`): `m − v > a`;
- `negative_std` (`std`): `v < −a`.

A bin that passes, or where the mean or the channel has no value, ends a run. Runs of one
rule (one channel) that follow each other on the grid for at least `min_duration` give a
finding on the channel's series, with the bin whose excess is largest as its worst:

- summary: "<channel> is above/below <mean> for <duration> from <start>: the interval
  minimum/maximum at <ts> is <v> against a mean of <m> (allowed <tolerance> % of the mean)",
  or for `std`: "<channel> is negative for <duration> from <start>: the standard deviation
  at <ts> is <v> against a mean of <m> (allowed −<tolerance> % of the mean)";
- evidence: the group's base keys (`group_id`, `group_name`, `members`), `rule`
  (`min_above_mean`, `max_below_mean`, `negative_std`), `channel` (`min`, `max`, `std`),
  `samples`, `worst_value`, `worst_mean`, `tolerance`, `worst_ts`, `from`, `to`.

Metric per UTC day on the channel's series: `implausible_samples` (bins of the day that
violate the rule).

Registration: the id is in `cross_builtin_ids` after `energy.pv.performance_ratio`, in
`build_cross` and `defaults`; the core catalogue has 39 ids (28 series, 11 group).

## Behaviour

1. Unit is checked before any alignment; a mismatch skips the group and is filed under the
   group's first member with data, as the other group checks skip.
2. A channel without data (absent frame or empty) is optional: the other channels' rules
   still run and nothing is reported for the missing one. A mean without data skips the
   group (`groups_skipped`, `missing`).
3. The values used are the grid's bin means like in every group check: a channel on the
   mean's interval keeps its own values (one sample per bin); a channel sampled finer than
   the mean has its bin mean compared, which smooths a min or max channel (a limit, see
   below).
4. Parameters: `tolerance` a finite number of 0 or more; `min_duration` a duration or empty;
   refused as `InvalidParams` naming the group when the check is saved or the group runs.
5. The check puts `ctx.window.overlap_fraction` into `score_impact` and uses the normalized
   members (sorted, duplicates removed, NaN kept).

## Acceptance criteria

- [x] A signal with plausible channels gives no finding and three days of
      `implausible_samples` metrics of 0 on each channel.
- [x] A minimum 1.0 m/s above the mean for three 10-minute bins gives one `min_above_mean`
      finding on the min series with `samples` 3, the window of those bins, the worst bin's
      `worst_value` and `worst_mean`, and a day metric of 3 on the min series only; a
      maximum below the mean and a standard deviation below zero give `max_below_mean` and
      `negative_std` findings.
- [x] A violation within `tolerance` of the mean is not flagged (and a tolerance of 0 flags
      the same bin); one bin is shorter than a 20-minute `min_duration` and two following
      bins make it, a 30-minute minimum drops them.
- [x] A group without the std member (or with an empty one) still reports the other rules;
      a channel in another unit or without a unit skips the group with the member's name and
      unit; the mean without a unit is named the same way.
- [x] The group is validated in the core and the API (exactly one mean, at most one of each
      channel, no other role), the registry lists the id, the catalogue count is 39 (28
      series, 11 group); migration 0035 adds the kind and the roles and its downgrade
      refuses while a statistics group exists.
- [x] Catalogue row 37 is ✅ with params, evidence and metrics; the "not built" lines of
      checks 30, 33 and 34 name check 38; TASKS.md, CHANGELOG and `docs/roadmap` name the
      spec.

## Measurement

Synthetic wind-speed statistics only (a 10-minute mean with its min, max and std channels):
no public dataset with statistics channels was fetched in the build environment. The
tolerance default (0.1 % of the mean) is a guard against rounding in stored aggregates, not
a measured figure.

## Test cases

Core: `checks::statistics_channels::tests` (the criteria above and `bad_parameters_are_refused`),
`registry::tests::statistics_groups_run_only_the_statistics_channels_check`,
`tests/extreme_timestamps.rs`. Bindings: `test_check_catalogue_and_validate_configs`
(counts), `test_spec_071_statistics_channels_runs`. API: `test_groups_api` (a statistics
group, its bad roles), `test_migrations` (0035), `test_suites_api` (bad parameters of the
id), `test_plugins_runs` and `test_rescoring` (counts, the cross check).

## Out of scope

- The IEC 61400-12-1 filter presets (spec 069) and event-log correlation (the rest of
  S15-2): they need air density, wind direction and a status member in the turbine group.
- A repair for a broken aggregation: the finding says the statistics are unusable, not
  which channel is right; triage decides.
- An asset model that names a signal's channels without a group: the group is the model.

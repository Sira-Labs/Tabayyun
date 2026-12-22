# Spec 074 — Check 17: linear runs of `tby.interpolation_artifacts` as episodes

Sprint 16, story S16-3 (third part of the oil and gas pack). Depends on: ADR-0011 (findings
describe episodes, recurring behaviour is one finding), research 05 §2/§10 (the 3W P-TPT
series: 43 `interpolation_artifacts` findings at a linear share of 48 %). Packages:
`core/tabayyun-core` (`checks/interpolation_artifacts.rs`, `registry.rs`), `docs/`.

## Goal

`tby.interpolation_artifacts` raises one finding per straight-line run, up to
`max_run_findings` (200). On the 3W P-TPT series (research 05 §10) that is 43 findings for one
series: each run is individually right and the list is noise, the case ADR-0011 names. Linear
runs that sit close together become **one episode finding**, and a series with more episodes
than `max_findings` reports one low-severity summary finding with the count and the largest
episodes in evidence. The algorithm that finds the runs and the `max_share` gate are unchanged;
only what is reported changes. No new check id (catalogue stays 41) and no schema change.

## User story

As a performance engineer I open a series whose historian interpolated or compressed most of
the day and read a handful of episodes (each with its duration and sampled share) instead of
one finding per straight stretch, so that I can tell at a glance whether interpolation is a
property of the tag or a fault in one window.

## Interface

`tby.interpolation_artifacts` (check 17; series check; validity, medium) keeps its parameters
and gains three:

| Param | Default | Meaning |
|---|---|---|
| `window` | `6` | minimum consecutive samples on a straight line |
| `max_share` | `0.20` | share of samples in linear runs above which findings are raised |
| `atol` | `None` | tolerance on the second difference; `None` = half the series resolution |
| `merge_gap` | `"auto"` | linear runs closer than this become one episode (`"auto"` = max(1 h, 10 × expected interval)) |
| `max_findings` | `5` | more episodes than this collapse into one summary finding for the window |
| `max_listed` | `10` | episodes listed in a summary finding (the largest first) |
| `severity` | `medium` | |

`max_run_findings` (200) is dropped; a stored configuration that still carries the key loads
(unknown keys are ignored) and its value has no effect.

### Episodes

The runs are those of `profile::linear_runs(values, window, atol)`, each with the window
`run_window(frame, start, end, interval)`. Runs in time order: a run joins the current episode
when its window starts at or before the episode's end plus `merge_gap`; a later run starts a
new episode. An episode's window is `[first run's start, last run's end)`, its `samples` the
sum of its runs' samples, its `runs` the number of its runs.

### Findings

- The metric `linear_share` per UTC day stays as it is; the gate is unchanged: when the share
  of samples in the normalized frame that lie in linear runs is at or below `max_share` the
  check reports nothing. The denominator is the normalized frame (`n`), `NaN` rows included.
- **One finding per episode** with the check's `severity`: summary "<samples> samples lie on a
  perfect straight line over <duration> (interpolated or compressed, <share>% of the window is
  linear)" for an episode of one run; for an episode of several runs "<samples> samples in <runs>
  linear runs spanning <duration>; each run lies on its own perfect straight line (interpolated
  or compressed, <share>% of the window is linear)" — the runs are merged by gap, not by slope,
  so only each run is linear, never the combined samples, and `<duration>` is the episode's
  span; window the episode's window; affected fraction the episode's `samples` divided by the
  samples in the normalized frame (the sum of its run shares), not the overlap of its window.
  Evidence: `samples` (also as `run_samples`, the name earlier findings carried), `runs`,
  `duration_ns`, `from`, `to`, `linear_share`, `atol`, `window`, `merge_gap_ns`.
- **More episodes than `max_findings`:** one finding of severity `low` over
  `[first episode's start, last episode's end)`, summary "Interpolation or compression
  artifacts throughout: <runs> linear runs in <episodes> episodes cover <share>% of the window
  (the largest episode holds <n> linear samples in <r> runs); episodes are not listed
  individually" ("holds <n> linear samples" without the run count when it is one run).
  Evidence: `summary_of` (the number of episodes), `runs`, `samples`, `linear_share`,
  `merge_gap_ns`, `max_findings`, `max_listed`, `atol`, `window`, and `largest_episodes` — the
  `max_listed` largest episodes by samples, each `{samples, runs, from, to}`. The summary is
  its own evidence shape: it has no `run_samples`, `duration_ns`, `from` or `to` at the top
  level.
- The score impact follows ADR-0011 ("the score impact of an episode equals the sum of its
  parts, so scores do not change"): the affected fraction is the episode's `samples / n`, and
  for the summary `total / n` (the linear share). The span of an episode or summary window
  includes the non-linear gaps between runs and does not count as affected. The summary is
  `low` severity, so its weight is smaller than the episodes' — only the fraction is additive.

## Behaviour

1. Parameters are validated when the check is built (`Registry::validate`, `Registry::build`,
   `Error::InvalidParams` naming the check): `window` at least 3; `max_share` a finite number
   above 0 and at most 1; `atol` absent or a finite number above 0; `merge_gap` `"auto"` or a
   duration (`"15m"`); `max_findings` at least 1; `max_listed` at least 1.
2. A normalized frame shorter than `window` samples, and a series without resolution and without
   `atol` that never leaves its resolution, gives no finding, as before.
3. Runs separated by a gap of at most `merge_gap` are one episode: one interpolated stretch
   with a few real samples in the middle is one finding, not two.
4. Two runs separated by more than `merge_gap` stay two episodes (and two findings, while the
   count is within `max_findings`).
5. More than `max_findings` episodes give exactly one summary finding, of severity `low`,
   whose `largest_episodes` lists the largest ones in descending order.
6. The share gate is on the whole window: a window whose linear share is at or below
   `max_share` gives no finding, however the runs are grouped.
7. `merge_gap` 0 turns merging off: only runs whose windows touch are one episode.

## Acceptance criteria

- [x] A stretch of 500 samples replaced by a straight line is one finding with `samples` 500
      and `runs` 1 (the detection benchmark scenario stays detected).
- [x] 43 straight stretches over ten days (the 3W P-TPT count) yield at most 5 findings: the
      episodes the gaps group them into, or one low summary finding when they are more than
      `max_findings`.
- [x] Two straight stretches 30 minutes apart are one finding; two stretches a day apart are
      two findings.
- [x] More episodes than `max_findings` give one `low` finding with `summary_of` and
      `largest_episodes` (at most `max_listed`, largest first).
- [x] A noisy series with a linear share at or below `max_share` gives no finding.
- [x] Invalid parameters (a non-duration `merge_gap`, `max_findings` 0, `max_share` 0) are
      refused with `InvalidParams` naming `tby.interpolation_artifacts` when the check is
      built, without running it.

## Test cases

Unit (`core/tabayyun-core`, `checks::interpolation_artifacts::tests`):

- `interpolated_third_flagged` (existing): one finding, `run_samples` at least 495, `runs` 1;
- `noisy_signal_passes` (existing): no finding on a clean series;
- `two_runs_in_one_episode_give_one_finding`: two 200-sample straight runs 30 minutes apart —
  one finding with `runs` 2 and `samples` at least 395 (the two runs), window from the first
  run's start to the last run's end (`from`, `to`, `duration_ns`), score impact the run share
  (`samples / n`), below the window's overlap;
- `runs_a_day_apart_stay_two_findings`: two 450-sample runs a day apart — two findings;
- `merge_gap_zero_does_not_merge`: the 30-minute pair with `merge_gap` `"0s"` gives two
  findings;
- `more_episodes_than_max_findings_give_one_summary`: six 600-sample stretches a day apart
  with `max_findings` 5 — one `low` finding with `summary_of` 6 and `largest_episodes` 6,
  largest first, whose window is `[first episode's start, last episode's end)` and whose score
  impact is the linear share (`total / n`); with `max_findings` 10 the six episodes are listed;
- `max_listed_limits_the_summary`: the same with `max_listed` 3 lists three;
- `forty_three_stretches_are_few_findings`: 43 stretches over ten days — no more than 5
  findings (episodes, or the one summary);
- `the_share_gate_still_holds`: a run of 100 of 1 440 samples gives nothing, `linear_share`
  under `max_share`.

Registry (`core/tabayyun-core/src/registry.rs`, `tests`):

- `interpolation_artifacts_refuses_bad_params`: `merge_gap` `"soon"`, `max_findings` 0,
  `max_listed` 0, `max_share` 0 and 1.5, `window` 2 and `atol` −1 are `InvalidParams` naming
  the check; defaults, a valid configuration and a stored `max_run_findings` build.

## Out of scope

- Compression-aware tolerances from PI `CompDev`/`ExcDev` (S16-2, spec 075): this spec changes
  what is reported, not how runs are found.
- A repair op for interpolated stretches (the correction ops of spec 035 cover masking and
  imputation; an interpolation repair would be their follow-up).

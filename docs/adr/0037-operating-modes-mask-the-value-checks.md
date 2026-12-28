# ADR-0037: Operating modes live in the series' metadata and mask the value checks

- **Status:** Accepted
- **Date:** 2026-12-27
- **Deciders:** maintainers (standing decision on technical design)

## Context

The checks that judge a value against what is usual for its series (flatline, operational
range, spikes, rate of change, drift, change-point and their relatives) assume one regime. A
pump that stands still every night has two: while it runs its discharge pressure is around
50 bar, while it is idle it is near zero. Judged as one series, every stop is a flat run, a
step, an excursion below the band and, when the stops become longer, a change of level; and
the idle hours widen the band the running hours are judged against, so a real excursion
while running is found later or not at all. Process engineers know when their asset is not
running. Spec 090 lets them say so, and three things had to be decided before code: where
the definition lives, what the checks do with it, and what happens to the samples that are
not running.

Two precedents exist. Spec 054 masks values outside the physical limits as NaN before the
statistical checks compare distributions. Spec 073 (ADR-0030) masks a well's signal series
during shut-in for three checks: the mask comes from another series of a group, travels in
the check context, and each of the three checks asks it sample by sample.

## Decision

- **The definition lives in the series' `metadata`, under `operating_modes`.** Like the
  site's location (ADR-0022), the plant's capacity (ADR-0023) and the historian's
  compression (ADR-0031): a fact about the series, validated by `PATCH /api/series/{id}`,
  with no migration. `idle` is a threshold on the series' own value (`below` or `above`)
  with a minimum duration; `maintenance` is a list of windows. Everything else is running.
  Maintenance wins over idle. An empty or absent definition means no modes, and then
  nothing changes: the same findings, metrics and evidence as before.

- **Segmentation is pure and in the core.** The definition travels to the core in
  `SeriesMeta.operating_modes`, and `modes::Modes::segment(frame)` turns it and a frame
  into the frame's idle and maintenance windows. Idle is decided on the samples the run
  reads. The check context does not change: the registry reads the definition from the
  frame's metadata, so every path that hands a series to the core (dataset runs,
  single-series runs, re-scoring) honours the modes without plumbing of its own.

- **Mode-aware checks see the running samples only.** The registry segments once per
  series. Twelve checks (the catalogue lists them, and marks them `mode_aware`) get the
  frame with every sample that is not running set to NaN, the idiom of spec 054. A NaN is
  never reported, takes no part in a statistic and breaks a run of consecutive samples, in
  every check already, because missing values exist in real data. No check was changed.
  Timestamps and quality stay, so expected intervals and segment boundaries are those of
  the whole frame, and `affected_fraction` stays relative to the whole window.

- **They take the running profile as their baseline.** `Profile::compute` fills
  `by_mode.running` and `by_mode.idle` for a series with modes: each is the profile of the
  frame with the other modes' samples as NaN, which is exactly what a mode-aware check
  computes for itself when it has no baseline. The top-level statistics stay those of the
  whole frame, so a stored baseline reads as before. The profile records the definition it
  was computed with (`modes`); the registry hands the running profile to the mode-aware
  checks only while the series still has that definition. A baseline from before the modes,
  or from another definition, is not used for them: they profile the masked frame
  themselves (`"baseline": "self"`), never the mixed baseline. A change of the definition
  makes the series' baseline due at the scheduler's next tick.

- **Idle and maintenance samples are not judged by those checks, and are still judged by
  the others.** Timing and completeness do not depend on the mode; physical limits, the
  sign and the quality flags hold in every mode: a fault code during a seal change is still
  a physical-range finding. Every finding of a series with modes says where it lies
  (`evidence.mode`, the mode at the start of its window), and the run reports
  `idle_fraction` and `maintenance_fraction`, so a series that is idle for 90 % of a window
  is visible as such and not as a clean one.

- **Repairs do not read the modes.** A correction fills and replaces samples whatever their
  mode; the metadata a repair gets carries no `operating_modes`.

## Alternatives considered

| Option | Pros | Cons | Why not now |
|---|---|---|---|
| Run each mode-aware check once per mode, on a sub-frame of that mode's samples (running against the running profile, idle against the idle profile) | idle samples are judged too: zero drift while idle, a stuck sensor that only shows at standstill; a sub-frame has no NaN stretches | a sub-frame is not a time series any more: dropping the other modes' samples puts the last sample before a stop next to the first after it, so every stop becomes a step for rate of change and spikes, a flat run joins across a stop, and segment and bucket statistics mix days. Keeping the timestamps and cutting the frame instead leaves the gap checks' assumptions to every value check (each would need the gap rule the NaN already gives). Twice the runs of twelve checks per series, two sets of findings per check to deduplicate and explain, and parameters that mean different things per mode (a flatline at standstill is the normal case) | the story is "judge the pump while it runs". Checks on the idle samples are a follow-up with its own questions (which checks, which parameters); `by_mode.idle` is already stored for it |
| A mask in the check context that each check honours, like shut-in (spec 073) | no copy of the frame; a check can treat a masked sample differently from a missing one | spec 073 needed three checks to ask the mask at every place they read a value, and it took review rounds to find the places; here it would be twelve checks, among them the segment and bucket checks whose statistics run through shared helpers. Every literal `CheckContext` in the code and the tests changes. A check written later forgets the mask silently, and nothing fails | a NaN is a mask every check honours already, proven by the tests of missing values. The copy is one `Vec<f64>` per series and run. Shut-in stays as it is: its mask comes from another series and reaches three checks that are not all value checks (`tby.physical_range` and `tby.non_negative` must not see a shut-in sample, while they must see an idle one) |
| Modes from a status series of the asset (a run-status tag, a valve position) | the asset says itself when it runs: no threshold to guess, and one definition for every series of the asset | needs a relation between series (a group kind with roles, as the well group of ADR-0030), the status series in every run that reads the signal, alignment of two sampling grids and a rule for stretches where the status is unknown. Many plants have no such tag in the historian, or one per train and not per pump | the threshold on the series' own value works for every series today and needs no second series. The windows `Modes` holds do not care where they come from, so a status series can produce them later (follow-up in `TASKS.md`) |
| Learn the modes from the data (two clusters of the value distribution) | nothing to configure | a bimodal distribution is also what a scale error, a stuck sensor and a change of level look like, which are the faults the checks are there to find; a learned regime explains them away | the engineer's statement is the fact; the data is what is being judged |
| A table `series_modes` with one row per window | windows can be queried and indexed; no size limit from the metadata object | a migration, routes of their own, row-level security and an audit trail for what is a property of one series; the idle rule is no window at all and would live elsewhere | the metadata object holds about 120 windows within its 8 KiB, which is years of maintenance for one series. A plant-wide maintenance calendar is another feature (default modes on an asset type, a follow-up) |

## Consequences

- No migration and no change of `CheckContext` or of any check. New in the core: the module
  `modes`, `SeriesMeta.operating_modes`, `Profile.by_mode` and `Profile.modes` (both
  default to empty in stored profiles), `CheckInfo.mode_aware`. `Registry::run` copies the
  frame once for a series with modes.
- Samples that are idle or in maintenance get no finding from the twelve checks, whatever
  they do. A sensor that drifts or freezes at standstill is not found by them. The share of
  such samples is a metric, and the other checks still see them.
- The idle rule is a threshold with a minimum duration, decided on the window a run reads:
  a stretch that began before the window counts from its first sample, so a stop that
  straddles the start of a window may be shorter than the minimum there and stay running.
  A threshold set too generously hides real excursions below it; the series page lists the
  windows and shares so that a wrong threshold is seen.
- A mode's profile keeps the whole frame's timing, quality shares and sample count: only
  its value statistics are the mode's. `constant_fraction` and `linear_fraction` keep the
  whole frame as their denominator.
- The baseline job profiles what it keeps of the trailing 28 days (without bad-quality
  samples and open critical findings' windows) for the top level, as for any series. The
  modes are segmented on every row of the window, with the samples it leaves out as NaN:
  removing them would open gaps that cut a stop in two, a NaN neither ends nor extends an
  idle stretch. `by_mode` comes from that second profile.
- The declared interval decides where a gap ends an idle stretch, so a change of it on a
  series with modes makes the baseline due like a change of the definition.
- A change of the definition does not rewrite stored baselines. Until the recomputation the
  mode-aware checks use the running profile of the window they check, which for a short
  window is a weaker reference than a 28-day baseline.
- The metadata object's limit of 8 KiB is reached before the limit of 200 maintenance
  windows; the request is then refused as metadata that is too large.
- Findings across series and findings of plugin checks (spec 046) say their mode too: the
  multi-series run keeps each series' windows and tags what is filed under the series later.

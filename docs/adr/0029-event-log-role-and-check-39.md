# ADR-0029: The turbine event log is a sparse code series; stoppages are matched by check 39

- **Status:** Accepted
- **Date:** 2026-12-21
- **Deciders:** maintainers (standing decision on technical design)

## Context

The catalogue names "stoppages without a matching status code" for check 30 and leaves
event-log correlation to S15-2 (spec 065). Spec 069 gave a `turbine` group the optional
role `status`, a sampled series of status codes read per wind-speed bin for the IEC
61400-12-1 filter. A turbine controller's event log is not that: it records an event code
at the instant something happens (an alarm, a stop, a maintenance state), sparsely and at
timestamps of its own, not at a sampling interval. Averaging or binning it would lose the
very fact the log carries — when.

## Decision

- **The event log is a series of its own: optional role `event_log` in a `turbine` group**
  (at most one; API role `event_log`, migration 0035; a unitless series whose usable
  samples are integer event codes at their own timestamps). It is never aligned into bins
  and never averaged; a finite non-integral sample is no event.
- **A new check, 39 `energy.wind.event_log`, matches stoppage episodes against it**, rather
  than extending check 30 or 34: a stop point is power at or below `zero_power` × rated
  power with wind inside `[cut_in, cut_out]` and a wind-speed bin whose centre gives power
  (as check 30's `stopped`, no `k`); runs of `min_duration` give an episode; an event with
  a code in `codes` (any code when `codes` is empty) within `[start − match_before, end +
  match_after]` explains it. Explained episodes give no finding (`logged_minutes`); an
  unexplained one is `unlogged_stop`, or `unlogged_icing` when the group's temperature
  member's mean inside the episode is at or below `temp_max`.
- **A `status` series stays the IEC filter's** (spec 069): the log is a different structure
  and is not read as one.
- **The cold/stop decision is made per episode**, by the mean of the usable temperature
  samples inside the episode's window (the temperature is not put on the grid), so a gap in
  the temperature does not cut an episode.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| Read the `status` series as the log | one role fewer | a sampled status series cannot say *when* an event happened and is already filtered per bin | the log is sparse by nature |
| A text message per code in the log | readable evidence | the core has no text column; a mapping lives with the source | numbers only |
| Extend check 34 to look up the log | one check fewer | check 34 needs temperature and reports icing only; a warm stoppage is check 30's | a check of its own keeps each finding kind stable (ADR-0013) |
| An aligned/binned log | reuses the alignment | an event is a point in time, binning smears it over the grid | the allowance `match_before`/`match_after` is the model |

## Consequences

- `series_group_members.role` takes `event_log` (migration 0035); the catalogue has 40 ids
  (28 series, 12 group).
- `codes` narrows which events explain an episode; the other codes of the window are
  reported in `nearby_codes` so a reader sees what the log did say.
- Event-log correlation for check 34's `icing_derate` episodes or check 30's `off_curve`
  points is not built.

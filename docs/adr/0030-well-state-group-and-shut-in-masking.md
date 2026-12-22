# ADR-0030: A well's shut-in state is a companion series in a `well` group; the mask is applied before the checks run

- **Status:** Accepted; amended 2026-12-22 by spec 077 (see Amendment below)
- **Date:** 2026-12-21
- **Deciders:** maintainers (standing decision on technical design)

## Context

Research 05 names shut-in awareness as the second oil-and-gas-specific check: a well that is
closed in reads flat, zero or off its range *because it is closed in*. Petrobras' 3W corpus
shows it: class 2 (spurious DHSV closure) has a 1 h 30 m flatline at 18.85 MPa on P-TPT that
is the event itself. The catalogue's flatline, non-negative and physical-range checks are pure
single-series checks (`run(frame, ctx)`); they know nothing about a second series, and a
finding's rule id and shape must stay stable (ADR-0013). The existing group kinds declare how
series relate for cross checks; none of them masks a check.

## Decision

- **A new group kind `well`** (migration 0037) with exactly one member of role `state` and at
  least one of role `signal`. The state series holds the shut-in state (a valve state: 0
  closed, 0.5 half open, 1 open; or a choke opening in %). The group has no cross check of its
  own; its only effect is the shut-in mask on its `signal` members.
- **Windows come from the state samples, sample-and-hold:** a usable (good or estimated)
  finite state sample at or below `state_max` (default 0) holds from its timestamp to the next
  usable state sample, at most `hold` (default 5m); a longer gap is unknown, not closed.
  Touching windows merge. A sample of a signal series inside a window is masked.
- **The mask is applied by the registry before the single-series checks run**, through
  `CheckContext.shut_in` (`ShutIn`), not as a finding or a separate check: the three checks
  `tby.flatline`, `tby.non_negative` and `tby.physical_range` skip masked samples, a masked
  sample breaks a run, and each reports a `shut_in_fraction` metric. A series in two well
  groups gets the union of the windows.
- **`params` of the group (`state_max`, `hold`) are validated by the core** when the group
  runs (`InvalidParams` naming the group), as a turbine group's params are; the API stores the
  params as given.
- **A run without the state series has no mask.** The group only exists in a run that
  includes all its members, as every group kind does today.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| A cross check that emits masked flatlines itself | no change to the series checks | findings would need their own rule ids or duplicate check ids; scores, dedupe and triage would double-count | the series checks already own the rule and evidence shape |
| Drop masked samples from the frame before the checks | no `CheckContext` change | a run next to a masked gap would get the window of the sample after the gap; `n` and fractions would shrink silently | the mask must not change what a finding covers |
| Mask every check | one rule | masking operational-range or changepoint findings would hide real faults a shut-in does not explain | the story names flatline, non-negative and range |
| Mark masked samples `bad` quality in the frame | reuses the unusable rule | changes completeness, quality_flags and the profile; pretends the data are bad | masking says "not a fault", not "bad data" |
| A per-series `state` metadata field | no group | points at another series from inside one; no follow of the reference; no multi-signal share | groups already express relations between series |

## Consequences

- `series_groups.kind` accepts `well` and `series_group_members.role` accepts `signal` and
  `state` (migration 0037); the catalogue stays at 41 ids (no new check id).
- `CheckContext` has a `shut_in` field; `tby.flatline`, `tby.non_negative` and
  `tby.physical_range` honour it and report `shut_in_fraction` when it is set.
- A dataset run must include the state series for the mask to apply (out of scope: automatic
  selection of companions).
- State from several valves combined stays with the uploader (a derived state series);
  combining roles in the core is not built.

## Amendment (2026-12-22): spec 077 adds the optional `choke` and `flow` roles

Spec 077 (`docs/specs/077-choke-flow-consistency.md`) supersedes three points above:

- **Members.** A `well` group keeps exactly one `state`, any number of `signal`s and takes at
  most one `choke` and at most one `flow` (migration 0038 widens the role check); a group
  with no `signal` (state, choke and flow alone) is valid. `choke` and `flow` are optional
  members (`SeriesGroup::is_optional`). Where this ADR says "at least one `signal`", read
  "any number of `signal`s, none included".
- **A cross check on the group.** The group does have a cross check now: check 40
  `tby.choke_flow` runs on a well group that has both a `choke` and a `flow` member (not
  judged otherwise) and builds the shut-in mask from the group's `state` member with the same
  params. The catalogue has 42 ids (28 series, 14 group). The mask for the `signal` members
  still comes from the registry and is unchanged.
- **Runs.** A group runs when its required members (`state`, `signal`) are in the run; an
  optional `choke` or `flow` without data is handed to the checks as an empty frame and no
  longer skips the group — nor its shut-in mask, which is built whenever the required members
  have data. The last decision point above ("The group only exists in a run that includes all
  its members") holds for the required members only.

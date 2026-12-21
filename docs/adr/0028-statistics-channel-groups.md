# ADR-0028: A signal's statistics channels are a `statistics` series group

- **Status:** Accepted
- **Date:** 2026-12-21
- **Deciders:** maintainers (standing decision on technical design)

## Context

The catalogue's statistics rule (a 10-minute minimum above its mean, a standard deviation
below 0) is named by checks 30, 33 and 34 and left out of all three. ADR-0023 recorded why:
it needs the minimum, maximum and standard deviation channels of an average as series with
a known relation to the mean, "which belongs to the asset model". This spec builds the
model.

## Decision

- **A `statistics` group kind names a mean and its channels**: roles `mean` (exactly one)
  and at least one of `min`, `max`, `std` (at most one of each), no other role
  (migration 0035). The channels are optional members: one without data leaves its rule
  out, the mean is required.
- **Check 38 `tby.statistics_channels`** (plausibility, medium) compares each channel with
  the mean on the aligned grid (spec 008): `min_above_mean`, `max_below_mean` and
  `negative_std`, with a relative `tolerance` (default 0.1 % of \|mean\|) and episodes of
  `min_duration` (default one bin). The finding goes to the channel's series.
- **All members are in the mean's unit**, trimmed and compared without regard to case;
  otherwise the group is skipped naming the member and its unit.
- **A relative tolerance, not zero**, guards against rounding in stored aggregates: a min
  of 0.30000000000000004 against a stored mean of 0.3 is not a broken aggregation.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| The channels as keys of the mean series' `metadata` | no new group kind | metadata holds no series id; two series of one source cannot be paired without one | series groups are the model for series that belong together |
| A full asset model (assets, signals, channels) | fits every future relation | a large schema for one rule; the rest of it has no consumer yet | build the group now, the asset model when a check needs it |
| An absolute tolerance in the series' unit | simple | means differ by orders of magnitude (wind speed vs power) | a share of the mean is unit-free |
| Each channel judged as a single-series check | no group | a min channel alone cannot be compared with its mean | the relation is the point |

## Consequences

- `series_groups.kind` and `series_group_members.role` take the new values (migration
  0034).
- Checks 30, 33 and 34 keep their wording and gain the reference to check 38; their own
  rules do not change.
- The catalogue lists 39 ids (28 series, 11 group).
- A channel sampled finer than the mean is averaged into the grid's bin by the alignment of
  spec 008, which smooths a min or max channel; a future spec can align channels at their
  own resolution if a source needs it.

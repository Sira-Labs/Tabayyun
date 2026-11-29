# ADR-0019: A publication is a record per target, not a status of the correction

- **Status:** Accepted
- **Date:** 2026-11-29
- **Deciders:** maintainers (standing decision on technical design)

## Context

ADR-0010 describes a correction's life as "proposed → approved → published", and the domain
model lists `published` among its statuses. Spec 038 adds publish targets (S11-5). A
workspace can have several targets, a publication can fail for one target and succeed for
another, a series can be published again by hand, and a target added later has never seen
the corrections approved before it. One status on the correction cannot say any of this.
What is published is also not one correction: it is the series' corrected layer, which is
every approved correction laid over the raw rows.

## Decision

- A correction's statuses stay `proposed`, `computed`, `failed`, `approved`, `rejected`.
- Publishing is recorded in `publications`: one row per target, series and attempt, with
  the corrected version that was written, its state (`queued`, `published`, `failed`), the
  rows, the location and, where an approval caused it, the correction.
- A publication writes the layer as it is when it reads it. It records the highest approved
  version it read, not the set of corrections that were in it, and nothing infers that set:
  not from versions (corrections of disjoint windows can be approved out of version order,
  so a publication with version 2 need not contain version 1) and not from times (a
  correction approved while a publication runs has an earlier `decided_at` than the
  publication's `finished_at` and may still be missing from it).
- `correction_id` names what caused an attempt, nothing more: every approval causes one
  publication per enabled target. Such an attempt can still be `queued` or `failed`; and
  once `published`, it wrote the layer as composed after that approval, in which a later
  approved correction of an overlapping window may cover the first one's rows. It is no
  proof that the correction's values are in the copy.
- Everything else in ADR-0010 holds: publishing goes to separate destinations and never to
  the source, and every read names its layer.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| `published` as a correction status | one field, as first sketched | cannot hold several targets, failures per target, or a later re-publication | loses what the user needs to see |
| A status per correction and target | exact per correction | a publication writes the whole layer, so every earlier correction would change state with it | records the wrong unit |

## Consequences

- The state diagram in `docs/architecture/03-system-architecture.md` ends at approved or
  rejected; publishing is a separate step after an approval.
- The series page shows publications of the series, not a badge on each correction.

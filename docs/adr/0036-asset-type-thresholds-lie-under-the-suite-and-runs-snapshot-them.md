# ADR-0036: An asset type's thresholds lie under the suite's, and a run takes a snapshot of them

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** maintainers (standing decision on technical design)

## Context

Until now a threshold had four sources (spec 027): the suite's check sets it (`override`),
or the core decides it from the series' metadata, from its baseline, or by the check's
default. Spec 047 added rules per series inside a suite's check. Both live in one suite. A
plant with 400 pumps and six suites therefore keeps the spike threshold for discharge
pressure in six places, and a new suite starts without it.

Spec 089 adds asset types: a workspace-wide kind of series ("Centrifugal pump, discharge
pressure") that carries values for parameters of single-series checks. A series is of at
most one. Two things had to be decided before code: where the asset type's value sits among
the sources that already exist, and which state of an asset type a run, and a later
re-scoring of that run, resolves with.

## Decision

- **One order, per parameter.** For a parameter of a check on a series, the value is that of

  1. the first rule of the suite's check that matches the series, where it sets the
     parameter; else
  2. the suite's check `params`, where they set it; else
  3. the series' asset type, where its thresholds for that check set it; else
  4. the core: metadata, baseline, default, as before.

  The levels are laid over each other parameter by parameter, not check by check: a suite
  that sets `window` still takes `t` from the asset type.

- **The asset type is the fleet's default, the suite is the local decision.** The more
  specific statement wins: an asset type says "pumps like this, anywhere"; a suite says
  "these series, in this plant, for this purpose"; a rule says "these of them". That is the
  order in which people expect an exception to hold, and it is the only order in which a
  suite's page can be read on its own: what a suite sets, it gets.

- **`skip` is about whether, not about how.** A rule with `skip: true` keeps the check from
  running on the series whatever the asset type says. An asset type sets values only; it
  cannot switch a check on or off, and it cannot reach checks across the series of a group,
  which belong to the group.

- **`null` sets nothing, on every level.** The core takes `null` only for parameters it
  decides at run time, and there it means "decide". So a `null` in a rule leaves the
  suite's value, a `null` in the suite leaves the asset type's, and a `null` in the asset
  type leaves the core's decision. A level cannot use `null` to send a parameter back to
  "decide at run time" over a value a weaker level sets. (Before this ADR a rule's `null`
  did replace the suite's value with the core's decision; that is the one behaviour of spec
  047 this changes.)

- **A run takes a snapshot.** When a run is created from a suite, the thresholds of the
  asset types that at least one series of the dataset is of are written into the run's own
  copy of the checks, `runs.checks[].templates`, keyed by asset type id with the name, the
  version and the parameters. The executor resolves from that copy, and so does every
  re-scoring of the run (spec 036). `asset_types.version` counts the changes of the
  thresholds, so `runs.stats.templates` and the snapshot say which state a run used.

- **Which type a series is of is read at resolution**, like its unit, kind and metadata
  (spec 047): when the run executes, and again at a re-scoring. The snapshot fixes the
  values, not the membership.

- **`templates` is the server's.** A suite's stored checks never carry it; the JSON and the
  YAML routes refuse a request that sends it. A suite's page and `GET
  /api/suites/{id}/thresholds?series_id=` resolve with the asset type as it is now, which
  is what the suite's next run will use.

- **Resolution stays pure.** `services/suite_rules.py` gets the checks (with `templates`)
  and the series' facts (with its asset type) and needs no database: `decide` for a run,
  `explain` for the six sources (`rule`, `override`, `template`, `metadata`, `baseline`,
  `default`). The two cannot drift apart, because `explain` starts from `decide`.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| The asset type above the suite's own value (rule > asset type > suite > core) | reads as "the fleet standard is enforced": nobody loosens the pumps' threshold in one suite by accident | a suite's check `params` stop meaning what they say for an unknown part of its dataset: a person who sets `t: 6` and sees findings at 8 has to know that an asset type exists and which series are of it; the suite's own answer (`thresholds`, four sources) would be wrong for those series; the only way to override the type would be a rule that repeats the suite's value; a strict "acceptance" suite and a tolerant "monitoring" suite over the same pumps could not differ | the more specific statement wins, and what a suite sets, it gets. Enforcing a fleet standard, if it is wanted later, is a flag on one value of the asset type ("locked"), not the default order |
| Look the asset type up live at a re-scoring (no snapshot; `runs.checks` stays the copy of the suite's checks) | less data on the run; thresholds stored in one place only | a re-scoring scores the raw layer again beside the corrected one with the run's checks, window and `now` (spec 036), to compare like with like. With a live lookup a change of an asset type between the run and an approval moves the raw score the correction is compared with, the run's findings no longer follow from the parameters shown for it, and a deleted asset type changes old runs after the fact | the run already copies the suite's checks for exactly this reason (spec 027); the asset type's values are part of the same facts |
| A snapshot of the resolved parameters per series (`{series: {check: params}}` on the run) | fixes which type each series was of, too | the product of series and checks on every run (a dataset of 5,000 series); disagrees with spec 047, where unit, kind and metadata are read at resolution | one rule for all the facts of a series: they are read when the run resolves |
| Asset types as generated suite rules (a change rewrites a rule `where: {asset_type: …}` into every suite) | no new level in the resolution | one change rewrites every suite of the workspace, each with its own audit event and its own possible conflict with the 50-rule limit; the first matching rule decides a whole check, so a generated rule hides the hand-written ones behind it or is hidden by them | propagation without rewriting is the point of the story |
| Laying the levels over each other check by check (a suite that sets any parameter of a check takes none from the asset type) | simpler to say | a suite that only sets `severity` would silently lose the fleet's threshold | per parameter, as rules already lie over the check's `params` (spec 047) |

## Consequences

- Migration 0043: `asset_types` (tenant table with row-level security; a name unique within
  its workspace whatever the case; `thresholds` as JSON; `version`) and
  `series.asset_type_id` (`ON DELETE SET NULL`). At most 200 asset types a workspace and 60
  checks an asset type.
- A change of an asset type's thresholds reaches the next run of every suite of the
  workspace without touching a suite. That is the purpose, and it is also the risk: a wrong
  value spreads as fast as a right one. The asset type's page shows the number of series,
  every change is audited (`asset_type.updated` with the checks it touched and the
  version), and `runs.stats.templates` says on how many series of a run an asset type
  decided a parameter.
- An asset type's thresholds are validated on their own, over the check's defaults. A
  combination with a suite's own parameters that the check refuses (a minimum from the
  asset type above a maximum from the suite) is found when the run executes, as it is for a
  rule's parameters combined with a later change of the suite.
- Runs grow by the snapshot: at most the asset types of the dataset's series times the
  checks they set, a few kilobytes for a typical plant.
- Threshold suggestions (spec 086) compare with the value that applies to the series, the
  asset type's included. Accepting one still writes a suite rule; it does not change the
  asset type, because feedback on one series is no statement about the fleet.
- A rule can ask for the asset type by name (`where.asset_type`). Renaming an asset type
  therefore stops such rules from matching; `runs.stats.rules` shows the rule with 0 series.
- A hierarchy of asset types, asset types for a whole organisation and asset types read
  from a connector (a PI AF element template, an OPC UA type definition) are not decided
  here. The order leaves room for them below the workspace's asset type.

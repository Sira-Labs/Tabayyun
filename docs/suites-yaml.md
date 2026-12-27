# Suites as YAML: rules per series

A check suite (spec 027) names a dataset, the checks to run on it and their parameters. Two
things come with spec 047:

- a check of a suite can carry **rules per series**: "on the feeders use a threshold of 8,
  on the status tags do not run this check at all", so one suite covers a dataset of unlike
  series;
- the whole suite, with its rules, has a **YAML form** that can be read, edited and saved on
  the suite's page and through the API, and kept in a repository next to the plant's other
  configuration.

The YAML is a second notation for the suite the JSON API stores. It adds no check ids and
runs no code: it parameterises the built-in checks ([catalogue](checks/catalogue.md)) and the
installed plugin checks ([plugins](plugins.md)), which is tier 1 of
[ADR-0009](adr/0009-plugin-checks-three-tiers.md).

## Example

```yaml
suite: Plant A, hourly
dataset: Plant A            # the dataset's name in the workspace
schedule: "5 * * * *"       # optional
enabled: true               # optional, default true
checks:
  - check: tby.completeness
  - check: tby.spikes
    params: {t: 6}
    for_each:
      - where: {kind: status}
        skip: true
      - where: {name: "feeder-*", unit: [kW, MW]}
        params: {t: 8}
  - check: tby.flatline
    enabled: false
```

Spikes are flagged at 6 robust standard deviations everywhere, at 8 on the series whose
name or external id starts with `feeder-` and whose unit is kW or MW, and not at all on
status series. `tby.flatline` is listed and switched off. (`t` is the threshold parameter of
`tby.spikes`; every check's parameters are in the catalogue and in
`GET /api/checks/catalogue`.)

## Keys

Keys other than these are refused.

| Key | Required | Meaning |
|---|---|---|
| `suite` | yes | The suite's name, 1 to 256 characters, unique in the workspace. |
| `dataset` | to create a suite | The dataset's name in the workspace. When a suite is replaced and the key is left out, the suite keeps its dataset. Dataset names are not unique: a name several datasets carry is refused, unless one of them is the dataset the suite already has. |
| `schedule` | no | A cron expression of five fields in UTC, at most 256 characters, firing at most every five minutes. Left out or `null`: the suite runs only on request. Quote it: a `*` at the start of a plain value is YAML syntax. |
| `enabled` | no | `true` (the default) or `false`: a disabled suite is not started by its schedule. |
| `checks` | yes | The checks, in order; at least one, and at least one switched on. Checks that are not listed do not run. |

Each entry of `checks`:

| Key | Required | Meaning |
|---|---|---|
| `check` | yes | The check's id, `tby.spikes` or `plugin.<plugin>.<check>`; each id once. |
| `enabled` | no | `false` keeps the check and its rules in the suite without running it. |
| `params` | no | A mapping of the check's parameters; those left out keep their defaults. |
| `for_each` | no | The check's rules per series, at most 50. In the JSON API this key is `rules`. |

Each entry of `for_each`:

| Key | Meaning |
|---|---|
| `where` | The series the rule is for: a mapping with at least one of `name`, `unit`, `kind`, `metadata`, `asset_type`. |
| `params` | A mapping with at least one of the check's parameters, laid over the check's `params` for those series. |
| `skip` | `true`: the check does not run on those series. |

A rule has exactly one of `params` and `skip: true`.

## Which series a rule matches

All conditions of a `where` must hold.

| Condition | Matches when |
|---|---|
| `name` | the glob matches the series' **name or its external id**, as a whole and case-sensitively. `*` stands for any run of characters (also none), `?` for exactly one. Every other character stands for itself: there are no character classes and no escapes, so `FIC[101].PV` means exactly that tag. At most 200 characters. |
| `unit` | the series' unit is the value, or one of the list (at most 20). Units compare as written (`kW` is not `kw`); a series without a unit matches no `unit`. |
| `kind` | the series' kind is the value, or one of the list: `measurement`, `counter`, `setpoint`, `status`. |
| `metadata` | every key listed is a key of the series' metadata with an equal value. Values are text, numbers or booleans; numbers compare by value (`3` equals `3.0`), text is not a number (`"3"` does not equal `3`) and a boolean equals only a boolean. A key the series lacks does not match. At most 20 keys. |
| `asset_type` | the series is of the asset type with this name, or with one of the names of the list (at most 20, each at most 100 characters). Names compare without case (`pump pressure` is `Pump pressure`); a series without an asset type matches none. The rule names the type, so renaming the type stops the rule from matching. See [Asset types](#asset-types-thresholds-across-suites). |

For each series, **the first rule that matches decides**; later rules are not looked at. A
series no rule matches gets the check's `params`. So the order of the rules matters: put the
narrow ones first.

Rules are allowed on checks that look at one series (built-in and plugin). A check across the
series of a group (`tby.balance_residual` and the others of scope `group`) takes no rules:
it belongs to the group, not to a series.

A disabled check's rules are kept and not applied. A threshold suggestion (spec 086)
compares with the value that applies to its series, rules and asset type included, and
accepting one writes a rule for that series at the top of the check's rules.

## Asset types: thresholds across suites

A rule lives in one suite. A threshold that belongs to a kind of series wherever it is
checked ("discharge pressure of the centrifugal pumps: spikes at 8") belongs to an **asset
type** (spec 089, [ADR-0036](adr/0036-asset-type-thresholds-lie-under-the-suite-and-runs-snapshot-them.md)).
A workspace has up to 200 of them, under *Asset types* in the navigation and at
`/api/asset-types`. An asset type has a name, an optional description and thresholds:

```json
{"name": "Pump pressure",
 "thresholds": {"tby.spikes": {"t": 8, "window": 25},
                "tby.flatline": {"min_run": 20}}}
```

`thresholds` names single-series checks (built-in or plugin, at most 60) with values for
their parameters, validated like a rule's `params`. A series is of at most one asset type:
set it on the series' page, on the asset type's page, with `PATCH /api/series/{id}
{"asset_type_id": …}` or for up to 1,000 series at once with `PUT
/api/asset-types/{id}/series {"series_ids": […]}`.

Every suite run then resolves **each parameter** of each check for each series in this order:

```mermaid
flowchart LR
    R["a rule of the suite's check<br/>that matches the series"] -->|does not set it| S["the suite's check<br/>params"]
    S -->|do not set it| T["the series'<br/>asset type"]
    T -->|does not set it| C["the core:<br/>metadata, baseline, default"]
```

- The levels are laid over each other per parameter: a suite that sets `window` still takes
  `t` from the asset type.
- A rule with `skip: true` keeps the check off the series whatever the asset type says.
- `null` sets nothing on any level: for a parameter the core decides at run time (a `null`
  default in the catalogue), a `null` in a rule leaves the suite's value, a `null` in the
  suite the asset type's.
- Checks across the series of a group take nothing from an asset type.

A change of an asset type's thresholds reaches the **next run of every suite**; no suite is
rewritten. A run keeps what it was created with: its checks carry the asset types' values as
`templates` (by asset type id, with the name and the version), and re-scoring a correction
resolves from that snapshot, not from the asset type as it is later. A suite never stores
`templates`, and a request that sends the key, in JSON or YAML, is refused. Which type a
series is of is read when the run resolves, like its unit and kind.

The run's `stats.templates` says what the asset types decided, one entry per asset type and
check of the snapshot; `series` counts the series on which at least one parameter came from
the asset type:

```json
[{"asset_type": "5f0c…", "name": "Pump pressure", "version": 3,
  "check": "tby.spikes", "series": 12}]
```

### Why this threshold

`GET /api/suites/{id}/thresholds?series_id=<uuid>` answers, for every enabled single-series
check of the suite, each parameter's value on that series and its source: `rule` (with the
rule's index), `override` (the suite), `template` (with the asset type), `metadata`,
`baseline` or `default`; a check a rule skips is listed with `"runs": false`. The suite's
page shows the same under "Why this threshold, for a series". It resolves with the asset
type as it is now: what the suite's next run will use.

## What a run does with the rules

The run copies the suite's checks with their rules when it is created, so a later change of
the suite does not change a run that is already queued. For every series of the dataset that
has data, each enabled check is resolved: the parameters of the first matching rule, or the
check's own, or "not on this series". A series for which every check is skipped still gets a
report and a score (of no findings). Plugin checks get their parameters per series the same
way, and a plugin check a rule skips for a series is not called for it.

The run's `stats.rules` says what the rules decided, one entry per rule of every enabled
check that has rules:

```json
[{"check": "tby.spikes", "rule": 0, "series": 1, "skip": false},
 {"check": "tby.spikes", "rule": 1, "series": 1, "skip": true}]
```

`rule` is the rule's position counted from 0, as in the places of error messages
(`for_each[0]`); `series` is the number of series it decided, 0 for a rule that matched
nothing (usually a mistyped `where`). The run report shows it as "tby.spikes: rule 1 on 1
series". A run whose checks have no rules has no `stats.rules`.

Re-scoring a correction (spec 036) resolves the rules for its one series, so the corrected
layer is scored with the parameters the run used for that series.

## API

Reading needs the viewer role, writing the editor role, as for suites.

| Route | Does |
|---|---|
| `GET /api/suites/{id}/yaml` | `{"yaml": "…"}`: the suite in the form above. |
| `PUT /api/suites/{id}/yaml` with `{"yaml": "…"}` | Replaces the suite's name, dataset, schedule, switch and checks in one transaction and answers the suite as `GET /api/suites/{id}` does. Recorded in the audit log as `suite.updated`. |
| `POST /api/suites/yaml` with `{"yaml": "…"}` | Creates a suite: 201 and the suite. |

`POST /api/suites` and `PATCH /api/suites/{id}` take the same rules as JSON, under
`checks[].rules`, and every suite answer carries `rules` per check (an empty list when there
are none). In JSON a rule is

```json
{"where": {"name": "feeder-*", "unit": ["kW", "MW"], "kind": "measurement",
           "metadata": {"site": "north"}},
 "params": {"t": 8}}
```

`unit` and `kind` are answered as lists, whether they were given as one value or several.

### What the export looks like

`GET …/yaml` writes the keys in the order of the example, the checks in stored order and
parameters in alphabetical order, and leaves the defaults out: `enabled: true`, an empty
`params`, a check without rules has no `for_each`, a suite without a schedule has no
`schedule`. A `unit` or `kind` of one value is written as that value, not as a list. A suite
whose dataset was deleted has no `dataset` key. Text that YAML would read as something else
(`yes`, `1e3`, `2026-01-01`, `*`) is written in quotes. Comments are not kept: the suite is
stored as data, not as text.

Saving what `GET …/yaml` returned changes nothing, and a suite written as JSON exports and
re-imports to the same checks. A plugin check is exported whether or not its plugin is
installed; importing it needs the plugin.

### Errors

A 422 of the YAML routes has one entry in `detail` whose `msg` starts with the place in the
document:

```
checks[1].for_each[0].params.treshold: `tby.spikes` has no parameter `treshold`
checks[1].for_each[1].where.kind: must be text (in YAML, quote a value that reads as a number, a date or yes/no)
checks[2].check: unknown check `tby.flat`
dataset: no dataset named `Plant Z`
suite: must be text (quote it if YAML reads it as a number, a date or yes/no)
```

Positions count from 0. Text that is not YAML, or that breaks the guard below, is answered
with the line instead: `line 8: anchors and aliases are not allowed`,
`not YAML: line 2: …`. A name another suite has is a 409, as in the JSON API. Nothing is
stored when a document is refused.

Through the JSON API the same mistakes are 422 on `checks`, and the message names the check
and the rule: `` `tby.spikes` rules[0].where.unit: must name at least one value ``.

### What the text may hold

- At most 256 KiB, one document.
- The checks of a suite, with their rules, take at most 248 KiB written as YAML, whichever
  way the suite is saved; the JSON API refuses a larger suite too, so what `GET …/yaml`
  writes can always be saved again.
- No anchors, aliases, merge keys (`<<`) or tags, and no key twice in one mapping: the guard
  of the plugin manifests (spec 046) reads the text before anything is built from it.
- Values are text, numbers, booleans, lists and mappings. YAML reads an unquoted `yes`,
  `on`, `2026`, `2026-01-01` or `1.0` as a boolean, a number or a date: where text is meant
  (a name, a unit, a kind), quote it. Numbers must be finite.

## Not there

- New checks written in YAML, expressions or formulas: tier 2 (SQL) of ADR-0009 is the place
  for logic.
- Rules on checks across series.
- A command-line tool or Git sync that applies YAML files to a server: the three routes are
  what such a tool calls.
- Selectors on tags or hierarchies the series model does not have.
- A hierarchy of asset types, asset types for a whole organisation, and asset types read
  from a connector's metadata.

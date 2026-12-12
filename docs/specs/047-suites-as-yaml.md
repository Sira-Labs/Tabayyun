# Spec 047 — Suites as YAML: rules per series for built-in and plugin checks

Sprint 13, story S13-1 (second of two specs; the plugin host is spec 046). Depends on:
- spec 027: check suites, the catalogue, `runs.checks`;
- spec 008: dataset runs; spec 046: plugin checks and the YAML guard of its manifests;
- ADR-0009, tier 1: "YAML parameterises built-in checks (thresholds, windows, selectors,
  `for each`)".

Packages: `core/tabayyun-core`, `core/tabayyun-py` (configurations per series),
`api/src/tabayyun/` (suite rules, YAML form, dataset runs, re-scoring, plugin host),
`web/src/` (suite page), `docs/`.

## Goal

A suite's check can carry rules: "for each series where the unit is kW and the name matches
`feeder-*`, use `threshold: 8`; for counters, do not run it". A run resolves the rules per
series, so one suite covers a dataset of unlike series. The whole suite, with its rules, has
a YAML form that can be read, edited and saved through the API and on the suite's page, and
kept in a repository. The YAML is a second notation for the same suite as the JSON API: it
adds no check ids and runs no code.

## User story

As a process engineer, I keep "Plant A, hourly" as a YAML file next to the plant's other
configuration: spikes at 6 sigma everywhere, 8 on the feeders, no flatline check on the
status tags. I paste it into the suite's page; if I mistype a parameter the answer names the
line of thought (`checks[1].for_each[0].params.treshold`), and the next run uses it.

## Interface

### Rules (JSON and YAML alike)

A suite's check is `{id, enabled, params, rules}`; `rules` is new, optional, a list of at
most 50:

```json
{"where": {"name": "feeder-*", "unit": ["kW", "MW"], "kind": "measurement",
           "metadata": {"site": "north"}},
 "params": {"threshold": 8}}
```

- `where`: at least one of `name` (glob with `*` and `?`, matched case-sensitively against
  the series' name and its external id; at most 200 characters), `unit` and `kind` (one
  value or a list of at most 20), `metadata` (keys of the series' metadata with scalar
  values, compared as equal). All given conditions must hold.
- exactly one of `params` (a non-empty object of the check's parameters, laid over the
  check's `params`) or `skip: true` (the check does not run on those series).
- The first rule that matches a series decides; a series no rule matches gets the check's
  `params`.
- Rules are allowed on single-series built-in checks and on plugin checks, not on checks of
  scope `group` (422).

### YAML form

```yaml
suite: Plant A, hourly
dataset: Plant A            # the dataset's name in the workspace
schedule: "5 * * * *"       # optional
enabled: true               # optional, default true
checks:
  - check: tby.completeness
  - check: tby.spikes
    params: {threshold: 6}
    for_each:
      - where: {name: "feeder-*", unit: [kW, MW]}
        params: {threshold: 8}
      - where: {kind: status}
        skip: true
  - check: tby.flatline
    enabled: false
```

Keys other than these are refused. The text is at most 256 KiB and goes through the guard
of spec 046's manifests (no anchors, aliases, merge keys, tags, duplicate keys), which moves
to a module both use.

### API

Roles as for suites (spec 027): reading needs viewer, writing editor.

- `POST /api/suites`, `PATCH /api/suites/{id}`: `checks[].rules` is accepted and validated;
  suite answers carry `rules` per check (an empty list when there are none).
- `GET /api/suites/{id}/yaml` → `{yaml}`: the suite in the form above, checks in stored
  order, defaults left out (`enabled: true`, empty `params`, no `for_each`), the dataset by
  name. A suite whose dataset was deleted has no `dataset` key.
- `PUT /api/suites/{id}/yaml` with `{yaml}` → the suite (as `GET /api/suites/{id}`):
  replaces name, dataset, schedule, enabled and checks in one transaction, audited as a
  suite update.
- `POST /api/suites/yaml` with `{yaml}` → 201, the new suite.
- Errors are 422 with the place in the document: `checks[1].for_each[0].where.unit: …`;
  text that is not YAML or breaks the guard: 422 with the guard's message and line. An
  unknown dataset name is 422 (`dataset: no dataset named …`), a taken suite name 409 as in
  spec 027.
- `export(import(text))` and `import(export(suite))` are stable: saving what `GET …/yaml`
  returned changes nothing.

### Core

`run_checks_multi` takes `series_configs`: `{series_id: [{id, params, enabled}]}`. A series
with an entry runs the single-series checks of its entry instead of those in `configs`;
cross-series checks always come from `configs`. An entry for a series that was not given,
or one naming a cross-series check, is refused. `validate_configs` is unchanged (the API
validates every rule's merged parameters with it).

### Run

- The executor resolves each check for each member series (name, external id, unit, kind,
  metadata as stored) and passes `series_configs` for the series whose resolved list
  differs from the suite-wide one. Plugin checks get their parameters per series the same
  way; a plugin check a rule skips is not sent to the child.
- `runs.stats.rules`: `[{check, rule, series, skip}]` — per check and rule index, how many
  series it decided; absent when the run's checks have no rules.
- Re-scoring a correction (spec 035) resolves the rules for its one series.

### Web

- The suite's page lists each check's rules under it ("where name is feeder-*, unit is kW
  or MW: threshold 8", "where kind is status: not run").
- A "YAML" section shows the suite's YAML with Copy, and for editors Edit: a text area,
  Save and Cancel; a 422 is shown with its place under the text area, which keeps the text.
- The form editor keeps a check's rules when the suite is saved through it, and says how
  many rules a check has.
- The run report names the rules that decided ("tby.spikes: rule 1 on 12 series").

## Behaviour

1. Validation of rules happens where checks are validated (spec 027's `validate_checks`):
   the shape of `where`, the one-of `params`/`skip`, parameter names the check has, and the
   merged parameters (check `params` overlaid with the rule's) accepted by the core, or for
   a plugin check by its manifest. Every failure is 422 and names the check and the rule.
2. A YAML document is parsed (guard, then `safe_load`), mapped to the JSON form, and from
   there on takes the same path as the JSON API: one validation, one storage form.
3. A run copies the suite's checks with their rules (as before, `runs.checks`).
4. Resolution per series: for each enabled check in order, the first matching rule; `skip`
   leaves the check out for that series; `params` are overlaid. A glob matches if it
   matches the name or the external id. A `metadata` condition on a key the series lacks
   does not match.
5. A series for which every check is skipped still gets a report and a score (of no
   findings).
6. A disabled check's rules are kept and not applied.
7. Threshold suggestions (spec 039) read and write the check's `params` as before; they do
   not look at rules.

## Acceptance criteria

- [ ] A suite with the rules of the example runs on a dataset with a feeder in kW, a second
      measurement and a status series: the feeder's spike findings are those of threshold
      8, the other measurement's those of threshold 6, the status series has no
      `tby.spikes` result; `stats.rules` counts one series per rule.
- [ ] Each validation rule of the Interface has a test with its 422 and the place.
- [ ] `PUT …/yaml` with the text `GET …/yaml` returned leaves the suite unchanged (compared
      field by field); a suite written as JSON with rules exports and re-imports to the
      same checks.
- [ ] YAML with an anchor, a duplicate key, an unknown key, an unknown check, an unknown
      dataset: 422 each, with the place or line; nothing is stored.
- [ ] A plugin check with a rule gets the rule's parameters for the matching series and is
      not called for a series a rule skips (test with a plugin that echoes its parameters).
- [ ] Core: `series_configs_replace_the_single_series_checks_of_their_series`,
      `series_configs_refuse_unknown_series_and_cross_checks`.
- [ ] Re-scoring a corrected series under a suite with rules uses the rule's parameters for
      that series.
- [ ] The suite page shows the rules and the YAML; editing and saving works, a 422 keeps
      the text and shows the place (Vitest); saving through the form keeps the rules.
- [ ] `docs/suites-yaml.md` documents the form with the example; `make lint` and
      `make test` pass.

## Test cases

Unit (`core/tabayyun-core`): the two named tests.
Unit (`api/tests/test_suite_rules.py`): `where` shapes, glob matching on name and external
id, first match wins, metadata conditions, resolution to per-series configs, the one-of.
Unit (`api/tests/test_suite_yaml.py`): parse errors with places, the guard, export shape,
round trips.
Integration (`api/tests/db/test_suite_yaml_api.py`, `test_suite_rules_runs.py`): the three
routes with roles, 409 and 422s, the run of the first criterion, the plugin case,
re-scoring.
Web (`web/src/__tests__/suites.yaml.test.tsx`): rules listed, YAML shown, edit and save,
error kept with the text, form keeps rules; run report line.

## Out of scope

- New check ids defined in YAML, expressions or formulas: tier 2 (SQL) of ADR-0009 is the
  place for logic; not on the sprint plan.
- Rules on cross-series checks (they belong to a group, not to a series).
- A CLI or Git sync that applies YAML files to a server: the API routes are what such a
  tool would call.
- Selectors on tags or hierarchies the series model does not have.

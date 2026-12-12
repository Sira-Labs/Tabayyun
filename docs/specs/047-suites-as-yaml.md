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
`feeder-*`, use `t: 8`; for counters, do not run it". A run resolves the rules per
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
 "params": {"t": 8}}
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
    params: {t: 6}
    for_each:
      - where: {kind: status}
        skip: true
      - where: {name: "feeder-*", unit: [kW, MW]}
        params: {t: 8}
  - check: tby.flatline
    enabled: false
```

Keys other than these are refused. The text is at most 256 KiB (and a suite whose checks
alone take more than 248 KiB written as YAML is refused by the JSON API too, so every
stored suite can be read back from its own export; added after review) and goes through the guard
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

- [x] A suite with the rules of the example runs on a dataset with a feeder in kW, a second
      measurement and a status series: the feeder's spike findings are those of `t: 8`,
      the other measurement's those of `t: 6`, the status series has no
      `tby.spikes` result; `stats.rules` counts one series per rule.
- [x] Each validation rule of the Interface has a test with its 422 and the place.
- [x] `PUT …/yaml` with the text `GET …/yaml` returned leaves the suite unchanged (compared
      field by field); a suite written as JSON with rules exports and re-imports to the
      same checks.
- [x] YAML with an anchor, a duplicate key, an unknown key, an unknown check, an unknown
      dataset: 422 each, with the place or line; nothing is stored.
- [x] A plugin check with a rule gets the rule's parameters for the matching series and is
      not called for a series a rule skips (test with a plugin that echoes its parameters).
- [x] Core: `series_configs_replace_the_single_series_checks_of_their_series`,
      `series_configs_refuse_unknown_series_and_cross_checks`.
- [x] Re-scoring a corrected series under a suite with rules uses the rule's parameters for
      that series.
- [x] The suite page shows the rules and the YAML; editing and saving works, a 422 keeps
      the text and shows the place (Vitest); saving through the form keeps the rules.
- [x] `docs/suites-yaml.md` documents the form with the example; `make lint` and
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

## Implementation notes

Written with the implementation (2026-12-12), on Linux 6.18 (x86_64), Python 3.13, PyYAML 6.

### Deviations from the text above, and why

1. **The example was wrong as first written and is corrected above.** It used
   `threshold` for `tby.spikes`, whose threshold parameter is `t`; `PUT …/yaml` with the
   first wording answers 422 `checks[1].params.threshold: … has no parameter …` (kept in
   the run below, as the proof that an unknown parameter is refused with its place). The
   example, the first acceptance criterion, the tests and `docs/suites-yaml.md` now say
   `t: 6` and `t: 8`.
   After review the example's two rules also changed places: with the status rule second,
   a status series named `feeder-1` in kW would have been checked with `t: 8`, against
   what the example says. The run below was made with the first order, so its
   `stats.rules` lists the feeder rule as rule 0 and the status rule as rule 1.
2. **`unit` and `kind` are stored and answered as lists**, also when one value was given;
   the export writes a list of one as that value. So `where: {kind: status}` comes back from
   the JSON API as `{"kind": ["status"]}`, and the two forms round-trip.
3. **`rules` is stored only on a check that has rules.** A suite without rules is stored
   byte for byte as before spec 047 (no migration; `checks` and `runs.checks` are jsonb).
   The API's answers always carry `rules`.
4. **`stats.rules[].rule` counts from 0**, like the places of error messages
   (`for_each[0]`); the run report shows it from 1 ("rule 1 on 12 series"). A rule that
   decided no series is listed with `series: 0` (the report: "rule 2 matched no series"),
   because that is how a mistyped `where` shows. Only series with data are counted.
5. **Globs have `*` and `?` only.** `[`, `]` and `\` stand for themselves: no character
   classes and no escapes, so `FIC[101].PV` is that tag (`fnmatch` would read a class). A
   pattern is never made into a regular expression: without `?` its literal pieces are
   searched in order, with `?` it is walked character by character, at most
   pattern × text steps (tested with the pattern a backtracking engine chokes on, and the two
   ways against each other on every pattern and text over a small alphabet).
6. **Metadata equality**: numbers compare by value (`3` equals `3.0`), text is never a
   number, a boolean equals only a boolean, a stored value that is a list or object equals
   nothing. `null` is not a value a condition can have. At most 20 keys, keys of 1 to 128
   characters, text values up to 256.
7. **`dataset` in a document** is required for `POST /api/suites/yaml`. For `PUT`, a
   document without it keeps the suite's dataset: the export of a suite whose dataset was
   deleted has no such key, and saving it must change nothing. Dataset names are not unique
   in a workspace (no constraint): a name several datasets carry is 422
   (`dataset: several datasets are named …`), unless one of them is the suite's current
   dataset, which is then kept. `checks` is required in a document (the JSON API's "left out:
   every built-in check" has no YAML form).
8. **A `PUT` that changes nothing** leaves `updated_at` alone and writes no audit event.
   Audit details of the YAML routes carry `"from": "yaml"` beside the changed fields.
9. **Errors.** The YAML routes answer `detail: [{loc: ["body", "yaml"], msg: "<place>: <what>"}]`.
   The JSON API keeps `loc: ["body", "checks"]` for rules; the message names the check and
   the rule (`` `tby.spikes` rules[0].where.unit: … ``). `SuiteError` gained `place` and
   `detail` for that; the messages of spec 027's refusals are unchanged. Built-in checks are
   now validated by the core one at a time (it was one call for all), so that a refusal has
   the place of its check.
10. **More is refused than the Interface lists**, so that no input is a 500: a rule's
    `skip` other than `true`, keys that are not text (YAML allows `1: x`), dates (YAML builds
    one from an unquoted `2026-01-01`), numbers that are not finite or beyond 64 bits, text
    with a NUL character or half a surrogate pair, text over 10 000 characters, a parameter
    value nested deeper than 8 levels, more than one document. A suite name with a NUL
    character is now 422 in the JSON API too (`validate_name`); before, the database refused
    it.
11. **The export quotes more than PyYAML would**: text a YAML 1.2 reader takes for a number,
    boolean or null (`1e3`, `0x1F`, `true`, `~`) is written in double quotes; PyYAML itself
    (YAML 1.1) already quotes `yes`, `on`, dates and syntax. Anchors are never written (the
    dumper would write one for an object it meets twice, and the guard refuses them).
    Parameters are written in alphabetical order: jsonb does not keep the order given.
    A check the core no longer ships is left out of the export, as it is left out of the JSON
    answer; a plugin check is exported whether or not its plugin is installed here.
12. **The plugin host takes the decisions as data**, `run_checks(…, series_params={check:
    {series: overrides | None}})`, not a resolver callback. A series whose parameters the
    worker's manifest does not take is skipped alone (`invalid parameters: …`); before, with
    one parameter set per check, all series were.
13. **Core:** a new `Registry::run_multi_per_series` beside `run_multi` (which the CLI calls
    and which is unchanged); the binding calls the new one. An entry that names a
    cross-series check is refused whether it is enabled or not.
14. **Re-scoring** resolves the rules against the series as it is stored when the correction
    is approved, not as it was when the run ran.
15. **Web:** the buttons are "Copy", "Edit YAML", "Save YAML" and "Cancel" (the suite page
    already has an "Edit" link to the form). The form shows "2 rules per series. Saving this
    form keeps them; edit them in the suite's YAML." under a check and sends the rules back
    unchanged; it does not edit them. `SuiteCheck.rules` is optional in the web's types.
16. **The YAML guard** moved to `tabayyun/yamlguard.py` (`plain_yaml`, `unique_keys`,
    `YamlGuardError`); the manifest module wraps it and its messages are unchanged
    (`plugin.yaml line 3: …`).

### Measured

One run by hand: local Postgres (`deploy/compose.dev.yaml`), `alembic upgrade head`, the API
with `TABAYYUN_AUTH_MODE=dev` and `TABAYYUN_INLINE_JOBS=true`. Three uploaded series of six
hours of minute values with two spikes each (7.4 and 23.6 robust standard deviations):
`feeder-1` in kW, `pump-7` in bar, `breaker-1` of kind `status`; the dataset `Plant A`; a
suite; then the example. Output of the script, trimmed:

```
== PUT the spec's example as written (tby.spikes has `t`, not `threshold`)
422 checks[1].params.threshold: `tby.spikes` has no parameter `threshold`
== PUT the example with `t`
200 [('tby.completeness', True, {}, []), ('tby.spikes', True, {'t': 6}, [{'where': {'name': 'feeder-*', 'unit': ['kW', 'MW']}, 'params': {'t': 8}}, {'where': {'kind': ['status']}, 'skip': True}]), ('tby.flatline', False, {}, [])]
== GET the YAML
suite: Plant A, hourly
dataset: Plant A
schedule: 5 * * * *
checks:
- check: tby.completeness
- check: tby.spikes
  params:
    t: 6
  for_each:
  - where:
      name: feeder-*
      unit:
      - kW
      - MW
    params:
      t: 8
  - where:
      kind: status
    skip: true
- check: tby.flatline
  enabled: false
== run succeeded n_series 3 n_findings 3
stats.rules: [{"rule": 0, "skip": false, "check": "tby.spikes", "series": 1}, {"rule": 1, "skip": true, "check": "tby.spikes", "series": 1}]
stats.skipped_checks: []
feeder-1 (kW): checks with findings ['tby.spikes']; tby.spikes (t, peak_z): [(8.0, 23.6)]
pump-7 (bar): checks with findings ['tby.spikes']; tby.spikes (t, peak_z): [(6.0, 7.4), (6.0, 23.6)]
breaker-1 (status): checks with findings []; tby.spikes (t, peak_z): []
```

Resolving rules (pure Python, in a thread of the worker): 5 000 series × 5 checks × 50 rules
whose glob matches nothing, 1.25 million rule evaluations, 1.9 s with globs of `*` only and
7.6 s with a `?` in each.

### Test runs on the final code (2026-12-12)

- `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`: clean; `cargo test`: 377
  unit tests of the core (the two named ones among them) and the other targets pass.
  Binding tests (`core/tabayyun-py`): 25 pass.
- `ruff check`, `ruff format --check`, `mypy`: clean.
- `pytest` with the database: 2094 passed, none skipped (25 min 28 s), run before the last
  change to the glob matcher and to where the rules are resolved (in a thread); after it the
  suite, dataset-run, re-scoring, plugin-run, schedule and plugin unit files and the four new
  files were run again: 474 passed.
- Web: `pnpm lint` (the known warning in `FindingsTable.tsx`), `pnpm test` 533 passed in 66
  files, `pnpm build`.

### Not verified

- The suite page in a browser: the YAML section, Copy (the clipboard needs a secure page)
  and the text area were exercised in Vitest (jsdom) only.
- A scheduled suite with rules (the scheduler's path creates the same run as "Run now",
  which is what the tests and the run above use), and a run on the `plugins` queue with a
  separate plugin worker: the plugin case ran with inline jobs in the tests, with the
  sandbox active.
- The export read by a YAML 1.2 parser: the quoting of `1e3`, `0x1F`, `true` and the like is
  tested against PyYAML and by looking at the text, no second parser was installed.
- Datasets beyond a few series: the timing above is of the resolution alone, not of a run.

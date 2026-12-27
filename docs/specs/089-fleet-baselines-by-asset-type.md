# Spec 089 — Fleet baselines: thresholds by asset type, with inheritance

Sprint 20, story S20-1. Depends on:
- spec 027: check suites, the catalogue, "why this threshold";
- spec 047: rules per series, `suite_rules`, `runs.checks`;
- spec 008: dataset runs; spec 086: accepted threshold suggestions write suite rules;
- ADR-0036 (this spec): where an asset type's thresholds sit in the order of sources.

Packages: `api/src/tabayyun/` (asset types, resolution, runs, re-scoring, suggestions),
`web/src/` (asset types page, series, suite page), `docs/`. The core is not touched: it
already takes the parameters per series (spec 047).

## Goal

A workspace has asset types ("Centrifugal pump, discharge pressure", "Feeder, active
power"). An asset type carries thresholds: values for parameters of single-series checks.
A series is of at most one asset type. Every suite run resolves each parameter of each
check for each series in a fixed order: a suite rule that matches the series, then the
suite's own value, then the asset type's value, then what the core decides (metadata,
baseline, default). Changing an asset type's threshold therefore changes the next run of
every suite on every series of the type, except where a suite or one of its rules sets the
parameter itself. For any suite and series, the API and the suite's page say which value
applies to each parameter and where it comes from.

## User story

As a reliability engineer responsible for 400 pumps, I set the spike threshold for
discharge pressure once, on the asset type, and every suite that checks those tags uses
it. Where one plant's pumps need another value, the plant's suite overrides it with a
rule, and the suite's page shows me for any tag which of the two applies and why.

## Interface

### Database (migration 0043)

`asset_types` (tenant table, row-level security by `org_id` like its neighbours):

| column | type | notes |
|---|---|---|
| `id` | uuid | primary key |
| `org_id`, `workspace_id` | uuid | tenant columns; workspace `ON DELETE CASCADE` |
| `name` | text | 1–100 characters after trimming; unique per workspace, compared case-insensitively (`lower(name)`) |
| `description` | text, null | at most 500 characters |
| `thresholds` | jsonb | `{"<check id>": {"<param>": value}}`, default `{}` |
| `version` | integer | 1 on creation, +1 on every change of `thresholds` |
| `created_at`, `updated_at` | timestamptz | |
| `updated_by` | uuid, null | `users.id`, `ON DELETE SET NULL` |

`series.asset_type_id` uuid, null, `REFERENCES asset_types(id) ON DELETE SET NULL`, with
an index. The downgrade drops the column and the table.

### API

All under the workspace of the request, like suites. Reads need `read`, changes `write`
(the same actions as suites; open to API tokens like suites). Every change writes an audit
event (`asset_type.created`, `asset_type.updated`, `asset_type.deleted`,
`asset_type.assigned`).

*Edited during implementation:* the spec named no event for taking a type away. Removing
series is `asset_type.unassigned` with `{"removed": n}` in its details, where assigning has
`{"assigned": n}`; `PATCH /api/series/{id}` writes one of the two with `{"series_id", "from",
"to"}`, on the asset type the series is of afterwards (the one it was of, when it is left
without). A request that changes nothing writes no event.

- `GET /api/asset-types` → `{items: [AssetType]}` ordered by name; each with `series`,
  the number of series of the type.
- `POST /api/asset-types` `{name, description?, thresholds?}` → 201 `AssetType`.
- `GET /api/asset-types/{id}` → `AssetType`.
- `PATCH /api/asset-types/{id}` `{name?, description?, thresholds?}` → `AssetType`;
  `thresholds` replaces the stored object as a whole.
  *Edited in review:* the body may carry `version`, the version the caller read the
  thresholds at; with `thresholds` and another stored version the answer is 409
  `version_conflict` and nothing changes, so that two editors do not undo each other. An
  assignment that changes no series writes no audit event, and the event counts the series
  that were not of the type before.
- `DELETE /api/asset-types/{id}` → 204; its series have no asset type afterwards.
- `PUT /api/asset-types/{id}/series` `{series_ids: [uuid]}` (1–1000) → `{assigned: n}`:
  those series are of this type now, whatever they were before.
- `DELETE /api/asset-types/{id}/series` `{series_ids: [uuid]}` (1–1000) → `{removed: n}`:
  those of them that are of this type have none afterwards.
- `PATCH /api/series/{id}` accepts `asset_type_id` (uuid or null); `SeriesOut` gains
  `asset_type: {id, name} | null`. `GET /api/series` accepts `asset_type_id=<uuid>` as a
  filter.
- `GET /api/suites/{id}/thresholds?series_id=<uuid>` → the resolution for one series:

```json
{"series": {"id": "…", "name": "P-101.PT", "asset_type": {"id": "…", "name": "Pump pressure"}},
 "checks": [
   {"id": "tby.spike", "runs": true, "rule": null,
    "thresholds": [
      {"param": "t", "value": 8, "source": "template", "note": null,
       "asset_type": {"id": "…", "name": "Pump pressure"}, "rule": null},
      {"param": "window", "value": 25, "source": "default", "note": null,
       "asset_type": null, "rule": null}]},
   {"id": "tby.flatline", "runs": false, "rule": 0, "thresholds": []}]}
```

`AssetType`: `{id, name, description, thresholds, version, series, created_at,
updated_at}`.

`source` is one of `rule` (a rule of the suite's check that matches the series; `rule` is
its index), `override` (the suite's check sets it), `template` (the series' asset type sets
it), `metadata` or `baseline` (the core decides it at run time, as today), `default`.
`ThresholdOut` of the suite's own answer (spec 027) keeps its four sources: without a
series there is no asset type.

Errors: 404 for an id of another workspace or none; 422 with the codes `invalid_name`,
`name_taken`, `invalid_description`, `invalid_thresholds` (with `place` and `message`, as
suite rules answer), `too_many` (more than 200 asset types in the workspace), 404
`series_not_found` when an id of `series_ids` is not a series of the workspace (nothing is
assigned then).

*Edited during implementation:* the spec named the codes and not the bodies. The asset type
routes answer `{"detail": "<code>"}` like the admin API; `invalid_thresholds` adds the two
members beside it: `{"detail": "invalid_thresholds", "place": "thresholds[tby.spikes].t",
"message": "…"}`. `PATCH /api/series/{id}` with an `asset_type_id` that is no asset type of
the workspace answers 422 on the field `asset_type_id`, in the shape of that route's other
422s. `GET /api/suites/{id}/thresholds` looks the suite up first (404), then answers 422
for a missing or malformed `series_id` and 404 for a series that is not the workspace's;
the series need not be one of the suite's dataset. It lists the enabled checks that look at
one series: neither rules nor asset types reach a check across series, whose parameters
are in the suite's own answer.

### Thresholds of an asset type

`thresholds` names checks by id. Allowed are the checks that may carry rules (spec 047):
single-series built-in checks and plugin checks; a check of scope `group` or an unknown id
is `invalid_thresholds`. Each check's object is validated like the `params` of a suite
rule for that check (non-empty, known parameters, storable values, the check's own
validation of the merged parameters over its defaults). At most 60 checks. An empty object
for a check is removed on save.

### Rules can ask for the asset type

A rule's `where` (spec 047) gains `asset_type`: one name or a list of at most 20, compared
case-insensitively with the name of the series' asset type; a series without one matches
none. The YAML form takes the same key.

### Web

- `/asset-types`: the workspace's asset types with the number of series each; create,
  rename, describe, delete. An asset type's page lists its thresholds by check (add a
  check from the catalogue, set or clear each parameter, with the parameter's default
  shown beside it) and its series, with adding (a picker over the series catalogue, filter
  by name) and removing.
- Series detail: the metadata panel shows the asset type and lets an editor change it.
- Suite page: "Why this threshold" for a series: pick one of the dataset's series; each
  enabled check lists its parameters with the value and a badge for the source ("rule 2",
  "suite", "asset type: Pump pressure", "metadata", "baseline", "default"), or "not run on
  this series (rule 1)".

*Edited during implementation:* two additions the story needs to be usable. The run report
lists `stats.templates` ("Pump pressure (version 3) on 12 series"), next to the rules per
series, so that a run says which state of an asset type it used; and the admin's audit log
has "Asset types" among its areas. The series picker of an asset type's page searches the
catalogue by name and adds one series at a time (the API's bulk route is for scripts), and
the page lists the first 200 series of the type.

## Behaviour

1. **Order of sources** (ADR-0036), per parameter of a check on a series: the first rule of
   the suite's check that matches the series, where it sets the parameter; else the suite's
   check `params`, where they set it; else the asset type's thresholds for that check,
   where they set it; else the core's own decision (metadata, baseline, default). A rule
   with `skip` keeps the check from running on the series whatever the asset type says. A
   `null` for a parameter the core decides at run time is "not set" on every level, as in
   spec 027.

   *Edited during implementation:* this changes one behaviour of spec 047. There a rule's
   parameters were laid over the check's as they were, so a rule's `null` replaced a value
   of the suite's check with the core's decision. Now a `null` never hides a value of a
   weaker level: a rule cannot send a parameter back to "decided at run time" for its
   series while the suite's check or the asset type sets it. The core takes `null` only for
   the parameters it decides at run time, so no other parameter is affected. ADR-0036
   records it.
2. **A run takes a snapshot.** When a run is created from a suite, each stored check of
   `runs.checks` that an asset type of the workspace has thresholds for gets `templates`:
   `{"<asset type id>": {"name": …, "version": …, "params": {…}}}`, for the asset types
   that at least one series of the run's dataset is of. A re-scoring of that run resolves
   with the snapshot, not with the asset types as they are later. `templates` is the
   server's: a suite's stored checks never carry it, and a request that sends it gets 422.

   *Edited during implementation:* of a built-in check the snapshot takes only the
   parameters the check has in this version of the core, so a threshold stored for a
   parameter a later core dropped cannot fail every run of the type's series. A disabled
   check gets its `templates` like an enabled one; they are not applied while it is off.
3. **Which type a series is of** is read when the run resolves (and again at a re-scoring),
   like its unit, kind and metadata (spec 047).
4. **Resolution** stays in `suite_rules` and stays pure: `SeriesFacts` gains
   `asset_type_id` and `asset_type` (the name); `decide` lays the three levels over each
   other; `has_rules` is true as well when a check carries `templates`. Checks across
   series and their parameters are untouched by asset types.
5. **Propagation.** A change of an asset type's thresholds reaches the next run of every
   suite; no suite is rewritten. Runs that exist keep their snapshot.
6. **Threshold suggestions** (spec 086) compare with the value that applies to the series,
   the asset type's included; accepting one still writes a suite rule, which then
   overrides the asset type for the series it names.
7. **Run statistics.** `runs.stats.templates` lists `[{asset_type, name, version, check,
   series}]`: for each asset type and check of the snapshot, the number of the run's
   series on which at least one parameter came from the asset type.

   *Edited during implementation:* the key is there only on a run whose snapshot holds
   thresholds, as `stats.rules` is there only on a run whose checks have rules. The entries
   are in the order of the checks, the asset types of a check by id.
8. **Deleting** an asset type clears it from its series (`ON DELETE SET NULL`); the next
   run resolves without it. Two changes of one asset type made at once: the row is locked
   for the change, `version` counts each.
9. **Assigning** is by id, within the workspace, at most 1000 series a request, in one
   transaction; an id that is not the workspace's fails the whole request.
10. **Limits**: 200 asset types a workspace; names 100 characters; 60 checks per asset type.

## Acceptance criteria

- [x] A suite run on a dataset with series of two asset types and series of none uses, per
      series, the asset type's value where neither the suite nor a matching rule sets the
      parameter; the findings differ accordingly.
- [x] After a change of an asset type's threshold, the next run of two different suites
      uses the new value on the type's series; a series a suite rule overrides, and a
      suite whose check sets the parameter, keep theirs.
- [x] A re-scoring of a run made before the change uses the run's snapshot.
- [x] `GET /api/suites/{id}/thresholds?series_id=` names for every parameter of every
      enabled check the value and one of the six sources, with the asset type or the rule
      it comes from, and marks a check a rule skips.
- [x] `where.asset_type` matches in JSON and YAML; a series without a type matches none.
- [x] The asset type API validates as specified and answers every error code; reads and
      changes are scoped to the workspace; row-level security covers `asset_types`.
- [x] Assigning and removing series works by id and in bulk; `PATCH /api/series/{id}` sets
      and clears the type; `GET /api/series?asset_type_id=` filters.
- [x] A threshold suggestion's "current value" is the asset type's where that applies.
- [x] `runs.stats.templates` counts as specified.
- [x] Every change writes its audit event.
- [x] The web creates an asset type, sets a threshold, assigns series, and the suite page
      shows the source of each threshold for a chosen series.
- [x] The migration upgrades and downgrades; `make lint` and `make test` pass.

## Test cases

Unit (`api/tests/test_suite_rules.py`, new `api/tests/test_asset_types.py`): the order of
the three levels per parameter; `skip` over a template; `null` for a run-time parameter on
each level; `where.asset_type` (case, lists, no type); `has_rules` with `templates` only;
validation of `thresholds` (unknown check, group check, unknown parameter, empty object,
bad value, 61 checks); `explain` gives each of the six sources.

Integration (`api/tests/db/test_asset_types.py`): the API with every error code; the two
runs before and after a change of a threshold (synthetic series with spikes that t=4 finds
and t=40 does not); the override by rule and by suite; the snapshot at re-scoring; the
statistics; assignment in bulk, with a foreign id; deletion clears series; the suggestion's
current value; audit events; row-level security (`test_rls.py`); the migration
(`test_migrations.py`); the token classification of the new routes (`test_api_tokens.py`).

Web (`web/src/__tests__`): the asset types list and page; the series panel; the suite
page's "Why this threshold".

## Out of scope

- An asset type from a connector's metadata (a PI AF element template, an OPC UA type
  definition): follow-up in `TASKS.md`.
- Asset types across workspaces or for the whole organisation.
- A hierarchy of asset types (a type that inherits from a type).
- Fleet statistics (a tag against its peers of the same type, check 38 of the research
  list): a later story.
- Operating modes (S20-2).

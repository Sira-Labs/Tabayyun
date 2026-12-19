# Spec 060 — the workspace's timezone as the default of check 5

Sprint 14, follow-up of story S14-3 (spec 058). Packages: `api/`
(`services/suites.py`, `tests/db/test_suites_api.py`), `docs/`, `TASKS.md`, `CHANGELOG.md`.

## Goal

A suite created in a workspace whose zone is not `UTC` runs check 5
(`tby.sampling_regularity`) in the workspace's zone unless the suite names a zone itself. Until
now every new suite left check 5 on the core's `UTC` default and an analyst had to type the zone
into the suite by hand, although the workspace already stores it (`workspaces.timezone`, spec
014) and the API's estimated share and local months read it.

## Interface

No route, parameter or schema changes. `POST /api/suites` (and the YAML import, which goes
through the same `create_suite`) stores `params.timezone` of check 5 as
`workspaces.timezone` when:

1. the workspace's zone is not `UTC` (the core's default; storing `"UTC"` would be a redundant
   override), and
2. the suite's check list does not set `timezone` on check 5 itself — not in `checks`, not in a
   VEE rule preset (none of the presets names check 5).

The value is a stored override of the suite, like one a person types: changing the workspace's
zone later touches no stored suite, and `PATCH /api/suites/{id}` with a `checks` list applies
no fill (it creates nothing). The suite's `thresholds` show `timezone` with source `override`.

## Behaviour

- `with_workspace_timezone(checks, timezone)` in `api/src/tabayyun/services/suites.py`; the
  workspace row is read in the caller's transaction (`_workspace_timezone`).
- Every other check and every other parameter of check 5 is stored as before.
- A workspace whose zone is `UTC` (the column's default) produces exactly the checks it did
  before this spec.

## Acceptance criteria

- [x] A workspace with `Europe/Berlin`: a suite created without `checks` stores
      `tby.sampling_regularity.params == {"timezone": "Europe/Berlin"}` and every other check
      with `{}`; the stored suite reads back the same.
- [x] A suite created with `checks` naming `timezone: UTC` keeps `UTC`; a suite created from a
      preset (`ubp`) gets the workspace's zone for check 5, since no preset sets one.
- [x] `PATCH` with a check list that leaves `timezone` out stores no zone.
- [x] After the workspace's zone changes to `Asia/Riyadh`, an existing suite keeps its zone and
      a new suite gets `Asia/Riyadh`.
- [x] A workspace with `UTC` stores no timezone override at all (existing tests unchanged).
- [x] `TASKS.md` and `CHANGELOG.md` are updated.

## Test cases

`api/tests/db/test_suites_api.py::test_a_new_suite_takes_the_workspace_timezone_for_check_5`;
the existing suites, YAML and preset tests run unchanged on the default `UTC` workspace.

## Out of scope

- Changing check 5's zone of an existing suite when the workspace's zone changes.
- The web's new-suite form: it reads defaults from the catalogue and leaves the stored suite's
  checks to the API, so it needs no change.
- The other checks' timezone-dependent parameters (none besides check 5, spec 058).

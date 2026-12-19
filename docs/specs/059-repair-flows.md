# Spec 059 — Repair flows: scheduled repair pipelines

Sprint 14, story S14-4. Depends on spec 034 (the repair operations), spec 035 (corrections
and their jobs), spec 036 (re-scoring a corrected layer), spec 038 (publish targets and
publications), spec 027 (schedules: cron in UTC, the claim function, the minute tick) and
ADR-0010 (corrections are versioned layers; RepairFlows chain operations and run on a schedule
or after a suite run under an approval policy). Packages: `api/src/tabayyun/` (`db/models.py`,
migration 0031, `services/repair_flows.py`, `routers/repair_flows.py`, `jobs/`,
`services/dataset_runs.py`, `services/publishing.py`), `api/tests/`, `docs/`, `TASKS.md`.
API only; no web page in this spec.

## Goal

A workspace can define a **repair flow**: an ordered pipeline of repair blocks over a dataset
— the core's operations in the order of the pipeline filter → impute → align (a step is one
operation: `mask` or `clamp` or `dedupe` filter, `impute.*` fills gaps, `align.resample`
aligns) — optionally ending in a **publish** block that names the publish targets. The flow
runs on a cron schedule, on request, or after a successful run of a suite; its **approval
policy** says whether the flow approves the corrections it computes (`auto`) or an editor
does (`editor`). A flow over a dataset whose window policy is "the last day", scheduled
nightly, repairs every evening's gaps and publishes the result: a flow repairs gaps nightly.

## User story

As a metering analyst I create the flow "Nightly gaps" over the dataset "Meter 42, last 24
hours": `impute.linear` up to 2 hours, then `impute.like_day`, then a `publish` step to the
"billing" target, `auto`, every night at 02:00. Every morning the day's gaps are estimated as
new versions of the corrected layer, the score shows what the repairs were worth, and the
billing export has the corrected data, with every value traceable to the flow through its
correction.

## Interface

### Tables (migration 0031)

`repair_flows` (tenant table with RLS by `org_id`, as 0028)

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `org_id`, `workspace_id` | uuid FK | tenant columns |
| `name` | text | 1 to 100 characters, one line, printable; unique per workspace (case-insensitive) |
| `dataset_id` | uuid null FK `datasets` ON DELETE SET NULL | the dataset whose series and window the flow runs on |
| `after_suite_id` | uuid null FK `check_suites` ON DELETE SET NULL | a suite whose successful runs trigger the flow |
| `schedule` | text null | five-field cron, UTC; fires at least five minutes apart; null: no schedule |
| `enabled` | bool | a disabled flow is not fired by its schedule or by its suite |
| `steps` | jsonb | `[{"op": "impute.linear", "params": {"max_gap_ns": 7200000000000}}, …]`; the stored form has `*_ns` as integers |
| `approval_policy` | text | `auto` or `editor` (CHECK) |
| `next_run_at` | timestamptz null | as `check_suites.next_run_at`; index where `enabled` |
| `last_run_at` | timestamptz null | when the flow last started a run |
| `created_by` | uuid null FK `users` ON DELETE SET NULL | |
| `created_at`, `updated_at` | timestamptz | |

`repair_flow_runs` (tenant table with RLS)

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `org_id`, `workspace_id` | uuid FK | tenant columns |
| `flow_id` | uuid FK `repair_flows` ON DELETE CASCADE | index `(flow_id, created_at desc, id)` |
| `trigger` | text | `schedule`, `manual`, `after_suite` (CHECK) |
| `status` | text | `running`, `done`, `failed` (CHECK) |
| `error` | text null | one line when the run as a whole failed |
| `summary` | jsonb | what the run did (below); `{}` until it ends |
| `created_by` | uuid null FK `users` ON DELETE SET NULL | null for `schedule` and `after_suite` |
| `created_at`, `started_at`, `finished_at` | timestamptz | |

`tabayyun_claim_due_repair_flows(now)`: as `tabayyun_claim_due_reports` (0028), for
`repair_flows`. A claim moves `next_run_at` ten minutes ahead as a lease; the scheduler then
sets the real next firing.

### Steps

A flow has 1 to 8 steps. Each step is `{"op": <name>, "params": {…}}`, no other keys.

- A **repair step** is one of the core's repair operations (spec 034 and 057): `mask`,
  `clamp`, `dedupe`, `impute.linear`, `impute.like_day`, `impute.zero`,
  `impute.previous_year`, `impute.precedence`, `align.resample`, `transform.affine`. The core
  validates the operation and its parameters against a series-less metadata
  (`{"id": "repair-flow"}`): a `clamp` step therefore names `min` or `max` (the flow cannot
  know a series' physical limits), and a step with an unknown parameter or an impossible
  value is refused with the core's message. `*_ns` parameters are given as decimal strings
  or integers and stored as integers, at any depth (as corrections store them).
- A **publish step**, `{"op": "publish", "params": {"target_ids": [...]}}`, may be the last
  step only, once, after at least one repair step. `target_ids` is 0 to 50 distinct UUIDs of
  the workspace's publish targets; empty or absent means every enabled target of the
  workspace at the time of the run. `publish` is no core operation and is refused in any
  other position or with any other parameter.
- A flow with `approval_policy: editor` has **one repair step** (a publish step may follow):
  each step is computed on the series' latest approved layer and an `editor` flow approves
  nothing, so a second step would be computed on the first step's base and be stale as soon
  as the editor decides the first. Several repair steps are refused with 422 on `steps`;
  a pipeline runs with `auto`.

### Running a flow

A run of the flow reads, in one transaction:

1. the flow's steps, policy, dataset, and the dataset's window policy resolved at the run's
   time to `[start, end)` (relative `{"last": "24h"}` windows are what make a nightly flow
   repair the last day);
2. the dataset's series, in `external_id` order;
3. the publish step's live targets (every enabled target when it names none).

Then, for each series in turn:

1. Each repair step becomes one **Correction** of that series over the run's window:
   `proposed` by the flow (`proposed_by` null, `reason` = `RepairFlow <flow name>`), computed
   in the same run (`apply_repair`'s computation, `TABAYYUN_CORRECTION_MAX_ROWS`), the next
   version of the series after the previous step. Steps run in order; a step that the core
   refuses or that ends `failed` stops the series' later steps with the error on its entry.
2. With **`auto`**, each computed correction is then approved by the flow in order
   (`decided_by` null, `decision_note` = `RepairFlow <flow name>`), so the layer at each step
   is built on the approved layer of the step before. With **`editor`** the corrections stay
   `computed`: an editor decides through the corrections API (spec 035), and the approval
   route re-scores and publishes to the workspace's enabled targets as it does for any
   correction (spec 038). Nothing is approved, re-scored or published by an `editor` flow.
3. After the series' last approval under `auto`, the corrected layer is re-scored (spec 036;
   queued as `rescore_corrected`, or run in place with inline jobs) and, when the flow has a
   publish step and **no step of the series failed**, one publication per target of that step
   is queued (or run in place with inline jobs): the publication's `correction_id` is the
   last correction the run approved, its `requested_by` null. A series with a failed step is
   not published; its earlier approved corrections stay in the layer.
4. One series' failure never stops the others.

A run's **`status`** is `failed` with `error` when the run could not start (the flow was
deleted, its dataset is gone, the dataset's window is refused, the dataset has no series) or
when every series ended in an error (the first error is the run's). Otherwise it is `done`,
with the per-series errors in its summary.

`summary`:

```json
{"window": {"from": "<ns>", "to": "<ns>"},
 "series": [{"id": "…", "external_id": "meter-42",
             "corrections": [{"id": "…", "version": 3, "method": "impute.linear",
                              "status": "approved", "error": "…"?}],
             "approved": 1, "publications": 1, "error": null}],
 "publish_errors": ["publish target <id> not found", "publish target <name> is disabled"],
 "corrections": 1, "approved": 1, "publications": 1, "failed": 0}
```

`corrections` counts the corrections proposed, `approved` those approved, `publications` the
publications queued, `failed` the series that ended with an error. `publish_errors` names
targets of the publish step that were deleted or disabled when the run looked them up; a run
still publishes to the others.

### Triggers and jobs

- **Manual:** `POST /api/repair-flows/{id}/run` starts a run now (`trigger: manual`,
  `created_by` the caller).
- **Schedule:** a periodic task `tabayyun.run_due_repair_flows` (queue `maintenance`, every
  minute) claims due flows through `tabayyun_claim_due_repair_flows` and, each in its org,
  sets `next_run_at` to the first firing after now (downtime gives one run, not one per
  missed firing), sets `last_run_at`, stores a run (`trigger: schedule`) and defers
  `tabayyun.run_repair_flow` (queue `runs`). A flow without a schedule or disabled is not
  claimed; a claim whose flow changed in between is dropped.
- **After a suite:** a flow with `after_suite_id` and `enabled` is started (`trigger:
  after_suite`) by `enqueue_after_suite`, called when a dataset run with a suite finishes
  successfully (in the transaction that stores its scores and publishes `run.completed`;
  spec 027/048's runs). Runs of other suites, failed runs and manual dataset runs without a
  suite start nothing. Both start the flow's run row in `running` and queue its job; a flow
  can have several runs, also concurrently.
- `tabayyun.run_repair_flow` runs `execute_run` and stores the terminal status and summary.
  It is not retried: a failure is recorded on the run and the next firing makes the next run.
  A run left `running` by a lost worker stays `running` (no reaper in this spec). Calling it
  for a run that is not `running` does nothing.

### API

`/api/repair-flows`. Reading needs any role in the workspace; creating, changing, deleting
and starting a flow need its admin role, as publish targets and reports do: an `auto` flow
approves and publishes corrections.

- `GET /api/repair-flows` (keyset list, newest first), `POST /api/repair-flows`,
  `GET`/`PATCH`/`DELETE /api/repair-flows/{id}`. A flow's JSON: `id`, `name`, `dataset_id`,
  `after_suite_id`, `schedule`, `enabled`, `approval_policy`, `steps` (parameters with `*_ns`
  as strings), `next_run_at`, `last_run_at`, `created_by` (user id or null), `created_at`,
  `updated_at`.
  - 422 with `[{"field", "message"}]` on: a name or schedule as above, an `approval_policy`
    other than `auto`/`editor`, steps as above, a `dataset_id` or `after_suite_id` that is
    not a UUID or not of the workspace, a publish target id that is not of the workspace. A
    PATCH is validated as a whole; `name`, `enabled`, `steps` and `approval_policy` cannot be
    set to null (`must not be null`); a null `dataset_id`, `after_suite_id` or `schedule`
    removes it. The next firing is recomputed from now on every change.
  - 409 `name_taken`: another flow of the workspace has the name, ignoring case.
  - 404 for unknown ids and ids of another workspace.
- `POST /api/repair-flows/{id}/run`: 202 and the new run. With inline jobs the run is done
  before the answer, which carries its status and summary.
- `GET /api/repair-flows/{id}/runs` (keyset list, newest first, without `summary`),
  `GET /api/repair-flows/{id}/runs/{run_id}` (with `summary`). A run's JSON: `id`, `flow_id`,
  `trigger`, `status`, `error`, `created_by`, `created_at`, `started_at`, `finished_at`, and
  `summary` where it is asked for.
- Audit events: `repair_flow.created`, `repair_flow.updated` (when something changed),
  `repair_flow.deleted`, `repair_flow.run` (with the run id and trigger).

## Behaviour

1. **Raw stays untouched.** A flow writes through corrections only: new corrected-layer
   versions, the raw layer and its coverage as they were (spec 035/036). The publish step
   writes to publish targets (spec 038), never to a source.
2. **Each step is a correction.** It appears in the corrections list with its method, window,
   parameters, reason, version, ranges and (with `auto`) note; it can be read and previewed
   like any correction. A stale approval of an editor or of the flow fails as spec 035's
   `stale` and is recorded on the series' entry, not raised.
3. **The flow's window is the dataset's.** Every repair step of a run uses the dataset's
   window as resolved at the run's start; a flow has no window of its own. Changing the
   dataset's window changes the next run.
4. **A failed step does not roll back the steps before it.** Approved earlier steps stay in
   the layer; the series is not published. Rejected or failed corrections never stop other
   series.
5. **The publish step names where, the approval names what.** With `auto` only a series with
   no failed step is published, once per target, after its last step; with `editor` the
   approval route publishes to every enabled target (spec 038), as for any correction, and
   the flow itself publishes nothing.
6. **One firing, one run.** A schedule that became due during downtime fires once. Two runs
   of a flow may overlap; corrections allocate versions under the series' row lock, so an
   overlap cannot give two corrections one version.
7. **Tenancy.** Flows and runs of another workspace read as 404; RLS hides their rows as for
   every tenant table. Lists show the workspace's rows only.

## Examples

Create a nightly flow (admin):

```http
POST /api/repair-flows
{"name": "Nightly gaps",
 "dataset_id": "9f0c…",
 "schedule": "0 2 * * *",
 "steps": [{"op": "impute.linear", "params": {"max_gap_ns": "7200000000000"}},
           {"op": "publish", "params": {"target_ids": ["0b1e…"]}}],
 "approval_policy": "auto"}
```

`201`:

```json
{"id": "5d2a…", "name": "Nightly gaps", "dataset_id": "9f0c…", "after_suite_id": null,
 "schedule": "0 2 * * *", "enabled": true, "approval_policy": "auto",
 "steps": [{"op": "impute.linear", "params": {"max_gap_ns": "7200000000000"}},
           {"op": "publish", "params": {"target_ids": ["0b1e…"]}}],
 "next_run_at": "2026-12-20T02:00:00Z", "last_run_at": null, "created_by": "…",
 "created_at": "…", "updated_at": "…"}
```

Run it now: `POST /api/repair-flows/5d2a…/run` → `202` with the run; with inline jobs:

```json
{"id": "3c9e…", "flow_id": "5d2a…", "trigger": "manual", "status": "done", "error": null,
 "created_by": "…", "created_at": "…", "started_at": "…", "finished_at": "…",
 "summary": {"window": {"from": "…", "to": "…"},
             "series": [{"id": "a1b2…", "external_id": "meter-42",
                         "corrections": [{"id": "77aa…", "version": 3,
                                          "method": "impute.linear", "status": "approved"}],
                         "approved": 1, "publications": 1, "error": null}],
             "publish_errors": [],
             "corrections": 1, "approved": 1, "publications": 1, "failed": 0}}
```

## Tests

- `api/tests/test_repair_flows_service.py`: the validation of a flow's fields and steps —
  the core's message for a refused operation, `publish` only last and once, `target_ids`,
  `*_ns` parameters at any depth, an `editor` flow with one repair step (a publish step may
  follow) and several refused, every wrong field at once.
- `api/tests/db/test_repair_flows.py`: CRUD and validation across orgs and roles; a manual
  run under `auto` (correction version 1 approved by the flow, corrected layer, publication
  with the correction, publish target file, run history, a second run as version 2, a
  finished run left alone); `editor` leaves the correction computed until approved through
  the corrections API; two steps as versions 1 and 2 with the publish step's targets (named
  and every enabled target); the failure semantics: a step that fails stops the series'
  later steps, keeps the approved ones and publishes nothing, one series failing leaves the
  others and the run `done` with `failed` counted, a run is `failed` with the first error
  only when every series failed, and a publish target disabled or deleted after the flow was
  written lands in `publish_errors` while the other targets are still published; a flow
  without a dataset fails its run; the schedule claim, next firing and queued job, and the
  same run executed once; a flow after a suite runs when the suite's run succeeds and not
  for another suite.
- `api/tests/db/test_rls.py`: the two tables in the tenant-table checks, the six routes with
  ids in the cross-org 404 check, the list in the org list check.
- `api/tests/db/test_migrations.py`: the two tables in the expected tables; autogenerate
  finds nothing to change.

## Out of scope

- A web page for flows and their runs: a later story. The API answers everything a page
  needs.
- **Dual approval** (ADR-0010): needs a four-eyes mechanism of its own; `approval_policy` has
  `auto` and `editor` only.
- A data `filter` step of its own (row predicates, quality filters): the filter stage of the
  pipeline is the core's `mask`, `clamp`, `dedupe` and `transform.affine` operations. A step
  that selects series or windows is not part of this spec; the dataset's series and window
  are.
- A trigger on other events (an approval, a finding), a flow that another flow starts, and a
  flow over several datasets.
- A reaper for a run left `running` by a lost worker, pruning of old runs, and pausing a
  schedule after repeated failures.
- The `impute.seasonal` and `impute.kalman` operations (S14-5): they join the steps when the
  core has them.

## Open

- A flow of `editor` policy with a publish step: the publish targets of the step are not
  used; an editor's approval publishes to every enabled target (spec 038). If the step's
  targets should limit that publication, the approval route has to know the flow.
- An `editor` flow of several repair steps: the approval route could compute the next step
  when the editor approves one, so that a pipeline could be chained by hand. Until then
  `editor` is one repair step and a pipeline runs with `auto`.
- A `mask` or `clamp` step over a dataset whose window holds no cached row computes an empty
  correction (as a hand-made correction does); a flow does not skip such a series, and a run
  over many empty series makes one computed correction per step and series. A skip rule
  could come with the run summary's use on a page.
- The publish step's targets are checked when the flow is written and once more when the run
  looks them up; a target disabled between the two is reported in `publish_errors` and the
  others are still published.

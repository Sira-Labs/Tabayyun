# Spec 039 — Audit and feedback: decisions on corrections and threshold suggestions

Sprint 11, story S11-6. Depends on:

- spec 029 (findings inbox: `feedback = false_positive`, audit events of a finding),
- spec 035 (corrections API: `correction.proposed|approved|rejected`, `finding_id`),
- spec 028 (baselines: the pattern of a periodic job that works org by org),
- ADR-0010 (corrections are layers; raw is never written).

Packages: `api/src/tabayyun/` (models, migration 0023, `services/suggestions.py`,
`services/corrections.py`, `routers/suggestions.py`, `jobs/`), `web/src/` (series page, audit
log filter), `docs/`.

## Goal

What people decide about a finding is kept in a form the product can learn from. The audit
event of an approved or rejected correction says which finding and which check it answered
and with what note. A job reads these decisions together with the "false positive" marks of
the findings inbox and, where a check on a series is contradicted often enough, writes a
threshold suggestion: a row that says "this check looks too sensitive on this series" with
the counts behind it. An editor sees the open suggestions of a series and can dismiss one.
The job does not yet compute a new value or change a suite: that is S18-3.

## User story

As a data engineer (persona 2) who has marked the same flatline check as a false positive on
one meter three times, I see on the series that Tabayyun noticed it, with the numbers, so
that I know which threshold to look at instead of dismissing the same finding every week.

## Interface

### Audit events of a correction

`correction.proposed`, `correction.approved` and `correction.rejected` keep their fields
(`series_id`, `series`, `version`, `method`, `window`) and gain:

| Field | Value |
|---|---|
| `finding_id` | the correction's finding, or null |
| `check_id` | that finding's check, or null when there is no finding or it is gone |
| `reason` | the proposer's reason |
| `note` | the decision's note (`approved`, `rejected`); absent on `proposed` |

### Table (migration 0023; a tenant table with RLS as in 0022)

`threshold_suggestions`

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `org_id`, `workspace_id` | uuid FK | tenant columns |
| `series_id` | uuid FK `series` ON DELETE CASCADE | |
| `check_id` | text | the catalogue's id |
| `direction` | text | `loosen`; the only value for now (CHECK) |
| `status` | text | `open`, `dismissed` (CHECK) |
| `evidence` | jsonb | `{"window_days", "false_positives", "rejected_corrections", "approved_corrections", "last_signal_at"}` |
| `param`, `current_value`, `suggested_value` | text, jsonb, jsonb | null in this spec; S18-3 fills them |
| `created_at`, `updated_at` | timestamptz | the database's clock |
| `decided_by` | uuid FK `users` ON DELETE SET NULL | who dismissed |
| `decided_at` | timestamptz | |
| `decision_note` | text | |

Indexes: unique `(series_id, check_id) WHERE status = 'open'` (one open suggestion per
series and check); `(workspace_id, status, created_at)`.

### Settings

| Key | Default | Meaning |
|---|---|---|
| `TABAYYUN_SUGGESTION_WINDOW_DAYS` | `90` | how far back signals count |
| `TABAYYUN_SUGGESTION_MIN_SIGNALS` | `3` | contradicting signals needed |

### Job

`tabayyun.suggest_thresholds` on the maintenance queue, periodic at `23 3 * * *` (once a
day). It asks the database which orgs have a signal in the window or an open suggestion (a
`SECURITY DEFINER` function `tabayyun_orgs_with_feedback(since timestamptz)`, as the other
cross-org jobs do) and runs `suggestions.refresh(factory_for_org, now, window_days, min_signals)` for each;
one org failing is logged and does not stop the others.

### API

- `GET /api/series/{series_id}/threshold-suggestions?status=open|dismissed|all` (default
  `open`), viewer of the series' workspace. `200` with
  `{"items": [{"id", "series_id", "check_id", "direction", "status", "evidence",
  "param", "current_value", "suggested_value", "created_at", "updated_at", "decided_by",
  "decided_at", "decision_note"}]}`, newest first.
- `POST /api/threshold-suggestions/{id}/dismiss` with `{"note": string | null}` (at most
  500 characters), editor of its workspace. `200` with the suggestion; `409`
  `not_open` when it is not open; `404` when it is not the caller's. Audit event
  `threshold_suggestion.dismissed` (target type `threshold_suggestion`) with `series_id`,
  `series`, `check_id`, `evidence`, `note`.

### Web

- Series page: when the series has open suggestions, a notice above the findings names
  each check with its counts ("3 false positives and 1 rejected correction in 90 days,
  0 approved corrections") and, for editors, a "Dismiss" button with an optional note.
  Nothing is shown when there are none.
- Audit log (admin): the area filter also offers Corrections, Findings, Suites, Publish
  targets and Suggestions.

## Behaviour

1. A signal is counted per series and check, inside the window that ends at the job's `now`:
   - a finding with `feedback = 'false_positive'`, by `feedback_at`;
   - a correction with status `rejected` whose `finding_id` names a finding of the series,
     by `decided_at` (the check is the finding's);
   - a correction with status `approved` and such a finding, by `decided_at`. It counts
     against the others: somebody found the finding worth a repair.
   A finding that is both marked false positive and has a rejected correction counts once
   for each; they are two decisions.
2. Contradicting signals are `false_positives + rejected_corrections`. A series and check
   qualify when that sum is at least `min_signals` and larger than `approved_corrections`.
3. For a qualifying pair with no open suggestion, the job inserts one (`direction =
   'loosen'`, `status = 'open'`) with the counts and `last_signal_at` (the newest
   contradicting signal). With an open suggestion it updates `evidence` and `updated_at`
   when the counts changed, and writes nothing otherwise.
4. A dismissed suggestion is not opened again by the signals it was dismissed with: the
   pair qualifies again only when `min_signals` contradicting signals are newer than the
   newest `decided_at` of its dismissed suggestions. Then a new row is inserted; the
   dismissed one stays.
5. An open suggestion whose pair no longer qualifies (signals left the window, or
   approvals caught up) is deleted by the job: nobody decided about it.
6. The job runs inside the org's row-level security, one refresh of an org at a time (an
   advisory lock held until its transaction ends), so a refresh never inserts from signals
   it read before another's suggestion was made and dismissed. The unique index stays as
   the guard against two open suggestions.
7. The job writes no audit event (no user acted, as with expired mutes in spec 029).
   Dismissing does.
8. The audit details of a correction are taken when the event is written; a finding that
   no longer exists gives `check_id: null` and keeps `finding_id`.

## Acceptance criteria

- [x] Audit events of proposed, approved and rejected corrections carry `finding_id`,
      `check_id`, `reason` and (decisions) `note`.
- [x] Three false-positive marks on one check of one series make the job write one open
      suggestion row with the counts; running it again writes nothing new.
- [x] Rejected corrections count as contradicting signals, approved ones against them.
- [x] A dismissed suggestion returns only after `min_signals` newer signals.
- [x] An open suggestion that no longer qualifies is removed.
- [x] The series route lists suggestions; dismissing needs an editor, is audited and
      refuses a suggestion that is not open.
- [x] Another org sees and changes nothing (RLS test, route list).
- [x] Migration 0023 goes up and down; the job is registered and periodic.
- [x] The series page shows open suggestions with their counts and lets an editor dismiss.
- [x] The audit log filter offers the new areas.

## Test cases

Unit and database (`api/tests/db/test_suggestions.py`): `three_false_positives_make_a_
suggestion`, `the_job_is_idempotent`, `counts_follow_new_signals`,
`rejected_corrections_count_and_approved_ones_count_against`,
`signals_outside_the_window_do_not_count`, `a_dismissed_suggestion_needs_newer_signals`,
`an_open_suggestion_that_no_longer_qualifies_is_removed`, `list_and_dismiss_roles_and_
audit`, `orgs_with_feedback_spans_orgs`, `the_task_runs_every_org_and_survives_one_failing`.
`api/tests/db/test_corrections_api.py::test_audit_events` with the new fields.
`test_migrations.py::test_0023_…`, `test_rls.py` (seed row, routes), `test_jobs.py`
(registered, queue, periodic).

Web (`web/src/__tests__/series.suggestions.test.tsx`): notice with counts, no notice
without suggestions, dismiss as editor, no button as viewer; `admin.audit` filter areas.

## Implementation notes

- **The org list includes orgs with an open suggestion**, not only those with a signal in
  the window: otherwise an org whose signals all left the window would never be visited and
  its open suggestion never removed (Behaviour 5).
- **The window is closed at both ends**, `[now - window_days, now]`.
- **A suggestion opened after a dismissal stores the whole window's counts**, not only the
  signals newer than the dismissal: it is what a reader of the series would count.
- **`decided_by` is `{"id", "name"}` or null**, as a correction's is.
- **The check of a correction is read through its finding** when the audit event is written
  and when the job counts; `corrections.finding_id` is no foreign key (`findings` is a
  hypertable), so a finding that is gone gives no check and no signal.
- **The series page shows nothing when the suggestions cannot be read** (the notice is an
  aside); an error of a dismissal is shown. The notice names the check by its id, as the
  findings table does.
- **A dismissal and the job at once:** the job's update and delete name `status = 'open'`
  again, so a suggestion dismissed after the job read it stays the person's.

## Out of scope

- A suggested value, "accept" and writing it into a suite: S18-3.
- Suggestions to tighten a check (missed faults): needs labelled misses; after R2.
- A workspace-wide page of suggestions and a notification: with S18-3.
- Signals from mutes and from findings resolved without a correction.

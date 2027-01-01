# Spec 094 — SOC 2 readiness pack: policies, audit-log retention, access reviews

Sprint 22, story S22-1. Depends on: spec 014 (audit log, roles), spec 055 (sign-in events),
spec 087 (service accounts and API tokens), spec 040 (link shares), spec 088 (embed keys).
Packages: `docs/compliance/`, `api/` (settings, migration, job, admin routes), `web/`
(admin pages), `deploy/`.

## Goal

An operator who prepares a SOC 2 examination of their Tabayyun installation finds three
things. First, a set of policy documents in `docs/compliance/` written for this product,
with a control matrix that names, for each Trust Services Criterion in scope, what the
software does, where the evidence is, and what stays the operator's own duty. Second, a
retention period for the audit log: events older than the configured period are removed
once a day by a job, and each removal is itself an audit event. Third, an access review: an
admin downloads who has which access to what (people, teams, service accounts, tokens,
invitations, shares), and records that the review was done; both are audit events.

The pack is readiness material. It is not a SOC 2 report, not legal advice, and no document
in it claims that Tabayyun or an installation of it has been examined.

## User story

As a platform admin (`docs/architecture/01-product-vision.md`), I export the access list
every quarter, sign it off, and show the auditor the policies, the retention setting and the
log of both, so that the examination asks for evidence that already exists.

## Interface

### Documents (`docs/compliance/`)

- `README.md`: what the pack is and is not, how to use it, who owns what (the project, the
  operator), the list of documents, the review cadence.
- `control-matrix.md`: one row per criterion of the Security category (common criteria CC1
  to CC9) and of Availability and Confidentiality where the product has something to say:
  the criterion, the control, whether the product, the operator or both carry it, the
  evidence (a file, a route, a setting, a test), and the gap where there is one.
- Policies, each with purpose, scope, the rules, roles, evidence and review cadence, and a
  header that marks what an operator must fill in (names, dates, thresholds):
  `information-security-policy.md`, `access-control-policy.md`,
  `change-management-policy.md`, `incident-response-policy.md`,
  `logging-and-monitoring-policy.md`, `data-retention-and-disposal-policy.md`,
  `backup-and-recovery-policy.md`, `vendor-management-policy.md`,
  `risk-assessment-policy.md`, `secure-development-policy.md`.
- `access-review-procedure.md`: the quarterly review, step by step, with the export and the
  sign-off of this spec.
- Every statement about the product names its evidence in the repository (a path, a route,
  a setting). A test checks that every such path exists.

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `TABAYYUN_AUDIT_RETENTION_DAYS` | `0` | Days an audit event is kept. `0` keeps every event (no job deletes anything). Otherwise 90 to 3650. |

The floor of 90 days is also enforced in the database (below), so that a mistaken or
hostile setting cannot empty the log.

### Database (one migration)

- A function `purge_audit_events(p_org uuid, p_before timestamptz) returns bigint`,
  `SECURITY DEFINER`, owned by the migration's role, `EXECUTE` granted to the app role only.
  It deletes the org's events with `created_at < p_before` and returns their number. It
  raises when `p_before` is later than `now() - interval '90 days'`. The app role still has
  no `DELETE` on `audit_events`: the function is the only way a row leaves the table.
- `search_path` of the function is pinned; it takes no SQL text.

*Edited during implementation:* four things differ from the lines above, each for a reason
found in the code.

- The function is named `tabayyun_purge_audit_events`: every function of the schema carries
  the `tabayyun_` prefix (`tabayyun_login`, `tabayyun_expire_shares`, …).
- The function also refuses (SQLSTATE 42501) an org that is not the tenant context of the
  calling transaction (`app.org_id`). Row-level security is enabled but not forced on the
  tenant tables (migration 0004), so a `SECURITY DEFINER` function of the owner runs past
  the policies: without this check any session of the app role could purge any org.
- The function writes the `audit.purged` event itself, in the statement that removes the
  events, instead of leaving it to the job. A caller of the function (a compromised app
  login included) then cannot remove events without the trace, and "both commit or
  neither" holds by construction. `retention_days` in the details is therefore derived:
  the days between the cutoff and the database's `now()`, rounded; `older_than` is the cutoff
  in UTC.
- The migration brings a second function, `tabayyun_orgs_with_audit_before(p_before)
  returns setof uuid` (same owner, same grants): a session without an org sees no rows, so
  the job needs it to learn which orgs have something to purge, as
  `tabayyun_orgs_with_feedback` (0023) serves the threshold suggestions.

The decision is recorded as ADR-0041
(`docs/adr/0041-audit-events-leave-only-through-a-purge-function.md`): the audit log was
strictly append-only until now.

### Job

- A periodic task, once a day, on the maintenance queue: for each org, when
  `audit_retention_days > 0`, call the function with `now - retention`, and when it removed
  rows write one audit event `audit.purged` (actor: the system; details: `removed`,
  `before`, `retention_days`). One org's failure is logged and the others still run.
  *Edited during implementation:* the cutoff's key is `older_than`, not `before`: the audit
  page reads a detail named `before` as the old value of a change and would show the cutoff
  as `… → none`.
- Log line `audit.purge_done` with orgs, removed, failed.

*Edited during implementation:* the job computes the cutoff on the database's clock
(`now() - make_interval(days => …)` in the statement that calls the function), not from the
worker's: with a retention of exactly 90 days a worker whose clock runs ahead of the
database would otherwise be refused by the floor every night. The event is written by the
function (see above), with the system as actor. The task runs at 03:47 UTC, is not
retried, and logs `audit.purge_failed` with the org for a purge that did not commit;
`audit.purge_done` is written on every run with a retention above 0.

### API (org admins, the gate of `routers/admin.py`; not open to API tokens)

- `GET /api/admin/access-review?format=json|csv` (default `json`): the access list as of
  now. JSON: `generated_at`, `org`, `sha256` and the sections below; CSV: one file, a
  `section` column first, the same rows, with the response header
  `X-Tabayyun-Content-SHA256`. Sections:
  - `members`: user id, email, name, org role, member since, last sign-in, identities
    (provider names), disabled or not.
  - `workspace_access`: workspace, user, role, how it is held (`direct`, or `team` with the
    team's name); one row per way.
  - `teams`: team, member.
  - `service_accounts`: name, workspace roles, created by, created at.
  - `api_tokens`: name, service account, scopes, created at, expires at, last used at,
    revoked or not. Never the token or its hash.
  - `embed_keys`: name, workspace, created at, last used at. Never the key.
  - `invitations`: email, role, invited by, created at, expires at (pending ones).
  - `shares`: what is shared, by whom, created at, expires at (active link shares).
  Each call writes the audit event `access_review.exported` (details: `format`, `sha256`,
  row counts per section).

  *Edited during implementation:* the sections as built, where the list above was silent
  or did not fit the schema.
  - `workspace_access` has a third way, `org_role`: org owners and admins act as admin in
    every workspace (spec 007), and a review that left that out would hide the widest
    access. People only; a service account's role is in `service_accounts`.
  - `shares` lists every live share, not only links: grants to a user or a team (spec 040)
    are access too. Columns `subject_type` (`link`, `user`, `team`) and `subject` (the
    link's label, the user's email, the team's name).
  - `members.identities` are the issuers of the person's logins (`user_identities.issuer`),
    which is what the database knows of a provider; the last sign-in is the newest
    `last_login_at` of those logins. Service accounts and the bootstrap user are no members
    here, as in the members list of spec 014.
  - `api_tokens`: a token's scope is its role (viewer or editor, spec 087), so the column is
    `role`. The token's 8-character prefix is left out with the token and the hash: it is
    part of the secret. The row carries the token's id instead.
  - `service_accounts` has one workspace and one role each (spec 087), and `disabled`.
  - `embed_keys` lists the keys that are not revoked; `teams` gives a team without members
    one row without a user, so that the team is seen.
  - `invitations` carries the org role and, where given, the workspace and its role.
  - The CSV has one header for all sections: `section`, then every column in order of first
    appearance; a section leaves the columns it does not have empty. Timestamps are ISO 8601
    in UTC with microseconds. `generated_at` is not in the CSV, so that the same state
    gives the same bytes.
  - The event's row counts are under `rows`.
- `POST /api/admin/access-review/attestations` with `sha256` (of an export) and `note`
  (0 to 2000 characters): records the audit event `access_review.attested` (details:
  `sha256`, `note`) and answers 201 with the event's id and time. 422 when no
  `access_review.exported` event of this org carries that `sha256` in the last 30 days.
- `GET /api/admin/access-review/attestations`: the last 50 attestations (who, when,
  `sha256`, `note`), newest first.

*Edited during implementation:* `sha256` must be 64 lower-case hex characters (422
otherwise) and `note` may be left out (it is then empty). An unknown hash answers 422 with
the code `unknown_export`, in the shape of the other admin errors. The 201 also carries the
actor, the hash and the note, so that it has the shape of a row of the list.

### Web (`/admin`)

- An "Access review" section in the admin area: "Download CSV", the list of past sign-offs,
  and a form "Record review" that takes the note and uses the hash of the export downloaded
  in this session.
- The audit page shows `audit.purged`, `access_review.exported` and
  `access_review.attested` like any other event.

*Edited during implementation:* the section is a tab, "Access review", shown to org admins
only (a workspace admin cannot call the routes). The hash of the downloaded export is kept
in the page's query cache: it survives a change of tab and is gone with a reload, which is
"this session". The page offers the CSV; the JSON is for programs. The audit page gets two
areas, "Access reviews" and "Audit log retention", and shows an event's counts by name
(`rows: members 4, teams 2`) where it used to print an object.

## Behaviour

1. The export reads everything in one transaction (one snapshot), in the caller's org,
   under row-level security. Rows are ordered so that the same state gives the same bytes;
   the `sha256` is of the CSV body (for JSON: of the CSV that the same state would give, so
   that both formats name one hash).

   *Edited during implementation:* the snapshot is a transaction of its own
   (`REPEATABLE READ`, read-only) on a second connection, in the caller's org: the request's
   transaction has already begun at `READ COMMITTED` when the route runs, and PostgreSQL
   sets the isolation level only before a transaction's first query. The route ends the
   request's transaction before the snapshot, so that no request holds one connection
   while it waits for a second (a pool of one connection still serves an export), and
   writes the `access_review.exported` event in a transaction of its own afterwards.
2. CSV cells that begin with `=`, `+`, `-`, `@`, tab or carriage return get a leading
   apostrophe, as the other exports do.
3. A non-admin gets 403, a caller without a session 401, an API token 403.

   *Edited during implementation:* the 401, the 403 without a fresh passkey and the 403 of
   an API token are not tested again in `test_access_review.py`: `test_admin_gate.py` and
   the walk of `test_api_tokens.py` read every `/api/admin` route from the app and cover
   the three new ones (the walk's count of refused routes went from 111 to 114).
4. The purge never runs with a retention under 90 days: the setting refuses it at start,
   and the function refuses it in the database.
5. The purge of one org is one transaction with its `audit.purged` event: both commit or
   neither does. Nothing is written when nothing was removed.
6. `audit.purged` events are kept like every other event and are purged in their turn.
7. With `TABAYYUN_AUDIT_RETENTION_DAYS=0` the task returns without a query that deletes.

## Acceptance criteria

- [x] `docs/compliance/` holds the README, the control matrix, the ten policies and the
      access-review procedure; a test finds every repository path they cite.
- [x] The retention job removes events older than the period and nothing younger, writes
      `audit.purged`, and does nothing at `0`.
- [x] The app role cannot `DELETE` from `audit_events`, and the function refuses a cutoff
      younger than 90 days (test against PostgreSQL).
- [x] The access-review export lists every section for a seeded org, in JSON and CSV with
      one hash, holds no secret, and writes `access_review.exported`.
- [x] An attestation needs a known export hash and is listed afterwards.
- [x] Only org admins reach the three routes; API tokens do not.
- [x] The admin area offers the download and the sign-off.
- [x] `deploy/README.md`, `deploy/.env.example`, the Helm helper and the security
      documents name the setting and the routes; ASVS self-assessment updated where a
      statement changes.
- [x] `make lint` and `make test` pass.

## Test cases

Unit (`api/tests`): `test_compliance_docs.py` (documents present, cited paths exist, no
claim of a completed examination), `test_settings` cases for the retention range,
`test_helm_chart.py` for the setting.
Integration (`api/tests/db`): `test_audit_retention.py` (purge by age, per org, event
written, zero keeps all, function floor, app role cannot delete),
`test_access_review.py` (sections, hash equal across formats, no secrets, formula guard,
roles, attestation rules, migration up and down in `test_migrations.py`).
Web (`web/src/__tests__`): the access-review section downloads, shows sign-offs and
records one.

*Edited during implementation:* the migration's test is in `test_migrations.py` only
(`test_0046_…`), `test_settings.py` has the range, and `test_helm_chart.py` needed no new
case: its `test_worker_imports_every_setting_it_may_read` fails for any setting that is
neither in the helper's key list nor declared the api's alone, and the worker reads this
one. `services/admin/audit.py::record` now returns the event it added (the attestation
answers with its id and time); no caller depended on `None`.

## Out of scope

- A SOC 2 report, an auditor, a penetration test (`docs/security/pentest-prep.md`).
- Archiving purged events to object storage before removal: follow-up in TASKS.md.
- Retention of container logs (Owner line of spec 055 in TASKS.md) and of series data.
- Scheduled reminders for the quarterly review (alert rules, sprint 23 or later).
- Offline licensing (S22-2) and release 1.0 (S22-3).

# Spec 049 — Sharing a report: a share of the type `report`

Sprint 13, story S13-2 (second of two specs; the report itself is spec 048). Depends on:
- spec 048: reports and their issues, the PDF and the CSV of an issue;
- spec 040 and ADR-0020: shares, the two doors, scopes, the expiry job;
- spec 041: the share dialog, the link page, "Shared with me", the inventory.

Packages: `api/src/tabayyun/` (migration 0029, models, `authz/shares.py`,
`services/shares.py`, `routers/shares.py`, `routers/share_view.py`, `routers/reports.py`,
`services/reports.py`), `web/src/` (report page, share dialog, the pages that read a share),
`docs/`.

## Goal

A workspace admin can share a report as every other shared thing: to a user or a team of the
org, or by a link that works without login, expires, can have a password and can be revoked.
The reader sees the report's kept issues, each on the page and as PDF and CSV, and nothing
else of the report: not its recipients, its schedule or what became of its emails.

## User story

As a plant operator (persona 3) I send the asset owner one link to the weekly quality
report, so that they open the newest issue every Monday without an account, and I do not
forward a PDF by hand.

## Interface

### Table changes (migration 0029)

- `shares.resource_type` also takes `report` (CHECK).
- `shares.resource_id` is the report for `report`: the CHECK becomes
  `(resource_type IN ('series', 'report')) = (resource_id IS NOT NULL)`.
- `tabayyun_expire_shares(p_now)` also ends a live `report` share whose report is gone
  (`resource_deleted`), as it does for a series.
- Downgrade: shares of the type `report` are deleted (the older table cannot hold them),
  then the two CHECKs and the function are as in 0024.

### Scope

| Resource | Scope | Shows |
|---|---|---|
| `report` | `{}` | the report's name and window, and every kept issue (spec 048 keeps the newest 30): its content, its PDF and its CSV |

Any key in the scope is a 422 `invalid_scope`. An issue made after the share was created is
part of it: the share is of the report, not of one issue.

### Management API

`POST /api/shares` takes `"resource_type": "report"` with the report's id as `resource_id`;
everything else is as in spec 040. `resource_name` of such a share is the report's name.
`GET /api/shares?resource_type=report&resource_id=` lists a report's shares.

### Reading a share

`{door}` as in spec 040. For a `report` share:

- `GET {door}` → as for every share; `window` is null.
- `GET {door}/report` → `{"name", "days", "asset", "source": name | null, "issues":
  [{"id", "window_start", "window_end", "generated_at"}]}`, newest first.
- `GET {door}/report/issues/{issue_id}` → `{"id", "window_start", "window_end",
  "generated_at", "content"}`; `content` as stored (spec 048).
- `GET {door}/report/issues/{issue_id}/series.csv` and `…/report.pdf` → the files of spec
  048, with the same names and `Content-Disposition: attachment`.

`GET /api/shared-with-me` lists a `report` grant like the others.

### Web

- The report page has "Share" for workspace admins: the dialog of spec 041 for this report
  (people, teams, links; the report's live shares; revoke). It has no scope fields; it
  says what the reader will see.
- The link page (`/share/{token}`) and the grant page (`/shared/{id}`) show a `report`
  share: the report's name and window, the list of its issues, and the chosen issue (the
  newest when none is chosen) drawn as on the issue page of spec 048 in its plain mode,
  with "Download PDF" and "Download CSV". The chosen issue is in the URL (`?issue=`).
- The inventory (admin) and "Shared with me" name the type "Report" and describe it as
  "The report with its issues, each as PDF and CSV."

## Behaviour

1. **Creating.** The report must be in the caller's workspace (404 otherwise). A report that
   is switched off or has no issue yet can be shared.
2. **What a reader gets** is the report's issues and nothing from the request except the
   issue's id. An issue of another report, an unknown id and a malformed id are the door's
   404. The report's recipients, schedule, `enabled`, `next_run_at`, and an issue's
   `trigger`, `mail_status`, `mail_error`, `mail_sent_at` and `created_by` are not in any
   answer of the door.
3. **A deleted report.** Deleting a report ends its live shares in the same transaction
   (`resource_deleted`, hashes cleared); the job does the same for any it finds. A link to
   a deleted report answers the one 404 of spec 040.
4. **Issues come and go.** The list is read at the time of the request: a new issue appears,
   and one removed by the limit of 30 is the door's 404 afterwards.
5. **Routes of other types.** `{door}/report…` on a share of another type is 404, and the
   series, findings and overview routes on a `report` share are 404.
6. **Link door.** Password, rate limits, headers, counting and `share.viewed` are those of
   spec 040; the files carry the link door's headers too. Downloads do not count as views.
7. **Audit.** `share.created`, `share.revoked` and `share.viewed` name the resource type
   `report` and the report's id; `share.updated` names the share and the changed fields, as
   for every share (spec 040); `report.deleted` names how many shares ended.

## Acceptance criteria

- [x] An admin shares a report by link; without login the link lists the report's issues
      and reads one, its PDF and its CSV, byte-equal to the signed-in downloads.
- [x] The door's answers hold none of the fields of "What a reader gets"; an issue of
      another report is 404; the other types' routes are 404 on a report share and the
      report routes 404 on other shares.
- [x] A user and a team member read a report grant through `/api/shared/{id}` and see it in
      `/api/shared-with-me` without a role in the workspace.
- [x] A scope with a key is 422; a report of another workspace is 404; editors and viewers
      cannot share a report.
- [x] Deleting the report ends its shares at once and the link answers 404; the job ends a
      report share whose report is gone.
- [x] A password-protected report link needs the header on every route, the files included.
- [x] Migration 0029 goes up and down; down removes report shares.
- [x] The web shows "Share" on the report page for admins, and the link page and the grant
      page show a report share with its issues and both downloads; inventory and "Shared
      with me" name it.
- [x] `docs/reports.md` and `docs/architecture/04-authz-and-sharing.md` describe report
      shares; `make lint` and `make test` pass.

## Test cases

Unit: scope validation for `report`. Database (`api/tests/db/test_report_shares.py`):
`link_lists_and_reads_issues_and_files`, `door_leaves_out_private_fields`,
`issue_of_another_report_is_404`, `routes_of_other_types_are_404_both_ways`,
`grant_to_user_and_team`, `validation_and_roles`, `deleting_the_report_ends_its_shares`,
`expire_job_ends_orphaned_report_shares`, `password_on_every_route`,
`pruned_issue_is_404`. `test_migrations.py::test_0029_…`, `test_rls.py` (the new routes).
Web (`shares.report.test.tsx`, additions to the report detail and share tests): the Share
button by role, the dialog for a report, the link page with issue list, chosen issue and
downloads (with the password header), the grant page, the labels.

## Out of scope

- Sharing one issue only, or a share that names a fixed number of issues.
- Mailing a share link to the report's recipients in place of the attachments.
- `editor` grants (ADR-0020).

## Implementation notes

### What was built

- `api`: migration `0029_report_shares.py` (the two CHECKs, `tabayyun_expire_shares` replaced
  in place so that it keeps its owner and grants; the downgrade deletes report shares, live
  and ended); `db/models.py` (`report` among the resource types, the CHECK);
  `authz/shares.py` (`ReportScope`, `RESOURCE_TABLES`: the table a share of a type names,
  the existence check of the doors for both); `services/shares.py` (a report as a resource:
  its name, the list's names, "Shared with me", `end_for_resource`); `routers/shares.py`
  (the list's `resource_type` filter); `routers/share_view.py` (four routes per door);
  `routers/reports.py` (the deletion ends the shares; `csv_download` and `pdf_download`,
  which the doors answer with too); `services/reports.py` (`get_report(lock=)`).
- `web`: `shares.ts` (the type, the door's three calls, the words), `api.ts` (`apiBlob`
  takes the request options a door needs), `reports.ts` (`REPORT_FILE_PATH`, `coversWords`),
  `pages/reports/IssueView.tsx` (the issue as it is drawn, taken out of `ReportIssue.tsx`,
  which now only adds what made the issue and its email), `pages/share/Reader.tsx`
  (`ReportShare`), `LinkPage.tsx` and `Shared.tsx` (`?issue=`), `ShareDialog.tsx` (a report
  as a target), `ReportDetail.tsx` ("Share"), `admin/Shares.tsx`, `router.tsx`.
- `docs`: `docs/reports.md` ("Sharing a report", with a sequence diagram),
  `docs/architecture/04-authz-and-sharing.md` ("A report share"), one line each in
  `02-domain-model.md`, `03-system-architecture.md` and `deploy/README.md`.

### The spec was edited

- **Packages** named `services/shares.py` only. A resource type is decided in
  `authz/shares.py` (the scope, the doors' check that the resource exists), the list's
  filter is in `routers/shares.py`, and the deletion needs a lock in `services/reports.py`;
  the line names them now. Nothing else of the spec's text was changed.

### Deviations from the spec and judgement calls

1. **`generated_at` is the issue's `created_at`**, the moment it was made, in the list and
   in the issue alike. The content has its own `generated_at` (spec 048: the same moment in
   whole seconds); the list is read without the content, so one field serves both.
2. **Two different 404 bodies, as in spec 040.** An issue that is not the report's (another
   report's, unknown, malformed, a NUL in it) is `{"detail": "share not found"}`, the door's
   one 404. A route of another resource type keeps the answer spec 040 gave it,
   `{"detail": "not found"}`. An id with an encoded slash is another path and gets the
   framework's 404.
3. **A lock between creating a share and deleting its report**, beyond what the spec asks.
   "Deleting a report ends its live shares in the same transaction" has a gap without it: a
   share whose transaction is open while the report is deleted would stay live until the
   job. The deletion locks the report's row (`FOR UPDATE`), the creation reads it under
   `FOR SHARE`; whichever comes second waits and then sees the other. Tested
   (`test_a_share_made_while_its_report_is_deleted_does_not_outlive_it`). A series share has
   no such lock; series have no delete route.
4. **`report.deleted` names the number as `shares_ended`**, also when it is 0. The ended
   shares get no `share.revoked` of their own: nobody revoked them (the job writes none
   either).
5. **`asset` and `source` of `GET {door}/report` are the report's as it is now**; `source` is
   the source's name, null without one and when the source is gone. Each issue's content
   keeps what the report was when the issue was made (spec 048), source id included: "content
   as stored".
6. **"Shared with me" leaves out a grant whose report is gone**, as it does for a series,
   before the job has ended it.
7. **The words for the type.** In lists (the inventory, "Shared with me", the label of a
   revoke button) a report share is "Report: {name}", and "Report" when the report is gone;
   the heading and the title of the page that reads it are the report's name alone
   (`sharedHeading`), so the title is "Shared: Plant A, weekly". An ended share of a deleted
   report says "report deleted" where a series share says "series deleted".
8. **The issue list of a reader is buttons, not links**: the link page has no link at all
   (spec 041), and a button changes `?issue=` in place. The address can still be copied.
9. **An `?issue=` that is not in the door's list is not sent to the API.** The page says
   "This issue is not part of the report (any more)" and keeps the list. So nothing a
   visitor types into the address reaches a route.
10. **What the dialog says**: the scope's sentence ("The report with its issues, each as PDF
    and CSV.") and a second line: the reader sees the name, the window and every kept
    issue, also later ones; not the recipients, the schedule and the emails.
11. **Downloads through a door** are fetched with the door's headers and then saved, as the
    reports page does: `apiBlob` takes `RequestOptions`, so a link's download is anonymous
    and carries the password header. A failed one says what the door's refusal means, and
    the message belongs to the issue it was of (`IssueView` is keyed by the issue).
12. **Shared code, small changes to existing modules.** `routers/reports._download` got two
    public callers (`csv_download`, `pdf_download`) that both APIs use; the issue page's
    body became `IssueView`; `filterWords` is `coversWords` underneath; `stateWords` takes
    the resource type. `describe`, `names_of` and the doors' check walk `RESOURCE_TABLES`
    instead of naming `Series`.
13. **An existing test was changed**: `test_share_scope.py::test_unknown_resource_types_
    have_no_scope` listed `report` among the unknown types. It lists `run`, `issue`,
    `reports` and `REPORT` now.
14. **The token in logs.** Spec 040 masks by prefix (`/api/share/` and the next segment), so
    the new routes are covered without a change of code. Added: cases for the four routes
    in `test_share_log_redaction.py`, and a database test that reads every structlog line
    written while the report routes answer and refuse.

### Suppressions

None added: no `noqa`, no `type: ignore`, no eslint-disable, no skipped test.
`test_report_shares.py` imports helpers from `db.test_shares` and `db.test_reports` instead
of copying them.

### Test runs

```
$ cd api && uv run ruff check . && uv run ruff format --check . && uv run mypy
All checks passed!
285 files already formatted
Success: no issues found in 173 source files

$ uv run pytest -q tests --ignore=tests/db
1346 passed

$ cd web && pnpm lint && pnpm test && pnpm build
✖ 1 problem (0 errors, 1 warning)        # the known one in FindingsTable.tsx
 Test Files  72 passed (72)
      Tests  577 passed (577)
✓ built
```

Database tests (`TABAYYUN_TEST_DATABASE_URL`, Postgres 17.11 with TimescaleDB 2.30.1 from
`deploy/compose.dev.yaml`):

- the touched files, `pytest tests/db/test_report_shares.py tests/db/test_shares.py
  tests/db/test_reports.py tests/db/test_rls.py tests/db/test_migrations.py`:
  **358 passed in 344 s**;
- the full suite once on the final code, `pytest tests`: **2267 passed, 1 skipped in
  1372 s**. The skip is not in a touched file (the touched files ran without one).
  `test_plugins_sandbox.py::test_helper_reports_a_failed_start_instead_of_hanging`, the
  known flake, passed in this run.

Migration by hand on the same Postgres, with one report share and one overview share stored
at 0029:

```
== alembic upgrade head            0029 (head)
shares: overview,report
ck_shares_resource: ((resource_type = ANY (ARRAY['series', 'report'])) = (resource_id IS NOT NULL))
ck_shares_resource_type: resource_type = ANY (ARRAY['series', 'findings', 'overview', 'report'])
tabayyun_expire_shares reads reports: t
== alembic downgrade 0028          0028
shares: overview                   # the report share is gone, the other is kept
ck_shares_resource: ((resource_type = 'series') = (resource_id IS NOT NULL))
ck_shares_resource_type: resource_type = ANY (ARRAY['series', 'findings', 'overview'])
tabayyun_expire_shares reads reports: f; tabayyun_app may call it: t, public: f
== alembic upgrade head (again)    0029 (head)
shares: overview; the function reads reports: t; tabayyun_app may call it: t
a report share stored, its report deleted by SQL: tabayyun_expire_shares(now()) = 1
    overview: live, report: resource_deleted
```

`test_migrations.py::test_0029_…` asserts the same, and `test_0024_…` still goes from the
head down to 0023 and up again through 0029.

### One run by hand (2026-12-14)

Postgres from `deploy/compose.dev.yaml` (17.11 with TimescaleDB 2.30.1), a database of its
own, `alembic upgrade head`, uvicorn with `TABAYYUN_AUTH_MODE=dev`,
`TABAYYUN_INLINE_JOBS=true` and a `TABAYYUN_SESSION_SECRET` (without one links cannot be
made). Two uploads were checked and their scores moved one day back by SQL, as in spec 048's
run, so that yesterday's window has them. Then, with curl (`{door}` is `/api/share/{token}`):

```
POST /api/reports 201 "Plant A, weekly", days 7, schedule 0 6 * * 1, recipients [ops@example.org]
POST /api/reports/{id}/issues 201
POST /api/shares {report, link, password, scope {"days": 7}}
    422 {"detail":"invalid_scope","errors":[{"field":"scope","message":"unknown keys: days"}]}
POST /api/shares {report, link, password} 201
    resource_type report, resource_name "Plant A, weekly", scope {}, has_password true
-- without the password
GET {door}, /report, /report/issues/{issue}, …/report.pdf, …/series.csv
    each 401 {"detail":"password_required"}
-- with X-Tabayyun-Share-Password
GET {door} 200 {resource_type: report, resource_name: "Plant A, weekly", scope: {}, role: viewer,
                expires_at: 2027-01-13T…Z, workspace: default, window: null}
GET {door}/report 200 {name: "Plant A, weekly", days: 7, asset: null, source: null,
    issues: [{id, window_start: 2026-12-07, window_end: 2026-12-13, generated_at: 2026-12-14T23:38:49.532922Z}]}
GET {door}/report/issues/{issue} 200 keys [content, generated_at, id, window_end, window_start]
    content keys [generated_at, overview, report, series, version, workspace]; 2 series listed;
    overall tile mean 99.2, min 98.4
report.pdf: signed in 44583 bytes, door 44583 bytes, cmp: identical
    door: content-disposition: attachment; filename="plant-a-weekly-2026-12-13.pdf"
    door: content-type: application/pdf, cache-control: no-store, referrer-policy: no-referrer,
          x-robots-tag: noindex
series.csv: signed in 365 bytes, door 365 bytes, cmp: identical
    door: content-disposition: attachment; filename="plant-a-weekly-2026-12-13.csv"
    door: content-type: text/csv; charset=utf-8, and the same three headers
GET {door}/report/issues/x/report.pdf                     404 {"detail":"share not found"}
GET {door}/report/issues/00000000-…-000000000000/report.pdf 404 {"detail":"share not found"}
GET {door}/report/issues/%00/report.pdf                   404 {"detail":"share not found"}
GET {door}/report/issues/{issue}%00/report.pdf            404 {"detail":"share not found"}
GET {door}/overview                                        404 {"detail":"not found"}
views counted on the share: 1          # the files and the list counted nothing
DELETE /api/reports/{id} 204
GET {door}, /report, /report/issues/{issue}, …/report.pdf, …/series.csv (with the password)
    each 404 {"detail":"share not found"}
GET /api/shares?state=all -> state resource_deleted, resource_name null, has_password false
shares row: ended_reason resource_deleted, token_hash null, password_hash null
audit: report.deleted shares_ended=1; share.created 1; share.viewed 1
the token in the api's log: 0 lines; "/api/share/[token]" in 20 lines
```

The built web app (`vite preview`, which proxies `/api` to this API) in Chromium through
Playwright, with a second report, two issues and a link with a password:

```
report page, "Share": dialog "Share Plant A, weekly", sentence "The report with its issues,
    each as PDF and CSV.", no Time fields; Link tab, password, "Create link": the link is
    shown once; "Shared now" lists "Link with a password"
link page in a fresh browser context (no cookie): "This link has a password"; a wrong one:
    "That is not the password."; the right one: banner "Plant A, weekly | The report with its
    issues, each as PDF and CSV. | From workspace default · read-only · expires …"
    2 issues listed, the newest chosen; 8 tiles; no link on the page; title "Shared: Plant A, weekly"
Download PDF: plant-a-weekly-2026-12-13.pdf, 44583 bytes, equal to the signed-in file
Download CSV: plant-a-weekly-2026-12-13.csv, 365 bytes, equal to the signed-in file
the older issue chosen: the address ends ?issue={its id}; after a reload (and the password
    again) that issue is the open one
requests of the page: {door}, /report, /report/issues/{second}, its two files, /report/issues/{first}
at 390 px wide: scroll width 390, client width 390
the report deleted while the page is open: "Download PDF" says "Could not download the file:
    this issue is no longer kept, or the share has ended. Reload the page." (the wording since the review); the link opened again: "Nothing to
    show. This link does not work. It may have expired or been revoked."
console errors: only the browser's own lines for the 401 and 404 answers above
```

### Not verified

- **Docker Hub refused pulls for the first two hours of the session** (429, the hourly
  limit of the shared address), so the tests first ran against the machine's PostgreSQL 16
  without TimescaleDB (the touched files passed there too, and a full run was stopped at 57 %
  without a failure when the pull began to work). Everything reported in these notes, the
  hand run included, is from the compose image (PostgreSQL 17.11, TimescaleDB 2.30.1).
- **The Mermaid diagrams were not rendered**: the sequence diagram that is new in
  `docs/reports.md`, and the two flowcharts that each got one node's text changed. No
  renderer is installed here and installing one was not allowed in this session; they were
  read against the syntax only.
- No worker process ran: `expire_shares` was exercised through its function and through the
  task's function with the worker's session factory, not by a worker's schedule.
- The lock between creation and deletion is tested in one order (a share's transaction open,
  then the deletion); the other order is tested only as "the report is gone, 404", not with
  two transactions held open.
- A proxy in front of the API: that a download through the link door is not cached there
  and that its access log is handled as `deploy/README.md` says.
- The link page and the dialog were not checked with a screen reader, and in Chromium only.
- The Docker images were not built.

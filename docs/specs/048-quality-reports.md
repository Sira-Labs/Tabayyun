# Spec 048 — Quality reports: scheduled, emailed, as CSV and PDF

Sprint 13, story S13-2 (first of two specs; sharing a report by link is spec 049). Depends on:
- spec 032: the overview and `score_days` (what a report shows);
- spec 027: schedules (cron in UTC, the claim function, the minute tick);
- spec 014 and spec 031: outgoing mail, the `mail` queue, recipients of alert rules;
- spec 029: the findings CSV export (cell escaping);
- ADR-0026 (this spec's decision on how the PDF is made).

Packages: `api/src/tabayyun/` (models, migration 0028, `services/reports.py`,
`services/report_pdf.py`, `services/report_csv.py`, `routers/reports.py`, `jobs/`, `mail.py`),
`web/src/` (reports pages, navigation), `docs/`.

## Goal

A workspace can define a quality report: the overview of the last 7, 30 or 90 full days,
optionally narrowed to an asset path or a source. A report can be made on request and on a
schedule; each time, the numbers are stored as an issue that does not change afterwards.
An issue can be read in the web app, downloaded as PDF (the summary) and as CSV (one row per
series), and is emailed with both files to the report's recipients when it was made by the
schedule.

## User story

As the data owner of a plant (persona 2) I get a PDF every Monday morning that says how good
last week's data was, which series were worst and how many problems are open, so that I can
forward it to my manager without opening the application.

## Interface

### Tables (migration 0028)

`reports` (tenant table with RLS as in 0024)

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `org_id`, `workspace_id` | uuid FK | tenant columns |
| `name` | text | 1 to 120 characters, one line; unique per workspace (case-insensitive) |
| `days` | int | 7, 30 or 90 (CHECK) |
| `asset` | text null | asset path prefix, as the overview's filter |
| `source_id` | uuid null FK `sources` ON DELETE SET NULL | |
| `schedule` | text null | cron, five fields, UTC; fires at most once a day |
| `recipients` | text[] | 0 to 10 email addresses, validated as alert rules validate theirs |
| `enabled` | bool | a disabled report is not made by its schedule |
| `next_run_at` | timestamptz null | as `check_suites.next_run_at` |
| `created_by` | uuid FK `users` ON DELETE SET NULL | |
| `created_at`, `updated_at` | timestamptz | |

`report_issues` (tenant table with RLS)

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `org_id`, `workspace_id` | uuid FK | tenant columns |
| `report_id` | uuid FK `reports` ON DELETE CASCADE | |
| `trigger` | text | `schedule`, `manual` (CHECK) |
| `window_start`, `window_end` | date | both included |
| `content` | jsonb | see "Content of an issue"; never changed |
| `mail_status` | text | `none`, `queued`, `sent`, `failed`, `skipped` (CHECK) |
| `mail_error` | text null | the server's reply or the reason it was skipped, at most 300 characters |
| `mail_sent_at` | timestamptz null | |
| `created_by` | uuid null FK `users` ON DELETE SET NULL | null for `schedule` |
| `created_at` | timestamptz | index `(report_id, created_at desc, id)` |

`tabayyun_claim_due_reports(now)`: as `tabayyun_claim_due_suites`, for `reports`.

A report keeps its newest 30 issues; older ones are deleted when a new one is stored.

### Content of an issue

```json
{"version": 1,
 "report": {"name": "Plant A, weekly", "days": 7, "asset": null, "source": null},
 "workspace": "Plant A",
 "generated_at": "2026-12-14T06:00:03Z",
 "overview": { "...": "what GET /api/overview answers for the window" },
 "series": {"total": 1234, "listed": 1234, "rows": [
   {"series_id": "…", "name": "feeder-1", "asset_path": "plant/a", "unit": "kW",
    "source": "SCADA", "overall": 97.2, "completeness": 100.0, "...": "one per dimension",
    "open_findings": 3, "new_findings": 1}]}}
```

- The window is `days` full UTC days that end **yesterday**: a report made on Monday morning
  covers Monday to Sunday of the week before and no part of today.
- `series.rows` holds each scored series' newest day in the window, lowest overall score
  first, at most 5 000 rows; `total` says how many there were. `open_findings` are the
  unresolved ones now, `new_findings` those first stored in the window.
- `source` in `report` is `{"id", "name"}` when the report names one.

### API

Reading needs viewer; writing needs the role that alert rules need (spec 031), because a
report sends the workspace's numbers to addresses outside it.

- `GET /api/reports` (keyset list: definition, `next_run_at`, the newest issue's id, date and
  `mail_status`), `POST /api/reports`, `GET`/`PATCH`/`DELETE /api/reports/{id}`.
  422 on: name, `days` not 7/30/90, asset over 200 characters, unknown source, a schedule
  that is not cron or fires more than once a day or is over 256 characters, recipients that
  are not 0 to 10 addresses. 409 when the name is taken.
- `POST /api/reports/{id}/issues` with `{"send": false}` → 201, the issue: made now, in the
  request. With `send: true` the mail is queued to the report's recipients (422 when it has
  none).
- `GET /api/reports/{id}/issues` (keyset list without `content`),
  `GET /api/reports/{id}/issues/{issue_id}` (with `content`).
- `GET /api/reports/{id}/issues/{issue_id}/series.csv`: the rows of `series`, UTF-8, the
  header `series_id,name,asset_path,unit,source,overall,<dimensions>,open_findings,new_findings`,
  cells escaped as the findings export escapes them (a cell that starts with `=`, `+`, `-`,
  `@`, tab or carriage return cannot become a formula).
- `GET /api/reports/{id}/issues/{issue_id}/report.pdf`: see "PDF".
- Both downloads answer `Content-Disposition: attachment` with a file name made of the
  report's name reduced to `[a-z0-9-]` and the window's end date, and `Cache-Control: no-store`.
- Audit events: `report.created`, `report.updated`, `report.deleted`, `report.issue_created`
  (with the trigger and whether mail was queued).

### PDF

A4, portrait, made with ReportLab (ADR-0026) from the issue's `content` alone, by a pure
function `render(content) -> bytes`:

1. Head: report name, workspace, window, filters, when it was generated.
2. Scores: one row per metric (overall and each dimension) with mean, lowest value and
   number of series; a line chart of the overall mean per day.
3. Findings: unresolved by severity, new per day in the window as a bar chart.
4. Worst series: the overview's list (at most 50) with the metric, its value, the overall
   score and the open findings.
5. Sources: name, type, health, series.
6. Foot of every page: report name, window, page number.

Text is set in the Bitstream Vera font that ReportLab ships. A character the font does not
have is drawn as `?`; rendering never fails on a name. The same content renders to the same
bytes (ReportLab's invariant mode), so a test can compare.

### Jobs and mail

- `run_due_reports` (every minute, `maintenance`): claims the due reports and queues
  `generate_report(report_id, org_id)` for each (`maintenance`).
- `generate_report`: stores the issue; with recipients it sets `mail_status = queued` and
  queues `send_report_email(issue_id, org_id)` (`mail`); without, `none`.
- `send_report_email`: one plain-text message to the recipients with the headline numbers
  (overall mean, lowest, series scored, unresolved findings by severity, new findings in the
  window), a link to the issue's page when `TABAYYUN_PUBLIC_URL` is set, and the attachments
  `<file name>.pdf` and `<file name>.csv`. A CSV over 5 MB is left out and the text says so.
  Mail switched off: `skipped` with the reason. A refusal by the server: retried as the
  invitation mail is, then `failed` with the reply.
- The message says why the reader gets it ("a report of this workspace names your address").

### Web

- Navigation: "Reports" (desktop and the mobile menu).
- `/reports`: the list with window, schedule in words as the suite page says it, next run,
  newest issue and its mail status; "New report" for those who may write.
- `/reports/new`, `/reports/{id}/edit`: name, window, asset prefix, source, schedule,
  recipients (one per line), enabled; the API's 422 shown at the field.
- `/reports/{id}`: the definition, "Generate now" and "Generate and send", the issues with
  trigger, window and mail status (and the error of a failed one).
- `/reports/{id}/issues/{issue_id}`: the issue as a page, drawn from `content` with the
  overview's tiles, trend, worst list, findings and sources, and the two download links.

## Behaviour

- An issue is a copy: renaming or deleting a series, or resolving findings afterwards, does
  not change it. Deleting the report deletes its issues.
- A schedule fires from `next_run_at`; a report that was due while no worker ran is made
  once, not once per missed firing (as suites).
- A report over a workspace without scored series is made and says so: the PDF has its
  head and "No series was scored in this window", the CSV its header only.
- Two firings of one report cannot overlap: the claim moves `next_run_at` first.

## Acceptance criteria

- [x] A report with a schedule and a recipient is made by the tick when it is due: an issue
      with the trigger `schedule` is stored and one email with a PDF and a CSV attachment is
      handed to the SMTP server (test with the fake server the alert tests use); the issue
      ends as `sent`.
- [x] Mail switched off: the issue ends as `skipped` with the reason. A refusing server:
      `failed` with its reply after the retries.
- [x] The window ends yesterday: an issue made at 00:10 UTC does not include today.
- [x] `POST …/issues` makes an issue now; with `send: true` and no recipients it is 422.
- [x] Each validation rule of "API" has a test with its 422; the name clash is 409.
- [x] The CSV has the header above and one row per listed series; a series named
      `=cmd|' /C calc'!A0` cannot become a formula.
- [x] The PDF of a fixed content is a valid PDF whose text (read back with pypdf in the
      test) holds the report's name, the window, each metric's mean and the worst series'
      names; rendering the same content twice gives the same bytes; a content without
      series, and one with a name in Arabic and an emoji, render without error.
- [x] An issue does not change when a series is renamed afterwards; the 31st issue removes
      the oldest.
- [x] RLS: another org cannot read or list a report or an issue (the routes are in the RLS
      route test).
- [x] The web shows the list, the form with field errors, the report with its issues, and
      an issue's page with the download links (Vitest).
- [x] `docs/reports.md` describes reports for an operator; `make lint` and `make test` pass.

## Test cases

- Schedule validation: `0 6 * * 1` accepted; `0 */6 * * *` refused (more than once a day);
  `*/5 * * * *` refused.
- Window: generated 2026-12-14T00:10Z with `days = 7` → 2026-12-07 to 2026-12-13.
- Retention: 31 issues → the oldest is gone, 30 remain.
- File name: `Plant A, weekly` with the window end 2026-12-13 → `plant-a-weekly-2026-12-13`.
- CSV over 5 MB (a content with many long names): the mail has the PDF only and says so.

## Out of scope

- Sharing a report by link or with a user or team: spec 049.
- Charts of single series, findings listed one by one, corrections: the report is the
  overview, not the findings inbox.
- Time zones other than UTC for the schedule and the window; languages other than English.
- Right-to-left text and scripts the Vera font does not have, in the PDF.
- HTML email.

## Implementation notes

### What was built

- `api`: migration `0028_reports.py` (both tables with RLS and the tenant policy, checks,
  indexes, `tabayyun_claim_due_reports`), models `Report` and `ReportIssue`,
  `services/reports.py` (validation, storing, an issue's content, schedule, email),
  `services/report_pdf.py` and `services/report_csv.py` (both pure), `routers/reports.py`,
  `mail.py` (`ReportMail`, `report_message`), three tasks in `jobs/tasks.py`
  (`run_due_reports`, `generate_report`, `send_report_email`).
- `web`: `src/reports.ts`, `src/pages/reports/` (list, form, new, edit, detail, issue),
  five routes, "Reports" in the desktop navigation and the phone's menu.
- `docs/reports.md` (operator guide), a row in the architecture document, a "Reports"
  section in `deploy/README.md`.

### Deviations from the spec and judgement calls

1. **One issue per window for the schedule.** `generate_report` takes the report's row
   lock and stores nothing when a `schedule` issue with the same `window_end` exists. That
   is what makes the job safe to run twice. Consequence: a report whose schedule is edited
   to a later time on a day it has already fired does not get a second issue for the same
   window that day ("Generate now" still makes one).
2. **No queue lock on the two jobs.** A Procrastinate lock would be held for good by a job
   a dead worker left "doing" and would stop the report's later firings; the row lock and
   point 1 do the work. Not covered: a `generate_report` job lost with its worker leaves
   that firing without an issue, and an email job lost with its worker leaves the issue
   `queued` (alerts have a requeue task for this; reports do not, the spec asks for none).
3. **Recipients are read when the email is sent**, not when the issue is made. If they were
   removed in between, the issue ends `skipped` with "the report has no recipients".
4. **File names and the email's subject use the report's name as stored in the issue**, so
   a renamed report does not rename old issues' files (an issue is a copy).
5. **PDF of a window without scored series**: head, the sentence, and still the Findings
   and Sources sections (findings and sources exist without scores). Scores and Worst
   series are left out.
6. **The downloads on the issue's page are buttons, not links**: the API needs the
   workspace header, which a plain link cannot send; the page fetches the file and saves it
   under the API's file name, as the app's other downloads do.
7. **The issue's page names series without linking to them** (the overview components'
   `plain` mode): the copy may name series that no longer exist.
8. **Extra CHECK constraints** beyond the spec's (`name` 1 to 120 characters, `asset` at
   most 200, `schedule` at most 256, at most 10 recipients, `window_start <= window_end`),
   so the table refuses what the API refuses. The name's uniqueness is a unique index on
   `(workspace_id, lower(name))`.
9. **`asset` must be one line without control characters** (the spec only says "over 200
   characters"): a NUL would otherwise be a 500 from the database.
10. **`generated_at` is stored in whole seconds.**
11. **Shared code was made public rather than copied**, with small changes to existing
    modules: `alerts.rules._recipients` became `clean_recipients(…, at_least=)` and now also
    refuses an address with a control character (a NUL passed the pattern before and would
    have been a 500 for an alert rule too); `triage._cell` became `csv_cell`;
    `suites.validate_schedule` takes `min_interval` and the message; `overview._latest` and
    `_series_filter` became `latest_scores` and `series_filter`. The suite's five-minute
    limit and the alert rule's "1 to 10" are unchanged and tested.
12. **PostgreSQL's `jsonb` reorders an object's keys**, so everything that reads severities
    from a stored content names them in a fixed order (found in the hand run: the email
    listed "0 low, 2 high, 1 medium, 0 critical" before the fix).
13. `GET …/issues` takes `limit` up to 30 (all a report keeps).

Something to know, by the spec's own rule: scores are kept per UTC day of the run, and the
window ends yesterday, so **a report made on the day of a workspace's first checks says "No
series was scored"**. The hand run below shows it.

### Dependencies, types, image

- `reportlab>=4.2` (runtime; resolved to 5.1.3, brings `pillow` 13.0.0 and
  `charset-normalizer`) and `pypdf>=5` (dev extra; 7.3.1); `uv.lock` is updated.
- ReportLab ships no types: `pyproject.toml` has a mypy override
  (`ignore_missing_imports`) for `reportlab` and `reportlab.*` only. No `type: ignore`.
- `api/Dockerfile` installs from the lock (`uv export --no-dev --frozen` then
  `uv pip install -r`), so the dependency arrives without a change. The lock has Pillow
  wheels for CPython 3.15, the image's Python. **The image was not built here.**

### Suppressions

Six `noqa` lines, all in `api/tests/db/test_reports.py`: `F401` on the import of the `smtp`
fixture and `F811` on the five tests that take it (the pattern of `test_alerts.py`). None
in `src`, no `type: ignore`, no eslint-disable.

### Measured

- PDF of the test content: 15 to 25 ms; with 50 worst series and 90 days of findings
  (3 pages) 46 ms. It is drawn in the request without a thread.
- A workspace of 10 002 series with 30 score days each (300 002 rows), local Postgres:
  `POST …/issues` 0.55 s (5 000 rows listed, response 1.70 MB, stored content 0.39 MB after
  Postgres' compression), `report.pdf` 0.07 s, `series.csv` 0.05 s (0.59 MB).

### Test runs

```
$ cd api && uv run ruff check . && uv run ruff format --check . && uv run mypy
All checks passed!
283 files already formatted
Success: no issues found in 172 source files

$ uv run pytest -q tests/test_report_pdf.py tests/test_report_csv.py tests/test_report_rules.py
69 passed

$ cd web && pnpm install --frozen-lockfile && pnpm lint && pnpm test && pnpm build
✖ 1 problem (0 errors, 1 warning)        # the known one in FindingsTable.tsx
 Test Files  71 passed (71)
      Tests  561 passed (561)
✓ built in 301ms
```

Database tests (`TABAYYUN_TEST_DATABASE_URL`, Postgres 17 with TimescaleDB from
`deploy/compose.dev.yaml`): the full suite once on the final code,
`pytest tests`: **2225 passed, 3 failed in 1499 s**. The three:

- `test_0026_takes_irradiance_groups…` and `test_0027_takes_turbine_groups…` in
  `tests/db/test_migrations.py` were written for a head of 0027 (relative downgrade targets
  such as `-2` and `head-1`). They were changed to count from the head, whatever it is; no
  code under `src` changed for it.
- `tests/test_plugins_sandbox.py::test_helper_reports_a_failed_start_instead_of_hanging`
  (spec 046, not touched here) failed once in the full run and passes alone and in the run
  of the non-database tests (1323 passed); it looks like a timing test under load.

After the full run only tests and comments were edited (the two migration tests, `noqa`
reasons in `test_reports.py`, three needless `noqa` removed). Re-run afterwards:
`pytest tests/db/test_migrations.py tests/db/test_reports.py tests/db/test_rls.py
tests/test_plugins_sandbox.py`: **421 passed**. The full suite was not run a second time.

Migration by hand on the same Postgres:

```
== alembic upgrade head            0028 (head)
== alembic downgrade 0027          0027
tables after downgrade: 0          claim function after downgrade: 0
== alembic upgrade head (again)    0028 (head)
table|rls: report_issues|t         table|rls: reports|t
```

### One run by hand (2026-12-13)

Local Postgres, `alembic upgrade head`, uvicorn with `TABAYYUN_AUTH_MODE=dev`,
`TABAYYUN_INLINE_JOBS=true`, SMTP pointed at a local aiosmtpd sink. Two uploads were checked
(scores 98.8 and 100.0), then:

```
POST /api/reports 201 {'name': 'Plant A, weekly', 'days': 7, 'schedule': '0 6 * * 1',
                       'next_run_at': '2026-12-14T06:00:00Z', 'recipients': [...2]}
issue made today: 2026-12-06 to 2026-12-12 series 0      # the scores are of today
# score_days and findings moved one day back by SQL, as if checked yesterday
POST issues send=true 201 manual 2026-12-06 to 2026-12-12 mail queued
  series 2 overall tile {'mean': 99.4, 'min': 98.8, 'n_series': 2}
GET series.csv 200 attachment; filename="plant-a-weekly-2026-12-12.csv" no-store
series_id,name,asset_path,unit,source,overall,completeness,...,open_findings,new_findings
48e4…,feeder-1,,,Uploads,98.8,97.0,100.0,100.0,100.0,100.0,94.0,100.0,3,3
a2a0…,pump-7,,,Uploads,100.0,100.0,100.0,100.0,100.0,100.0,100.0,100.0,0,0
GET report.pdf 200 application/pdf attachment; filename="plant-a-weekly-2026-12-12.pdf" 44596 bytes
PDF pages: 2 | text read back with pypdf:
    Plant A, weekly 2026-12-06 to 2026-12-12   Page 1
    Plant A, weekly
    Workspace: default
    Window: 2026-12-06 to 2026-12-12 (7 days, UTC)
    Filters: none
    Generated: 2026-12-13 22:57:27 UTC
    Scores
    Metric Mean Lowest Series
    Overall 99.4 98.8 2
    Completeness 98.5 97.0 2
    ...
same bytes on a second request: True
SMTP sink got 1 message to ['ops@example.org', 'boss@example.org']
  Subject: [Tabayyun] Plant A, weekly: 2026-12-06 to 2026-12-12
    Overall score: mean 99.4, lowest 98.8, over 2 series scored.
    Unresolved findings now: 0 critical, 2 high, 1 medium, 0 low.
    New findings in the window: 3.
    Attached: plant-a-weekly-2026-12-12.pdf (the summary) and plant-a-weekly-2026-12-12.csv (one row per series).
    Open: http://localhost:8765/reports/…/issues/…
  attachment plant-a-weekly-2026-12-12.pdf application/pdf 44596 bytes, equal to the download: True
  attachment plant-a-weekly-2026-12-12.csv text/csv 364 bytes, equal to the download: True
issue after the send: {'mail_status': 'sent', 'mail_error': None, 'mail_sent_at': '2026-12-13T22:57:27.409613Z'}
  name with a newline: 422 [{'field': 'name', 'message': 'must be one line without control characters'}]
  name with a NUL: 422 [{'field': 'name', ...}]
  11 recipients: 422 [{'field': 'recipients', 'message': 'give at most 10 email addresses'}]
  address with a comma: 422 [{'field': 'recipients', 'message': 'not an email address: a@example.org, b@example.org'}]
  schedule of 300 characters: 422 [{'field': 'schedule', 'message': 'must be at most 256 characters'}]
  schedule twice a day: 422 [{'field': 'schedule', 'message': 'must not fire more than once a day'}]
  days 8: 422 [{'field': 'days', 'message': 'must be one of 7, 30, 90'}]
  unknown source: 422 [{'field': 'source_id', 'message': 'unknown source'}]
  same name in capitals: 409 {'detail': 'name_taken'}
```

The built web app was also opened in Chromium (Playwright) against this API: the list, the
form with the API's errors at the schedule and the recipients, "Generate now" on the
report's page, the issue's page of the 10 002-series workspace, both downloads (the browser
received `whole-plant-monthly-2026-12-12.pdf` and `.csv`), and the four pages at 390 px
without horizontal overflow, "Reports" in the phone's menu.

### Not verified

- **No worker process ran**: the three tasks were exercised through the functions they
  call (the tick, the job, the delivery, each also a second time), and their registration,
  queues, cron and retry strategy are asserted; Procrastinate's own retry timing with a
  real worker was not watched.
- The Docker image was not built; ReportLab was not run on Python 3.15 (tests ran on 3.13).
- No real SMTP relay: the size of a message with a CSV near 5 MB against a relay's limit.
- The PDF was looked at as rendered by poppler (`pdftoppm`) only, not in Acrobat or a
  browser's viewer, and not printed.
- The Mermaid diagram in `docs/reports.md` was not rendered (no renderer here).
- The reports pages were not checked with a screen reader.

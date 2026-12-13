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

- [ ] A report with a schedule and a recipient is made by the tick when it is due: an issue
      with the trigger `schedule` is stored and one email with a PDF and a CSV attachment is
      handed to the SMTP server (test with the fake server the alert tests use); the issue
      ends as `sent`.
- [ ] Mail switched off: the issue ends as `skipped` with the reason. A refusing server:
      `failed` with its reply after the retries.
- [ ] The window ends yesterday: an issue made at 00:10 UTC does not include today.
- [ ] `POST …/issues` makes an issue now; with `send: true` and no recipients it is 422.
- [ ] Each validation rule of "API" has a test with its 422; the name clash is 409.
- [ ] The CSV has the header above and one row per listed series; a series named
      `=cmd|' /C calc'!A0` cannot become a formula.
- [ ] The PDF of a fixed content is a valid PDF whose text (read back with pypdf in the
      test) holds the report's name, the window, each metric's mean and the worst series'
      names; rendering the same content twice gives the same bytes; a content without
      series, and one with a name in Arabic and an emoji, render without error.
- [ ] An issue does not change when a series is renamed afterwards; the 31st issue removes
      the oldest.
- [ ] RLS: another org cannot read or list a report or an issue (the routes are in the RLS
      route test).
- [ ] The web shows the list, the form with field errors, the report with its issues, and
      an issue's page with the download links (Vitest).
- [ ] `docs/reports.md` describes reports for an operator; `make lint` and `make test` pass.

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

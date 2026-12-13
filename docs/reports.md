# Quality reports

A quality report (spec 048) is the workspace's overview of the last 7, 30 or 90 full days,
optionally narrowed to an asset path prefix or one source, as two files:

- a **PDF** with the summary: the scores, the trend of the overall score, the findings, the
  worst series and the sources;
- a **CSV** with one row per scored series.

A report is made on request or on a schedule. Each time, the numbers are stored as an
**issue** that does not change afterwards, and the issue can be emailed to the addresses the
report names. The people who get the email need no account.

```mermaid
flowchart LR
    tick["run_due_reports<br/>every minute"] -->|claims due reports| gen["generate_report<br/>stores the issue"]
    now["Generate now<br/>(a request)"] --> issue
    gen --> issue[("report issue<br/>the numbers, stored once")]
    issue -->|recipients| mail["send_report_email<br/>PDF and CSV attached"]
    issue --> page["issue page"]
    issue --> pdf["report.pdf"]
    issue --> csv["series.csv"]
```

## Who may do what

Reading reports, issues and both files needs any role in the workspace. Creating, changing
and deleting a report, and making an issue, need the workspace's **admin** role, as alert
rules do: a report sends the workspace's numbers to addresses outside it.

## Defining a report

Reports, "New report":

| Field | Meaning |
|---|---|
| Name | 1 to 120 characters on one line, unique in the workspace whatever the case of its letters. It becomes the email's subject and the files' name. |
| Window | The last 7, 30 or 90 **full UTC days that end yesterday**. A report made on Monday morning covers Monday to Sunday of the week before and no part of Monday. |
| Asset prefix | Optional: only series whose asset path starts with it, as the overview's filter. |
| Source | Optional: only series of this source. A source that is deleted later leaves the report, which then covers every source. |
| Schedule | Optional: a cron expression of five fields in UTC that fires **at most once a day**, for example `0 6 * * 1` (Mondays at 06:00 UTC). Without one the report is made on request only. |
| Recipients | 0 to 10 email addresses, one per line. |
| Enabled | A disabled report is not made by its schedule; it can still be made on request. |

The same through the API: `POST /api/reports`, `GET`/`PATCH`/`DELETE /api/reports/{id}`. A
field the API refuses comes back as 422 with the field's name; a name that is taken is 409.

## Issues

An issue is made

- by the schedule: the worker's `run_due_reports` job looks every minute for reports whose
  time has come and queues one `generate_report` job for each. A report that was due while
  no worker ran is made once when a worker is back, not once per missed firing;
- on request: "Generate now" on the report's page (`POST /api/reports/{id}/issues`) makes it
  in the request; "Generate and send" (`{"send": true}`) also emails it.

An issue is a copy. Renaming or deleting a series, resolving findings or renaming the report
afterwards changes neither the issue's page nor its files. A report keeps its **newest 30
issues**; older ones are deleted when a new one is stored. Deleting a report deletes its
issues.

What an issue holds:

- the overview as `GET /api/overview` answers it for the window (tiles with their trend,
  the worst series, findings, sources);
- one row per scored series with its newest day in the window, lowest overall score first,
  at most 5 000 rows (the issue says how many there were). "Open findings" are the
  unresolved ones at the time the issue was made; "new findings" those first stored in the
  window.

A workspace without scored series still gets its issue: the PDF says "No series was scored
in this window" and the CSV has its header only.

## The files

- `GET /api/reports/{id}/issues/{issue_id}/report.pdf`: A4, portrait. Head (report,
  workspace, window, filters, time made), scores per metric with the trend of the overall
  mean, unresolved findings by severity and new findings per day, the worst series (at most
  50), the sources; every page has the report's name, the window and the page number at its
  foot.
- `GET /api/reports/{id}/issues/{issue_id}/series.csv`: UTF-8, the columns
  `series_id,name,asset_path,unit,source,overall,completeness,timeliness,validity,accuracy,consistency,plausibility,integrity,open_findings,new_findings`.
  A cell that starts with `=`, `+`, `-`, `@`, a tab or a carriage return gets an apostrophe
  in front, so a spreadsheet does not run it as a formula.

Both are named after the report as it was called when the issue was made and the window's
last day (`plant-a-weekly-2026-12-13.pdf`), and are never cached. Files are not stored: they
are drawn from the issue each time, and the same issue always gives the same bytes
([ADR-0026](adr/0026-pdf-reports-are-drawn-with-reportlab.md)).

**Limits of the PDF.** Text is set in Bitstream Vera, the font ReportLab ships. A character
it does not have (Arabic, Chinese, an emoji) is printed as `?`; right-to-left scripts are not
shaped. Such names are complete in the CSV and on the issue's page.

## The email

An issue made by the schedule is emailed when the report has recipients; one made by hand
only with "Generate and send". It is one plain-text message to all recipients with the
overall mean and lowest score, the number of series scored, the unresolved findings by
severity and the new findings of the window, a link to the issue's page when
`TABAYYUN_PUBLIC_URL` is set, and the PDF and the CSV attached. A CSV over 5 MB is left out,
and the text says so; it stays a download.

The issue shows what became of its email:

| Status | Meaning |
|---|---|
| not emailed | The report had no recipients, or the issue was made without sending. |
| email queued | The worker has not sent it yet. |
| emailed | The SMTP server accepted it. |
| email failed | The server refused it on each of three attempts (with a growing pause between them); its last reply is shown. |
| email skipped | Email is not configured on this server, or the report's recipients were removed before it was sent. |

Email uses the server's SMTP settings (`TABAYYUN_SMTP_HOST`, `TABAYYUN_SMTP_FROM`; see
[`deploy/README.md`](../deploy/README.md)), the same account that sends invitations and
alerts. The addresses are those the report names at the time the email is sent.

## For the operator

- The schedule and the email need the **worker**; the api alone only makes issues on
  request. With `TABAYYUN_INLINE_JOBS=true` (development) "Generate and send" sends from the
  api process after the response; schedules do not fire without a worker.
- `generate_report` runs on the `maintenance` queue, `send_report_email` on `mail`. Neither
  needs a new setting, a new service or a system package: ReportLab is a Python dependency
  of the api image.
- A `generate_report` job that is lost with its worker leaves that firing without an issue
  (the next firing makes the next one; "Generate now" makes one by hand). An issue whose
  email job is lost stays "email queued".
- Changes of reports and every issue made are in the audit log: `report.created`,
  `report.updated`, `report.deleted`, `report.issue_created` (with the trigger and whether
  an email was queued).
- An issue stores up to 5 000 series rows as JSON (about 1.5 MB at that size), 30 issues per
  report.

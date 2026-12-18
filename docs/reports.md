# Quality reports

A quality report (specs 048 and 049) is the workspace's overview of the last 7, 30 or 90 full days,
optionally narrowed to an asset path prefix or one source, as two files:

- a **PDF** with the summary: the scores, the trend of the overall score, the findings, the
  worst series and the sources;
- a **CSV** with one row per scored series.

A report is made on request or on a schedule. Each time, the numbers are stored as an
**issue** that does not change afterwards, and the issue can be emailed to the addresses the
report names. The people who get the email need no account. A report can also be
[shared](#sharing-a-report): by a link that works without login, or with a user or a team.

```mermaid
flowchart LR
    tick["run_due_reports<br/>every minute"] -->|claims due reports| gen["generate_report<br/>stores the issue"]
    now["Generate now<br/>(a request)"] --> issue
    gen --> issue[("report issue<br/>the numbers, stored once")]
    issue -->|recipients| mail["send_report_email<br/>PDF and CSV attached"]
    issue --> page["issue page"]
    issue --> pdf["report.pdf"]
    issue --> csv["series.csv"]
    issue -->|a share of the report| door["link page · Shared with me<br/>the issues, each as PDF and CSV"]
```

## Who may do what

Reading reports, issues and both files needs any role in the workspace. Creating, changing
and deleting a report, and making an issue, need the workspace's **admin** role, as alert
rules do: a report sends the workspace's numbers to addresses outside it. Sharing a report
needs the same role. Whoever a report is shared with reads it without any role in the
workspace, and only it.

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
  the worst series, findings, sources); in a report narrowed to an asset path or a source,
  the source list is narrowed too: only the sources the report reads are listed, each with
  the number of series the filter matches, so a shared issue does not show the workspace's
  other sources;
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

## Sharing a report

"Share" on the report's page (workspace admins) opens the dialog every shared thing has
(spec 041): **People** for a user or a team of the organisation, **Link** for a link that
works without login, always expires, can have a password and can be revoked. Below them are
the report's live shares, each with "Revoke". The dialog asks for nothing about the report:
a report is shared whole.

```mermaid
sequenceDiagram
    participant Admin as Workspace admin
    participant Api as Tabayyun
    participant Owner as Asset owner (no account)
    Admin->>Api: Share, Link (expiry, password)
    Api-->>Admin: the link, shown once
    Admin->>Owner: the link (and the password, another way)
    Note over Api: every Monday the schedule stores a new issue
    Owner->>Api: opens the link
    Api-->>Owner: the report's issues, the newest one open
    Owner->>Api: Download PDF
    Api-->>Owner: the issue's PDF
```

What the reader sees, on the link's page (`/share/…`) or under "Shared with me":

- the report's name, its window and what it covers;
- the issues the report keeps (its newest 30), newest first. The newest is open; choosing
  another puts it in the address (`?issue=`), so that address can be passed on with the link;
- the chosen issue as on the issue's page: the tiles, the worst series, the findings and
  the sources, and **Download PDF** and **Download CSV**. The files are the ones described
  under [The files](#the-files), byte for byte.

A share is of the report, not of one issue: **an issue made later is part of it**, so one
link serves every week's report, and an issue the report no longer keeps is gone for the
reader too. A report that is switched off or has no issue yet can be shared.

What the reader does not see: the report's recipients, its schedule, whether it is switched
on, and what made an issue or became of its email. A reader cannot reach another report,
an issue of another report or anything else of the workspace.

**Deleting the report ends its shares at once**: a link to it answers as any link that does
not work, and the admin's list of shares shows them as "report deleted". Revoking a share,
an expiry, a link's password, the workspace's switch for links and the limits on requests
are those of every share ([`deploy/README.md`](../deploy/README.md), "Shares").

Through the API: `POST /api/shares` with `"resource_type": "report"` and the report's id as
`resource_id` (no `scope`, or `{}`); `GET /api/shares?resource_type=report&resource_id=…`
lists a report's shares. Reading: `GET {door}/report` (name, window, asset prefix, the
source's name and the issues), `GET {door}/report/issues/{issue_id}`, and
`…/series.csv` and `…/report.pdf` behind it, where `{door}` is `/api/share/{token}` or
`/api/shared/{share_id}`
([`04-authz-and-sharing.md`](architecture/04-authz-and-sharing.md), "A report share").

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
  `report.updated`, `report.deleted` (with `shares_ended`, how many shares the deletion
  ended), `report.issue_created` (with the trigger and whether an email was queued). Shares
  of a report are `share.created`, `share.revoked` and, for each opening of a link,
  `share.viewed`, each with the resource type `report` and the report's id, and
  `share.updated`, which names the share and what changed. A download is not a view.
- A link to a report is a secret that shows the workspace's numbers to whoever has it, as
  the email does to its recipients: give it an expiry that fits and a password where the
  numbers matter. The token is in the link's address; see "Shares" in
  [`deploy/README.md`](../deploy/README.md) for what that means for a proxy's access log.
- An issue stores up to 5 000 series rows as JSON (about 1.5 MB at that size), 30 issues per
  report.

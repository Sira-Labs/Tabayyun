# Spec 049 — Sharing a report: a share of the type `report`

Sprint 13, story S13-2 (second of two specs; the report itself is spec 048). Depends on:
- spec 048: reports and their issues, the PDF and the CSV of an issue;
- spec 040 and ADR-0020: shares, the two doors, scopes, the expiry job;
- spec 041: the share dialog, the link page, "Shared with me", the inventory.

Packages: `api/src/tabayyun/` (migration 0029, models, `services/shares.py`,
`routers/share_view.py`, `routers/reports.py`), `web/src/` (report page, share dialog, the
pages that read a share), `docs/`.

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
7. **Audit.** `share.created`, `share.updated`, `share.revoked` and `share.viewed` name the
   resource type `report` and the report's id; `report.deleted` names how many shares ended.

## Acceptance criteria

- [ ] An admin shares a report by link; without login the link lists the report's issues
      and reads one, its PDF and its CSV, byte-equal to the signed-in downloads.
- [ ] The door's answers hold none of the fields of "What a reader gets"; an issue of
      another report is 404; the other types' routes are 404 on a report share and the
      report routes 404 on other shares.
- [ ] A user and a team member read a report grant through `/api/shared/{id}` and see it in
      `/api/shared-with-me` without a role in the workspace.
- [ ] A scope with a key is 422; a report of another workspace is 404; editors and viewers
      cannot share a report.
- [ ] Deleting the report ends its shares at once and the link answers 404; the job ends a
      report share whose report is gone.
- [ ] A password-protected report link needs the header on every route, the files included.
- [ ] Migration 0029 goes up and down; down removes report shares.
- [ ] The web shows "Share" on the report page for admins, and the link page and the grant
      page show a report share with its issues and both downloads; inventory and "Shared
      with me" name it.
- [ ] `docs/reports.md` and `docs/architecture/04-authz-and-sharing.md` describe report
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

# Incident response policy

> Part of the Tabayyun SOC 2 readiness pack (`docs/compliance/README.md`). A template for
> an operator of a Tabayyun installation: it becomes a policy when your organisation fills in
> the marked fields and approves it. It is not a SOC 2 report and not legal advice, and no
> examination of Tabayyun or of an installation has taken place.

## Operator fill-ins

| Field | Value |
|---|---|
| Policy owner | `<<operator: role and name>>` |
| Approved by, on; next review | `<<operator: name, dates>>` |
| How to report an incident | `<<operator: address, phone, channel>>` |
| Incident lead and deputy | `<<operator: names>>` |
| Severity levels and response times | `<<operator: e.g. S1 one hour, S2 one working day>>` |
| Who decides to notify customers and authorities | `<<operator: role>>` |
| Notification deadlines you are bound by | `<<operator: contracts, law>>` |
| Where incidents are recorded | `<<operator: system>>` |
| Exercise cadence | `<<operator: e.g. yearly table-top>>` |

## Purpose

A security event in the installation is noticed, judged, contained, recovered from and
learned from, by people who know their part before it happens.

## Scope

Events that affect the confidentiality, integrity or availability of the installation or
its data: a taken-over account, a leaked token, share link or secret, access across
tenants, malicious or faulty code, loss of data, an outage. A vulnerability in Tabayyun
itself is reported to the project (`SECURITY.md`) as well as handled here.

## Rules

### What Tabayyun gives you to work with

Tabayyun does not detect or handle incidents. It keeps records and offers the switches.

| Need | Means | Where |
|---|---|---|
| See what an account did | The audit log filtered by actor; the access-log lines with the user's id | `GET /api/admin/audit`, `deploy/README.md` ("Logs") |
| Follow one request across api and worker | The request id on every line | `api/src/tabayyun/request_log.py` |
| Lock an account out | Remove the member: grants and sessions in the org end at once. Disable the account at the identity provider. An admin cannot remove an owner, and nobody can remove the last owner: then disable the account at the identity provider and rotate `TABAYYUN_SESSION_SECRET` (next row), which ends that owner's open session with everyone else's | `api/src/tabayyun/services/admin/members.py` |
| End every session and every share link, API token and embed key at once | Rotate `TABAYYUN_SESSION_SECRET` and restart | `deploy/.env.example`, `docs/architecture/04-authz-and-sharing.md` |
| Stop one token | Revoke it, or disable its service account; effective on the next request | `api/src/tabayyun/services/api_tokens.py` |
| Stop one share, or all links of a workspace | Revoke the share; switch the workspace's public links off | `api/src/tabayyun/services/shares.py`, `api/src/tabayyun/services/admin/workspaces.py` |
| Replace a historian credential | Set new credentials on the source; rotate the master key if it may have leaked | `deploy/caprover.md` ("Connector credentials: rotating the master key"), `api/src/tabayyun/secrets/__main__.py` |
| Know who had access at a point in time | An access-review export now, and the audit log back to that time | `GET /api/admin/access-review` |
| Know what is running | Version, commit and schema revision; the image's digest and signature | `GET /api/version`, `deploy/README.md` ("Verifying an image") |
| Restore data | The backup and the restore script | `docs/runbooks/backup-and-restore.md` |

Raw series are never overwritten by a correction, so a wrong or malicious correction can
be seen and withdrawn (`docs/adr/0010-corrections-as-versioned-layers.md`).

### What the operator does

1. **Report.** Anyone who sees something wrong reports it the way the table above says.
   No blame for a report that turns out harmless.
2. **Triage.** The incident lead opens a record, sets a severity, and names who works on
   it. `<<operator: severity definitions>>`
3. **Preserve.** Before changing anything: note the time, export the relevant audit-log
   pages and log lines, take a database backup if data may have been altered. If an
   audit-log retention period is set, events older than it are already gone: act within
   it, and consider raising it during a long investigation.
4. **Contain** with the means above, starting with the narrowest that works (one token,
   one share, one member) and going to the session secret when the extent is unknown.
5. **Eradicate and recover.** Remove the cause (a credential, a plugin, a
   misconfiguration, a vulnerable version: upgrade to the fixed release under
   `docs/compliance/change-management-policy.md`), restore data where needed, and watch
   for recurrence.
6. **Communicate.** The role in the table decides who is told and when: affected
   customers, authorities where the law asks, the Tabayyun project if the software was at
   fault. `<<operator: templates>>`
7. **Review.** Within `<<operator: days>>` of closing: what happened, what worked, what
   changes. Changes go into the risk register (`docs/compliance/risk-assessment-policy.md`).
8. **Exercise** the process on the cadence above with a realistic case, for instance a
   leaked API token of an editor service account.

## Roles

| Role | Responsibility |
|---|---|
| Incident lead `<<operator>>` | Runs the incident, keeps the record, decides on containment |
| Installation operator | Logs, backups, secrets, host |
| Org owner or admin in Tabayyun | Members, tokens, shares, the audit log |
| Communications `<<operator>>` | Customers, authorities |
| The Tabayyun project | Fixes in the software; advisories; a first answer to a report within five working days (`SECURITY.md`) |

## Evidence

- Product: audit events of the containment steps (`member.removed`, `api_token.revoked`,
  `share.revoked`, `auth.session_revoked`), the events and log lines of the incident's
  time.
- Operator: incident records with times, decisions and notifications; post-incident
  reviews; exercise records.

## Known gaps

- The product raises no alert; detection depends on your monitoring
  (`docs/compliance/logging-and-monitoring-policy.md`).
- An admin cannot end one user's sessions without removing the member; the session secret
  ends everyone's.
- The project commits to a first answer to a vulnerability report, not to a time to fix.
- The project has no incident history of a production install to learn from: its own
  infrastructure is a staging install (`docs/adr/0016-staging-and-production-servers.md`).

## Review cadence

Yearly, after every incident of the two highest severities, and after each exercise.
`<<operator: review month>>`

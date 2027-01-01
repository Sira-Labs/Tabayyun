# Data retention and disposal policy

> Part of the Tabayyun SOC 2 readiness pack (`docs/compliance/README.md`). A template for
> an operator of a Tabayyun installation: it becomes a policy when your organisation fills in
> the marked fields and approves it. It is not a SOC 2 report and not legal advice, and no
> examination of Tabayyun or of an installation has taken place.

## Operator fill-ins

| Field | Value |
|---|---|
| Policy owner | `<<operator: role and name>>` |
| Approved by, on; next review | `<<operator: name, dates>>` |
| Audit-log retention | `<<operator: days; TABAYYUN_AUDIT_RETENTION_DAYS>>`, decided by `<<operator: name, date, reason>>` |
| Retention of findings, runs and series data | `<<operator: period, or "life of the contract">>` |
| Retention of application logs in the collector | `<<operator: days>>` |
| Retention of backups | `<<operator: e.g. daily for 30 days, monthly for 12 months>>` |
| Deadline to repair a failing audit purge | `<<operator: e.g. two working days>>` |
| Deadline to delete a customer's data at the end of a contract | `<<operator: days>>` |
| Who handles a deletion request | `<<operator: role>>` |
| How storage media are disposed of | `<<operator: provider's process, or your own>>` |

## Purpose

Data is kept as long as there is a reason and no longer, and when it goes it is gone from
every place it was kept, backups included.

## Scope

Everything the installation stores: the PostgreSQL database, the Parquet cache, files
written by publish targets, logs, backups, and the identity provider's records about the
installation's users.

## Rules

### What Tabayyun does today

Only the audit log has a retention period you can set. Everything else is kept until a
person deletes it, apart from a few housekeeping rules. The table is the complete list.

| Data | Where | Kept | Evidence |
|---|---|---|---|
| Audit events | `audit_events` | Forever by default. With `TABAYYUN_AUDIT_RETENTION_DAYS` between 90 and 3650: removed once a day when older than that, per org, with an event `audit.purged` saying how many | `api/src/tabayyun/services/admin/retention.py`, `api/src/tabayyun/jobs/tasks.py` (`purge_audit_events`), `api/tests/db/test_audit_retention.py` |
| Sessions | `sessions` | A user's ended and expired sessions are removed at their next sign-in | `api/src/tabayyun/auth/store.py` |
| Sign-ins in progress | `login_flows` | 10 minutes | `api/src/tabayyun/auth/store.py` |
| Rate-limit counters | `rate_limits` | One day | `api/src/tabayyun/services/rate_limits.py` |
| Connector fetch history | `source_fetches` | 30 days | `api/src/tabayyun/jobs/tasks.py` (`prune_source_fetches`) |
| Issues of a scheduled report | `report_issues` | The newest 30 per report | `api/src/tabayyun/services/reports.py` |
| API tokens, embed keys | `api_tokens`, `embed_keys` | Rows are kept after revocation so that the audit trail still names them; a revoked or expired token opens nothing | `api/src/tabayyun/services/api_tokens.py`, `api/src/tabayyun/services/embeds.py` |
| Shares | `shares` | Rows are kept; an ended share's token and password hashes are cleared | `api/src/tabayyun/services/shares.py` |
| Users | `users` | A removed member loses grants and sessions; the user row stays, because audit events refer to it | `api/src/tabayyun/services/admin/members.py` |
| Runs, findings, metrics, scores, corrections | PostgreSQL | Until deleted by hand; no schedule | `docs/security/asvs-l2-self-assessment.md` (G3) |
| Series samples | The Parquet cache (`TABAYYUN_CACHE_URL`) | Until deleted by hand. For an uploaded series the cache is the only copy; for a connector source it can be fetched again | `docs/architecture/03-system-architecture.md` ("Storage layout") |
| Connector credentials | `source_credentials`, encrypted | Until the source's credentials are removed or replaced | `api/src/tabayyun/secrets/__init__.py` |
| Application log | Standard output | Not kept by Tabayyun at all | `deploy/README.md` ("Logs") |
| Backups | Where you put them | The scripts rotate nothing | `docs/runbooks/backup-and-restore.md` ("Retention") |

How the audit-log purge is protected: the application's database login cannot delete from
the table; the purge runs through one database function that refuses to remove an event
younger than 90 days and only works on the org of the calling transaction; a setting below
90 stops the process at start (`docs/adr/0041-audit-events-leave-only-through-a-purge-function.md`,
migration `api/src/tabayyun/db/migrations/versions/0046_audit_retention.py`,
`api/tests/test_settings.py`).

### What the operator adds

1. **Decide and record the periods** in the table at the top. The audit log's period
   should cover at least your examination period and the time until its report, and
   whatever your contracts and the law ask for. A purge cannot be undone except from a
   backup.
2. **Set `TABAYYUN_AUDIT_RETENTION_DAYS`** on the worker (and the api, so both say the
   same) and check after a day that the worker logged `audit.purge_done`
   (`deploy/README.md`, "Audit log: retention and access reviews").
3. **Backups follow the same clock.** A purged event is still in every backup taken before
   the purge, and a backup holds events of every age up to the retention period on the day
   it was taken. An event can therefore outlive its period by as long as you keep backups:
   with 90 days of retention and backups kept for 30 days, up to 120 days, plus the day
   between two purges. That sum holds only while the purge runs: a purge that fails keeps
   events until it is repaired, for as long as that takes. Alert on `audit.purge_failed`
   (one org failed; `audit.purge_done` is still written) and on a day without
   `audit.purge_done` (`docs/compliance/logging-and-monitoring-policy.md`), set the deadline
   for the repair (table above), and add it. Promise the sum
   (retention, a day for the purge, the repair deadline, and the life of a backup), or
   keep backups short enough that the sum stays within what you promise; state the figure
   you chose, and that it is not kept while a failure stays unrepaired. Restoring an old backup
   brings old events back until the next purge, which runs only while a period is set. The
   sum assumes that no backup is taken in between: a backup of a freshly restored database
   would hold those events for its own life again. After a restore, back up only once the
   purge has run (`docs/runbooks/backup-and-restore.md`, step 5 of the restore); a backup
   taken earlier is deleted once it has. The sum is for normal operation and does not cover
   a restore: events a restore brought back stay in the live database until that purge
   completes, up to a day longer, or as long as its repair takes. Say so where you state
   the figure.
4. **Logs.** Set the collector's retention and the container runtime's rotation
   (`docs/compliance/logging-and-monitoring-policy.md`).
5. **Data without a product schedule** (findings, runs, series, the cache): if you promise
   a period, you delete by your own procedure, in the database and the cache bucket, and
   record it. `<<operator: procedure>>` There is no button for it today.
6. **End of a contract; deletion requests.** Remove the customer's members, revoke tokens
   and shares, delete their data by your procedure within the deadline above, and let the
   backups expire. For a single-tenant install, destroying the database volume, the cache
   bucket and the backups removes what Tabayyun itself stores. The deletion is complete
   only when the other copies named under Scope are gone too, each by its own procedure:
   what was published to targets outside Tabayyun, the collected application logs, and the
   customer's accounts at the identity provider.
7. **Personal data.** Email addresses, names, client addresses and user agents are in
   `users`, `sessions`, `audit_events` and the logs. A person's request for erasure meets
   the audit log's purpose of keeping who did what; decide the balance with your
   data-protection officer and write it here. `<<operator: decision>>`
8. **Media.** Disks, volumes and buckets that held the database, the cache or backups are
   wiped or destroyed by the process in the table above; encrypted volumes whose key is
   destroyed count where your policy says so.
9. **The identity provider** keeps its own user records and events; set its retention too
   (`deploy/keycloak/tabayyun-realm.json` sets events to 90 days).

## Roles

| Role | Responsibility |
|---|---|
| Policy owner `<<operator>>` | The periods and their reasons |
| Installation operator | The setting, backup rotation, log retention, media |
| Org owner | Requests to delete an org's data |
| Data-protection officer `<<operator>>` | Personal-data questions |

## Evidence

- Product: `audit.purged` events (how many, older than when, under which period); the
  worker's `audit.purge_done` lines; the setting in your deployment.
- Operator: the decision record, backup rotation configuration, deletion tickets with
  dates, disposal certificates.

## Known gaps

- No retention period for anything but the audit log, and no per-workspace setting
  (`docs/security/asvs-l2-self-assessment.md`, G3).
- Purged audit events are not archived before removal (out of scope of
  `docs/specs/094-soc2-readiness-pack.md`).
- No function that erases one person from the installation.
- Container-log retention is undecided for the project's own install and is yours to set
  on yours.
- The Parquet cache keeps deleted objects for as long as your bucket's versioning does.

## Review cadence

Yearly, when a contract or a law changes a period, and after any deletion that could not
be completed. `<<operator: review month>>`

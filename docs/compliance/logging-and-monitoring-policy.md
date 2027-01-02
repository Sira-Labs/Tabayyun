# Logging and monitoring policy

> Part of the Tabayyun SOC 2 readiness pack (`docs/compliance/README.md`). A template for
> an operator of a Tabayyun installation: it becomes a policy when your organisation fills in
> the marked fields and approves it. It is not a SOC 2 report and not legal advice, and no
> examination of Tabayyun or of an installation has taken place.

## Operator fill-ins

| Field | Value |
|---|---|
| Policy owner | `<<operator: role and name>>` |
| Approved by, on; next review | `<<operator: name, dates>>` |
| Audit-log retention | `<<operator: days; TABAYYUN_AUDIT_RETENTION_DAYS, 0 or 90 to 3650>>` |
| Log collector | `<<operator: product, where it runs>>` |
| Application-log retention in the collector | `<<operator: days>>` |
| Edge and proxy access-log retention | `<<operator: days>>` |
| Identity provider event retention | `<<operator: days; the realm template sets 90>>` |
| Who may read logs | `<<operator: roles>>` |
| Alert recipients and on-call hours | `<<operator: names, hours>>` |
| Audit-log review cadence and reviewer | `<<operator: e.g. monthly; name>>` |
| Time source of the hosts | `<<operator: NTP servers>>` |

## Purpose

What happened in the installation can be reconstructed: who did what, when, from where;
and events that may be an attack or a failure are noticed by a person in time to act.

## Scope

Three records, which differ in who keeps them:

| Record | Where it lives | Who keeps it |
|---|---|---|
| The audit log | The table `audit_events` in PostgreSQL | Tabayyun writes it; your database backup covers it; the retention period is your setting |
| The application log | Standard output of the api, the worker and the Flight service | Tabayyun writes the lines; collecting, keeping and protecting them is entirely yours |
| Everything else | The edge's access log, the identity provider's events, the host's and the database's logs | Yours |

## Rules

### What Tabayyun does

1. **Audit events** are written in the same transaction as the change they describe, with
   the actor, the client address, the user agent and the database's time (an event nobody
   signed in caused has no actor: a view of a share link, a failed sign-in, and
   `audit.purged` and, where licensing is on, `licence.changed`, which the database writes
   without address or agent either): changes to
   members, roles, teams, workspaces, invitations, sources and their credentials, suites,
   alert rules, reports, shares, publish targets, service accounts, API tokens and embed
   keys; every view of a share link; sign-ins, sign-outs, ended sessions, failed sign-ins
   and refused requests of a signed-in caller; exports and sign-offs of the access review;
   each purge of the log itself (`api/src/tabayyun/services/admin/audit.py`,
   `api/src/tabayyun/auth/events.py`, `api/tests/db/test_audit.py`,
   `api/tests/db/test_auth_audit.py`). The list of security events is in
   `docs/architecture/threat-model.md`, "Security events".
2. **The application cannot rewrite the audit log.** Its database login may insert and
   read; update, delete and truncate are revoked (migration
   `api/src/tabayyun/db/migrations/versions/0006_invitations_and_audit.py`). An event
   leaves the table only through the retention purge, which is off by default, never takes
   an event younger than 90 days, and writes an event `audit.purged` for what it removed
   (`docs/adr/0041-audit-events-leave-only-through-a-purge-function.md`,
   `api/tests/db/test_audit_retention.py`).
3. **No secret is in an audit event or a log line**: never a token, a password, a
   credential, a cookie, a header or a query string; a token is named by its id
   (`api/tests/test_share_log_redaction.py`, `api/tests/test_logging.py`).
4. **Log lines are structured**: with `TABAYYUN_ENV=prod` one JSON object per line with a
   UTC timestamp, level, event, service and the id of its request or job, which joins the
   api's lines to the jobs a request queued (`api/src/tabayyun/logs.py`,
   `api/src/tabayyun/request_log.py`, `deploy/README.md`, "Logs").
5. **The audit log is readable by admins only**: org admins for the org, workspace admins
   for their workspace, with a fresh passkey sign-in (`GET /api/admin/audit`,
   `api/src/tabayyun/routers/admin.py`; in the web app **Admin** → Audit log).
6. **Health** is one endpoint, `/healthz`, which also reports a database that does not
   answer (`api/tests/test_health.py`).

### What the operator adds

1. **Set the audit log's retention** to what your obligations ask for, at least as long as
   an examination period plus the time to the report. Record the value and who decided.
   With the default `0` every event is kept (`deploy/README.md`, "Audit log: retention
   and access reviews").
2. **Ship the application log off the host** to a collector that the installation's
   operators cannot silently edit, with the retention in the table above. Tabayyun ships
   nothing itself; the way is the container runtime's log driver (`deploy/README.md`,
   "Logs"; `deploy/caprover.md`, section 4b). Docker's default keeps lines on the host's
   disk without a limit until the container is removed.
3. **Treat logs as personal data**: lines and events name user ids and client addresses.
   Limit who reads them to the roles in the table above.
4. **Keep the other records**: the edge's access log (it holds share-link tokens in URLs:
   protect it like the database), the identity provider's user and admin events (on in the
   realm template `deploy/keycloak/tabayyun-realm.json` for 90 days; a realm imported
   from an older file has them off until set by hand, `deploy/caprover.md`, section 4a),
   the host's authentication log.
5. **Alert on at least these**, from your collector, to the recipients above:
   - a rise of `auth.sign_in_failed` or `auth.refused`;
   - any `db.rls_violation` (it is a bug or an attack, never routine);
   - `rate.limited` on the sign-in routes;
   - `run.crashed`, `audit.purge_failed`, and a worker whose log goes silent;
   - with a retention period set, a day without `audit.purge_done`: a purge that fails
     before it reaches the first org logs neither that line nor `audit.purge_failed`;
   - `/healthz` failing or degraded, a full disk, an expiring certificate.
6. **Review the audit log** on the cadence above: new owners and admins, new service
   accounts and tokens, new share links, role changes of the reviewer's own colleagues.
   Record that it was done.
7. **Synchronise clocks** of every host: audit events carry the database's time, log lines
   the container's.

## Roles

| Role | Responsibility |
|---|---|
| Policy owner `<<operator>>` | This policy; the retention decisions |
| Installation operator | The collector, the log driver, alerts, clock synchronisation |
| On-call `<<operator>>` | Reacts to alerts (`docs/compliance/incident-response-policy.md`) |
| Org owner and admins | The periodic review of the audit log |

## Evidence

- Product: the audit log itself; `audit.purged` events for what retention removed; the
  setting's value in your deployment.
- Operator: the collector's configuration and retention, alert rules and their history,
  records of the periodic review, the access list of the collector.

## Known gaps

- Nothing in the product ships logs, watches them or alerts
  (`docs/security/asvs-l2-self-assessment.md`, G4 and G9). Without your collector the
  application log is only as durable and as protected as the host.
- How long container logs are kept is undecided for the project's own install as well.
- The audit log has no export to another system (no webhook, no syslog), and a purged
  event is not archived first.
- Whoever holds the database owner login or root on the database host can change the
  audit log. Limit and record that access.
- Reads of data are not audit events: who viewed which series is in the access log line
  of the request, not in the audit log. A share link's views are the exception.
- No traces and no metrics endpoint (G5 of the self-assessment).

## Review cadence

Yearly, after an incident where a record was missing, and when the retention period
changes. `<<operator: review month>>`

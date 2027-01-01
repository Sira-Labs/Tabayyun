# ADR-0041: Audit events leave the log only through a purge function with a floor

- **Status:** Accepted
- **Date:** 2026-12-31
- **Deciders:** maintainers (standing decision on technical design); the retention story
  itself (S22-1) is the owner's

## Context

Since spec 014 the audit log has been append-only in a strict sense: migration 0006 revokes
`UPDATE`, `DELETE` and `TRUNCATE` on `audit_events` from the application's role, and no code
path removes an event. The threat model, the ASVS self-assessment and the security baseline
all say so, and they also list the other side of it as a gap (G3): nothing is ever deleted,
so personal data in the log (who, from which address) is kept without limit, and an operator
who must state a retention period cannot keep to one.

Spec 094 gives the log a retention period (`TABAYYUN_AUDIT_RETENTION_DAYS`). Something has
to delete rows, and the application's role cannot. What had to be decided:

1. **Who deletes.** The purge runs in the worker, as the application's login.
2. **How a mistake or an attacker is kept from emptying the log.** A setting can be typed
   wrong; a compromised worker can call whatever the application's role may call.
3. **How the purge meets row-level security.** RLS is enabled, not forced, on tenant tables
   (migration 0004, ADR-0007): the tables' owner is not held to the policies.

## Decision

- **The application's role still has no `DELETE` on `audit_events`.** Nothing is granted on
  the table.
- **One database function removes events**: `tabayyun_purge_audit_events(p_org uuid,
  p_before timestamptz) returns bigint` (migration 0046). It is `SECURITY DEFINER`, owned
  by the role that runs migrations, with `search_path` pinned to `public, pg_temp`;
  `EXECUTE` is revoked from `PUBLIC` and granted to the application's role. It takes values,
  never SQL text.
- **The floor is in the function.** It raises when `p_before` is later than `now() - 90
  days`. No caller, whatever the setting or its intent, can remove an event younger than 90
  days through it. The setting has the same floor (0, or 90 to 3650) so that a wrong value
  stops the process at start instead of failing every night.
- **The function names its tenant twice.** As the owner's function it runs past row-level
  security, so it filters `org_id = p_org` itself, and it raises unless `p_org` equals the
  caller's tenant context (`app.org_id`). A transaction in one org's context cannot purge
  another's events, and one without an org can purge none. The application sets that
  context itself, so this keeps a wrong call from reaching the wrong org; it is no bound
  on a login that was taken over (see Consequences).
- **Both sides of the floor are the database's clock.** The job computes the cutoff in SQL
  (`now() - make_interval(days => …)`) in the transaction that calls the function, so a
  worker whose clock runs ahead cannot push a 90-day retention under the floor.
- **A purge leaves a trace in the log it purges, and the function writes it.** When it
  removed any event, the function inserts `audit.purged` for that org (the system as actor;
  how many, older than when, and the days between that cutoff and now) in the same
  statement. A caller cannot remove events and skip the trace, and the two cannot commit
  apart. That event is kept and purged like any other, and the next purge's own event
  says so again.
- **The default is off.** With the setting at 0 the job makes no query and the log is as
  append-only as before.
- A second function, `tabayyun_orgs_with_audit_before(p_before)`, names the orgs that have
  something to purge. The job is the kind that crosses orgs to find its work and then acts
  inside each org's context, as the threshold suggestions do (migration 0023).

"Append-only" in the documents now means: the application can add and read events and can
change none; events leave only by age, through this function, when the operator set a
period.

## Alternatives considered

| Option | Pros | Cons | Why not now |
|---|---|---|---|
| Grant `DELETE` on `audit_events` to the application's role and delete in the service | no function; plain SQLAlchemy | every code path and every SQL injection in the application could then delete any event of its org, of any age; the floor would be a line of Python | the revocation of 0006 is the property the security documents rest on |
| A separate database login for the purge, with `DELETE` | the api's login keeps nothing | a third login to provision, rotate and document on every install path; the worker that holds it can still delete anything; the floor is again in the caller | a function gives the narrower right: one statement with a floor |
| Partition `audit_events` by month and drop old partitions | removal is cheap and leaves no bloat | retention would be per install, not per org, and whole months; a migration that rewrites an existing table; dropping a partition is DDL, which the application's role must not have | the volumes here (events of people's actions) do not need it |
| Let the operator run a script as the owner | no new right inside the application | no install path has a place for scheduled owner scripts; what a person runs by hand is forgotten or run with the wrong date; no `audit.purged` event unless the script writes it | a control that depends on a cron job outside the product is hard to show evidence for |
| Archive events to object storage before removing them | nothing is ever lost | a second store with its own access control, retention and encryption to design; the purpose of a retention period is that data goes | out of scope of spec 094; a follow-up |
| No floor in the database, only in the settings | simpler function | a compromised worker calls the function with tomorrow's date and the log is empty | the floor is the point of the function |
| A floor that is a setting of the database | operators with a legal need below 90 days could lower it | one more thing to get wrong; 90 days is short enough for every retention rule we know of that also wants an audit trail | can be revisited with evidence |

## Consequences

- The sentence "the audit log is append-only for the application" stays true for change and
  for direct deletion, and gains a qualifier wherever it is written: `threat-model.md`,
  `docs/security/asvs-l2-self-assessment.md`, `docs/frontend/02-security-baseline.md`,
  `deploy/README.md`.
- The tenant check guards against mistakes, not against a compromised application login.
  The application sets `app.org_id` itself (row-level security rests on the same setting,
  ADR-0007), so whoever holds that login can name any org's context in turn and remove
  **any org's events older than 90 days**, whatever the retention setting says: the
  function does not read the setting, only the job does. What the database does enforce
  against that login: nothing younger than 90 days goes, and every removal writes
  `audit.purged` in that org, which the login can neither change nor delete while it is
  younger than 90 days. An operator who must rule even that out keeps backups for as long
  as the evidence is needed, or ships the audit log elsewhere (not built: gap G4).
- An operator who sets a period loses events for good unless a backup holds them. The
  deploy guide and the retention policy say so.
- The `auth.refused` limiter and the attestation rule of spec 094 read recent events only
  (a minute, 30 days), so a purge at 90 days or more cannot change their answers.
- A restore of an older backup brings purged events back until the next nightly run.
- The downgrade drops both functions; from there down nothing removes an event again.
- The owner of the database and the host's root could always edit the log; this ADR
  changes nothing there.

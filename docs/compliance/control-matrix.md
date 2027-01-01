# Control matrix

Part of the readiness pack (`docs/compliance/README.md`): preparation material, not a SOC 2
report and not legal advice. No examination of Tabayyun or of an installation has taken
place.

One row per criterion of the 2017 Trust Services Criteria (points of focus revised 2022):
the common criteria (Security), then Availability and Confidentiality where the product has
something to say. The topic of each criterion is given in our words, not quoted; read the
criterion's own text in the AICPA's publication.

How to read a row:

- **Carried by** is `product` (the software does it and the evidence is in this
  repository), `operator` (your organisation does it and holds the evidence), or `both`
  (the software offers it; you configure, run or use it). No row is `product` alone: a
  control the software carries still needs an installation that is configured and run, and
  a person who can show it.
- **Evidence** for the product is a file, a route, a setting or a test. Paths are from the
  repository root; a test is `file::name`, and those under `api/tests/db/` need a
  PostgreSQL (`CONTRIBUTING.md`). Evidence for the operator is named as the kind of record
  to keep.
- **Gap** is what is missing today. An empty cell means nothing known is missing in the
  product's part; it says nothing about yours.

`<<operator: …>>` marks what only you can fill in.

## CC1 Control environment

| Criterion | Topic | Control | Carried by | Evidence | Gap |
|---|---|---|---|---|---|
| CC1.1 | Commitment to integrity and ethical values | A code of conduct that staff acknowledge; for contributors to the software, the project's own | operator | `<<operator: code of conduct, acknowledgements>>`. The project's: `CODE_OF_CONDUCT.md` | The project's code of conduct binds contributors, not your staff |
| CC1.2 | Oversight by a board or equivalent, independent of management | A body that reviews security and control reports | operator | `<<operator: charter, minutes>>` | Nothing in the product |
| CC1.3 | Structures, reporting lines, authorities and responsibilities | Named roles for security, operations and the installation; in the product, the roles a person can hold | both | `<<operator: organisation chart, role descriptions>>`. Product roles: `docs/architecture/04-authz-and-sharing.md`, `api/src/tabayyun/authz/roles.py` | |
| CC1.4 | Attracting, developing and keeping competent people | Hiring checks, onboarding, security training | operator | `<<operator: training records>>` | Nothing in the product |
| CC1.5 | Holding people accountable for their control duties | Duties in role descriptions and reviews; in the product, every change names who made it | both | `<<operator: performance process>>`. Audit events with actor, address and agent: `api/src/tabayyun/services/admin/audit.py`, `api/tests/db/test_audit.py::test_an_event_records_actor_ip_and_agent` | |

## CC2 Communication and information

| Criterion | Topic | Control | Carried by | Evidence | Gap |
|---|---|---|---|---|---|
| CC2.1 | Relevant, quality information to support internal control | The audit log and the structured application log as sources; the access-review export with a hash | both | `GET /api/admin/audit` (`api/src/tabayyun/routers/admin.py`), `GET /api/admin/access-review` (`api/src/tabayyun/services/admin/access_review.py`), log format in `api/src/tabayyun/logs.py`; `docs/compliance/logging-and-monitoring-policy.md` | The audit log has no export to another system |
| CC2.2 | Internal communication of objectives and responsibilities | Policies published to staff; changes of the software described in a changelog and release notes | both | `<<operator: policy distribution, acknowledgements>>`. `CHANGELOG.md`, `docs/adr/` (decisions), `docs/specs/` (what each feature does) | |
| CC2.3 | Communication with external parties | A way for outsiders to report a security problem; terms and notices to your customers | both | `SECURITY.md` (private reporting, first answer within five working days). `<<operator: customer contracts, status page, contact>>` | The project commits to no fix time by severity (`docs/security/asvs-l2-self-assessment.md`, G19) |

## CC3 Risk assessment

| Criterion | Topic | Control | Carried by | Evidence | Gap |
|---|---|---|---|---|---|
| CC3.1 | Objectives clear enough to identify risks against | Your service commitments and system requirements, written down | operator | `<<operator: service description, commitments>>` | Nothing in the product |
| CC3.2 | Identifying and analysing risks | A risk register reviewed on a schedule; for the software, a threat model | both | `docs/compliance/risk-assessment-policy.md`, `<<operator: risk register>>`. `docs/architecture/threat-model.md` (STRIDE per component, operator assumptions A1 to A9, residual risks) | The threat model covers the software, not your organisation |
| CC3.3 | Considering fraud | Fraud scenarios in the risk register; in the product, admin actions need a fresh passkey sign-in and are logged | both | `<<operator: register entries>>`. `api/src/tabayyun/routers/admin.py` (the gate), `api/tests/db/test_admin_gate.py` | No separation of duties inside the product: an org owner can grant themselves any role (it is logged) |
| CC3.4 | Changes that could affect internal control | Reviewing the register on significant change; for the software, an ADR for every design deviation and a threat-model review per minor release | both | `<<operator: change triggers>>`. `CONTRIBUTING.md` ("Design first"), `docs/adr/0000-adr-template.md`, `docs/architecture/threat-model.md` | |

## CC4 Monitoring activities

| Criterion | Topic | Control | Carried by | Evidence | Gap |
|---|---|---|---|---|---|
| CC4.1 | Ongoing and separate evaluations of controls | Internal reviews of your controls; for the software, a self-assessment against OWASP ASVS and automated tests on every change | both | `<<operator: internal audit plan and results>>`. `docs/security/asvs-l2-self-assessment.md`, `.github/workflows/ci.yml` | The self-assessment is the project's own. No penetration test by an outside party has been done (`docs/security/pentest-prep.md`) |
| CC4.2 | Communicating deficiencies to those who must act | A findings log with owners and dates; for the software, a gap list with where each gap closes | both | `<<operator: findings log>>`. Gaps G1 to G24 in `docs/security/asvs-l2-self-assessment.md`, the backlog in `TASKS.md` | |

## CC5 Control activities

| Criterion | Topic | Control | Carried by | Evidence | Gap |
|---|---|---|---|---|---|
| CC5.1 | Selecting control activities that reduce risk | Controls chosen from the risk register | operator | `<<operator: register with controls>>`; this matrix as a starting list | |
| CC5.2 | General controls over technology | Access control, change management, operations and backup as described in the policies | both | `docs/compliance/access-control-policy.md`, `docs/compliance/change-management-policy.md`, `docs/compliance/backup-and-recovery-policy.md` | See the rows of CC6 to CC9 |
| CC5.3 | Deploying controls through policies and procedures | Adopted policies with owners and review dates | operator | `<<operator: approved policies>>`; the templates in `docs/compliance/` | A template is not an adopted policy |

## CC6 Logical and physical access

| Criterion | Topic | Control | Carried by | Evidence | Gap |
|---|---|---|---|---|---|
| CC6.1 | Logical access security over protected assets | Sign-in through an OpenID Connect identity provider; server-side sessions; deny-by-default authorisation in one place; row-level security in PostgreSQL on every tenant table with an application login that does not own the tables; connector credentials encrypted with AES-256-GCM; tokens stored as keyed hashes | both | `api/src/tabayyun/auth/oidc.py`, `api/src/tabayyun/auth/store.py`, `api/src/tabayyun/authz/policy.py`, `docs/adr/0007-rbac-in-postgres-with-rls.md`, `api/tests/db/test_rls.py`, `api/tests/db/test_app_role.py`, `api/src/tabayyun/secrets/__init__.py`. Operator: the identity provider, `TABAYYUN_SESSION_SECRET`, `TABAYYUN_MASTER_KEY`, the database logins (`deploy/caprover.md`) | No second factor enforced for ordinary users (G2). Disk and bucket encryption are the operator's |
| CC6.2 | Registering and authorising users before access; removing access | Invitation by an org admin, bound to an email and expiring; access only after a verified sign-in with that email; removal of a member ends their grants and sessions; API tokens expire and can be revoked | both | `api/src/tabayyun/services/admin/invitations.py`, `api/src/tabayyun/services/admin/members.py`, `api/tests/db/test_accept_invitations.py`, `api/tests/db/test_admin_members.py`, `api/src/tabayyun/services/api_tokens.py`. Operator: joiner and leaver process, the identity provider's accounts | An account disabled at the identity provider can no longer sign in, but its membership rows stay until an admin removes the member |
| CC6.3 | Access by role, least privilege, changes on role change, periodic review | Org roles (owner, admin, member) and workspace roles (admin, editor, viewer), directly or through teams; API tokens limited to viewer or editor of one workspace; an access-review export and a recorded sign-off | both | `api/src/tabayyun/authz/roles.py`, `docs/adr/0034-api-tokens-act-as-service-accounts.md`, `GET /api/admin/access-review` and `POST /api/admin/access-review/attestations` (`api/src/tabayyun/routers/admin.py`), `api/tests/db/test_access_review.py`, `docs/compliance/access-review-procedure.md` | The review is not scheduled or reminded by the product. No separation of duties between org admins |
| CC6.4 | Physical access to facilities and media | Data-centre controls of your hosting provider; office and device controls | operator | `<<operator: provider's assurance report, office policy>>` | Nothing in the product: it is software you host |
| CC6.5 | Disposing of data and equipment so that data cannot be recovered | Purge of audit events past the retention period; ended shares and revoked tokens lose their hashes or stop working at once; media disposal by the host | both | `TABAYYUN_AUDIT_RETENTION_DAYS`, `api/src/tabayyun/services/admin/retention.py`, `api/tests/db/test_audit_retention.py`; `docs/compliance/data-retention-and-disposal-policy.md`. Operator: disk, bucket and backup disposal | Only the audit log has a retention period (G3). A purged event stays in older backups until they expire |
| CC6.6 | Protection against threats from outside the system boundary | One edge that serves HTTPS; request-size limits, a CSRF guard and rate limits in front of every route; connectors may only reach allowed networks; no CORS | both | `deploy/caddy/Caddyfile`, `api/src/tabayyun/body_limit.py`, `api/src/tabayyun/auth/csrf.py`, `api/src/tabayyun/services/rate_limits.py`, `api/tests/test_net_policy.py`, `api/tests/test_edge_headers.py`. Operator: firewall, TLS certificate, `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS` | TLS versions of a live host were not scanned (G14). Uploads, runs and exports have no per-tenant limit (G6) |
| CC6.7 | Protecting information in transit, in movement and on removal | HTTPS at the edge with HSTS; TLS verified to historians; downloads and exports need a role; share links are scoped, expiring, revocable and may carry a password; every link view is logged | both | `deploy/caddy/Caddyfile`, `docs/adr/0020-shares-have-their-own-door.md`, `api/tests/db/test_shares.py`, `api/tests/db/test_export.py`. Operator: TLS between your proxy and the edge, encrypted backups in transit | Traffic between api, worker and database is not encrypted on the private network (threat model, A3). A share link's token is in its URL |
| CC6.8 | Preventing and detecting unauthorised or malicious software | Locked dependencies; vulnerability and licence audits on every pull request and weekly; a seven-day cooldown on dependency updates; images scanned, signed and attested before they are tagged; operator-installed plugin checks run in a sandbox; user SQL runs in a child process without the api's environment | both | `.github/workflows/ci.yml`, `.github/workflows/audit.yml`, `.github/dependabot.yml`, `core/deny.toml`, `.github/workflows/release.yml`, `docs/adr/0025-plugin-sandbox-without-privileges.md`, `docs/adr/0040-explorer-sql-runs-in-a-child-process.md`. Operator: verify an image before an upgrade (`deploy/README.md`, "Verifying an image"), host hardening | The Explorer's child process has no kernel sandbox. No secret scanner runs in CI. Four of the six workflows name actions by tag, not by commit (G21) |

## CC7 System operations

| Criterion | Topic | Control | Carried by | Evidence | Gap |
|---|---|---|---|---|---|
| CC7.1 | Detecting configuration changes and new vulnerabilities | Weekly dependency audits; the version an install runs is readable; the process refuses to start with placeholder secrets or an owner database login in production | both | `.github/workflows/audit.yml`, `GET /api/version`, `api/src/tabayyun/settings.py` (`require_secrets_in_prod`), `api/tests/db/test_app_role.py`. Operator: host and image vulnerability scanning, configuration baselines | The weekly audit covers the repository's lock files, not your running install |
| CC7.2 | Monitoring for anomalies that may be security events | Security events recorded as audit events and structured log lines with a request id | both | The "Security events" list in `docs/architecture/threat-model.md`, `api/src/tabayyun/auth/events.py`, `api/tests/db/test_auth_audit.py`, `deploy/README.md` ("Logs"). Operator: a log collector, alerts, somebody who reads them | Nothing watches the events and nothing alerts (G9). Nothing ships the log off the host (G4) |
| CC7.3 | Evaluating events to decide whether they are incidents | Triage rules and severity levels | operator | `docs/compliance/incident-response-policy.md`, `<<operator: incident log>>` | Nothing in the product beyond the records |
| CC7.4 | Responding to incidents: contain, remediate, communicate | An incident process with roles; in the product, the means to contain: revoke a token or share, remove a member, end sessions, rotate secrets | both | `docs/compliance/incident-response-policy.md`. `api/src/tabayyun/services/api_tokens.py`, `api/src/tabayyun/services/shares.py`, `api/src/tabayyun/services/admin/members.py`, `deploy/caprover.md` ("Connector credentials: rotating the master key") | No "sign this user out" without removing them (G22) |
| CC7.5 | Recovering from incidents and learning from them | Restore from backup; a review after each incident | both | `docs/runbooks/backup-and-restore.md`, `deploy/backup/restore.sh`. Operator: `<<operator: post-incident reviews>>` | The restore was rehearsed on a local server only (the runbook's "Not rehearsed" list) |

## CC8 Change management

| Criterion | Topic | Control | Carried by | Evidence | Gap |
|---|---|---|---|---|---|
| CC8.1 | Authorising, designing, testing, approving and implementing changes | For the software: a written spec before code, a pull request with CI and an automated review as required checks, a build that is scanned and signed once and promoted by digest, production behind a named approver. For your install: you decide which release you run and when | both | `CONTRIBUTING.md`, `.github/rulesets/protect-main.json`, `.github/workflows/ci.yml`, `.github/workflows/release.yml`, `.github/workflows/promote.yml`, `docs/adr/0016-staging-and-production-servers.md`, `docs/adr/0017-auto-merge-releases-and-reviews.md`, schema migrations in `api/src/tabayyun/db/migrations/versions/`. `docs/compliance/change-management-policy.md` | Pull requests of the project merge without a person reading the diff (ADR-0017); the review is automated. Whether the ruleset is active is a repository setting |

## CC9 Risk mitigation

| Criterion | Topic | Control | Carried by | Evidence | Gap |
|---|---|---|---|---|---|
| CC9.1 | Mitigating risks of business disruption | Backups, a restore procedure, an install path without network access; your continuity plan and insurance | both | `docs/runbooks/backup-and-restore.md`, `docs/runbooks/air-gapped-install.md`, `docs/compliance/backup-and-recovery-policy.md`. Operator: `<<operator: continuity plan>>` | |
| CC9.2 | Managing risks from vendors and business partners | A vendor list with reviews; for the software, the third parties it can talk to are listed and each is optional or replaceable | both | `docs/compliance/vendor-management-policy.md`, `<<operator: vendor register, assurance reports>>`. Dependencies: `api/uv.lock`, `web/pnpm-lock.yaml`, `core/Cargo.lock`; licences: `core/deny.toml`, `NOTICE` | No licence gate for the Python lock file (G18) |

## A1 Availability

| Criterion | Topic | Control | Carried by | Evidence | Gap |
|---|---|---|---|---|---|
| A1.1 | Monitoring and managing capacity | Bounds per request and per job; a health endpoint; workers that scale out | both | `/healthz` (`api/tests/test_health.py`), the row and time limits in `api/src/tabayyun/settings.py`, `deploy/README.md` ("Worker"), `docs/performance.md`. Operator: host metrics, capacity planning | No metrics endpoint and no traces (G5). No per-tenant quotas (G6) |
| A1.2 | Environmental protection, backup and recovery infrastructure | Backup and restore scripts with checksums; the hosting provider's environment | both | `deploy/backup/backup.sh`, `deploy/backup/restore.sh`, `api/tests/test_deploy_scripts.py`. Operator: schedule, off-host encrypted storage, provider's assurance report | The scripts schedule, rotate and encrypt nothing. The project's planned production backups are not built (`deploy/caprover.md`, section 7) |
| A1.3 | Testing the recovery plan | A restore drill on a schedule, with the time it took | operator | `<<operator: drill records>>`; the steps in `docs/runbooks/backup-and-restore.md` | The project's own rehearsal did not cover a fresh server, compose mode or TimescaleDB |

## C1 Confidentiality

| Criterion | Topic | Control | Carried by | Evidence | Gap |
|---|---|---|---|---|---|
| C1.1 | Identifying and protecting confidential information | A data classification with the protection per class; tenant isolation; secrets never returned by the API or written to a log | both | The classification table in `docs/architecture/threat-model.md`, `api/tests/db/test_rls.py`, `api/tests/test_share_log_redaction.py`, `api/tests/db/test_access_review.py::test_no_secret_in_either_format`. Operator: your own classification and handling rules | The Parquet cache has no tenant prefix in its paths; isolation rests on the api, not on the store |
| C1.2 | Disposing of confidential information | Retention periods and deletion on request; in the product, the audit-log purge | both | `docs/compliance/data-retention-and-disposal-policy.md`, `TABAYYUN_AUDIT_RETENTION_DAYS`, migration `api/src/tabayyun/db/migrations/versions/0046_audit_retention.py`. Operator: deletion requests, backups, the cache bucket | No scheduled deletion of findings, uploads, series data or the cache (G3) |

# Information security policy

> Part of the Tabayyun SOC 2 readiness pack (`docs/compliance/README.md`). A template for
> an operator of a Tabayyun installation: it becomes a policy when your organisation fills in
> the marked fields and approves it. It is not a SOC 2 report and not legal advice, and no
> examination of Tabayyun or of an installation has taken place.

## Operator fill-ins

| Field | Value |
|---|---|
| Organisation | `<<operator: legal name>>` |
| Policy owner | `<<operator: role and name>>` |
| Approved by, on | `<<operator: name, date>>` |
| Effective from; next review | `<<operator: dates>>` |
| Installation in scope | `<<operator: URL, hosting provider, region>>` |
| Tabayyun version in scope | `<<operator: version and commit from GET /api/version>>` |
| Security contact | `<<operator: address>>` |
| Criteria in scope | `<<operator: Security; Availability and Confidentiality if chosen>>` |

## Purpose

To state what your organisation protects when it runs Tabayyun, who is responsible, and
which policies carry the detail. Tabayyun holds operational time series of industrial
sites, findings about their quality, corrections, and the credentials of the historians it
reads from; a loss of confidentiality, integrity or availability of any of these is what
this policy is about.

## Scope

- The Tabayyun installation named above: the web app, the api, the workers, the PostgreSQL
  database, the Parquet cache, the identity provider it signs in through, and the hosts and
  networks they run on (`docs/architecture/03-system-architecture.md`).
- Everyone who administers it or holds a role in it, and every program that holds an API
  token.
- Not in scope: the historians and other sources Tabayyun reads from, except the
  credentials it stores for them and the network path to them.

## Rules

### What Tabayyun does

1. **Access is denied unless a rule grants it.** Every request is authorised in one place,
   and PostgreSQL enforces the tenant boundary a second time with row-level security
   (`api/src/tabayyun/authz/policy.py`, `docs/adr/0007-rbac-in-postgres-with-rls.md`,
   `api/tests/db/test_rls.py`).
2. **Changes are recorded.** Changes to membership, roles, sources, credentials, shares,
   tokens and suites, and sign-ins, sign-outs and refused requests, are audit events with
   actor, address and time (`api/src/tabayyun/services/admin/audit.py`,
   `docs/architecture/threat-model.md`, "Security events").
3. **Secrets are not kept readable.** Connector credentials are encrypted with a master key
   from the environment; session, API and share tokens are stored as keyed hashes; no
   secret is in the repository, and production refuses placeholder secrets
   (`api/src/tabayyun/secrets/__init__.py`, `api/src/tabayyun/settings.py`,
   `api/tests/test_settings.py`).
4. **Raw data is never overwritten.** Corrections are versioned layers beside the raw
   series (`docs/adr/0010-corrections-as-versioned-layers.md`).
5. **The software's security posture is written down**, gaps included:
   `docs/architecture/threat-model.md`, `docs/security/asvs-l2-self-assessment.md`,
   `docs/frontend/02-security-baseline.md`.

### What the operator adds

1. Name an owner for information security and for each policy of this pack, and approve
   the policies. `<<operator: owners>>`
2. Meet the threat model's operator assumptions A1 to A9 (TLS at the edge, generated
   secrets kept off the host, a private network, restricted egress, encrypted and backed-up
   storage, a patched host, a protected identity provider, synchronised clocks, trusted
   admins): `docs/architecture/threat-model.md`, "What an operator must provide".
3. Require a second factor for every user at the identity provider. Tabayyun asks for a
   passkey only on its admin routes. `<<operator: identity provider setting>>`
4. Train the people who administer the installation, and have them acknowledge these
   policies. `<<operator: training cadence>>`
5. Classify the data you load. The product's classification is a starting point
   (`docs/architecture/threat-model.md`, the classification table); your contracts may
   ask for more.
6. Handle exceptions in writing: who asked, why, until when, who approved.
   `<<operator: exception register>>`

## The policies under this one

| Topic | Policy |
|---|---|
| Accounts, roles, tokens, shares, reviews | `docs/compliance/access-control-policy.md`, `docs/compliance/access-review-procedure.md` |
| Changes to the installation and the software | `docs/compliance/change-management-policy.md`, `docs/compliance/secure-development-policy.md` |
| Logs and what is watched | `docs/compliance/logging-and-monitoring-policy.md` |
| Incidents | `docs/compliance/incident-response-policy.md` |
| Retention and deletion | `docs/compliance/data-retention-and-disposal-policy.md` |
| Backups and recovery | `docs/compliance/backup-and-recovery-policy.md` |
| Third parties | `docs/compliance/vendor-management-policy.md` |
| Risks | `docs/compliance/risk-assessment-policy.md` |

## Roles

| Role | Responsibility |
|---|---|
| Policy owner `<<operator>>` | Keeps this policy current, reports on it to management |
| Installation operator `<<operator>>` | Host, network, secrets, upgrades, backups, log collection |
| Org owner and org admins in Tabayyun | Members, roles, workspaces, the access review (`docs/architecture/04-authz-and-sharing.md`) |
| Workspace admins in Tabayyun | Sources and their credentials, shares, service accounts and tokens of their workspace |
| Every user | Their own sign-in, reporting what looks wrong |
| The Tabayyun project | The software and its documents; vulnerability reports through `SECURITY.md` |

## Evidence

- Product: the files named above at the version you run; the audit log (**Admin** → Audit
  log, `GET /api/admin/audit`).
- Operator: the approved policy, acknowledgements, the exception register, training
  records, the filled-in control matrix (`docs/compliance/control-matrix.md`).

## Known gaps

No penetration test by an outside party has been done on the software, and the
self-assessment is the project's own (`docs/security/pentest-prep.md`). The list of
product gaps is in `docs/compliance/README.md`.

## Review cadence

At least once a year, after a security incident, and when the installation changes shape
(a new hosting provider, a new identity provider, a new category of data).
`<<operator: review month>>`

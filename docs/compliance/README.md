# SOC 2 readiness pack

For an operator who runs Tabayyun for their own organisation or for customers and prepares
a SOC 2 examination of that installation (spec 094).

## What this is, and what it is not

- It is **readiness material**: policy documents written for this product, a control matrix
  that maps the Trust Services Criteria to what the software does, and a procedure for the
  quarterly access review that the software supports.
- It is **not a SOC 2 report**. No examination of Tabayyun, of the project's own
  infrastructure or of any installation has taken place, and no document here says
  otherwise. A SOC 2 report is written by an independent CPA firm about one organisation's
  system over a period; software cannot hold one, and this repository does not.
- It is **not legal advice**, and not accounting or audit advice. Which criteria are in
  scope, how a control must be worded and what evidence is enough are decided by your
  organisation with its auditor and counsel.
- The policies are **templates until you adopt them**. A policy counts once a named person
  in your organisation has filled in the marked fields, approved it, told the people it
  binds, and can show that it is followed.

The criteria are those of the 2017 Trust Services Criteria (with the points of focus revised
in 2022): the common criteria CC1.1 to CC9.2 for Security, and the Availability (A1) and
Confidentiality (C1) criteria where the product has something to say. Processing Integrity
and Privacy are not covered. The criteria are named here by number and topic in our own
words; read their text in the AICPA's publication.

## Who owns what

| Party | Owns |
|---|---|
| The project (this repository) | What the software does and how it is built: access control, the audit log, encryption of stored credentials, the build and release pipeline, the documents under `docs/`. Evidence: files, routes, settings and tests in this repository. |
| The operator (you) | Everything about your organisation and your installation: people, approvals, training, the host, the network, the identity provider, secrets, backups, log collection, monitoring, incident handling, vendors, and the decision how long to keep what. Evidence: your own records. |
| Both | Controls the software offers and you must switch on, configure or use: the retention period of the audit log, the quarterly access review, backups with the shipped scripts, image verification before an upgrade. |

Most of the criteria of CC1 to CC5 (governance, communication, risk assessment, monitoring
of controls) are about your organisation, and no software can meet them for you. The
matrix says so row by row rather than filling the cells.

## How to use it

1. Read `control-matrix.md`. For each row marked operator or both, decide who in your
   organisation carries it.
2. Copy the policies into your own document system (or keep them in a fork), and fill in
   every field marked `<<operator: …>>`. The table at the top of each policy lists them.
   Delete what does not apply to you, and say why.
3. Set what the policies name: `TABAYYUN_AUDIT_RETENTION_DAYS`, backups, the log driver,
   the identity provider's settings (`deploy/README.md`, `deploy/caprover.md`).
4. Run the first access review with `access-review-procedure.md`, and put the next one in a
   calendar.
5. Keep the evidence where your auditor can read it. The product's part is in the audit log
   (**Admin** → Audit log) and in this repository at the version you run
   (`GET /api/version` names it).

## The documents

| Document | What it covers |
|---|---|
| `docs/compliance/control-matrix.md` | One row per criterion: the control, who carries it, the evidence, the gap |
| `docs/compliance/information-security-policy.md` | The frame: objectives, roles, the other policies |
| `docs/compliance/access-control-policy.md` | Accounts, roles, service accounts and tokens, shares, reviews |
| `docs/compliance/change-management-policy.md` | How a change reaches an installation |
| `docs/compliance/secure-development-policy.md` | How the software is written, tested and built |
| `docs/compliance/logging-and-monitoring-policy.md` | The audit log, the application log, what to watch |
| `docs/compliance/incident-response-policy.md` | Detect, contain, recover, learn |
| `docs/compliance/data-retention-and-disposal-policy.md` | How long each kind of data is kept and how it goes |
| `docs/compliance/backup-and-recovery-policy.md` | Backups, restore drills, recovery objectives |
| `docs/compliance/vendor-management-policy.md` | Sub-processors and third-party software |
| `docs/compliance/risk-assessment-policy.md` | How risks are found, rated and treated |
| `docs/compliance/access-review-procedure.md` | The quarterly review, step by step |

## Known gaps of the product

Stated once here, and again where they matter. None of them is hidden by a policy.

| Gap | Where it is tracked |
|---|---|
| No penetration test by an outside party has been done | `docs/security/pentest-prep.md`, `SECURITY.md` |
| No second factor is enforced for ordinary users; only the admin routes need a passkey | `docs/security/asvs-l2-self-assessment.md` (G2) |
| The Explorer's query process has no kernel sandbox around it | `docs/adr/0040-explorer-sql-runs-in-a-child-process.md` |
| Container logs: nothing ships them off the host, and how long they are kept is undecided | `docs/security/asvs-l2-self-assessment.md` (G4), `deploy/README.md` ("Logs") |
| The audit log has no export to another system, and purged events are not archived first | `docs/specs/094-soc2-readiness-pack.md` (out of scope), `docs/adr/0041-audit-events-leave-only-through-a-purge-function.md` |
| Retention exists for the audit log only; findings, uploads, the cache and series data are kept until somebody deletes them | `docs/security/asvs-l2-self-assessment.md` (G3) |
| The project's own infrastructure is a staging install; a production install with backups, monitoring and its own identity provider is not built | `docs/adr/0016-staging-and-production-servers.md`, `deploy/caprover.md` (section 7) |
| Whether branch protection is active on the project's repository cannot be read from the repository; the ruleset files are the definition | `CONTRIBUTING.md` ("Repository settings") |
| No alerting on security events; nothing watches the log lines | `docs/security/asvs-l2-self-assessment.md` (G9) |
| No reminder for the quarterly review; the calendar is yours | `docs/specs/094-soc2-readiness-pack.md` (out of scope) |

## Review cadence

| What | When | Who |
|---|---|---|
| This pack against the code | At each minor release, with the threat model (`docs/architecture/threat-model.md`) | The project |
| Your adopted policies | At least once a year, and after an incident or a change of the installation's shape | `<<operator: policy owner>>` |
| The access review | Every quarter (`access-review-procedure.md`) | `<<operator: org owner or admin>>` |
| The control matrix's operator rows | Before each examination period starts | `<<operator: compliance lead>>` |

A test (`api/tests/test_compliance_docs.py`) keeps three things true: every document of the
list exists, every repository path a document cites exists, and no document words a claim
that an examination took place.

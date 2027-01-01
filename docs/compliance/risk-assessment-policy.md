# Risk assessment policy

> Part of the Tabayyun SOC 2 readiness pack (`docs/compliance/README.md`). A template for
> an operator of a Tabayyun installation: it becomes a policy when your organisation fills in
> the marked fields and approves it. It is not a SOC 2 report and not legal advice, and no
> examination of Tabayyun or of an installation has taken place.

## Operator fill-ins

| Field | Value |
|---|---|
| Policy owner | `<<operator: role and name>>` |
| Approved by, on; next review | `<<operator: name, dates>>` |
| Risk register | `<<operator: where it is kept>>` |
| Scales for likelihood and impact | `<<operator: e.g. 1 to 5 each>>` |
| Score above which a risk must be treated | `<<operator: number>>` |
| Who may accept a risk | `<<operator: role, by score>>` |
| Assessment cadence | `<<operator: e.g. yearly, and on significant change>>` |

## Purpose

Risks to the installation and its data are found before they happen, rated the same way
each time, and either treated or accepted by somebody with the authority to accept them.

## Scope

Risks to the confidentiality, integrity and availability of the Tabayyun installation and
the data in it, from the software, its configuration, the people, the vendors and the
environment. Risks of your business as a whole belong to your wider register; this policy
feeds it.

## Rules

### What the project provides as input

The project assesses the software, not your organisation. Three documents are yours to
read as input, at the version you run:

1. **The threat model**: data flows and trust boundaries, threats per component by STRIDE
   with what counters each and what remains, a data classification, the nine assumptions
   about what an operator provides (A1 to A9), and the residual risks R1 to R10
   (`docs/architecture/threat-model.md`). It is reviewed at each minor release.
2. **The self-assessment** against OWASP ASVS 5.0 Level 2, with a numbered gap list that
   says where each gap closes (`docs/security/asvs-l2-self-assessment.md`). It is the
   project's own judgement.
3. **The decisions**: why the design is what it is, and what was given up
   (`docs/adr/`), for instance the automated merge of pull requests
   (`docs/adr/0017-auto-merge-releases-and-reviews.md`) or the purge of audit events
   (`docs/adr/0041-audit-events-leave-only-through-a-purge-function.md`).

### What the operator does

1. **Keep a register.** Each entry: the risk in a sentence, its owner, likelihood, impact,
   score, the controls in place, the treatment (reduce, avoid, transfer, accept), the due
   date, the status.
2. **Start from these entries** and rate them for your situation; each is a known property
   of the product or of running it:

   | Risk | Why it exists | Typical treatment |
   |---|---|---|
   | An account is taken over through a phished sign-in | No second factor enforced by Tabayyun outside the admin routes | Require one at the identity provider |
   | An unknown flaw in the software | No penetration test by an outside party; merges without a person reading the diff | Commission a test of your install (`docs/security/pentest-prep.md`); stage upgrades; monitor |
   | An incident cannot be reconstructed | Logs stay on the host unless you ship them; reads are not audit events | A collector with retention (`docs/compliance/logging-and-monitoring-policy.md`) |
   | Data is lost for good | Backups are yours to schedule and test; an uploaded series exists only in the cache | `docs/compliance/backup-and-recovery-policy.md` |
   | A share link is read from where it was pasted | Links are bearer secrets in a URL | Passwords, short expiry, or links switched off per workspace |
   | An org owner misuses their role | No second approver in the product | Two owners, the quarterly review, review of the audit log |
   | A leaked API token | Tokens are bearer secrets | One account per integration, short expiry, a secret manager, revocation |
   | A historian is reached or written by mistake | Workspace admins can add sources and publish targets | Read-only source accounts, the network allow-list, write-back to separate tags |
   | A heavy user slows the install for all | No per-tenant quotas | Capacity monitoring; one install per customer where needed |
   | A hostile SQL query in the Explorer | Its process has limits and no credentials but no kernel sandbox | A container memory limit; `TABAYYUN_EXPLORER_ENABLED=false` where not needed |
   | A plugin check misbehaves | Operator-installed code; the sandbox is not a defence against hostile code | Review plugins; run them on their own worker |
   | Audit evidence is purged too early | A retention period shorter than your obligations | Decide the period in writing (`docs/compliance/data-retention-and-disposal-policy.md`) |
   | Data is kept longer than promised | Only the audit log has a retention period | A deletion procedure of your own |
   | The database owner or host root edits the audit log | They are outside the application's controls | Few named people, their access logged by the host and reviewed |

3. **Add your own**: your people, your hosting, your customers' requirements, fraud
   scenarios, legal obligations.
4. **Assess on the cadence above and on significant change**: a new major or minor release
   of Tabayyun with new features you switch on, a new source type, a new hosting or
   identity provider, a new category of data, an incident.
5. **Treat or accept.** Risks above the threshold get a treatment with an owner and a
   date. Acceptance is written, by the role allowed to accept at that score, and expires.
6. **Report** the register's state to management at least yearly.

## Roles

| Role | Responsibility |
|---|---|
| Policy owner `<<operator>>` | The method and the register |
| Risk owners `<<operator>>` | Each risk's treatment |
| Management `<<operator>>` | Accepts risks; reviews the register |
| The Tabayyun project | The threat model, the self-assessment and the decision records for the software |

## Evidence

- Product: the three documents above at the version you run, with their dates.
- Operator: the register with its history, assessment minutes, acceptance records.

## Known gaps

- The project's documents are self-assessments. Nobody outside the project has checked
  them.
- The threat model assumes the operator provides A1 to A9. Where your installation does
  not, the model's conclusions do not hold for you.
- The project's own risk list is about the software and a staging install; it has no
  experience of a production install to draw on yet
  (`docs/adr/0016-staging-and-production-servers.md`).

## Review cadence

The policy yearly; the register on the cadence in the table at the top.
`<<operator: review month>>`

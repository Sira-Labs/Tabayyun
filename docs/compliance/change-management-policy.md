# Change management policy

> Part of the Tabayyun SOC 2 readiness pack (`docs/compliance/README.md`). A template for
> an operator of a Tabayyun installation: it becomes a policy when your organisation fills in
> the marked fields and approves it. It is not a SOC 2 report and not legal advice, and no
> examination of Tabayyun or of an installation has taken place.

## Operator fill-ins

| Field | Value |
|---|---|
| Policy owner | `<<operator: role and name>>` |
| Approved by, on; next review | `<<operator: name, dates>>` |
| Who approves an upgrade of the installation | `<<operator: role>>` |
| Who approves a configuration change (settings, secrets, identity provider) | `<<operator: role>>` |
| Where changes are recorded | `<<operator: ticket system>>` |
| Test environment | `<<operator: URL of your staging install, or "none">>` |
| Maintenance window | `<<operator: days and hours>>` |
| Longest time to apply a security release | `<<operator: e.g. 14 days; critical: 72 hours>>` |

## Purpose

Changes to the installation are requested, tested, approved and traceable, and can be
undone. There are two kinds of change: changes to the **software** (made by the Tabayyun
project, which you receive as a release) and changes to **your installation** (which
release you run, its settings, its host).

## Scope

The images you deploy, their configuration (environment variables, secrets, the identity
provider's realm), database schema changes that come with an upgrade, plugin checks you
install, and the host. Changes of data made by users inside the application (corrections,
suites, thresholds) are not changes in this sense; they are recorded in the audit log.

## Rules

### How the software changes (the project's process)

1. **A written spec before code**, and an architecture decision record for every deviation
   from a documented decision (`CONTRIBUTING.md`, `docs/specs/000-template.md`,
   `docs/adr/0000-adr-template.md`).
2. **Every change is a pull request** against `main`. Required before it merges: four CI
   jobs (the Rust core, the Python bindings, the api with its tests against PostgreSQL,
   the web app), an automated code review with every thread resolved, no force-push and no
   bypass. The definition is `.github/rulesets/protect-main.json`; the checks are
   `.github/workflows/ci.yml`.
3. **Pull requests of the project merge themselves** once those conditions hold
   (`.github/workflows/automerge.yml`, `docs/adr/0017-auto-merge-releases-and-reviews.md`).
   No person reads each diff before the merge; the project's owner reviews results on
   staging. Say so to your auditor: the human approval in this chain is the one before
   production, below, and yours before you upgrade.
4. **One build, promoted.** A merge builds the images once, scans them, signs them
   (cosign, keyless), checks signature, SBOM and provenance, and deploys them to the
   project's staging install (`.github/workflows/release.yml`). Every merge that reaches
   staging becomes a tagged release (`.github/workflows/cut-release.yml`, `CHANGELOG.md`).
   The project's production takes the same image digests only after a named reviewer
   approves (`.github/workflows/promote.yml`,
   `docs/adr/0016-staging-and-production-servers.md`).
5. **Schema changes are migrations** with a downgrade, applied by the api image at start
   with the owner login before it serves, and tested up and down
   (`api/src/tabayyun/db/migrations/versions/`, `api/tests/db/test_migrations.py`,
   `deploy/README.md`, "Schema migrations"). The api refuses to serve when the schema does
   not match its code.
6. **Release tags are protected**: only organisation admins create or move `v*` tags
   (`.github/rulesets/protect-release-tags.json`).

### How your installation changes (the operator's process)

1. **Pin what you run.** Deploy images by digest, not by a moving tag, and record the
   digest and the version (`GET /api/version`) with each change.
2. **Verify before you deploy.** Check the image's signature and read its provenance as
   described in `deploy/README.md`, "Verifying an image". Read the release's entry in
   `CHANGELOG.md` for settings, migrations and owner steps.
3. **Request, test, approve, deploy, check.** A change has a ticket with what and why; it
   is tried on your test environment where you have one; the role in the table above
   approves it; after the deploy, `GET /api/version` shows the expected commit on api and
   worker, and `/healthz` answers. `<<operator: ticket template>>`
4. **Back up before an upgrade that carries a migration**
   (`docs/runbooks/backup-and-restore.md`). A downgrade of the schema exists for every
   migration, but the tested way back is the backup.
5. **Configuration is code or a record.** Settings live in your deployment's configuration
   (`deploy/.env.example` lists every variable); a change of a setting or a secret is a
   change like any other. Secrets are rotated on a schedule and on suspicion.
   `<<operator: rotation schedule>>`
6. **Plugin checks are code you install**: review them like any code you run, and keep
   who installed which version (`docs/plugins.md`,
   `docs/adr/0025-plugin-sandbox-without-privileges.md`).
7. **Emergency changes** may be deployed first and approved after, within
   `<<operator: hours>>`, with the reason on the ticket.
8. **Security releases** are applied within the time in the table above.

## Roles

| Role | Responsibility |
|---|---|
| Policy owner `<<operator>>` | This policy; reviews the change records |
| Change approver `<<operator>>` | Approves upgrades and configuration changes; is not the person who deploys, where your size allows |
| Installation operator | Verifies, deploys, checks, records |
| The Tabayyun project | The release process above; release notes; security advisories (`SECURITY.md`) |

## Evidence

- Product: the pull request and CI run of every commit (public in the project's
  repository), the release with its notes, the image's signature and attestations, the
  migration files.
- Operator: change tickets with approval and digest, the output of the image verification,
  the version check after the deploy, backups taken before upgrades.

## Known gaps

- The project's merges are gated by automated checks and an automated review, not by a
  second person. Production of the project is gated by a person.
- Whether the rulesets are active on the project's repository is a repository setting and
  cannot be read from the files (`CONTRIBUTING.md`, "Repository settings").
- Four of the six workflows name actions by tag rather than by commit
  (`docs/security/asvs-l2-self-assessment.md`, G21).
- The project names no time by which it fixes a vulnerability of a given severity (G19 of
  the same document); your own deadline above starts when a release exists.

## Review cadence

Yearly, and after a change that failed or had to be rolled back.
`<<operator: review month>>`

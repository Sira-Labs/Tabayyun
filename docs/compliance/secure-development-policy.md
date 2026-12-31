# Secure development policy

> Part of the Tabayyun SOC 2 readiness pack (`docs/compliance/README.md`). A template for
> an operator of a Tabayyun installation: it becomes a policy when your organisation fills in
> the marked fields and approves it. It is not a SOC 2 report and not legal advice, and no
> examination of Tabayyun or of an installation has taken place.

## Operator fill-ins

| Field | Value |
|---|---|
| Policy owner | `<<operator: role and name>>` |
| Approved by, on; next review | `<<operator: name, dates>>` |
| Do you change Tabayyun's code (a fork) | `<<operator: yes or no>>` |
| Do you write plugin checks | `<<operator: yes or no; repository>>` |
| Do you write integrations against the API | `<<operator: yes or no; repositories>>` |
| Reviewer for your own code | `<<operator: role>>` |

## Purpose

To describe how Tabayyun is written, tested and built, so that you can rely on it and say
why; and to set the rules for the code your organisation adds around it.

## Scope

The Tabayyun repository (the Rust core, the Python api and worker, the web app, the
deployment files) as the project develops it, and your own forks, plugin checks and
integrations.

## Rules

### How the project develops Tabayyun

1. **Design is written down first**: a spec per feature with acceptance criteria and test
   cases, and decision records (`CONTRIBUTING.md`, `docs/specs/`, `docs/adr/`).
2. **Threats are modelled** per component and reviewed at each minor release
   (`docs/architecture/threat-model.md`), and the software is assessed against OWASP ASVS
   5.0 Level 2 by the project itself, requirement by requirement, with a gap list
   (`docs/security/asvs-l2-self-assessment.md`).
3. **Every change is tested and analysed before it merges** (`.github/workflows/ci.yml`):
   unit and integration tests of all three parts, the api's against a real PostgreSQL with
   the application's unprivileged login; static typing and linting (`cargo clippy` with
   warnings as errors, `mypy`, `ruff`, `eslint`, the TypeScript compiler).
4. **Dependencies are locked and audited**: lock files are committed and builds use them
   (`core/Cargo.lock`, `api/uv.lock`, `web/pnpm-lock.yaml`); known vulnerabilities block
   a pull request and are checked again every week (`cargo audit`, `pip-audit`,
   `pnpm audit`; `.github/workflows/audit.yml`), within two limits that
   `.github/workflows/ci.yml` shows: the web audit blocks at severity high and above, and
   an advisory can be accepted by naming it there with a reason (one is today, for
   Pillow); licences, advisories and sources of the
   Rust dependencies are gated (`core/deny.toml`); updates are proposed weekly, a week
   after their release at the earliest (`.github/dependabot.yml`).
5. **Security-relevant code follows fixed patterns**:
   - SQL only through bound parameters; the one place that runs SQL written by a user is a
     read-only engine in a child process without the api's environment
     (`docs/adr/0040-explorer-sql-runs-in-a-child-process.md`,
     `api/tests/test_explorer_child.py`);
   - one authorisation path, deny by default, with a cross-tenant test per table
     (`api/src/tabayyun/authz/policy.py`, `api/tests/db/test_rls.py`);
   - outbound requests of connectors only to checked addresses, without redirects
     (`api/tests/test_net_policy.py`);
   - no secret in code, fixtures or logs (`api/tests/test_share_log_redaction.py`);
   - a strict content security policy and no inline script in the web app
     (`deploy/caddy/Caddyfile`, `api/tests/test_edge_headers.py`).
6. **Builds come from one pipeline**: images are built by the release workflow only, scanned (Trivy), signed (cosign, keyless), and carry an SBOM and build
   provenance that the workflow checks before it sets a tag
   (`.github/workflows/release.yml`, `api/Dockerfile`, `web/Dockerfile`).
7. **Vulnerabilities are reported privately** and answered within five working days
   (`SECURITY.md`).
8. **Code that an operator installs is contained**: plugin checks run in a separate
   process with resource limits, Landlock and seccomp where the kernel has them
   (`docs/adr/0025-plugin-sandbox-without-privileges.md`, `api/tests/test_plugins_sandbox.py`).

### What the operator adds

1. If you run the published images unchanged, your part is
   `docs/compliance/change-management-policy.md`: verify, pin, upgrade.
2. If you fork the code: keep the project's CI and audits running on the fork, review
   every change by a second person, and rebuild images in a pipeline, never on a laptop.
   A fork's images are yours: the project's signature does not cover them.
3. Plugin checks you write are reviewed and versioned; they read samples and return
   findings, and must not need network or files outside their folder (`docs/plugins.md`).
   The sandbox contains a faulty plugin; it is not a licence to run code you do not trust.
4. Integrations use a service account's token with the least role, keep it in a secret
   manager, and send it only over HTTPS to the installation.
5. Developers with access to your fork or your plugins use a second factor and signed or
   reviewed commits. `<<operator: repository settings>>`

## Roles

| Role | Responsibility |
|---|---|
| The Tabayyun project | The process above and its evidence in the repository |
| Policy owner `<<operator>>` | This policy for your own code |
| Your developers | Follow it for forks, plugins and integrations |
| Reviewer `<<operator>>` | Reviews your own code before it is deployed |

## Evidence

- Product: the workflow runs of the commit you deploy, the test suites (`api/tests/`,
  `web/src/__tests__/`, the tests in `core/`), the self-assessment and the threat model
  at that version, the image's signature, SBOM and provenance.
- Operator: your repositories' settings and review records, plugin versions installed.

## Known gaps

- No penetration test by an outside party has been done (`docs/security/pentest-prep.md`).
- The automated review of pull requests is not a person's review
  (`docs/adr/0017-auto-merge-releases-and-reviews.md`).
- The Explorer's child process is not inside a kernel sandbox; its guarantees rest on the
  engine being given nothing to open, a timeout and resource limits
  (`docs/adr/0040-explorer-sql-runs-in-a-child-process.md`).
- No secret scanner runs in CI, and the Python lock file has no licence gate
  (`docs/frontend/02-security-baseline.md`; G18 of the self-assessment).
- The Rust wheel's build is not reproducible bit for bit (G21 of the self-assessment).

## Review cadence

Yearly, and when the project changes its process (a new ADR about merging, releasing or
reviewing). `<<operator: review month>>`

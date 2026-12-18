# Security policy

Tabayyun handles operational data from industrial sites, so we treat security reports
seriously and aim for OWASP ASVS 5.0 Level 2.

Where the project stands, in the repository:

| Document | What it says |
|---|---|
| `docs/security/asvs-l2-self-assessment.md` | Requirement by requirement: met, partly, not met or not applicable, with the evidence and, for every gap, where it closes. A self-assessment, not an audit |
| `docs/architecture/threat-model.md` | Data flow and trust boundaries, STRIDE per component, what an operator must provide, the risks that are left. Reviewed at each minor release |
| `docs/security/pentest-prep.md` | Scope, accounts, rules and the surfaces worth most attention, for a tester |
| `docs/frontend/02-security-baseline.md` | The short checklist |
| `deploy/README.md`, "Verifying an image" | How to check an image's signature and read its SBOM and provenance |

No penetration test by an outside party has been done yet.

## Reporting a vulnerability

Please **do not open a public issue**. Use GitHub's private reporting:
<https://github.com/Sira-Labs/Tabayyun/security/advisories/new>.

Include the affected component (core, bindings, api, web, deploy), a version or commit, steps
to reproduce, and impact. You should hear back within 5 working days. We will keep you
informed while we triage, fix and publish an advisory, and credit you unless you prefer not.

## Supported versions

Tabayyun is pre-1.0. Only the `main` branch and the most recent `v*` tag receive fixes.

## Scope

In scope: the code in this repository, the published container images
(`ghcr.io/sira-labs/tabayyun-api`, `ghcr.io/sira-labs/tabayyun-web`) and the compose
bundles in `deploy/`. Out of scope: third-party services you integrate (Keycloak, PI Web API,
OPC UA servers) except where Tabayyun's use of them is at fault; findings that require a
compromised host or administrator credentials.

## Design notes for reporters

- No secrets in the repository; configuration comes from environment variables and production
  refuses placeholder values.
- Authorization is enforced in Postgres with row-level security (ADR-0007); a bypass of RLS is
  always in scope.
- Corrections never overwrite raw data (ADR-0010); anything that mutates a raw layer is in scope.
- Images are built with SBOM and provenance attestations and signed with cosign (keyless,
  by the release workflow's identity); `cargo audit`, `cargo deny`, `pip-audit` and
  `pnpm audit` run in CI and weekly.
- The share door (`/api/share/{token}`) is the one part of the API that answers without a
  login (ADR-0020); the plugin sandbox (ADR-0025) contains operator-installed check code. A
  way through either is in scope.

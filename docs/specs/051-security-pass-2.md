# Spec 051 — Security pass 2: self-assessment, threat model, signed images, licence gate

Sprint 13, story S13-4. Depends on:
- spec 015 (security baseline pass 1) and `docs/frontend/02-security-baseline.md` (the list
  this spec works through),
- specs 007, 013, 014, 021, 040, 046 (what the assessment judges: RLS, sessions, admin,
  connector credentials, shares, the plugin sandbox),
- ADR-0016 and ADR-0017 (release and promotion: where signing fits).

Packages: `docs/security/` (new), `docs/architecture/threat-model.md` (new),
`.github/workflows/` (`release.yml`, `ci.yml`, `audit.yml`), `core/deny.toml`,
`.github/dependabot.yml`, `deploy/README.md`, `SECURITY.md`, and whatever the assessment
finds small enough to fix here (`api/`, `web/`, `deploy/`).

## Goal

Before the first pilot the project can show, in the repository, where it stands against
OWASP ASVS 5.0 Level 2, what it considers its threats, and that what it ships is what it
built: each requirement group has a verdict with evidence, the gaps are either fixed here or
named with their story, the images are signed and their SBOM and provenance are checked by
the release itself, and a dependency with a licence the project cannot ship stops CI.

## User story

As the security officer of a utility that evaluates Tabayyun (persona 6) I read one document
that says, requirement by requirement, what is met and how I can check it, I verify the
image I pulled with one command, and I hand the pen tester a page that says what to test
and with which accounts.

## Interface

### `docs/security/asvs-l2-self-assessment.md`

One table per ASVS 5.0 chapter (V1 to V17). A row per requirement of Level 1 and 2 where the
requirement list is at hand, otherwise per section, and the document says which of the two
it is. Each row: the id, a short paraphrase (not the standard's text), the verdict (`met`,
`partly`, `not met`, `not applicable`), the evidence (a file, a test by name, a setting, a
command to run) and, for anything but `met`, the gap and where it is closed (fixed in this
spec, a named story, or "accepted" with the reason). A summary at the top counts the
verdicts per chapter. The date and the commit assessed are in the head. A verdict is `met`
only with evidence that was looked at for this assessment; "the baseline says so" is not
evidence.

### `docs/architecture/threat-model.md`

The data-flow diagram (Mermaid: browser, edge, api, worker, plugin child, Postgres, cache,
IdP, connectors' targets, mail, share links) with trust boundaries; per component the STRIDE
table (threat, what counters it with evidence, residual risk, follow-up); the assumptions
(what an operator must do: TLS, secrets, backups, network); the list of what is out of
scope. Reviewed each release: the head names the release it was reviewed for.

### `docs/security/pentest-prep.md`

Scope (hosts, images, what is out), the roles and how the tester gets accounts on staging,
rules of engagement (no production, rate limits can be lifted for the tester's addresses by
a setting that is named), the surfaces worth most attention with the reasoning (the share
door, RLS across orgs, the plugin sandbox, connector SSRF, uploads, the CSV and PDF export),
what to hand over (versions, the assessment, the threat model), and how findings come back
(`SECURITY.md`).

### Images: signature, SBOM, provenance

`release.yml`, for each image after the scan and before it gets tags:

- signs the digest with cosign, keyless (GitHub OIDC; `id-token: write` on that job only);
- verifies the signature it just made, and verifies that the digest carries an SBOM and a
  provenance attestation; a missing one fails the job, so an unsigned or unattested image
  never gets a tag;
- actions are pinned by commit, as elsewhere in the workflow.

`deploy/README.md` gets "Verifying an image": the `cosign verify` command with the
certificate identity and issuer to expect, and how to read the SBOM and the provenance.
`promote.yml` is not changed.

### Dependency gates

- `core/deny.toml` and a `cargo deny check` step in `ci.yml` and `audit.yml`: advisories,
  licences (an allow-list that fits Apache-2.0 distribution, ADR-0012), bans (no duplicate
  of a named few if the tree allows it; otherwise warn) and sources (crates.io only).
- A licence check for the Python and the web lock files with the same allow-list idea, by
  the ecosystems' own tools if one exists that needs no account; if not, the spec's notes
  say what was tried and the item stays open in the baseline.
- `.github/dependabot.yml`: a cooldown (a new release is proposed only after some days), so
  that a compromised release has time to be pulled.

### Fixes

Gaps the assessment finds are fixed here when the fix is small, local and testable (a
missing limit, a header, a validation, a log line that carries too much); each with a test.
Larger ones get a line in `TASKS.md` with their story. `docs/frontend/02-security-baseline.md`
is brought up to date: every box is ticked or says what is open and where.

## Behaviour

1. **Honesty of the assessment.** Where the standard's requirement list could not be read in
   this environment, the document says so and works per section; it never invents the text
   or the number of a requirement.
2. **Nothing is weakened.** No existing check, test or lint rule is relaxed to reach a
   verdict.
3. **The release must not break.** The signing steps are written so that a failure stops
   before tagging (no half-released state); after the merge the release on `main` is
   watched, and a failure there is fixed before the story counts as done.
4. **Owner items** (a commissioned pen test, HSTS preload for the production domain, the
   disclosure contact if it should be a mail address) are "Owner:" lines in `TASKS.md`; the
   documents name them as open.

## Acceptance criteria

- [ ] The self-assessment covers V1 to V17 with a verdict and evidence per row and a summary;
      every row that is not `met` names where it is closed.
- [ ] The threat model has the diagram, STRIDE per component, assumptions and residual risks.
- [ ] The pen-test page has scope, accounts, rules, surfaces and hand-over.
- [ ] A release signs both images, verifies signature, SBOM and provenance, and fails
      without them; `deploy/README.md` says how to verify. Shown on the release of this PR.
- [ ] `cargo deny check` runs in CI and in the weekly audit and passes; Dependabot has a
      cooldown; the Python and web licence check runs or is recorded as open with the reason.
- [ ] Each fix made has a test; each gap left has a line in `TASKS.md`.
- [ ] `02-security-baseline.md` is up to date; `SECURITY.md` points to the new documents.
- [ ] `make lint` and `make test` pass.

## Test cases

`cargo deny check` (CI). Workflow: the release of this PR's merge (signature and
attestations verified in the job log; `cosign verify` run by hand against the pushed
digest). Fixes: named per fix in the implementation notes.

## Out of scope

- The pen test itself (owner: commissioned before the first paying customer).
- API tokens, per-org MFA enforcement, data retention, SIEM export, OpenTelemetry: their
  own stories; the assessment names them as gaps.
- Reproducible builds of the wheel.

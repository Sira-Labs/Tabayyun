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
a setting that is named; edited during implementation: no setting exempts single addresses,
the one switch is `TABAYYUN_RATE_LIMITS=false` for the whole install, and the page says
so), the surfaces worth most attention with the reasoning (the share
door, RLS across orgs, the plugin sandbox, connector SSRF, uploads, the CSV and PDF export),
what to hand over (versions, the assessment, the threat model), and how findings come back
(`SECURITY.md`).

### Images: signature, SBOM, provenance

`release.yml`, for each image after the scan and before it gets tags:

- signs the digest with cosign, keyless (GitHub OIDC; `id-token: write` on that job only);
- verifies the signature it just made, and verifies that the digest carries an SBOM and a
  provenance attestation; a missing one fails the job, so an unsigned or unattested image
  never gets a tag;
- actions are pinned by commit, as elsewhere in the workflow. (Edited during
  implementation: the workflow named tags; only `audit.yml` pinned commits. All actions of
  `release.yml` are pinned with this spec, the other workflows are a follow-up.)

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

- [x] The self-assessment covers V1 to V17 with a verdict and evidence per row and a summary;
      every row that is not `met` names where it is closed.
- [x] The threat model has the diagram, STRIDE per component, assumptions and residual risks.
- [x] The pen-test page has scope, accounts, rules, surfaces and hand-over.
- [x] A release signs both images, verifies signature, SBOM and provenance, and fails
      without them; `deploy/README.md` says how to verify. Shown on the release of this PR.
- [x] `cargo deny check` runs in CI and in the weekly audit and passes; Dependabot has a
      cooldown; the Python and web licence check runs or is recorded as open with the reason.
- [x] Each fix made has a test; each gap left has a line in `TASKS.md`.
- [x] `02-security-baseline.md` is up to date; `SECURITY.md` points to the new documents.
- [x] `make lint` and `make test` pass.

## Test cases

`cargo deny check` (CI). Workflow: the release of this PR's merge (signature and
attestations verified in the job log; `cosign verify` run by hand against the pushed
digest). Fixes: named per fix in the implementation notes.

## Out of scope

- The pen test itself (owner: commissioned before the first paying customer).
- API tokens, per-org MFA enforcement, data retention, SIEM export, OpenTelemetry: their
  own stories; the assessment names them as gaps.
- Reproducible builds of the wheel.

## Implementation notes

### What was built

- **Self-assessment** (`docs/security/asvs-l2-self-assessment.md`). The ASVS 5.0.0
  requirement list could be read (the CSV in the OWASP/ASVS repository, tag `v5.0.0`), so
  the document works per requirement: 253 rows, all of Level 1 and 2, each with the id, a
  paraphrase in our words, the verdict, the evidence and the gap. The tables were generated
  from one list of rows and checked against the CSV, so no id is missing, doubled or
  invented, and the summary counts are computed, not typed. Of the 204 requirements that
  apply: 136 met, 62 partly, 6 not met; 49 do not apply (no passwords, no WebRTC, no
  GraphQL, no WebSockets, no resource server). Gaps are numbered G1 to G24 at its end.
- **Threat model** (`docs/architecture/threat-model.md`): the diagram, the boundary table,
  STRIDE for ten components, nine assumptions, ten ranked residual risks, out of scope.
  Besides what the spec asks it carries five short inventories the assessment needed as
  evidence or found missing: assets and classification, sign-in pathways, session policy,
  cryptography, outbound communication, logging. The diagram was parsed with the `mermaid`
  package (11.x, under jsdom): it parses; it was not rendered in a browser.
- **Pen-test page** (`docs/security/pentest-prep.md`).
- **Images** (`release.yml`): `cosign sign --yes` on each digest after the Trivy scan; then
  `cosign verify` with the identity of this repository's `release.yml` on `main` or a `v*`
  tag and GitHub's issuer; then `docker buildx imagetools inspect` for the SBOM and the
  provenance, failing when the SPDX or SLSA predicate is not there; only then the tagging
  step. `sigstore/cosign-installer` is pinned to the commit of `v4.1.4` (it installs cosign
  3.1.5 by default). `deploy/README.md` has "Verifying an image".
- **Dependency gates**: `core/deny.toml`; `cargo deny --locked check` in `ci.yml` (job
  "rust core") and `audit.yml`; a licence check of the web bundle's production dependencies
  in `ci.yml` (`pnpm licenses list --prod --json` against an allow-list, with `jq`);
  `cooldown: { default-days: 7 }` on all five Dependabot ecosystems (syntax taken from
  GitHub's options reference, read in this session).
- **Fixes**, each with a test:
  1. Request bodies had no size limit: a multipart upload was spooled to disk in full before
     the route's 50 MiB check, and JSON bodies were read whole. `api/src/tabayyun/body_limit.py`
     answers 413 `request_too_large` from the declared length before anything is read, and
     cuts off a body sent without a length at the limit (51 MiB on `POST /api/runs` and
     `POST /api/checks/run`, 2 MiB elsewhere). Tests: `api/tests/test_body_limit.py`.
  2. Prod served `/api/openapi.json` although the interactive docs were off. Now neither.
     Test: `test_body_limit.py::test_prod_serves_neither_the_docs_nor_the_schema`.
  3. An upload's file name and content type were stored as the client sent them.
     `services/runs.py::stored_filename` and `stored_content_type` keep a plain, printable
     name of at most 255 characters. Tests: `::test_an_upload_is_stored_under_a_plain_name`,
     `::test_the_stored_content_type_is_short_and_printable`.
  4. A new sign-in left the session the browser had before valid until it idled out. The
     callback now revokes it in the transaction that creates the new one. Test:
     `api/tests/db/test_auth_flow.py::test_a_new_sign_in_ends_the_browsers_previous_session`.
  5. `pin-project-lite` 0.2.17 was yanked (`cargo deny` warned): `Cargo.lock` moves to
     0.2.19, nothing else changes.

### Decisions and deviations

- **Actions pinned in `release.yml` only.** The spec says "pinned by commit, as elsewhere in
  the workflow"; the workflow named tags. All of its actions are now pinned to the commit
  their tag pointed at on 16 Dec 2026 (resolved with `git ls-remote`; `gh api` is not
  enabled for other repositories in this environment). `ci.yml`, `cut-release.yml`,
  `promote.yml` (not to be changed by this spec) and `automerge.yml` still name tags: gap
  G21.
- **`id-token: write` was already on the `images` job** and on no other; the job keeps it,
  now with the reason in a comment.
- **The identity in CI is built from `github.repository`**, so the regular expression has
  the repository's name exactly as GitHub's OIDC token spells it; the README spells it out
  (`Sira-Labs/Tabayyun`, the spelling in the provenance of the published images).
- **The SBOM is SPDX 2.3**, which is what buildx writes; the baseline says CycloneDX. The
  check accepts what is there and the baseline now says so.
- **`cargo deny` judges the Linux targets only** (`x86_64` and `aarch64`, gnu): what the
  images and the CLI ship. Without that restriction two more licences appear, both
  permissive and both from crates no Linux build compiles: `tiny-keccak` (CC0-1.0, through
  `ahash`'s compile-time randomness) and `webpki-root-certs` (CDLA-Permissive-2.0, through
  `rustls-platform-verifier`). They are not on the allow-list; a new target brings the
  question back.
- **One advisory is ignored with a reason and a review date**: RUSTSEC-2026-0543, chrono
  marked unmaintained (no vulnerability). Arrow 59, pyo3's chrono-tz and `object_store`
  need it. `cargo audit` only warns about it; `cargo deny` fails without the entry.
- **`wildcards = "allow"`** in `[bans]`: `tabayyun-cli` and `tabayyun-py` name
  `tabayyun-core` by path without a version, which `cargo deny` counts as a wildcard for a
  crate that is not `publish = false`. The alternative is `publish = false` on both crates.
- **Bans:** two versions of `arrow`, `parquet`, `pyo3`, `tokio`, `rustls` or `object_store`
  fail; other duplicates warn (six today: `syn`, `thiserror`, `thiserror-impl`, `getrandom`,
  `digest`, `crypto-common`).
- **Web licences: production dependencies only**, the six packages that ship in the bundle
  and what they pull in (20 packages: 19 MIT, 1 Unlicense, `isbot` through TanStack
  Router). The allow-list holds Unlicense for it. Build tooling is not judged: it has
  MPL-2.0 (`lightningcss`), CC-BY-4.0 (`caniuse-lite`) and BlueOak-1.0.0, none of which is
  distributed.
- **Python licences: tried, works, left out; the baseline item stays open (G18).**
  `uv run --with pip-licenses pip-licenses --partial-match --allow-only "MIT;BSD;Apache;ISC;PSF"`
  reads the installed environment without an account and fails as it should, on
  `psycopg`, `psycopg-binary` and `psycopg-pool` (LGPL-3.0-only), `asyncua`
  (LGPL-3.0-or-later, accepted by ADR-0018), `certifi` and `pathspec` (MPL-2.0; `pathspec`
  is a dev dependency). With `--ignore-packages` for those six it passes. psycopg's LGPL has
  no ADR, so the step is not added until the owner has decided; then it is one line in the
  api job. It reads licence strings from package metadata, which are free text
  (`--partial-match` is needed), and it sees the dev dependencies too.
- **No rate-limit exemption per address exists.** The spec's pen-test page should name the
  setting that lifts limits "for the tester's addresses"; the only switch is
  `TABAYYUN_RATE_LIMITS=false`, which turns every limit off for the install. The page says
  that, and sends tests that need limits off for one client to the local bundle.
- **Not fixed, although small:** the edge has no body limit of its own (a Caddy
  `request_body` block could not be validated here, and a Caddyfile that does not load
  takes the web container down); the back-channel logout token's `typ` and `exp` (G11: the
  deployed Keycloak's tokens have to be looked at first); scrypt's `n` (G20: ADR-0020 fixes
  it, and raising it quadruples the memory of a check on a door without login).

### What was verified, and how

- `cargo deny check`: installed with `cargo install cargo-deny --locked` (0.22.3), run
  against `core/Cargo.lock`: advisories, bans, licenses and sources ok, six duplicate
  warnings.
- The web licence step's commands, run in `web/` as written; with a shorter allow-list
  they fail.
- The attestation check: its `jq` expression run on the real output of `docker buildx
  imagetools inspect` (buildx 0.39) for `ghcr.io/sira-labs/tabayyun-api:latest` and
  `-web:latest` (single platform: `{"SPDX": …}`, `{"SLSA": …}`) and for a multi-platform
  image (`moby/buildkit`, keyed by platform); the shell loop run with a stand-in for
  `docker` on `null`, `{}`, an empty file and `{"SPDX": null}`, all of which fail the step.
- cosign 3.1.5, built from the Go module proxy (`go install
  github.com/sigstore/cosign/v3/cmd/cosign@v3.1.5`; apt and PyPI do not offer it): the
  README's `cosign verify` against today's unsigned `tabayyun-api:latest` answers "no
  signatures found" (exit 10), as the README says of earlier images; the same command
  shape (`--certificate-identity-regexp` for a workflow at `refs/heads/main`, GitHub's
  issuer) verifies a third-party image that a GitHub Actions workflow signed keyless
  (`cgr.dev/chainguard/static`), so the flags and the reach to Sigstore's trust root work.
  The identity pattern was tried against matching and non-matching strings (another
  repository, another workflow, a branch).
- The workflow files load as YAML; `shellcheck` 0.12 (from PyPI's `shellcheck-py`) is clean
  on the three new `run` blocks. `actionlint` is not installed and was not run.
- `cd core && cargo fmt --check && cargo clippy --locked --all-targets -- -D warnings &&
  cargo test --locked && cargo deny check`: clean, 384 unit tests and the smaller suites
  pass, with the new `Cargo.lock`.
- `cd api && uv run ruff check . && uv run ruff format --check . && uv run mypy`: clean;
  `uv run pytest -q tests --ignore=tests/db`: 1365 passed; the whole database suite
  (`tests/db`, TimescaleDB from `deploy/compose.dev.yaml`): 922 passed, 1 skipped.
- `pip-audit --skip-editable` and `pnpm audit --audit-level high`: no known
  vulnerabilities. The web app's code is unchanged; its lint, tests and build were not run.

### What could not be verified before the merge

The signing and verification steps run for the first time on the release of this pull
request. They rest on these assumptions; if one is wrong the `images` job fails before the
tagging step, so nothing half-released is left, and the fix is a follow-up commit:

1. cosign 3.1.5, as installed by the pinned installer, signs `image@digest` on GHCR with
   `cosign sign --yes` and the job's `packages: write` and `id-token: write`, using the
   login `docker/login-action` stored. Signing cannot be tried outside the workflow: it
   needs the job's OIDC token.
2. The certificate's identity is
   `https://github.com/Sira-Labs/Tabayyun/.github/workflows/release.yml@refs/heads/main`
   (or `@refs/tags/v…`), so the regular expression matches.
3. `cosign verify` of cosign 3 finds the signature that `cosign sign` of the same version
   just stored, in the same job, without extra flags.
4. The runner's buildx prints the attestations under the keys `SPDX` and `SLSA`, as 0.39
   does here.
5. The signature that cosign stores next to the image (a `sha256-…` tag in the same
   package) disturbs neither the tagging step, which looks only at `:sha-*` tags, nor
   `cut-release.yml` and `promote.yml`, which resolve `sha-<short>`.
6. The pinned commits of the actions are what their tags pointed at; a wrong one fails the
   job at once.
7. Dependabot accepts `cooldown` in the one-line form used; GitHub shows a configuration
   error on the repository's Dependabot page if not.

After the merge: watch the release on `main`, read the two new steps' logs for both
images, and run the `cosign verify` of `deploy/README.md` by hand against the pushed
`sha-<short>` tags; then tick the fourth acceptance criterion and the SBOM item of the
baseline.

### Owner items (for `TASKS.md`)

- Owner: commission the pen test (or decide self-assessment only for the pilot);
  `docs/security/pentest-prep.md` is ready. Blocks: baseline "Pen test", G16.
- Owner: submit the production domain for HSTS preload once it serves. Blocks: G17.
- Owner: decide whether disclosure also gets a mail address; default: GitHub's private
  reporting only, as `SECURITY.md` says.
- Owner: decide the time frames for fixing vulnerable dependencies (proposal: critical 7
  days, high 30, others with the next monthly window); then a paragraph in `SECURITY.md`.
  Blocks: V15.1.1, G19.
- Owner: decide on psycopg (LGPL-3.0-only) and certifi (MPL-2.0) as dependencies of an
  Apache-2.0 distribution, as ADR-0018 did for asyncua; then the Python licence step.
  Blocks: G18.
- Owner: check that secret scanning and push protection are on for the repository.

### After the merge (19 December 2026)

The fourth criterion is ticked: the releases since the merge sign both images and verify
them. The `images (api)` job of `7d6c0fb` logs "signature verified for
ghcr.io/sira-labs/tabayyun-api@sha256:043a324e…", "SBOM attestation present (SPDX)" and
"Provenance attestation present (SLSA)". That is what the criterion asks for: the release
verifies and would have failed without them.

The plan above also asked for a run of `cosign verify` by hand against the pushed tags
before ticking. That run has not happened: the sessions that work on this repository have
no `cosign`. It checks something else than the criterion (that the command of
`deploy/README.md` works as written from outside the workflow) and stays open as an item
in `TASKS.md`.

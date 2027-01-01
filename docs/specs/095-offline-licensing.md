# Spec 095 — Offline licensing and entitlements

Sprint 22, story S22-2. Depends on: spec 014 (admin area, audit log), spec 087 (service
accounts), spec 046 (plugin checks), spec 093 (Explorer), spec 088 (embeds), spec 091
(Flight), spec 094 (audit events of the system). Packages: `api/` (new package `licence`,
settings, routes, job), `web/` (banner, admin tab), `deploy/`, `docs/`.

## Goal

An install can be given a licence file that it checks without any network access. The file
is signed with Ed25519; the install holds only public keys. The file names the customer, a
period of validity and entitlements: how many series, how many seats, which check packs and
which optional features. The api and the worker enforce those entitlements, every signed-in
user sees a warning from 30 days before expiry, and an org admin sees the licence and the
usage against it.

An install with no public key configured is unlicensed in the plain sense: nothing is
checked and nothing is gated, exactly as before this spec. The project's own builds and
every existing install stay that way. Whoever distributes a build with licensing switches
it on by configuring a public key.

## User story

As the operator of an air-gapped install I put the licence file I was sent next to the
configuration, restart, and see under **Admin → Licence** whom it is for, until when, and
how much of each limit is used. A month before it ends everyone sees a notice, so that the
renewal is not a surprise.

As the vendor I issue a licence with a command on a machine that holds the private key, and
never put that key on an install or in this repository.

## Interface

### The licence file

One line of text, `TBY1.<payload>.<signature>`: `payload` is the base64url (no padding) of
a UTF-8 JSON object, `signature` the base64url of the Ed25519 signature over the ASCII
bytes `TBY1.<payload>`. Surrounding whitespace and a trailing newline are ignored; the file
may be at most 16 KiB.

Payload fields (unknown fields are ignored, so that a newer licence works on an older
install; a missing required field makes the licence invalid):

| Field | Type | Meaning |
|---|---|---|
| `v` | int, `1` | format version; another value is invalid |
| `id` | string, 1–64 | the licence's id, shown and logged |
| `key_id` | string, 1–32 | which public key signed it |
| `customer` | string, 1–200 | whom it is for |
| `issued_at` | RFC 3339 UTC | when it was made |
| `not_before` | RFC 3339 UTC | optional; earlier than this it is `not_yet_valid` |
| `expires_at` | RFC 3339 UTC | the end of the period |
| `entitlements.max_series` | int ≥ 1 or null | series in the whole install; null is no limit |
| `entitlements.max_seats` | int ≥ 1 or null | people (not service accounts, not the bootstrap user) who are a member of any org and not disabled; null is no limit |
| `entitlements.check_packs` | list of strings | packs beyond the generic one; a check's pack is the first segment of its id (`energy.metering.…` is `energy`); `tby` is always allowed; `*` allows all |
| `entitlements.features` | list of strings | optional features from the list below; `*` allows all |

Features that can be gated (the vocabulary of `entitlements.features`; an unknown name in a
licence is ignored): `explorer` (spec 093), `embeds` (spec 088), `flight` (spec 091),
`plugins` (spec 046), `api_tokens` (spec 087), `reports` (spec 048), `repair_flows`.
Everything not in this list is never gated.

### Settings

- `TABAYYUN_LICENCE_PUBLIC_KEYS`: comma-separated `key_id:base64` pairs, each a raw 32-byte
  Ed25519 public key. Empty (the default): licensing is off. Not a secret.
- `TABAYYUN_LICENCE_FILE`: path of the licence file. `TABAYYUN_LICENCE`: the licence text
  itself, for install paths without a volume. At most one of the two; both set fails at
  start. Neither is a secret in the sense of a credential, but the Helm chart takes the
  text from a Secret or the values like any other setting.
- `TABAYYUN_LICENCE_GRACE_DAYS`: int 0–90, default 14. Days after `expires_at` during which
  entitlements still hold.
- A malformed key list fails at start. A missing, unreadable or invalid licence does not:
  the install starts in the state `missing` or `invalid`, so that an operator can sign in
  and see why.

The api and the worker both read these; the Flight process reads them too.

### States

| State | When | Entitlements |
|---|---|---|
| `off` | no public key configured | nothing gated, no limits |
| `valid` | signature good, inside the period, more than 30 days left | as in the file |
| `expiring` | as `valid`, 30 days or fewer left | as in the file |
| `grace` | past `expires_at`, within the grace days | as in the file |
| `expired` | past the grace days | none: see below |
| `not_yet_valid` | before `not_before` | none |
| `invalid` | bad format, unknown `key_id`, bad signature, bad field | none |
| `missing` | a key is configured and no licence is given | none |

With no entitlements (the last four states) the install stays readable and operable on
what exists: sign-in, every read, runs of existing suites, alerts and the admin area work.
What is refused is growth and the gated features: creating a series, adding a person,
checks of packs other than `tby`, and every feature of the list. Nothing is deleted or
hidden, ever, because of a licence.

The licence is read at start and again when the file's modification time or size changes
(checked at most once a minute), so a renewal needs no restart where the file is mounted.

### API

- `GET /api/licence` (any signed-in user; no API token): `{state, expires_at, days_left,
  warning}` where `warning` is a short text for the states `expiring`, `grace`, `expired`,
  `not_yet_valid`, `invalid`, `missing`, else null. No customer, no limits.
- `GET /api/admin/licence` (org admins; the admin gate): the above plus `id`, `customer`,
  `issued_at`, `not_before`, `key_id`, `grace_days`, `reason` (why it is invalid, in words,
  never the licence text), `entitlements` and `usage` (`series`, `seats`: counts of the
  whole install, not of the caller's org).
- A refusal is `403` with `{"detail": {"code": "licence_required", "feature": "<name>"}}`
  for a feature or pack and `{"code": "licence_limit", "limit": "max_series" | "max_seats",
  "allowed": n, "used": m}` for a limit.

### Enforcement points

- **Series limit:** wherever a series is created (manual, upload, connector discovery,
  file-drop scan). A batch that would pass the limit creates none and is refused whole; a
  background scan logs `licence.limit` and creates none past the limit.
- **Seat limit:** accepting an invitation and any other path that makes a person a member
  for the first time. Inviting is not refused (the invitation may never be accepted), but
  the admin page shows when open invitations would pass the limit.
- **Check packs:** at run time. A check of a pack that is not allowed is skipped, the run
  records it as skipped with the reason `licence`, and the suite editor marks such checks.
  A run never fails because of a licence.
- **Features:** a dependency on the routes of each feature; for `flight`, the Flight
  process refuses `DoGet` with an unauthenticated-style error naming the licence; for
  `plugins`, plugin checks are skipped like a pack; for `reports` and `repair_flows` the
  periodic ticks skip their work and log `licence.skipped` once a day, not every minute.

### Audit and log

- A change of state or of licence id, seen by the api at start or on reload, writes the log
  line `licence.state` (state, id, expires_at, key_id) and, in every org, the audit event
  `licence.changed` with the system as actor. Not on every start: only when it differs from
  the last recorded one (a small table or the existing settings table keeps the last seen
  id and state).
- The worker logs `licence.expiring` once a day in the states `expiring` and `grace`.

### Web

- A banner on every signed-in page for a non-null `warning`; dismissible for the session in
  the state `expiring`, not dismissible otherwise.
- **Admin → Licence** (org admins): customer, id, period, state, entitlements, usage with
  the limits, and the reason when invalid. With licensing `off` the tab says so in one
  sentence.
- A gated page (Explorer, embeds, API tokens, reports, repair flows, plugins) shows a short
  "not part of this licence" panel instead of an error when the api answers
  `licence_required`.

### Issuing

`python -m tabayyun.licence keygen --key-id K --out-private FILE` writes a new private key
(PEM, mode 0600) and prints the `key_id:base64` line for `TABAYYUN_LICENCE_PUBLIC_KEYS`.
`python -m tabayyun.licence issue --private FILE --key-id K --id … --customer … --expires
… [--not-before …] [--max-series N] [--max-seats N] [--pack P]… [--feature F]…` prints a
licence. `python -m tabayyun.licence show FILE` prints a licence's payload without
verifying; `verify` checks it against the configured keys. The private key is never read
from an environment variable and never logged.

## Behaviour

1. Verification uses `cryptography` (already a dependency) in the api package, not the Rust
   core as the architecture document said; ADR-0042 records why.
2. Time comes from the system clock. A clock set back makes an expired licence look valid;
   the install does not try to detect that (out of scope, stated in the threat model).
3. Usage counts are install-wide and cached for at most 30 seconds; a limit check at a
   creation counts afresh inside the creating transaction's view, so two requests racing at
   the limit can pass it by the size of the race, never by more than one batch each. That
   is accepted and documented.
4. `off` is tested to be byte-for-byte the old behaviour at the enforcement points: no
   query for counts, no dependency that can refuse.
5. Nothing in a log line, an audit event or an API answer contains the licence text or the
   signature.

## Acceptance criteria

- [ ] A licence signed with a configured key is accepted offline; a changed payload, a
      wrong key, an unknown `key_id`, a wrong version and a malformed file are `invalid`
      with a reason.
- [ ] The states follow the table, including `expiring` at 30 days, `grace` and `expired`.
- [ ] With licensing off nothing is gated and no count is queried.
- [ ] The series and seat limits refuse growth with `licence_limit`; existing data stays
      usable in every state.
- [ ] A check of a pack that is not allowed is skipped with the reason `licence`; the run
      succeeds.
- [ ] Each feature of the list is refused with `licence_required` when not entitled, and
      works when entitled.
- [ ] Every signed-in user sees the warning from 30 days before expiry; an org admin sees
      the licence and usage.
- [ ] `keygen`, `issue`, `show` and `verify` work, and a licence made by `issue` is
      accepted by the api.
- [ ] Deploy docs, `.env.example`, the Helm chart, the air-gapped runbook, the threat
      model and the architecture document describe it; ADR-0042 is written.
- [ ] `make lint` and `make test` pass.

## Test cases

- `api/tests/test_licence_file.py`: format, signature, every invalid reason, unknown
  fields, size limit, states at the boundaries with an injected clock, reload on change.
- `api/tests/test_licence_cli.py`: keygen, issue, show, verify; the private key file's
  mode; round trip into the verifier.
- `api/tests/test_settings.py` and `test_helm_chart.py`: the settings, both-set refusal.
- `api/tests/db/test_licence_api.py`: both routes, who may call them, usage counts,
  nothing secret in answers.
- `api/tests/db/test_licence_enforcement.py`: series and seat limits on each creation
  path, packs skipped in a run, each feature's refusal and pass, the `off` state making no
  count query, the no-entitlement states leaving reads and existing runs alone.
- Web tests: the banner per state, the admin tab, the gated-page panel.
- Keys in tests are generated in the test; no key is committed.

## Out of scope

- Custody of the real signing key, the price list and which features a commercial edition
  gates: the owner's (TASKS.md). This spec ships the mechanism with licensing off.
- Binding a licence to a machine or an install id; revocation lists; online activation.
- Detecting a clock that was set back.
- Per-org licences inside one install.
- Gating in the `tabayyun` command-line binary and in the Rust core.
- S22-3.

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

*Edited during implementation:* what the lines above left open.

- A key id is 1 to 32 characters of letters, digits, `.`, `_` and `-`, and the key is
  standard base64 (as `TABAYYUN_MASTER_KEY` is); the same id twice fails at start.
- `TABAYYUN_LICENCE` is held as a secret string in the settings although it is no
  credential: behaviour 5 forbids the licence text in a log line, and a settings object that
  is printed would show it otherwise.
- A file that does not exist, cannot be read or is empty is the state `missing` (with the
  reason); one that is larger than 16 KiB, is not text or does not verify is `invalid`.
- The compose bundle mounts the host folder `TABAYYUN_LICENCE_DIR` (default `./licence`,
  beside `.env`) read-only at `/licence` in the api, the workers and the Flight service, so
  that "next to the configuration" is a place a container can read:
  `TABAYYUN_LICENCE_FILE=/licence/licence.txt`. A folder is mounted, not the file: a renewal
  that replaces the file is then seen without a restart. The Helm chart takes the four
  settings from the Secret like every other and mounts nothing: `TABAYYUN_LICENCE` there.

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

*Edited during implementation:* `days_left` is the whole days from now to `expires_at`,
rounded down, so it is 0 on the last day and negative afterwards (−1 in the first day of
the grace period); it is null without a licence that verified. A state also changes when
the clock passes a boundary, not only when the file changes; see "Audit and log" for when
such a change is recorded. The warning every user sees names dates and never the reason a
file was refused (that is the admin's `reason`): the reason can name a key id.

### API

- `GET /api/licence` (any signed-in user; no API token): `{state, expires_at, days_left,
  warning}` where `warning` is a short text for the states `expiring`, `grace`, `expired`,
  `not_yet_valid`, `invalid`, `missing`, else null. No customer, no limits.
  *Edited in review:* also `unlicensed_features`, the optional features that are off now
  (empty with licensing off), so that a page can say so and still list what exists.
- `GET /api/admin/licence` (org admins; the admin gate): the above plus `id`, `customer`,
  `issued_at`, `not_before`, `key_id`, `grace_days`, `reason` (why it is invalid, in words,
  never the licence text), `entitlements` and `usage` (`series`, `seats`: counts of the
  whole install, not of the caller's org).
- A refusal is `403` with `{"detail": {"code": "licence_required", "feature": "<name>"}}`
  for a feature or pack and `{"code": "licence_limit", "limit": "max_series" | "max_seats",
  "allowed": n, "used": m}` for a limit.

*Edited during implementation:*

- With licensing off both routes answer the state `off` and null for every other field; the
  admin route asks for no count then (`usage` is null).
- `usage` has a third count, `invited`: open invitations to emails that hold no seat yet,
  each email once. The admin page needs it to say when open invitations would pass the seat
  limit (see "Enforcement points"), and only the database can count it across orgs.
- `entitlements` are what the file names, and are shown whenever a licence verified, also
  in the states `expired` and `not_yet_valid`, where they do not hold; the state says which.
- In the states without entitlements a creation is refused with `licence_limit` and
  `allowed: 0` (the limit in force is nothing), not with a third code.
- A refusal is not an `auth.refused` audit event: the caller's rights were enough. The api
  writes the log line `licence.refused` with the route and the refusal.
- `GET /api/checks/catalogue` marks a check the licence does not allow with
  `licensed: false` (the key is absent otherwise, and always with licensing off). The suite
  editor needs it and may not read the admin route.
- `GET /api/auth/me` adds `licence: {"code": "licence_limit", "limit": "max_seats", …}` to
  its 403 `no_access` answer when an invitation of the caller was left open for lack of a
  seat. A sign-in ends in a redirect and cannot carry a 403 of its own.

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

*Edited during implementation:* how each point was built, and where the lines above were
narrowed or widened, with the reason.

- **Series limit.** A series is made in three places. (1) An upload: the series is created
  by the run, in the worker, after the checks. The limit is asked at the request
  (`POST /api/runs`) when the upload names a series that does not exist yet; the run that
  follows is not asked again, so uploads that were accepted together at the limit each make
  their series (the race of behaviour 3). (2) The registration of a connector source's
  points (`POST /api/sources/{id}/series`), which is also the only way a series is made by
  hand: the call is refused whole. (3) A scan of a file-drop source: each file is one batch.
  A file whose new series would pass the limit makes none, is recorded as `failed` with an
  error that starts with `licence limit`, and the scan goes on and ends `partial`. Like any
  failed file it is read again when it changes, not on every scan. *Edited in review:*
  the same bytes copied over the same path are not a change (the scan knows the refused
  content by its digest), so after a renewal the operator drops the file under a new name
  or with changed content, and the recorded error says so. There is no other path: connector discovery lists points and
  makes no series until they are registered.
- **Seat limit.** A person becomes a member in one place, the database function
  `tabayyun_accept_invitations` (called by `tabayyun_login` at sign-in and by
  `GET /api/auth/me` for a session without access). The limit is enforced there (migration
  0047): the api tells the function the limit through the transaction-local setting
  `tabayyun.max_seats`; an invitation that would give a seat to a person who holds none is
  left open while none is free, and is accepted at a later sign-in. A person who is a member
  of an org already accepts as before. The first owner (`TABAYYUN_ADMIN_EMAIL`) is not held
  to the limit: without it an install whose seats are taken, or whose licence is missing,
  could not get its administrator. The refusal reaches the person on the "No access yet"
  page (see "API") and the log as `licence.limit`; it is no audit event.
- **Check packs** are enforced where checks are run for a run: an upload's run (the core's
  default set, written out without the checks that are not allowed), a dataset's or a
  suite's run (its built-in checks and, per series, what its rules resolve), and the
  stateless `POST /api/checks/run`. A skipped check is listed as
  `{"check": id, "reason": "licence"}` in the skipped checks of each series it would have
  run on, as a plugin check that did not run is. The re-scoring of a corrected layer (spec
  036) is not filtered: it replays the checks of the run whose score it compares with, for
  the corrected and the raw layer alike, and stores a pair of scores and no finding.
  Filtering it meant a licence argument through the correction and repair-flow paths for no
  finding that anyone sees.
- **Features.** The dependency is added to a feature's router only when licensing is on
  (behaviour 4). It lets `DELETE` pass in every state: a token can always be revoked, a key,
  a report or a flow deleted, whatever the licence says ("operable on what exists").
  *Edited in review:* for `embeds` and `api_tokens` the router's `GET` routes pass too.
  They only list what an admin manages (keys, accounts, tokens), and a key that cannot be
  listed cannot be found to revoke; the feature itself is refused where it is used, at the
  frame and at a request that comes with a token. The web pages keep the list with only
  Revoke and Delete and show the "not part of this licence" panel.
  `api_tokens` also refuses a request that comes with a token, on every route (403
  `licence_required`): gating only the routes that manage tokens would leave every issued
  token working for good. The frame of an embedded chart answers the 404 page it answers to
  every refusal, and the log says `embed.refused` with the reason `licence`: that route
  never tells the embedding site why. `flight` refuses `DoGet` only, as written; a licence
  with `flight` and without `api_tokens` serves the tokens that exist and lets nobody make
  new ones, so who issues a licence names both.
- `licence.skipped` is logged once a day per feature by each worker process that takes the
  tick, since the memory of having logged it is the process's.

### Audit and log

- A change of state or of licence id, seen by the api at start or on reload, writes the log
  line `licence.state` (state, id, expires_at, key_id) and, in every org, the audit event
  `licence.changed` with the system as actor. Not on every start: only when it differs from
  the last recorded one (a small table or the existing settings table keeps the last seen
  id and state).
- The worker logs `licence.expiring` once a day in the states `expiring` and `grace`.

*Edited during implementation:*

- The api has no timer, and a state changes with the clock as well as with the file. The
  api records what it sees at its start and whenever `GET /api/licence` is asked (every
  signed-in page asks it, for the banner): a change is therefore recorded by the first
  request after it, at the latest. Each process remembers what it recorded, so a request in
  an unchanged state asks the database nothing.
- The last seen state is the one row of `licence_state` (migration 0047), which the app
  role may read and not write. The database function `tabayyun_record_licence_state`
  compares, writes the row and the events in one transaction, and returns whether anything
  changed; several api processes record one change once. The event's target is the licence
  (`target_type` `licence`, `target_id` its id, or `none`), its details are `state`,
  `licence_id`, `key_id`, `expires_at`, `previous_state` and `previous_licence_id`.
- The state `off` is not recorded: with licensing off nothing is asked of the database. An
  install that switches licensing off and on again is compared with the row it left.
- A process also logs `licence.read` (licence id, key id, or the problem and its reason)
  when what it read from the file or the setting changes; the worker and the Flight service
  name the state in their start line. The worker's `licence.expiring` is the periodic task
  `licence_expiring`, daily at 06:13 UTC.

### Web

- A banner on every signed-in page for a non-null `warning`; dismissible for the session in
  the state `expiring`, not dismissible otherwise.
- **Admin → Licence** (org admins): customer, id, period, state, entitlements, usage with
  the limits, and the reason when invalid. With licensing `off` the tab says so in one
  sentence.
- A gated page (Explorer, embeds, API tokens, reports, repair flows, plugins) shows a short
  "not part of this licence" panel instead of an error when the api answers
  `licence_required`.

*Edited during implementation:*

- The web app has no page for repair flows and none for plugins (plugin checks appear in
  the suite editor only), so there is nothing to put a panel on. The panel is on the
  Explorer (when a query is refused), on Admin → Embeds and Admin → API tokens, and on the
  reports list, a report and an issue.
- The suite editor marks a check the licence does not allow ("not in this licence") from
  the catalogue's `licensed: false`, and a run's report says "did not run: not allowed by
  this installation's licence" for the reason `licence`.
- "Dismissible for the session" is the browser's session storage, and the dismissal is of
  one end date: a renewed licence that is about to end again is shown again.
- The "No access yet" page says when an invitation waits for a free seat.

### Issuing

`python -m tabayyun.licence keygen --key-id K --out-private FILE` writes a new private key
(PEM, mode 0600) and prints the `key_id:base64` line for `TABAYYUN_LICENCE_PUBLIC_KEYS`.
`python -m tabayyun.licence issue --private FILE --key-id K --id … --customer … --expires
… [--not-before …] [--max-series N] [--max-seats N] [--pack P]… [--feature F]…` prints a
licence. `python -m tabayyun.licence show FILE` prints a licence's payload without
verifying; `verify` checks it against the configured keys. The private key is never read
from an environment variable and never logged.

*Edited during implementation:* `--expires` and `--not-before` take an RFC 3339 time in UTC
or a date (`--expires 2028-12-31` is the last second of that day, `--not-before` its first);
`issue` has `--issued-at` (default: now) and checks what it made with the key's own public
half before it prints it. `keygen` never overwrites a file. `verify` takes `--public-keys`
in place of the setting and `--grace-days`, prints the state the install would be in now,
and exits 0 for a licence that verifies (whatever its state), 1 for one that does not, 2
for a command that cannot be done. `show` and `verify` read `-` as standard input.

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

- [x] A licence signed with a configured key is accepted offline; a changed payload, a
      wrong key, an unknown `key_id`, a wrong version and a malformed file are `invalid`
      with a reason.
- [x] The states follow the table, including `expiring` at 30 days, `grace` and `expired`.
- [x] With licensing off nothing is gated and no count is queried.
- [x] The series and seat limits refuse growth with `licence_limit`; existing data stays
      usable in every state.
- [x] A check of a pack that is not allowed is skipped with the reason `licence`; the run
      succeeds.
- [x] Each feature of the list is refused with `licence_required` when not entitled, and
      works when entitled.
- [x] Every signed-in user sees the warning from 30 days before expiry; an org admin sees
      the licence and usage.
- [x] `keygen`, `issue`, `show` and `verify` work, and a licence made by `issue` is
      accepted by the api.
- [x] Deploy docs, `.env.example`, the Helm chart, the air-gapped runbook, the threat
      model and the architecture document describe it; ADR-0042 is written.
- [x] `make lint` and `make test` pass.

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

*Edited during implementation:* also `api/tests/test_licence_enforce.py` (which checks a run
may run, the catalogue's marks and the feature dependency, without a database; and that the
core's default set written out gives the report the core gives by itself),
`api/tests/test_licence_jobs.py` (the worker's ticks and the daily line), a test of
migration 0047 in `api/tests/db/test_migrations.py`, and the helpers in
`api/tests/licence_support.py`. The web tests are `web/src/__tests__/licence.test.tsx`.

## Out of scope

- Custody of the real signing key, the price list and which features a commercial edition
  gates: the owner's (TASKS.md). This spec ships the mechanism with licensing off.
- Binding a licence to a machine or an install id; revocation lists; online activation.
- Detecting a clock that was set back.
- Per-org licences inside one install.
- Gating in the `tabayyun` command-line binary and in the Rust core.
- S22-3.

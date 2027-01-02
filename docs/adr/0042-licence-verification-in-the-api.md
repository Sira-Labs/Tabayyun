# ADR-0042: The licence is verified in the api package, and enforced where the api decides

- **Status:** Accepted
- **Date:** 2027-01-01
- **Deciders:** maintainers (standing decision on technical design); which features a
  commercial edition gates, the price list and the custody of the signing key are the
  owner's (`TASKS.md`)

## Context

The architecture document has said since the first draft that licensing is an
"Ed25519-signed offline licence file with entitlements (series count, check packs, seats);
verified in core", the Rust workspace. Spec 095 builds the mechanism, and the first question
was whether that sentence still describes the right place.

What a licence has to decide, and where that is decided today:

1. **Growth**: may a series be made, may a person become a member. Series are rows written
   by the api (an upload, a registration of points) and by the worker (a scan of a file-drop
   source); a membership is written in one place only, the database function
   `tabayyun_accept_invitations`, which `tabayyun_login` calls (migrations 0005, 0006).
2. **Features**: the Explorer, embeds, Flight, plugin checks, API tokens, reports, repair
   flows. Each is a router, a process or a periodic task of the Python package.
3. **Check packs**: which checks a run may run. The core runs the checks it is given; the
   list is made by the api from a suite, or is the core's default set.
4. **The period**: a clock, a file that is read again when it changes, a grace period.

The core is pure by convention (`CLAUDE.md`: "Checks are pure (no I/O)"): it takes frames
and configurations and returns findings. It reads no file, no setting and no clock of its
own, and it is also shipped as the `tabayyun` command-line binary, which the spec leaves
ungated on purpose. Everything is Apache-2.0 (ADR-0012): whoever runs an install has the
source and the host.

What had to be decided:

1. **Where the signature is verified.**
2. **What a licence that cannot be used does to an install**: stop it, or narrow it.
3. **How the limits are counted and enforced** under row-level security, where a tenant's
   session sees its own org only, and where the one writer of a membership is a database
   function.
4. **What the mechanism is and is not.** It is easy to mistake a licence check for a
   security control.

## Decision

- **The licence is verified in the Python package `tabayyun.licence`, with `cryptography`**
  (Ed25519; already a dependency for the OIDC tokens and the sealed credentials). The core
  is not touched and gates nothing. Reasons:
  - Every decision of the list above is taken in Python. A verifier in the core would be
    called from Python, which would then act on its answer; the check would be no harder to
    remove than one in Python, and it would be one more crossing of the binding.
  - The core would need a clock, a file and a setting to do it alone, which is what its
    purity rules out, or it would be handed all three by the caller, which is the Python
    verifier with extra steps.
  - The core would gain dependencies (an Ed25519 crate, base64, and the `cargo deny` review
    of each) to do what a present dependency of the api does.
  - The command-line binary would carry code that it must not act on.
- **An install holds public keys only.** `TABAYYUN_LICENCE_PUBLIC_KEYS` is a list of
  `key_id:base64` pairs, so a vendor can change keys: a licence names the key that signed it,
  and the old and the new key are configured side by side while licences of both are in the
  field. The private key is read by the issuing command from a file named on its command
  line and from nowhere else; no key material is in the repository, and the tests make their
  keys at run time.
- **No public key is "off", and off is the absence of the mechanism.** `Licensing.status()`
  is then one constant that allows everything; the feature dependencies are not added to the
  routers at all (`create_app`), no statement about a licence reaches the database, and no
  file is read. The project's own builds and every install before this spec are in that
  state.
- **A licence that cannot be used narrows an install; it never stops it and never hides or
  deletes anything.** A missing, invalid, not yet valid or ended licence (past the grace
  days) leaves sign-in, every read, runs of existing suites, alerts and the admin area as
  they are. It refuses growth (a new series, a new member) and the optional features, and a
  run skips the checks of packs other than `tby`. The process starts in every state, so that
  an operator can sign in and read why under Admin, Licence. `DELETE` routes of the gated
  features pass in every state: what exists can always be taken away. For embed keys and
  for service accounts with their tokens the listing `GET` routes pass as well, since what
  cannot be listed cannot be found to remove; those two features are refused where they
  are used (the frame, a request with a token).
- **The counts are the install's, and the database counts them.**
  `tabayyun_licence_usage()` (migration 0047) is a `SECURITY DEFINER` function of the owner
  that returns three numbers (series, seats, invited emails without a seat) and no row of any
  tenant. A creation counts in its own transaction, so two requests that race at a limit can
  pass it by what each creates; that is accepted (spec 095, behaviour 3), and no lock is
  taken for it.
- **The seat limit is enforced where a membership is made, inside the database function.**
  The api tells the function the limit through a transaction-local setting
  (`tabayyun.max_seats`) before it calls `tabayyun_login` or `tabayyun_accept_invitations`.
  The function leaves an invitation open, instead of accepting it, when the person holds no
  seat yet and none is free, and says so through a second transaction-local setting. Unset,
  the function accepts as before, and with licensing off, or a licence without a seat limit,
  the api sets nothing. The first owner (`TABAYYUN_ADMIN_EMAIL`) is made by `tabayyun_login`
  itself and is not held to the limit: an install must be able to get its administrator.
- **The last state the api saw is one row, written by a function that also writes the audit
  event.** `tabayyun_record_licence_state` compares the state and the licence id with the
  row of `licence_state` under an advisory lock and, when they differ, writes the row and one
  `licence.changed` event in every org (the system as actor) in one transaction. The app
  role reads the table and cannot write it. Several api processes record one change once.
  The api asks at its start and on `GET /api/licence`, which every signed-in page requests:
  a state changes with the clock as well as with the file, and the api has no timer. Each
  process remembers what it recorded, so an unchanged state costs a comparison.
- **The mechanism is a commercial control, not a security control, and is documented as
  such.** The signature stops a licence from being forged or altered by someone who does not
  hold the vendor's private key. It does not stop an operator who controls the host: the
  clock can be set back, the source is open and can be rebuilt without the check, the
  database owner can edit `licence_state` and the counts' inputs, and the transaction-local
  seat limit is set by the same login it binds. None of that is defended against, and the
  threat model says so. Nothing else in the product's security rests on a licence: a licence
  grants no access and no role, and its refusals are not `auth.refused` events.

## Alternatives considered

| Option | Pros | Cons | Why not now |
|---|---|---|---|
| Verify in the Rust core, as the architecture document said | one verifier for the api and the command-line binary; harder to read than Python for someone who wants to remove it | the core needs a clock, a file and settings or is handed them; new crates; the decisions are still taken in Python; the binary is not to be gated (spec 095) | it moves the signature check away from everything that uses its answer and buys no protection against the only party that could attack it |
| Verify in the core and make it refuse to run checks of a pack without a licence | pack gating cannot be skipped by the caller | a pure library would read process-wide state; every test and the command-line binary would need a licence or a switch; an Apache-2.0 library that refuses to compute is a fork away from not refusing | the spec puts the core and the binary out of scope; the owner can revisit it with a commercial edition |
| Stop the process on a missing or invalid licence | simple; nothing runs unlicensed | an expired file at 02:00 takes monitoring of a plant's data down; the operator cannot sign in to see why; data written under the licence becomes unreachable | availability of what exists is worth more than the leverage |
| A seat limit checked in Python before `tabayyun_login` | no change to a database function | the person is not known before the function has run, and the membership is made inside it; a check afterwards would have to undo a membership or roll the sign-in back | the function is the one writer, so the rule belongs there |
| Pass the seat limit as a new argument of `tabayyun_login` and `tabayyun_accept_invitations` | explicit | two signatures change, so an api process of the release before, still running after the migration, calls functions that are gone | a transaction-local setting is read by the new function and ignored by nothing: an api that does not set it gets the old behaviour |
| Count series and seats from the application with row-level security switched off for the query | no function | the app role cannot bypass RLS, and prod refuses a login that can (spec 007) | a function that returns three numbers is the narrow way across orgs, as 0023 and 0046 do it |
| Keep the last seen state in a file or in memory | no table | replicas would each announce the same change; a restart would announce it again | the spec asks for one event per change |
| Bind a licence to a machine or an install id; revocation lists; online activation | a copied licence file is of no use elsewhere | an air-gapped site has no way to activate or to fetch a list; an install id is data the operator controls | out of scope of spec 095; the period of validity is the bound on a leaked file |
| JWT (EdDSA) as the file format | a known format, libraries everywhere | algorithm agility and header parsing are the part of JWT that goes wrong; the embed tokens already need care to pin one algorithm | one fixed prefix, one algorithm, nothing to negotiate |

## Consequences

- The architecture document's licensing bullet now names the api package; the threat model
  has the licence in its cryptography inventory, its security events and its residual risks.
- Migration 0047 replaces `tabayyun_accept_invitations` (same signature, `CREATE OR REPLACE`,
  grants kept) and adds one table and two functions. The downgrade puts the function of 0006
  back.
- A licence that gates `api_tokens` refuses requests that come with a token as well as the
  routes that manage tokens. The Flight service asks for `flight` only: its callers
  authenticate with API tokens, and a licence with `flight` and without `api_tokens` serves
  Flight to the tokens that exist and lets nobody make new ones. Who issues licences should
  name both.
- The re-scoring of a corrected layer (spec 036) replays the checks of the run it compares
  with and is not filtered by the licence: it stores a score pair and no finding. Check packs
  are enforced where a run starts.
- An invited person who finds no seat is signed in without access and is told why on the
  "No access yet" page; the invitation stays open and is accepted at a later sign-in. There
  is no audit event for it: the admin's Licence page shows the seats in use and how many
  open invitations cannot be accepted.
- A file of a file-drop source whose new series would pass the limit is recorded as failed
  with the reason. Like every failed file it is read again when it changes, and the same
  bytes under the same name are not a change: after a renewal the operator drops it under
  a new name or with changed content.
- Usage on the admin page may be 30 seconds old per api process; the limits never read that
  cache.
- Clock rollback, a rebuilt image and a database owner who edits the state are not
  detected. That is stated, not mitigated.

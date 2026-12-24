# Spec 087 — API tokens and service accounts

Sprint 19, story S19-2. Depends on: ADR-0007 and spec 007 (roles, `authorize()`, row-level
security), spec 013 (the session and the CSRF guard), spec 014 (workspaces, members, the
admin API, the audit log), spec 015 (rate limits), spec 040 (how a secret token is stored as
a keyed hash and looked up before the org is known), spec 055 (log context), ADR-0034 (this
spec's decision record). Packages: `api/` (`auth`, `authz`, a new `services/api_tokens.py`,
`routers/`, migration 0041), `web/` (workspace settings), `docs/`, `deploy/README.md`.

## Goal

A program can use the API without a browser session. A workspace admin creates a service
account, a principal that is no person, gives it a role in the workspace and issues tokens
for it. A request that carries a token acts as that service account, in that one workspace,
with at most the role the token was issued for, until the token expires or is revoked. Only
a keyed hash of a token is stored; the token itself is shown once. Everything a person can
do only as an org admin, as themselves or with a fresh passkey stays closed to tokens.

## User story

As a data engineer, I give our nightly export job a token that can read one workspace for
ninety days, and when the job is retired I revoke it without touching anyone's login.

## Interface

### Tables (migration 0041; tenant tables with RLS as the others)

- `users` gains `kind` (`person` | `service`, default `person`). A service user has no
  identity at the identity provider and no session; whatever the model requires of a
  person's row (an email) is not required of it.
- `service_accounts`: `user_id` (PK, FK `users` ON DELETE CASCADE), `org_id`,
  `workspace_id` (FK, CASCADE), `name` (1 to 100 characters, unique per workspace),
  `created_by`, `created_at`, `disabled_at`. Its role is its row in
  `workspace_memberships` for that workspace (`viewer` or `editor`), nothing else: no org
  membership role above member, no team.
  *Edited during implementation:* the app login cannot write `users` (spec 007), so the
  user row is made, renamed and retired by a trigger of `service_accounts` that runs as the
  owner after row-level security has let the account's row in; the foreign key to `users`
  is therefore deferred. A second trigger keeps a service user out of sessions, identities
  and teams and holds its memberships to `member` and to `viewer` or `editor` in its own
  workspace, so that the rule above does not rest on application code alone.
- `api_tokens`: `id`, `org_id`, `workspace_id`, `service_account_id` (FK, CASCADE), `name`
  (1 to 100), `role` (`viewer` | `editor`), `prefix` (the first 8 characters of the secret
  part, shown to tell tokens apart), `token_hash` bytea unique (HMAC-SHA-256 with the
  server's secret, as sessions and shares), `expires_at` (required), `created_by`,
  `created_at`, `last_used_at`, `revoked_at`, `revoked_by`.

### The token

`tby_<8 characters>_<43 characters>`: URL-safe random, 32 bytes of entropy in the secret
part. Sent as `Authorization: Bearer <token>`.

### Settings

`TABAYYUN_API_TOKEN_MAX_DAYS` (default 366): the longest life a token may be given.
`TABAYYUN_API_TOKEN_DEFAULT_DAYS` (default 90).

### API (workspace admin; creating and revoking need what the admin API's other sensitive
changes need, a fresh passkey where the install asks for one)

- `GET /api/service-accounts` → `{items: [{id, name, role, disabled, created_at, tokens:
  n}]}`; `POST` `{name, role}` → 201; `PATCH /api/service-accounts/{id}` `{name?, role?,
  disabled?}`; `DELETE` → 204 (its tokens go with it; what it created stays, attributed to
  a deleted user as for a removed person).
  *Edited during implementation:* `tokens` counts the tokens that can be used now (neither
  revoked nor expired). "As for a removed person" is taken literally: the service user's
  row stays, without any membership and disabled, so `created_by` and the audit log keep
  naming the account; deleting the row would have set both to null. A passkey is asked for
  every change (also `PATCH` and deleting an account), not only for creating and revoking:
  raising a role or enabling an account is as sensitive.
- `GET /api/service-accounts/{id}/tokens` → tokens without any secret: `{id, name, role,
  prefix, expires_at, created_at, last_used_at, revoked_at, state}` (`active` | `expired` |
  `revoked`).
- `POST /api/service-accounts/{id}/tokens` `{name, role?, expires_in_days?}` → 201 with the
  same object plus `token`, the only time it is returned. `role` defaults to the account's
  and may not be above it.
- `DELETE /api/api-tokens/{id}` → 204: revoked now.
- 422 codes: `name_taken`, `invalid_role` (not viewer or editor), `role_above_account`,
  `invalid_expiry` (below 1 day or above the maximum), `account_disabled`.
  *Edited during implementation:* also 422 `invalid_name` (not 1 to 100 characters, the
  admin API's code) and `too_many` (behaviour 11), and 409 `tokens_unavailable` when the
  install has no session secret (dev mode without one), as `links_unavailable` for shares.
- Audit: `service_account.created|updated|deleted`, `api_token.created|revoked`, never the
  token or its hash; the prefix is in the details.

### Web

Workspace settings gain "API tokens": the service accounts with their tokens' state, create
and disable an account, issue a token (shown once with Copy and the sentence that it will
not be shown again), revoke a token.

*Edited during implementation:* there is no workspace settings page; what a workspace's
admins manage (publish targets, shares) lives in the admin area as tabs for the current
workspace, so "API tokens" is a tab there (`/admin?tab=tokens`), behind the same passkey
gate.

## Behaviour

1. **Authentication.** A request with an `Authorization` header whose scheme is `Bearer` is
   a token request and nothing else: the session cookie is not looked at. A token that is
   malformed, unknown, expired, revoked, or whose account is disabled or deleted answers
   401 `invalid_token`, the same in every case, with `WWW-Authenticate: Bearer`. The lookup
   is by the keyed hash through a `SECURITY DEFINER` function, as a session's.
2. **Principal.** A token request acts as the service account's user in the token's org,
   with a grant: the token's id, workspace and role. `get_principal` returns it in every
   auth mode (also `dev`).
3. **Workspace.** The request's workspace is the token's. An `X-Tabayyun-Workspace` header
   naming another answers 404, as a workspace the caller cannot see.
4. **Role.** `require(action)` allows what the lower of the two allows: the service
   account's role in the workspace now, and the token's role. A viewer token cannot mutate
   even while the account is an editor.
5. **What a token never opens**, whatever its role: every route that is not authorised
   through `require()` in a workspace (the org admin API, members, teams and invitations;
   the caller's own account, sessions and passkeys; the login and logout routes), the
   management of service accounts and tokens themselves, shares management, source
   credentials (creating or changing a source), and anything that asks for a fresh passkey.
   These answer 403 `token_not_allowed`. The list is enforced by the dependencies, and a
   test walks every route of the app with a valid editor token and asserts for each one
   either that it is on the allowed list or that it answers 401/403/404.
   *Edited during implementation, each more restrictive than the text above:*
   (a) every route outside the allowed list answers exactly 403 `token_not_allowed` to a
   valid token, also the routes that answer anybody (`/healthz`, `/api/version`, the
   sign-in options, the login routes, the link door of a share): the refusal is a
   dependency of the whole app, with no list of exceptions;
   (b) these editor and viewer routes are closed as well, by the route
   (`require(action, tokens=False)`): publishing a series to a target and approving a
   correction (both write outside the workspace: an approval publishes), rejecting a
   correction (a person's decision, as approving), registering series of a source,
   searching it, importing its metadata and checking its connection (they widen or probe
   what is reached through the source's stored credentials), and saved finding filters
   (the caller's own);
   (c) every `manage` route is closed, not only the ones named: also alert rules, reports,
   repair flows and publish targets.
   Open at editor level and not obvious: starting a fetch or an ingest of an existing
   source, and running a suite (which may fetch). They read through a connection an admin
   set up, into the token's workspace.
6. **CSRF.** A token request sends `X-Tabayyun-Request: 1` on unsafe methods like every
   other client; the guard is unchanged.
7. **Use.** `last_used_at` is written at most once in five minutes per token. A request's
   log lines carry `token_id` beside `user_id`; the token is in no log line, no audit event
   and no error message. Audit events of what a token did name the service account as the
   actor and the token's id in their details.
8. **Guessing.** Failed token authentications count against a rate limit per client
   address (`auth.token`, 30 a minute), answered 429 as the other limits.
   *Edited during implementation:* only failures count, and an address over the limit is
   answered 429 for whatever it presents until its minute ends, a usable token included:
   otherwise the limit would not stop the guess that is right.
9. **Expiry and revocation** take effect on the next request; nothing is cached across
   requests. A disabled account's tokens stop working and work again when it is enabled.
10. **A service user is no person**: it cannot sign in, has no sessions, is not offered in
    pickers of people (assignees, share recipients, invitations), and is shown in the
    members list as a service account. Removing its workspace membership is done by
    deleting or disabling the account.
    *Edited during implementation:* "the members list" is the workspace's access list
    (`GET /api/admin/workspaces/{id}/access`, `kind: "service"`), where its role is shown
    and cannot be changed or removed (422 `service_account`). The org's member list
    (`/api/admin/members`) is a list of people, keyed and paged by email, and leaves
    service accounts out; changing or removing one there is 404.
11. Limits: at most 50 service accounts in a workspace and 20 unrevoked tokens per account
    (422 `too_many`).

## Decisions (ADR-0034)

- **A token acts as a service account, a user row of its own**, so that every table that
  names an actor (audit, `created_by`) and the one authorisation path (`authorize()`) work
  unchanged, and so that rotating a token does not change who acted.
- **Bound to one workspace, at most editor.** Administration by token is not offered: the
  blast radius of a leaked token is one workspace's data, never its members or its secrets.
- **A keyed hash, shown once, with a visible prefix**; expiry is mandatory.
- **Bearer wins over the cookie and never falls back**, so that a request is never
  authenticated by something its sender did not mean.
- **Deny by default for routes outside `require()`**, proved by a walk over the routes.
- **No scopes finer than the role** (per resource or per action) in this spec.

## Acceptance criteria

- [x] A viewer token reads and cannot mutate (403); an editor token mutates; an expired, a
      revoked and a disabled account's token are 401 `invalid_token`; only the hash is in
      the database (a test searches the tables' text for the token).
- [x] The token's workspace is the only one it reaches; another org's token reaches nothing
      of this org (row-level security test).
- [x] The walk over all routes with an editor token (behaviour 5) passes, and fails when a
      route outside `require()` is added without a decision (the test's own allow list).
- [x] The lower of account role and token role decides; lowering the account's role lowers
      a live token.
- [x] Bearer never falls back to the cookie: a request with a valid session cookie and an
      invalid token is 401.
- [x] Rate limit on failures; `last_used_at` throttled; log and audit hold no token (the
      redaction tests' scenarios extended).
- [x] The management API: every error code, the limits, audit events, a viewer and an
      editor cannot manage, a token cannot manage.
- [x] The web creates an account, issues a token shown once, revokes it.
- [x] The threat model, the security baseline (the API-token item), the ASVS self-assessment
      rows that named G1 and `deploy/README.md` say what now holds; ADR-0034 exists.
- [x] The migration upgrades and downgrades; `make lint` and `make test` pass.

## Test cases

Unit: token format, parse and hash; role arithmetic; expiry bounds.

Database (`api/tests/db/test_api_tokens.py`): the acceptance cases; the route walk;
isolation; throttled use; deleted account; `X-Tabayyun-Workspace` mismatch; dev auth mode.

Web: the settings section, once-only display, errors in words.

## Out of scope

- OAuth client credentials, token exchange, personal access tokens of a person.
- Scopes per resource or action; an org-wide token; admin by token.
- CORS for browser-based API clients (tokens are for servers).
- Per-organisation identity providers (S19-1), embeds (S19-3), SCIM (S19-4).

## Implementation notes

What was built, where, and what was not verified.

**Migration 0041** (`db/migrations/versions/0041_api_tokens.py`): `users.kind`, `users.email`
nullable with `ck_users_person_email` ((kind = 'service') = (email IS NULL)),
`service_accounts`, `api_tokens`, both under the tenant policy; `tabayyun_api_token(hash)`
(`SECURITY DEFINER`, `STABLE`, callable by the app role only) returns the token's id, the
account's org, workspace and user, the token's role and three flags (expired, revoked,
disabled); `tabayyun_service_account_user()` (`SECURITY DEFINER` trigger, after insert,
update and delete) keeps the user row; `tabayyun_person_only()` (invoker's rights, on
`sessions`, `user_identities`, `team_members`, `org_memberships`, `workspace_memberships`)
is the guard. The downgrade deletes tokens, accounts and the service users: what they
created keeps no creator, their audit events no actor.

**The token** (`auth/api_tokens.py`): `tby_<8>_<43>`, the 43 from `secrets.token_urlsafe(32)`
and the 8 their first characters; `HMAC-SHA256(session secret, whole token)` is stored.
`authenticate()` hashes and looks up whatever was presented, then judges it.

**Authentication** (`auth/deps.py::current_token`): one short transaction without a tenant
context for the lookup, the read of the failure counter and the throttled write of
`last_used_at` (the write names the token's org first, since `api_tokens` is under
row-level security). `current_session` returns nothing for a bearer request and never reads
its cookie; `require_session` and `require_recent_passkey` refuse a token.

**The grant** (`authz/scope.py::TokenGrant` on `Principal`; `authz/policy.py`): held in
`authorize()`, `workspace_role()`, `workspace_roles()` and `visible_workspaces()`: no role
outside the grant's workspace, the lower of the two roles inside it (`roles.capped`), and
no action outside `TOKEN_ACTIONS` (`read`, `write`).

**The refusal** (`authz/deps.py`): `token_gate` is a dependency of the app
(`FastAPI(dependencies=[...])`), so it runs before any route's own; it lets a token through
only when the matched route's dependency tree holds a `require()` marked open to tokens.
`require()` marks itself open when its action is in `TOKEN_ACTIONS` and the route did not
pass `tokens=False`, and refuses a token itself otherwise.

**Route classes** (189 route-and-method pairs; `tests/db/test_api_tokens.py` holds the
lists): 80 open to tokens (57 `read` for a viewer or an editor token, 23 `write` for an
editor token); 42 authorised through `require()` and closed to tokens (32 `manage`, 10
closed by the route); 64 without `require()` (the admin API with invitations 25, the two
doors of a share 20, the auth routes 10, and `/api/checks`, `/api/checks/catalogue`,
`/api/checks/run`, `/api/events`, `/api/plugins`, `/api/shared-with-me`, `/api/workspaces`,
`/api/version`, `/healthz`); 3 documentation routes that are no API routes and are never
served in prod.

**Management** (`services/api_tokens.py`, `routers/service_accounts.py`): the workspace's
row is locked for a change, so names and the two limits hold under concurrent requests.

**Log and audit**: `user_id` and `token_id` are bound to the request's log context;
`audit.record` adds `token_id` to the details of every event written during a token's
request (a context variable set where the token is authenticated and cleared at the start
of every request). A refused token writes `auth.rejected` with `reason=token_<why>`.

**Service users in what assumed a person**: changed are the org member list and member
lookup, the team and workspace member pickers (`teams.org_user`), removing a workspace
member, the share subjects and a share's user subject, the assignee list (and with it who a
finding can be assigned to), `Person` in the admin API (`kind`, an empty email), `/me`
(typing only). Checked and left: `tabayyun_login` (matches by identity or by email; a
service user has neither, and the guard refuses it an identity), `tabayyun_accept_invitations`
(reads the user's email: null matches nothing), invitations (by email), sessions (the guard),
the admin bootstrap (by email), the "user disabled" path of sessions (a service user has
none), report and alert recipients (typed addresses, not users), `created_by` and actor
names (they read `display_name`, which the account's name is).

**Web**: `web/src/apiTokens.ts`, `web/src/pages/admin/ApiTokens.tsx`, a tab in
`Admin.tsx`; the audit log names a service account by its name, the workspace access list
shows one without a role menu or a remove button. The issued token is taken out of the
mutation's result before the query client keeps it, and lives in the component's state
until "Done".

**Existing tests changed**, each because this spec changes what it pinned:
`test_rate_limit_rules.py` (the bucket table gains `auth.token`);
`db/test_rate_limits.py::test_every_bucket_is_used_by_a_route` (also reads `auth/deps.py`,
where the token bucket is counted for every route);
`db/test_audit.py::test_an_event_records_actor_ip_and_agent` (the actor has `kind`);
`db/test_shares.py::test_link_door_needs_no_session_and_opens_nothing_else` (a link's token
sent as `Authorization: Bearer` is now 401 `invalid_token`, not `not_authenticated`, and
each path presents it from its own address because such failures are limited);
`db/test_migrations.py` (`EXPECTED_TABLES`); `db/test_rls.py` (the seed makes an account and
a token per org; routes, read-backs, lists and the seeded audit actions gain theirs);
web: the admin tab lists in `AdminWorkspaces.test.tsx` and `admin.shares.test.tsx`, the
audit areas in `AdminAudit.test.tsx`.

**Not verified**:
- Timing: unusable tokens take the same steps (hash, lookup, counter), which was read in
  the code and not measured; a usable token's request does one write the others do not.
- The web was tested with a fake API in jsdom, not in a browser against the real api; the
  clipboard path was tested with a stub.
- The by-hand run was in dev auth mode against a local database (accounts, tokens, a viewer
  and an editor token on a read and a write route, disabling, revoking, deleting). Oidc
  mode, with the passkey gate, was exercised by the database tests against the fake
  identity provider only, never against Keycloak.
- Behind the edge (Caddy, CapRover's nginx): that the `Authorization` header reaches the
  api unchanged and that `X-Real-IP` keys the failure limit was not tried.
- The Helm chart only gained the two settings in its pass-through list; it was not
  rendered or installed.
- The ASVS self-assessment was changed in the two rows that named G1; no other row was
  judged again (a token is a new credential, and chapters V6 and V7 were not re-read).
- The Mermaid diagrams were parsed with Mermaid, not looked at as GitHub renders them.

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
- `GET /api/service-accounts/{id}/tokens` → tokens without any secret: `{id, name, role,
  prefix, expires_at, created_at, last_used_at, revoked_at, state}` (`active` | `expired` |
  `revoked`).
- `POST /api/service-accounts/{id}/tokens` `{name, role?, expires_in_days?}` → 201 with the
  same object plus `token`, the only time it is returned. `role` defaults to the account's
  and may not be above it.
- `DELETE /api/api-tokens/{id}` → 204: revoked now.
- 422 codes: `name_taken`, `invalid_role` (not viewer or editor), `role_above_account`,
  `invalid_expiry` (below 1 day or above the maximum), `account_disabled`.
- Audit: `service_account.created|updated|deleted`, `api_token.created|revoked`, never the
  token or its hash; the prefix is in the details.

### Web

Workspace settings gain "API tokens": the service accounts with their tokens' state, create
and disable an account, issue a token (shown once with Copy and the sentence that it will
not be shown again), revoke a token.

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
6. **CSRF.** A token request sends `X-Tabayyun-Request: 1` on unsafe methods like every
   other client; the guard is unchanged.
7. **Use.** `last_used_at` is written at most once in five minutes per token. A request's
   log lines carry `token_id` beside `user_id`; the token is in no log line, no audit event
   and no error message. Audit events of what a token did name the service account as the
   actor and the token's id in their details.
8. **Guessing.** Failed token authentications count against a rate limit per client
   address (`auth.token`, 30 a minute), answered 429 as the other limits.
9. **Expiry and revocation** take effect on the next request; nothing is cached across
   requests. A disabled account's tokens stop working and work again when it is enabled.
10. **A service user is no person**: it cannot sign in, has no sessions, is not offered in
    pickers of people (assignees, share recipients, invitations), and is shown in the
    members list as a service account. Removing its workspace membership is done by
    deleting or disabling the account.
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

- [ ] A viewer token reads and cannot mutate (403); an editor token mutates; an expired, a
      revoked and a disabled account's token are 401 `invalid_token`; only the hash is in
      the database (a test searches the tables' text for the token).
- [ ] The token's workspace is the only one it reaches; another org's token reaches nothing
      of this org (row-level security test).
- [ ] The walk over all routes with an editor token (behaviour 5) passes, and fails when a
      route outside `require()` is added without a decision (the test's own allow list).
- [ ] The lower of account role and token role decides; lowering the account's role lowers
      a live token.
- [ ] Bearer never falls back to the cookie: a request with a valid session cookie and an
      invalid token is 401.
- [ ] Rate limit on failures; `last_used_at` throttled; log and audit hold no token (the
      redaction tests' scenarios extended).
- [ ] The management API: every error code, the limits, audit events, a viewer and an
      editor cannot manage, a token cannot manage.
- [ ] The web creates an account, issues a token shown once, revokes it.
- [ ] The threat model, the security baseline (the API-token item), the ASVS self-assessment
      rows that named G1 and `deploy/README.md` say what now holds; ADR-0034 exists.
- [ ] The migration upgrades and downgrades; `make lint` and `make test` pass.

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

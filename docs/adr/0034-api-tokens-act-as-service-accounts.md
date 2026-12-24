# ADR-0034: An API token acts as a service account, in one workspace, and never administers

- **Status:** Accepted
- **Date:** 2026-12-24
- **Deciders:** maintainers (standing decision on technical design)

## Context

Until now the api took the session cookie and nothing else (ADR-0005: a backend for the
frontend, no token in the browser). A program that reads a workspace every night had no
way in but a person's cookie. Spec 087 gives programs a way of their own, and with it the
api gets a second way to say who a request is.

That is the kind of change where the first design sets what a leak costs. Four questions
had to be answered once, and the same way everywhere: who acts when a token acts; how much
a token can ever do; what is stored of it; and what happens on every route that was written
when only people could call it.

## Decision

- **A token acts as a service account, and a service account is a user row of its own.**
  `users.kind` is `person` or `service`. A service user has no email, no identity at the
  identity provider and no session; it is an org member (`member`) with one workspace role.
  Every table that names an actor (`audit_events`, the `created_by` columns) and the one
  authorisation path (`authorize()`, ADR-0007) work unchanged, and rotating a token does not
  change who acted. The app login still cannot write `users`: a service user's row is made,
  renamed and retired by a trigger of `service_accounts`, which runs after row-level
  security has let the account's row in.
- **Bound to one workspace, at most editor.** A token's request holds the lower of the
  account's role now and the role the token was issued for (`viewer` or `editor`), in the
  account's workspace only; a header naming another workspace is 404. `manage` is not an
  action a token can perform. What a leaked token costs is therefore one workspace's data,
  read or changed, and never its members, its sources' credentials, its shares or its
  tokens.
- **A keyed hash, shown once, with a visible prefix; expiry is mandatory.** The token is
  `tby_<8>_<43>`: 32 random bytes, and their first characters again as a prefix that is
  stored in the clear to tell tokens apart. The table holds HMAC-SHA256 of the token under
  the session secret, as for sessions and share links, and the token is in one response.
  A token lives 90 days unless told otherwise and at most
  `TABAYYUN_API_TOKEN_MAX_DAYS` (366).
- **`Authorization: Bearer` wins over the cookie and never falls back.** A request with
  that header is a token request and nothing else: the cookie is not read, and an unusable
  token beside a valid cookie is 401. A request is never authenticated by something its
  sender did not mean.
- **One answer for every unusable token.** Malformed, unknown, expired, revoked, of a
  disabled or a deleted account: 401 `invalid_token` with `WWW-Authenticate: Bearer`. The
  presented value is always hashed and looked up first and judged afterwards, so the cases
  differ in neither answer nor work done; the log line says which it was. The lookup crosses
  orgs by design, through a `SECURITY DEFINER` function that names the token, its account's
  org, workspace and user, its role and three flags, and nothing else. Everything after it
  runs in that org under row-level security, as a session's request does.
- **Deny by default for every route outside `require()`.** A dependency of the whole app
  (`authz.deps.token_gate`) runs before any other: a token request passes only when the
  matched route has, among its dependencies, a `require()` with an action a token may
  perform that the route did not close. Nothing else opens a route, so a route added later
  with `get_principal`, `require_session`, the admin gate or no caller at all is closed to
  tokens without anyone remembering to close it. `require()` refuses a token again itself,
  and so do `require_session` and the passkey gate. A test walks every route of the app with
  a valid editor token against an allow list written out in the test.
- **Some editor routes stay a person's.** A route can close itself with
  `require(action, tokens=False)`. Closed this way are: what reaches outside the workspace's
  data (publishing a series to a target; approving a correction, which publishes; probing,
  browsing or widening what is read from a source's system), a person's decision (approving
  and rejecting a correction) and a person's own things (saved filters). Fetching and
  ingesting through a source an admin set up, and running a suite, stay open: without them
  a token could not do the nightly job it exists for.
- **Managing accounts and tokens needs what the admin API's changes need.** A workspace
  admin, and for every change a passkey sign-in within `TABAYYUN_PASSKEY_FRESH`.
- **Guessing is limited per client address.** Failed authentications count in `auth.token`
  (30 a minute); an address over the limit is answered 429 whatever it presents next.
- **A service user is kept out of what is a person's in the database too.** A trigger
  refuses it a session, an identity, a team, an org role above `member` and a workspace
  role other than `viewer` or `editor` in its own workspace.

```mermaid
flowchart TD
    R["Request"] --> B{"Authorization: Bearer?"}
    B -->|no| C["Cookie session as before<br/>(spec 013)"]
    B -->|yes| H["Hash the value, look it up<br/>(SECURITY DEFINER, no org yet)"]
    H --> L{"address over the<br/>failure limit?"}
    L -->|yes| X429["429 rate_limited"]
    L -->|no| U{"well formed, found, not expired,<br/>not revoked, account enabled?"}
    U -->|no| X401["401 invalid_token<br/>(counted)"]
    U -->|yes| G{"route has a require()<br/>open to tokens?"}
    G -->|no| X403["403 token_not_allowed"]
    G -->|yes| W{"header names<br/>another workspace?"}
    W -->|yes| X404["404 not found"]
    W -->|no| A["authorize(): lower of the account's role<br/>and the token's, in the token's org (RLS)"]
    A -->|too low| X403b["403 not allowed to write"]
    A -->|enough| OK["The route runs as the service account"]
```

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| Personal access tokens of a person | no new kind of user | a token is as strong as its person, an admin's token administers, and a job dies with a leaver | the blast radius would be the person's whole reach |
| A token row as the principal, without a user | no change to `users` | every actor column and `authorize()` would need a second kind of actor | one path stays one path |
| OAuth client credentials at the identity provider | standard; expiry and rotation at the IdP | a second trust path to verify (JWTs, audiences, keys), per-install Keycloak set-up, and a workspace scope the IdP knows nothing about | more to get wrong than a hashed random token; possible later beside it |
| Scopes per resource or action | least privilege per job | a second authorisation model beside roles, to be kept in step with every route | the role is the scope in this spec |
| An org-wide or admin token | one token for everything | a leak costs the org | not offered |
| A hand-kept list of routes closed to tokens | simple | the route added next year is open until someone remembers | the default must be refusal |
| A bearer header that falls back to the cookie | a browser extension that adds a header keeps working | a request authenticated by a credential the sender did not present | never |
| Storing the token encrypted, to show it again | convenience | the database, with the key, would give every token back | shown once |
| Deleting the user row with the account | no rows left over | the audit log and `created_by` would lose who acted (`ON DELETE SET NULL`) | the row is retired and kept |

## Consequences

- Migration 0041: `users.kind`, `users.email` nullable with a check that ties the two,
  `service_accounts`, `api_tokens`, two trigger functions and the lookup function. Its
  downgrade deletes tokens, accounts and the service users; what they created keeps no
  creator and their audit events no actor.
- `users.email` is `None` for a service user. Lists of people (org members, assignees,
  share recipients, the picker of the workspace access list) leave service users out; the
  workspace access list and the audit log show them as service accounts.
- Every route not authorised through `require()` answers a token 403, also the ones that
  answer anybody: `/healthz`, `/api/version`, the sign-in options, the login routes and the
  link door of a share. A probe that sends a bearer header to `/healthz` is refused.
- `GET /api/workspaces`, the check catalogue (`/api/checks`), the stateless check run and
  the live event stream are closed to tokens, because they are not authorised through
  `require()` in a workspace. Opening any of them is a decision per route.
- Every token request costs one short transaction before the route's own: the lookup, the
  read of the failure counter and, at most once in five minutes, the write of
  `last_used_at`.
- The session secret is now also the key of token hashes: rotating it ends every token, as
  it ends every session and share link.
- A job that a token's request queued runs later as the service account without the
  token's cap (the worker has no request); it was authorised when it was queued.
- A deleted workspace takes its service accounts and tokens with it; their user rows stay,
  retired.
- Not built: OAuth client credentials, scopes finer than the role, an org-wide token,
  administration by token, CORS for browser clients, a "last used from" address, an
  expiry reminder.

# ADR-0020: Shares are read through their own routes, with a keyed token hash

- **Status:** Accepted
- **Date:** 2026-12-01
- **Deciders:** maintainers (standing decision on technical design)

## Context

`docs/architecture/04-authz-and-sharing.md` and ADR-0007 sketch sharing before any of it was
built: a share adds to a principal's effective role on a resource, a link viewer is a
synthetic principal that goes "through the same code path as a logged-in viewer", and only
the SHA-256 hash of a link token is stored. Spec 040 builds shares (S12-1) on what the code
has become since:

- `authorize()` works on a workspace, not on a resource. Routes take a `Scope` (org and
  workspace) and every list, search and export of a workspace is open to whoever has it.
- A share is narrower than a workspace role in two ways: it names one resource, and it has a
  locked scope (window, layer, filter). Neither can be expressed as a role.
- Session tokens are stored as HMAC-SHA256 under `TABAYYUN_SESSION_SECRET`, not as a bare
  SHA-256.
- There is no password hashing in the code base and no library for it among the
  dependencies.

## Decision

- **A share opens its own routes and no others.** `/api/share/{token}` (no login) and
  `/api/shared/{share_id}` (the grantee, signed in) lead to read-only routes that compute
  their answer from the share's workspace and stored scope. A share never makes a
  workspace route (`/api/series/...`, `/api/findings`, ...) visible, and `authorize()` and
  `effective_role()` do not read shares. The link reader is not a `Principal`.
- **The routes reuse the services** the workspace routes use (`Scope` built from the share),
  so what is shown is computed by the same code; what may be asked is decided in one place,
  `authz/shares.py`.
- **Grants are `viewer` for now.** The column allows `editor`; the API refuses it until a
  share route exists that writes (triage through a share), instead of storing a role that
  does nothing.
- **Grants go to users and teams of the org.** A share row lives inside one org's row-level
  security; somebody outside the org gets a link.
- **Link tokens are stored as HMAC-SHA256 under the session secret**, as session tokens
  are. A copy of the table alone then does not let anybody test guessed tokens, and one
  function hashes every token in the code base. Rotating the secret ends all links, as it
  ends all sessions.
- **Passwords are hashed with scrypt from the standard library** (`n=2^15, r=8, p=1`,
  16-byte salt, 32-byte key, parameters stored with the hash) and sent with each request in
  a header; there is no unlock state on the server.
- **An ended share loses its hashes.** Revocation and expiry set `ended_at` and clear the
  token hash and the password hash; the row stays for the inventory and the audit trail.
- **Every refusal of a link is the same 404**, whether the token is unknown, revoked,
  expired, switched off or its resource is gone.
- **Links can be switched off per workspace** (`workspaces.public_links`), not yet per org.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| Shares feed `effective_role()`, link viewer as synthetic principal on the workspace routes | one set of routes, as the architecture sketch says | every workspace route would have to learn resource-level visibility and scope locking at once; one forgotten route leaks a workspace to a link | too much surface for a no-login reader |
| Bare SHA-256 of the token, as the sketch says | no dependency on a secret | a leaked table allows offline checks of candidate tokens; two hashing conventions | the keyed hash costs nothing here |
| Argon2 via a new dependency | the usual recommendation | a new native dependency for one optional field | scrypt is in the standard library and adequate |
| Unlock endpoint that sets a cookie | password sent once | server-side or signed state, CSRF surface on a public POST | a header keeps the door stateless |
| Distinct errors for expired and revoked links | friendlier page | tells a guesser that a token once existed | one answer |

## Consequences

- `04-authz-and-sharing.md` is updated: shares are read through their door; the link
  reader is not a principal; the token hash is keyed.
- A new kind of shareable thing needs its read routes behind the door; it does not come
  for free from the workspace routes.
- "Shared with me" lists grants; it is not a second way into the workspace.
- When resource-level roles arrive (OpenFGA, ADR-0007's upgrade path), grants can move
  into `authorize()`; links stay behind their door.

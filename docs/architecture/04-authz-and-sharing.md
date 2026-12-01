# Authorization and sharing design

## Principals and roles

```
Organisation
 ├─ org roles:        owner, admin, member, billing (org-wide)
 └─ Workspace
     ├─ workspace roles: admin, editor, viewer
     ├─ Team (workspace-scoped group with one workspace role)
     └─ Resource (dataset, suite, dashboard, report, finding view)
         └─ share: (user | team | link) × (editor | viewer) × expiry
```

Effective role in a workspace = **max** of: org role mapping (owner/admin → admin),
workspace membership role, team role. Deny by default. A share is not part of it (ADR-0020):
it gives no role in the workspace and opens only its own routes, see "Sharing".

| Action | viewer | editor | admin | org owner |
|---|---|---|---|---|
| view findings, scores, series | ✔ | ✔ | ✔ | ✔ |
| ack / mute / resolve findings | | ✔ | ✔ | ✔ |
| edit datasets, suites, thresholds | | ✔ | ✔ | ✔ |
| manage sources and credentials | | | ✔ | ✔ |
| manage members, teams, shares | | | ✔ | ✔ |
| org settings, SSO, billing, delete workspace | | | | ✔ |
| read audit log | | | ✔ (workspace) | ✔ (org) |

## Enforcement

1. **Two entry points, no third.** Workspace routes go through
   `authz.authorize(principal, action, workspace)`; route handlers never inline permission
   logic, and `authz.visible_workspaces()` produces the filter for lists. Reading through a
   share goes through `authz/shares.py` (`resolve_link`, `resolve_grant`) and not through
   `authorize()`: see "Shares are read through their own door" below.
2. **Postgres RLS as a safety net.** Every tenant table has `org_id`; policies compare
   against `current_setting('app.org_id')`, set per request/job with `SET LOCAL`. The API
   role is *not* table owner. Background jobs set the context explicitly.
3. **Cross-tenant tests in CI.** For every list/get endpoint: user in org A requests a
   resource of org B → 404 (not 403, to avoid existence leaks).
4. **IDs are UUIDv7.** No sequential IDs in URLs.
5. **Audit.** Every authz-relevant mutation (membership, role, share, credential) writes an
   `audit_events` row.

## Sharing

Spec 040, ADR-0020. A workspace admin lets somebody see one thing without making them a
member of the workspace: a series, a fixed findings list, or the overview.

### Shares are read through their own door

A share never makes a workspace route (`/api/series/...`, `/api/findings`, ...) visible, and
`authorize()` and `effective_role()` do not read shares. It opens read-only routes of its
own, which compute their answer from the share's workspace and its stored scope with the
services the workspace routes use:

- `/api/share/{token}`: the link door, without login;
- `/api/shared/{share_id}`: the grant door, for the share's user or a member of its team,
  signed in. `GET /api/shared-with-me` lists the caller's grants; it is not a second way
  into the workspace.

Who gets in and what may be asked is decided in one place, `authz/shares.py`
(`resolve_link`, `resolve_grant`, the scope and its window). A new kind of shareable thing
needs its read routes behind the door; it does not come for free from the workspace routes.

```mermaid
flowchart LR
    linkDoor["GET /api/share/:token<br/>no login"] --> tokenHash["keyed hash of the token<br/>tabayyun_share_by_token"]
    tokenHash --> orgSession["session in the share's org (RLS)"]
    grantDoor["GET /api/shared/:share_id<br/>signed in"] --> shareSubject["share's user,<br/>or member of its team"]
    shareSubject --> orgSession
    orgSession --> shareAccess["ShareAccess<br/>workspace · resource · locked scope"]
    shareAccess --> readRoutes["read-only routes<br/>series · chart · profile · findings · overview"]
    readRoutes --> readServices["the services of the workspace routes"]
```

### The scope is locked

Fixed at creation and never changed: for a series the layer (`raw` or `corrected`) and a
window (none, fixed, or the last *n* days at the moment of reading); for a findings list its
filter and a window; for the overview its days, asset prefix and source. A reader cannot
widen it: the routes take nothing from the request but the chart's width, a `from`/`to`
that is clamped into the window (`422 outside_scope` outside it) and a list's cursor and
limit.

### Share with a person or team

A `shares` row `(resource_type, resource_id, subject_type=user|team, subject_id, role, scope,
expires_at, created_by)`. The subject is a user or a team of the share's org: the row lives
inside one org's row-level security, and somebody outside the org gets a link. Grants are
`viewer` for now; the column allows `editor`, the API refuses it until a share route writes.
The grantee does not gain workspace membership, and loses the grant when it ends or expires,
when they leave the team, or when their user is disabled. One live grant per subject and
resource.

### Share by link

- Token: 32 random bytes from the OS CSPRNG, base64url in the URL. The table holds
  **HMAC-SHA256 of the token under `TABAYYUN_SESSION_SECRET`**, as for session tokens: a copy
  of the table alone does not let anybody test guessed tokens. The token is shown once, in
  the answer to its creation; rotating the secret ends all links, as it ends all sessions.
- The link reader is **not a principal**: the door does not sign anybody in, and its token
  is accepted nowhere else in the API.
- Resolving: the token's shape, then its hash through the `SECURITY DEFINER` function
  `tabayyun_share_by_token`, which names the share and its org and nothing else; the share
  is then read inside that org's row-level security. Unknown, revoked, expired (whether or
  not the job has run), switched off, or its series gone: **one** `404 share not found`.
- A link always expires (`TABAYYUN_SHARE_LINK_TTL`, at most `TABAYYUN_SHARE_LINK_MAX_TTL`)
  and may have a password: scrypt from the standard library, parameters stored with the
  hash, sent with each request in `X-Tabayyun-Share-Password`; there is no unlock state.
- An ended share (revoked, or ended by the `expire_shares` job) keeps its row for the
  inventory and loses its token hash and its password hash.
- **Per-workspace switch**: `workspaces.public_links`; switched off, every link of the
  workspace answers 404 and none can be made, grants are untouched. Not yet per org.
- Rate limited per IP, per share, and per share and IP for wrong passwords. Creation, change,
  revocation and every link view (`share.viewed`, without an actor) are audit events; the
  token is in the response that creates the link and nowhere else: no other response, no
  event and no log line carries a token or a hash. The door's answers are `no-store`,
  `no-referrer` and `noindex`, and the access log names its path without the token.

### Embeds (later)
Signed JWT (HS256 with per-org secret, `exp` ≤ 1 h) with locked parameters, served in an
iframe with `frame-ancestors` restricted to the customer's domains.

## Upgrade path
If sharing inheritance becomes a graph (folders of dashboards, teams of teams), move the
relationship resolution to OpenFGA behind the same `authorize()` interface. Nothing in the
route handlers changes.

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
| export the access review and record its sign-off (spec 094) | | | | ✔ (org owner and org admin; a fresh passkey sign-in, never an API token) |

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

## API tokens and service accounts

A program calls the API with a token (spec 087, ADR-0034). It is not a fourth role and not a
share:

- A token belongs to a **service account**: a user row of kind `service`, without email,
  identity or session, an org `member` with one workspace role, `viewer` or `editor`. What a
  token does is done by that user, so `authorize()`, row-level security, `created_by` and
  the audit log work as for a person.
- The request's principal carries a **grant**: the token's id, workspace and role.
  `authorize()` gives it no role outside that workspace, the lower of the account's role
  and the token's inside it, and never `manage`.
- **Deny by default outside `require()`.** `token_gate` runs before every route's own
  dependencies and refuses a token (403 `token_not_allowed`) unless the route has a
  `require()` with `read` or `write` that it did not close with `tokens=False`. The admin
  API, the login routes, the caller's own account, the two doors of a share and every route
  that only asks for a principal are therefore closed without being listed anywhere.
- `Authorization: Bearer` is a token request and nothing else: the cookie is not read. Every
  unusable token is one `401 invalid_token`, after the same lookup through the `SECURITY
  DEFINER` function `tabayyun_api_token`.

| Action | viewer token | editor token |
|---|---|---|
| view findings, scores, series, runs, suites, sources, reports | ✔ | ✔ |
| upload, run suites, edit datasets, groups, suites; ack, mute, resolve and assign findings; propose corrections; fetch and ingest a source | | ✔ |
| approve or reject a correction, publish a series, register or search a source's series | | |
| anything an admin manages; members, teams, shares, tokens; the caller's own account | | |

## Sharing

Spec 040, ADR-0020; reports spec 049. A workspace admin lets somebody see one thing without
making them a member of the workspace: a series, a fixed findings list, the overview, or a
quality report with its issues.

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
    shareAccess --> readRoutes["read-only routes<br/>series · chart · profile · findings · overview<br/>report · its issues · PDF · CSV"]
    readRoutes --> readServices["the services of the workspace routes"]
```

### The scope is locked

Fixed at creation and never changed: for a series the layer (`raw` or `corrected`) and a
window (none, fixed, or the last *n* days at the moment of reading); for a findings list its
filter and a window; for the overview its days, asset prefix and source. A reader cannot
widen it: the routes take nothing from the request but the chart's width, a `from`/`to`
that is clamped into the window (`422 outside_scope` outside it), a list's cursor and
limit, and the id of an issue of a shared report.

### A report share

Spec 049. A share of the type `report` names its report in `resource_id` and has the scope
`{}`: nothing narrows it, and a key in the scope is a `422 invalid_scope`. It is of the
report, not of one issue: the door lists the issues the report keeps at the moment of the
request (spec 048 keeps the newest 30), so an issue made after the share is part of it and
one the report dropped is the door's 404.

| Route under a door | Answer |
|---|---|
| `/report` | `name`, `days`, `asset`, `source` (a name or null) and `issues`, newest first: `id`, `window_start`, `window_end`, `generated_at` |
| `/report/issues/{issue_id}` | the same four fields and `content`, the numbers as the issue stored them |
| `/report/issues/{issue_id}/series.csv`, `/report.pdf` | the files of the reports API: the same bytes, names and `Content-Disposition: attachment` |

What stays in the workspace: the report's recipients, its schedule, whether it is switched
on and when it fires next, and of an issue what made it, who asked for it and what became
of its email. No answer of either door has these fields. An issue of another report, an
unknown id and an id that is none are the door's one 404; the routes of a series, a
findings list and the overview are 404 on a report share, and the report routes on every
other share. Downloads are not views: only `GET {door}` of a link is counted.

Deleting a report ends its live shares in the same transaction (`resource_deleted`, both
hashes cleared), and the audit event `report.deleted` names how many (`shares_ended`). The
deletion locks the report's row and the creation of a share reads it under a share lock, so
a share made at the same moment is either ended by the deletion or refused with 404. A
report that goes any other way is covered twice: the doors refuse a share whose report is
not there, and the `expire_shares` job ends it.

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
  not the job has run), switched off, or its series or report gone: **one**
  `404 share not found`.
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

### Embeds

Spec 088, ADR-0035. A customer shows one series chart of a workspace inside a page of their
own, in an iframe, without signing the viewer in.

- **Embed key**: a row of `embed_keys` in one workspace with a name and 1 to 10 **origins**
  that may frame its charts. A workspace admin (a person, with a fresh passkey for every
  change) makes, changes and revokes keys under `/api/embed-keys`; at most 20 live keys in
  a workspace. An origin is `https://host[:port]` in lower case, or `http://localhost[:port]`
  and `http://127.0.0.1[:port]`; anything else is `422 invalid_origin`.
- **No secret is stored.** A key's secret is `base64url(HMAC-SHA256(TABAYYUN_SESSION_SECRET,
  "tabayyun-embed-key-v1:" + id))`, shown once in the answer that creates the key. Rotating
  the session secret ends every embed key, as it ends sessions, links and API tokens.
- **Token**: the customer's server signs a JWT with HS256 and the key's secret. Header:
  `alg` `HS256`, `kid` the key's id. Claims: `iat`, `exp` (at most
  `TABAYYUN_EMBED_MAX_SECONDS` apart, default and upper bound one hour), `aud`
  `tabayyun-embed`, `resource` `{type: "series", id}` and optional `params` (`days` or
  `from`/`to`, `layer`, `findings`, `title`, `theme`). Anything unknown in the header, the
  claims or the parameters is refused, and nothing in the request but the token decides
  what is shown.
- **Frame**: `GET /api/embed/frame?token=…` answers one self-contained HTML page with the
  chart as inline SVG, rendered by the api (`services/embed_chart.py`). The page has no
  script and loads nothing. Its `Content-Security-Policy` is `default-src 'none'; style-src
  'unsafe-inline'; frame-ancestors <the key's origins>; base-uri 'none'; form-action
  'none'`; it has no `X-Frame-Options`, and the edge passes these headers through on
  `/api/embed/*` only.
- The reader is **not a principal**, as at the link door: the route signs nobody in, its
  token is accepted nowhere else, and a request with an API token never reaches it.
- **Resolving**, in this order: the token's length and shape; its header, `alg` compared
  with `HS256` before anything else; the key through the `SECURITY DEFINER` function
  `tabayyun_embed_key`, which names the key's org, workspace and origins and whether it is
  revoked, and nothing else; the signature, in constant time, also against a stand-in when
  there is no such key; the claims; then the series, read inside the key's org under
  row-level security and inside the key's workspace. The layer is named explicitly
  (ADR-0010): `raw`, or the latest approved corrected layer.
- **One refusal**: every refused token is `404` with one fixed page; the same page answers
  a request over a limit (`429`) and a store that cannot be read (`503`). A refusal for a token whose
  `kid` names a live key carries that key's `frame-ancestors`; any other carries `'none'`.
- Rate limited per client address and per key, and per address for refused tokens.
  Creating, changing and revoking a key are audit events (`embed_key.*`); a view is a log
  line (`embed.viewed`), not an event. No log line, audit event, error answer or row holds
  a token or a secret, and the access log names the frame's path without its query.

```mermaid
flowchart TD
    R["GET /api/embed/frame?token=…"] --> I{"address over<br/>embed.view?"}
    I -->|yes| X429["429, fixed page,<br/>frame-ancestors 'none'"]
    I -->|no| S{"length, three parts,<br/>alg == HS256, kid a uuid?"}
    S -->|no| N["404, fixed page,<br/>frame-ancestors 'none'"]
    S -->|yes| K["tabayyun_embed_key(kid)<br/>(SECURITY DEFINER, no org yet)"]
    K --> V["derive the secret (stand-in id without a key),<br/>compare the signature in constant time"]
    V --> L{"key found<br/>and not revoked?"}
    L -->|no| N
    L -->|yes| G{"signature good?"}
    G -->|no| O["404, fixed page,<br/>frame-ancestors = the key's origins"]
    G -->|yes| C{"claims: aud, iat, exp,<br/>resource, params?"}
    C -->|no| O
    C -->|yes| Q{"key over<br/>embed.key?"}
    Q -->|yes| Y429["429, fixed page,<br/>the key's origins"]
    Q -->|no| D{"series in the key's org (RLS)<br/>and workspace?"}
    D -->|no| O
    D -->|yes| F["200: HTML with inline SVG,<br/>frame-ancestors = the key's origins"]
```

## Upgrade path
If sharing inheritance becomes a graph (folders of dashboards, teams of teams), move the
relationship resolution to OpenFGA behind the same `authorize()` interface. Nothing in the
route handlers changes.

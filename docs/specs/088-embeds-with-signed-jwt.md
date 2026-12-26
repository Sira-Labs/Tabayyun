# Spec 088 — Embeds with a signed JWT and a locked scope

Sprint 19, story S19-3. Depends on: spec 015 (security headers, rate limits), spec 040 and
`docs/architecture/04-authz-and-sharing.md` (the link door: a reader that is no principal,
a lookup before the org is known, one refusal), spec 014 (the admin API, the passkey gate,
the audit log), spec 055 (log context), spec 087 (a route without `require()` is closed to
API tokens), ADR-0035 (this spec's decision record). Packages: `api/` (a new
`services/embeds.py`, `services/embed_chart.py`, `routers/embeds.py`, migration 0042),
`web/` (an admin tab), `deploy/caddy/Caddyfile`, `docs/`, `deploy/README.md`.

## Goal

A customer shows one series chart of a workspace inside a page of their own, in an iframe,
without signing the viewer in to Tabayyun. A workspace admin creates an embed key and names
the origins that may frame it. The customer's server signs a short-lived JWT with the key's
secret; the JWT names the series and every parameter of the chart. Tabayyun answers a frame
with exactly that chart, and nothing in the frame's URL other than the token changes what is
shown. A token that is tampered with, expired, too long-lived or signed with a revoked key
shows nothing.

## User story

As a platform engineer at a utility, I show the cleaned feeder load of the last week in our
operations portal, so that operators see it where they already work and I do not hand out
Tabayyun accounts or public links for it.

## Interface

### Table (migration 0042; a tenant table with RLS as the others)

- `embed_keys`: `id` uuid, `org_id`, `workspace_id` (FK, CASCADE), `name` (1 to 100, unique
  among the workspace's unrevoked keys), `origins` text[] (1 to 10), `created_by`,
  `created_at`, `last_used_at`, `revoked_at`, `revoked_by`.
- No secret is stored. A key's secret is `base64url(HMAC-SHA256(TABAYYUN_SESSION_SECRET,
  "tabayyun-embed-key-v1:" + id))`: 43 characters, shown once in the answer that creates the
  key. Rotating the session secret ends every embed key, as it ends sessions, links and API
  tokens.
- `tabayyun_embed_key(id uuid)`: `SECURITY DEFINER`, callable by the app role only; for a
  key id it names the key's org, workspace, origins and whether it is revoked, and nothing
  else (the frame is asked for before any org is known).

### An origin

`https://host[:port]`, lower case, no path, no query, no wildcard, no trailing slash; at
most 253 characters. `http://localhost[:port]` and `http://127.0.0.1[:port]` are accepted
too, for a developer's machine. Anything else is 422 `invalid_origin`.

### The token

A JWT in compact form, signed with HS256 and the key's secret.

- Header: `alg` must be `HS256` (anything else, `none` included, is refused before any
  verification), `kid` is the key's id, `typ` if present is `JWT`.
- Claims, all of them required unless marked:
  - `iat`, `exp`: integers; `exp` > now, `iat` ≤ now + 60 s, and `exp` − `iat` ≤
    `TABAYYUN_EMBED_MAX_SECONDS` (default and upper bound 3600).
  - `aud`: `"tabayyun-embed"`.
  - `resource`: `{"type": "series", "id": "<uuid>"}`. `series` is the only type.
  - `params` (optional object, unknown members refused):
    - `days`: 1 to 90, default 7: the chart ends now and spans that many days; or
    - `from`, `to`: RFC 3339 instants, `from` < `to`, at most 366 days apart (not together
      with `days`);
    - `layer`: `"raw"` (default) or `"corrected"`: the series' latest published corrected
      layer, the raw one where there is none;
    - `findings`: boolean, default false: mark the windows of open findings;
    - `title`: boolean, default true: show the series' name and unit;
    - `theme`: `"light"` (default) or `"dark"`.
- At most 2048 characters.

*Edited during implementation:* the lists above are closed. A header member other than
`alg`, `kid` and `typ`, a claim other than the five named, and a member of `resource` other
than `type` and `id` are refused like an unknown parameter, and so is a JSON member given
twice: a restriction the signer meant (`nbf`, say) is never read past. Each of the three
parts must be canonical base64url without padding. `kid` and the series' id are uuids in
their canonical lower-case form. `corrected` reads the latest *approved* corrected layer
(`corrected@latest`, as a share's scope does); "open" findings are those with status `open`.

### The frame

`GET /api/embed/frame?token=<jwt>` → 200 `text/html`: one self-contained page with the chart
as inline SVG and its style inline. No script, no image, no font, no link and no request to
anywhere.

Headers of every answer of this route, refusals included:

- `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; frame-ancestors
  <the key's origins>; base-uri 'none'; form-action 'none'`, with `frame-ancestors 'none'`
  when the token names no live key;
- no `X-Frame-Options`;
- `Cross-Origin-Resource-Policy: cross-origin`;
- `Cache-Control: no-store`, `Referrer-Policy: no-referrer`, `X-Robots-Tag: noindex`.

The edge (`deploy/caddy/Caddyfile`) sends its own `Content-Security-Policy`,
`X-Frame-Options` and `Cross-Origin-Resource-Policy` on every path except `/api/embed/*`,
where the api's are passed through.

*Edited during implementation:* the edge's `Referrer-Policy` (`strict-origin-when-cross-
origin`, written over the api's on every other path) leaves `/api/embed/*` out as well, or
the frame would not keep its `no-referrer`. An answer of the path that comes from before
the route (the 401 and 403 of spec 087's gate, a 500) is JSON as everywhere, with the
headers above and `frame-ancestors 'none'`.

### Management (workspace `admin`, a person; a change needs a fresh passkey as the admin
API's changes do)

- `GET /api/embed-keys` → `{items: [{id, name, origins, created_at, last_used_at,
  revoked_at}]}`, live keys first, then by name.
- `POST /api/embed-keys` `{name, origins}` → 201 with the key and `secret`, once.
- `PATCH /api/embed-keys/{id}` `{name?, origins?}` → the key.
- `DELETE /api/embed-keys/{id}` → 204: revoked now; revoking twice changes nothing.
- 422 `invalid_name`, `name_taken`, `invalid_origin`, `too_many` (more than 10 origins, or
  more than 20 live keys in a workspace); 409 `embeds_unavailable` without a session secret.
- *Edited during implementation:* an origin given twice counts once; an empty list is
  `invalid_origin`; `PATCH` of a revoked key is 404 (a revoked key cannot be changed, and
  its name is free for a new one).
- Audit: `embed_key.created|updated|revoked`, never the secret.

### Settings

`TABAYYUN_EMBED_MAX_SECONDS` (60 to 3600, default 3600).

### Web

The admin area gains the tab "Embeds" for the current workspace: the keys with their origins
and when each was last used, create (the secret shown once with Copy and the sentence that
it will not be shown again), edit origins, revoke. Below it a short "How to embed" with the
claims and an iframe line; the signing example lives in `deploy/README.md`.

## Behaviour

1. **Order of the checks.** Length; three base64url parts; header (`alg`, `kid` a uuid);
   the key by `kid` through `tabayyun_embed_key`; the signature, compared in constant time
   (the secret is derived and the signature verified also when no key was found, with a
   fixed stand-in id, so that an unknown key and a wrong signature take the same steps);
   then the claims; then the series.
2. **One refusal.** Every failure answers 404 `text/html` with one fixed page ("This chart
   is not available.") and nothing of the reason: malformed, another algorithm, an unknown
   or revoked key, a wrong signature, a missing or wrong claim, an expired token, one that
   lives too long, an unknown parameter, a series that does not exist or is in another
   workspace than the key's. The log line `embed.refused` names the reason and the key id
   when a live key was named, never the token.
3. **Framing.** A refusal for a token whose `kid` names a live key carries that key's
   `frame-ancestors`, so that an expired token shows the fixed page inside the customer's
   page; any other refusal carries `frame-ancestors 'none'`.
   *Edited during implementation:* a `token` parameter given twice is refused (which of
   the two a proxy and the api would read is not left open). Two failures are not the
   token's: a window that holds more rows than `TABAYYUN_CHART_MAX_ROWS` is the one refusal
   (reason `window_too_large`); a cache store that cannot be read answers 503 with the same
   fixed page and the key's `frame-ancestors`, and is logged as `embed.cache_read_failed`.
4. **Scope.** The chart is of the token's series, read inside the key's org (row-level
   security) and the key's workspace, with the token's parameters. The route takes no
   parameter other than `token`; any other query parameter is ignored. The reader is no
   principal: nothing else in the API accepts the token, and a request to this route with a
   session cookie or an API token is answered the same as one without (a bearer header is
   refused by spec 087's gate before the route: 401 or 403).
5. **The chart.** Rendered on the server by `services/embed_chart.py`, a pure function from
   points, findings and parameters to SVG: the series downsampled by the core's min/max
   reducer to at most 1500 buckets, a time axis in UTC, a value axis with the unit, gaps
   left open, estimated points in the estimate colour, finding windows as bands when asked
   for, "No data in this window" when there is none. Every text that comes from the
   workspace (name, unit, check names) is escaped.
6. **Use.** `last_used_at` of the key is written at most once in five minutes. Each frame
   served logs `embed.viewed` with the key id, the series id and the request's id.
7. **Limits.** `embed.view`: 120 a minute per client address and 600 a minute per key,
   answered 429 with the fixed page's headers; `embed.refused`: 30 failures a minute per
   client address, then 429 for whatever that address presents until the minute ends.
   *Edited during implementation:* a bucket has one limit, so the two limits of views are
   two buckets: `embed.view` (120 a minute per client address, counted before anything of
   the token is read) and `embed.key` (600 a minute per key, counted once the signature and
   the claims are good, so that a key's id alone cannot use up the key's budget). A 429 of
   an address limit carries `frame-ancestors 'none'`, a 429 of the key's limit the key's
   origins; both have the fixed page as their body and `Retry-After`.
8. **Revoking and changing** take effect on the next request; nothing is cached.
9. **Logs.** The token is in the query string. The access log and the request log name the
   path without it; no log line, audit event, error answer or database row holds a token or
   a key's secret.

## Acceptance criteria

- [x] A token signed with a key's secret shows the series' chart as SVG in a page that has
      no script; the chart follows `days`, `from`/`to`, `layer`, `findings`, `title` and
      `theme`, and no query parameter beside `token` changes it.
- [x] Refused with the one 404 page: a changed payload with the old signature, a signature
      by another key, `alg` `none` and `HS384`, a missing `exp`, an expired token, `exp` −
      `iat` above the maximum, an `iat` in the future, a wrong `aud`, an unknown parameter,
      another resource type, a series of another workspace and of another org, a revoked
      key, a token longer than 2048 characters.
- [x] `frame-ancestors` lists exactly the key's origins on a served frame and on a refusal
      that names a live key, and is `'none'` otherwise; no answer of the route has
      `X-Frame-Options`; the Caddyfile leaves the three headers to the api on
      `/api/embed/*` and sets them everywhere else.
- [x] Origins are validated as specified; the management API answers every error code,
      enforces the limits, writes the audit events, shows the secret once, and is closed to
      viewers, editors and API tokens.
- [x] The database holds no secret; the secret is the documented derivation; another
      session secret refuses every token.
- [x] Rate limits; `last_used_at` throttled; no log line or audit event holds a token or a
      secret (the test greps); the access log shows `/api/embed/frame` without its query.
- [x] Row-level security covers `embed_keys`; the lookup function is callable by the app
      role only.
- [x] By hand in a browser: a page on another origin that is listed shows the chart in an
      iframe; a page on an origin that is not listed is refused by the browser; a tampered
      token shows the fixed page.
- [x] The web creates a key, shows the secret once, edits origins, revokes.
- [x] The threat model, the security baseline, `04-authz-and-sharing.md` and
      `deploy/README.md` ("Embedding a chart", with a signing example) describe embeds;
      ADR-0035 records the decisions.
- [x] The migration upgrades and downgrades; `make lint` and `make test` pass.

## Test cases

Unit (`api/tests/test_embeds.py`): origin validation table; the derivation; the token
checks one by one with hand-made tokens (each refusal reason); the order (header before
key, signature before claims). `api/tests/test_embed_chart.py`: SVG for a plain series, a
gap, estimated points, findings bands, no data, dark theme, escaping of a hostile name and
unit, no `<script`, no `href`, no external URL in any output.
`api/tests/test_edge_headers.py`: the Caddyfile's exception for `/api/embed/*`.

Integration (`api/tests/db/test_embeds.py`): the frame for each parameter; every refusal of
the acceptance list with its headers; cross-workspace and cross-org; revocation; rate
limits; `last_used_at`; management API with roles and tokens; audit; log grep;
`tests/db/test_rls.py` and `test_migrations.py` extended.

Web: the tab, once-only display, errors in words.

## Out of scope

- Embedding anything but one series chart (findings lists, the overview, reports); an
  interactive chart (zoom, hover) inside the frame; a JavaScript SDK.
- Asymmetric signatures (RS256, EdDSA) with a customer-held private key.
- Per-viewer claims (a user id in the token) and an audit event per view.
- Per-organisation identity providers (S19-1), SCIM (S19-4).

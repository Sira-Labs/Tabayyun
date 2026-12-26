# ADR-0035: An embed is a server-rendered frame without script, signed with a workspace key

- **Status:** Accepted
- **Date:** 2026-12-25
- **Deciders:** maintainers (standing decision on technical design)

## Context

A customer wants one series chart of a workspace inside a page of their own, for viewers
who have no Tabayyun account. Until now nothing of the site could be framed at all: the
edge sends `frame-ancestors 'none'` and `X-Frame-Options: DENY` on every response (spec
015), and that is what keeps the app out of clickjacking. Spec 088 makes the first
exception, and the first answer of the api that is meant to be loaded by another site.

`docs/architecture/04-authz-and-sharing.md` had sketched it in two lines: a JWT signed with
HS256 and a per-org secret, at most an hour long, with locked parameters, in an iframe
whose `frame-ancestors` names the customer's domains. Four things in that sketch had to be
decided before code: what is inside the frame, where the signing secret lives, what a
secret is scoped to, and how the token is verified.

## Decision

- **The frame is a page the api renders, with the chart as inline SVG and no script.**
  `GET /api/embed/frame?token=…` answers one self-contained HTML document: the chart as
  SVG, its style inline, no script, no image, no font, no link, no request to anywhere.
  Its policy is `default-src 'none'; style-src 'unsafe-inline'; frame-ancestors <origins>;
  base-uri 'none'; form-action 'none'`. Two reasons, either of which would be enough:
  - *The frame needs its own `frame-ancestors` per key.* Who may frame an answer is a
    response header, and it differs from key to key. The SPA is one static `index.html`
    served by the edge with one policy for everybody; it cannot carry a header that
    depends on a token it has not read yet. Only a response computed per request can.
  - *Without script the embed cannot become a way into the app's origin.* The frame is
    served from the same origin as the app and its API. A scripted page there, framed by
    a site Tabayyun does not control, would be the app's origin running inside someone
    else's page: any cross-site scripting in it, or any mistake in what it loads, would
    reach the session cookie's origin. A document that the browser is forbidden to run
    anything in has nothing to exploit: the worst a hostile series name can do is be
    text, and it is escaped as well.
- **The secret of a key is derived, not stored.** It is
  `base64url(HMAC-SHA256(TABAYYUN_SESSION_SECRET, "tabayyun-embed-key-v1:" + key id))`.
  HS256 verification needs the secret itself, so a stored secret could not be hashed as
  sessions, share links and API tokens are; it would have to sit in the table in the
  clear, or encrypted under a key the api holds anyway. Derived, the table holds nothing
  that signs: a copy of the database, a backup or a SQL injection that reads `embed_keys`
  gives no secret. The secret is shown once, when the key is made, like every other
  credential here; the api can derive it again but no route does. Rotating the session
  secret ends every embed key, as it ends sessions, links and API tokens.
- **Keys belong to a workspace, not to the org.** The sketch said "per-org secret". A
  secret for the whole org would let whoever holds it sign a token for any series of any
  workspace of the org, and every workspace admin would have to be trusted with it or
  none could embed. A key is therefore one workspace's (as an API token is, ADR-0034), a
  workspace can have several (one per portal, at most 20 live), each with its own origins,
  and each can be revoked without touching the others. The series is read inside the
  key's org under row-level security and checked against the key's workspace.
- **HS256, and nothing else.** The customer's server and the api share a secret; one
  party issues it and the same party verifies, so there is nobody to whom a public key
  would have to be published. `alg` is compared with the literal `HS256` before anything
  else of the token is read, and the verification never takes its algorithm from the
  token: `none`, another HMAC and every asymmetric algorithm are refused before any key
  is looked at. The verification is written out with `hmac` from the standard library
  (some thirty lines) instead of a JWT library, so that the order of the checks is the
  code's own: length, shape, header, key, signature, claims, series.
- **Nothing in the request but the token decides.** The token names the series and every
  parameter of the chart; the route reads no other query parameter, no cookie and no
  header. Unknown claims, unknown header members and unknown parameters are refused, not
  ignored: a claim a customer believed to restrict the token (`nbf`, say) is never passed
  over silently.
- **One refusal.** Every refused token gets the same 404 page; the same page answers a request over a limit (429) and a store that cannot be read (503). A key that does not exist and a
  signature that is wrong take the same steps: the secret of a fixed stand-in id is
  derived and compared in constant time when no key was found. A refusal for a token whose
  `kid` names a live key carries that key's `frame-ancestors`, so that an expired token
  shows the fixed page inside the customer's page and not a browser error; any other
  refusal may be framed by nobody.
- **The reader is no principal.** The route depends on no session; in dev mode it is not
  the bootstrap owner's either. The token is accepted nowhere else, and a request with an
  API token is refused by the app-wide gate of ADR-0034 before the route.
- **The edge steps back on one path.** The Caddyfile sets `Content-Security-Policy`,
  `X-Frame-Options` and `Cross-Origin-Resource-Policy` on every path except
  `/api/embed/*`, where the api's own are passed through. The api never sends
  `X-Frame-Options` there (the header cannot name origins and would refuse them all) and
  sends `Cross-Origin-Resource-Policy: cross-origin`.
- **Origins are validated when saved and again when the header is built.** An origin is
  `https://host[:port]` in lower case (and `http://` for `localhost` and `127.0.0.1`),
  matched whole against a fixed grammar; anything with a space, a quote, a semicolon, a
  comma, a wildcard, a path or a user part is refused. The header is assembled from values
  that pass the same check at that moment, so a row written some other way cannot inject
  a directive.

```mermaid
sequenceDiagram
    participant A as Workspace admin
    participant T as Tabayyun api
    participant S as Customer's server
    participant B as Viewer's browser
    A->>T: POST /api/embed-keys (name, origins)
    T-->>A: key id and secret, once
    A->>S: key id and secret (out of band)
    B->>S: GET the portal page
    S->>S: sign JWT (HS256, kid, exp ≤ 1 h, series, params)
    S-->>B: page with iframe src=/api/embed/frame?token=…
    B->>T: GET /api/embed/frame?token=…
    T->>T: length, shape, alg == HS256, kid
    T->>T: look the key up, derive its secret, compare the signature
    T->>T: claims, then the series in the key's org and workspace
    T-->>B: HTML with inline SVG, frame-ancestors = the key's origins
    B->>B: render only if the framing page is on one of those origins
```

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| The SPA in an iframe, with a token in its URL | the interactive chart for free | one static page cannot have a `frame-ancestors` per key; a scripted page of the app's origin runs inside a foreign page; the SPA's bundle, its API calls and its CSP would all need an embed mode | both reasons under the first decision |
| A separate origin for embeds (`embed.example.com`) serving a scripted page | isolates the app's origin | a second host, certificate and deployment for every install, and a second build of the web app | too much for one chart; possible later for interactive embeds |
| An image (`<img src=…png>`) instead of a frame | no framing at all | a raster renderer in the api, nothing readable by a screen reader, no text selection, and `frame-ancestors` does not apply to images, so any site could hotlink a token's chart | the origin list is the point |
| A stored random secret per key, encrypted with the keyring | rotation per key without a new id | the table plus the keyring gives every secret; one more thing to back up and restore consistently | derivation stores nothing; a new key is a new secret |
| A per-org secret, as sketched | one secret to hand out | signs for every workspace of the org; cannot be revoked for one portal; who may see it? | keys per workspace |
| RS256 or EdDSA with the customer's public key | the api holds nothing that signs | key upload and validation, algorithm confusion to guard against, more for a customer to set up | out of scope in spec 088; HS256 with a derived secret keeps the table as empty of secrets |
| A JWT library for the verification | less code | the library chooses the order of the checks and what it tolerates (algorithms, `typ`, padding, unknown headers) | the checks are few and their order is the security property |
| A share link (spec 040) in an iframe | exists already | a link is a bearer secret in the page's source, lives for days, and its door answers JSON for a scripted page | a short-lived signed token names one chart and expires in minutes |
| Ignoring unknown claims and parameters | tolerant of other JWT tooling | a restriction the signer meant is dropped without a word | refused |
| Different answers per failure (401 expired, 403 wrong origin, 404 unknown) | easier to debug in a browser | tells a prober which keys exist and which signatures were close | one 404; the log has the reason |

## Consequences

- Migration 0042: `embed_keys` (tenant table with row-level security, a name unique among
  a workspace's unrevoked keys, 1 to 10 origins) and the `SECURITY DEFINER` lookup
  `tabayyun_embed_key(id)`, callable by the app role only. No column holds a secret.
- The session secret is now also what embed keys' secrets are derived from: rotating it
  ends every embed key, and an install without one (dev mode without a session secret)
  has no embeds (`409 embeds_unavailable`).
- Whoever can read the session secret can derive every key's secret. That was already
  true of what it protects: with it, sessions, share links and API tokens can be forged
  or tested too. It stays an environment variable and never a row.
- A key's secret cannot be rotated in place: the admin revokes the key and makes a new
  one, with a new id for the token's `kid`.
- The frame is the first answer of the site that another origin may frame, and the edge's
  exception is one path prefix. A test parses the Caddyfile and fails if the three headers
  are set anywhere else or the matcher changes; a deployment that puts another proxy in
  front and sets `X-Frame-Options` or a CSP there itself will block embeds until that
  proxy leaves `/api/embed/*` alone.
- The token is in the frame's URL. The api logs the path without its query (its own
  request line and uvicorn's access line), answers `no-store`, `no-referrer` and
  `noindex`, and writes no token into any row; a proxy in front that logs full URLs will
  log tokens, which live minutes.
- A viewer of the customer's page can copy the frame's URL and open or re-embed it until
  the token expires, on any of the key's origins. The token's life (`exp`, at most
  `TABAYYUN_EMBED_MAX_SECONDS`) is what limits that; there is no per-viewer claim.
- The chart is static: no zoom, no hover beyond the browser's own tooltip of a finding's
  band. Interaction would need script, and with it the separate origin above.
- Each frame costs one short transaction for the lookup and the failure counter, the
  counters of the address and the key, and one transaction in the key's org for the read;
  `last_used_at` is written at most once in five minutes.
- Not built: other resources than one series chart, asymmetric signatures, per-viewer
  claims, an audit event per view, a JavaScript SDK.

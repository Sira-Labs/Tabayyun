# Threat model

- **Reviewed for:** the release that carries spec 051 (the first after `v0.6.8`), on
  16 December 2026; the parts that API tokens touch (spec 087, ADR-0034) on 24 December
  2026: the data flow, the assets, the sign-in pathways, the cryptography and logging
  inventories, the api's STRIDE rows and the residual risks; the parts that embedded charts
  touch (spec 088, ADR-0035) on 25 December 2026: the data flow, the assets, the
  cryptography and logging inventories, the STRIDE rows of the browser, the edge and the
  new embed frame, and the residual risks; the parts that the Arrow Flight service and
  workers on several nodes touch (spec 091, ADR-0038) on 28 December 2026: the data flow,
  the sign-in pathways, the logging inventory and the new STRIDE rows of the Flight
  service and of the worker; the rows that the audit log's retention touches (spec 094,
  ADR-0041) on 31 December 2026: the assets, the logging inventory, the Postgres row on the
  audit trail and residual risk R8. The rest was not read again.
- **Review rule:** at each minor release, and with any change that adds a component, a trust
  boundary or a way in (a new connector type, API tokens, embeds). The head names the
  release it was last reviewed for; a release whose head is older has not been reviewed.
- **Method:** a data-flow diagram with trust boundaries, then STRIDE per component
  (spoofing, tampering, repudiation, information disclosure, denial of service, elevation of
  privilege). Each row names what counters the threat with evidence in the repository, what
  risk is left, and the follow-up. Gap ids (`G1` to `G24`) are those of
  `docs/security/asvs-l2-self-assessment.md`.

It describes the shipped bundle (`deploy/compose.yaml`, or the same containers on CapRover):
one install, one or more organisations in it, operated by one party. It is not a model of a
multi-tenant service run for strangers (ADR-0009, ADR-0025).

## Data flow and trust boundaries

Each box with a title is a trust boundary: what is inside trusts each other more than what
comes across its edge.

```mermaid
flowchart LR
    subgraph internet["Internet (untrusted)"]
        user["Signed-in user<br/>browser with the SPA"]
        reader["Link reader<br/>no account"]
        program["Program with an API token<br/>no browser"]
        flightclient["Flight client with an API token<br/>an analyst's tool"]
        portal["Customer's page and its server<br/>holds an embed key's secret"]
        viewer["Viewer of that page<br/>no account"]
    end

    subgraph identity["Identity (own host or another operator)"]
        idp["Keycloak realm"]
        social["Google and GitHub"]
    end

    subgraph install["The install (operator's trust)"]
        subgraph edgezone["Edge"]
            proxy["Caddy or CapRover nginx<br/>TLS, headers, static SPA"]
        end
        subgraph appzone["Application network"]
            api["api<br/>sessions, authorize, share doors"]
            worker["worker, on one or more nodes<br/>runs, connectors, mail, publishing"]
            flight["flight (optional, own process and port)<br/>streams one series per call"]
            subgraph sandbox["Plugin sandbox"]
                plugin["plugin child process<br/>rlimits, Landlock, seccomp"]
            end
        end
        subgraph datazone["Data"]
            pg[("Postgres<br/>tenant data under RLS, audit, job queue")]
            cache[("Parquet cache<br/>local disk or S3")]
            folders[("Publish folder and file-source folder")]
        end
    end

    subgraph plant["Operator's systems (semi-trusted)"]
        sources["PI Web API and OPC UA servers"]
        smtp["SMTP relay"]
        hooks["Alert webhooks"]
    end

    subgraph supply["Build and release"]
        actions["GitHub Actions"]
        registry["GHCR images<br/>signed, with SBOM and provenance"]
    end

    user -- "HTTPS, session cookie, CSRF header" --> proxy
    reader -- "HTTPS, token in the URL, optional password header" --> proxy
    program -- "HTTPS, API token in the Authorization header, CSRF header" --> proxy
    flightclient -- "gRPC with TLS (in the service or at a proxy), API token in the authorization header" --> flight
    flight -- "SQL as the app login" --> pg
    flight -- "read" --> cache
    portal -- "page with an iframe, signed token in its URL" --> viewer
    viewer -- "HTTPS, GET /api/embed/frame, signed token in the query" --> proxy
    proxy -- "HTTP, X-Real-IP set by the edge" --> api
    user -- "sign-in redirect" --> idp
    idp -- "brokered sign-in" --> social
    api -- "code exchange, JWKS" --> idp
    idp -- "back-channel logout" --> proxy
    api -- "SQL as the app login" --> pg
    worker -- "SQL as the app login" --> pg
    pg -- "jobs by LISTEN and NOTIFY" --> worker
    api -- "read" --> cache
    worker -- "read and write" --> cache
    worker -- "pipe: Arrow in, JSON out" --> plugin
    worker -- "connector calls, address-checked" --> sources
    worker -- "mail" --> smtp
    worker -- "POST, address-checked" --> hooks
    worker -- "write and read" --> folders
    actions -- "push by digest, scan, sign" --> registry
    registry -- "image pull" --> api
```

What crosses a boundary, and what is checked there:

| Crossing | Checked at the boundary |
|---|---|
| Browser to edge | TLS; HSTS, CSP and the other headers (`deploy/caddy/Caddyfile`, `api/tests/test_edge_headers.py`) |
| Edge to api | Request body size (`body_limit.py`); CSRF header and `Origin` on unsafe methods (`auth/csrf.py`); rate limits keyed on the address the edge reports (`limits.py`); the session cookie (`auth/deps.py`) |
| Link reader to api | The token's shape, then its keyed hash; one 404 for every refusal; the password with scrypt; rate limits per address and per share (`authz/shares.py`, `routers/share_view.py`) |
| Program with an API token to api | The token's keyed hash, looked up before anything else of the route runs; one 401 for every unusable token; failures limited per address; the route must be authorised through `require()` and open to tokens, else 403; the workspace is the token's; the CSRF header on unsafe methods as for every client (`auth/api_tokens.py`, `auth/deps.py::current_token`, `authz/deps.py::token_gate`) |
| Flight client to the Flight service (spec 091) | Not the edge: its own port. TLS in the service, or at a proxy the operator names with `TABAYYUN_FLIGHT_ALLOW_PLAINTEXT`; prod refuses plaintext otherwise. On every call, before any handler: the token's keyed hash by the REST API's lookup, then `authorize()` for reading in the token's workspace; one `Unauthenticated` for every refusal. The ticket is parsed strictly; a series is looked up in the token's workspace only; at most `TABAYYUN_FLIGHT_MAX_STREAMS` streams (`flight/server.py`, `flight/service.py`, `tests/db/test_flight.py`) |
| Viewer of a customer's page to api (the embed frame, spec 088) | The token's length and shape; `alg` against the literal `HS256`; the key by its id; the signature in constant time, with a stand-in when there is no key; every claim and parameter, unknown ones refused; the series inside the key's org (row-level security) and workspace; one 404 page for every refused token; limits per address, per key and for refused tokens, answered with that page and 429 (`services/embeds.py`, `routers/embeds.py`). Which page may frame the answer is the browser's check of the key's `frame-ancestors` |
| api and worker to Postgres | A login that is no owner and cannot bypass row-level security; the org set per transaction (`db/roles.py`, `api/tests/db/test_rls.py`) |
| Worker to plugin child | Empty environment, closed descriptors, resource limits, Landlock, seccomp; every answer validated and capped (`plugins/host.py`, `plugins/sandbox.py`, ADR-0025) |
| Worker to operator's systems | Every resolved address against the network policy; connection pinned to it; TLS verified; no redirects (`connectors/net.py`) |
| Identity provider to api | ID and logout tokens: signature, issuer, audience, `nonce`, expiry (`auth/oidc.py`) |
| Registry to the install | The operator verifies the image's signature (`deploy/README.md`, "Verifying an image") |

## Assets and classification

| Class | Data | Where | Protection |
|---|---|---|---|
| Secret | `TABAYYUN_SESSION_SECRET`, `TABAYYUN_MASTER_KEY`, database passwords, the OIDC client secret, S3 and SMTP credentials | The environment of the api and the worker | Never in the repository or an image; prod refuses placeholders (`settings.py::require_secrets_in_prod`); not logged |
| Secret | Connector credentials, OPC UA client keys, webhook signing secrets | Postgres, sealed | AES-256-GCM under the master key, bound to org and source; write-only in the API (`secrets/__init__.py`) |
| Secret | Session tokens, sign-in flow tokens, share-link tokens, link passwords | The browser's cookie or the link itself; Postgres holds only HMAC-SHA256 or scrypt | Keyed hash at rest; cleared when a share ends; never in a response after creation, an event or a log line |
| Secret | API tokens (spec 087) | Wherever the program that uses one keeps it; Postgres holds only HMAC-SHA256 and an 8-character prefix | Keyed hash at rest; in one response, the one that issues it; never in an event, a log line or an error (`tests/db/test_api_tokens.py::test_only_the_hash_is_in_the_database`, `::test_no_log_line_holds_the_token`) |
| Secret | Embed keys' secrets and embed tokens (spec 088) | The secret on the customer's server; Postgres holds none (it is derived from the session secret and the key's id). A token is in the URL of a frame, for minutes | Nothing at rest; the secret is in one response, the one that creates the key; neither is in an event, a log line or an error (`tests/db/test_embeds.py::test_the_database_holds_no_secret_and_no_token`, `::test_no_log_line_holds_a_token_or_a_secret`) |
| Confidential | Time series (uploads, fetched observations, corrections), findings, scores, reports | Postgres and the Parquet cache | Row-level security per org, a workspace role on every route; the cache is reached only through the api and the worker; encryption at rest is the operator's (A5) |
| Personal | Email, display name, sessions' address and user agent, audit events' actor and address, ID tokens kept for sign-out | Postgres | As confidential; `users` is read-only to the app login. Audit events have a retention period the operator sets (spec 094, `TABAYYUN_AUDIT_RETENTION_DAYS`; off by default); for the rest retention is undefined (G3) |
| Internal | Configuration of suites, sources, alerts, shares; the audit trail | Postgres | Row-level security; the audit trail is append-only for the app login (it can add and read; an event leaves only by age through the purge function of ADR-0041, when a retention period is set) |
| Public | The SPA's files, `/healthz`, `/api/version`, the sign-in options | Edge and api | Integrity by TLS and the image's signature |

## Sign-in pathways

| Pathway | Proof | Where it is allowed |
|---|---|---|
| Google or GitHub, brokered by Keycloak | The provider's sign-in; a verified email; the ID token names the provider | Everything but `/api/admin` |
| Passkey in Keycloak | WebAuthn with user verification, asked afresh each time (`prompt=login`) | Everything; `/api/admin` needs one from the last 12 hours |
| `TABAYYUN_AUTH_MODE=dev` | None: every request is the bootstrap user | Development and tests; prod refuses to start with it |
| Share link | Not a sign-in: the token (and the optional password) opens the link's read-only routes and nothing else | `/api/share/{token}` |
| API token (spec 087, ADR-0034) | Not a sign-in: `Authorization: Bearer` with a token of a service account, issued by a workspace admin with a fresh passkey. The cookie is not read on such a request | The routes authorised through `require()` for reading and writing one workspace's data, as a viewer or an editor; never `/api/admin`, `/api/auth`, the share doors, or anything a workspace admin manages. In every auth mode |
| API token over Arrow Flight (spec 091, ADR-0038) | Not a sign-in: the same token as above, as `authorization: Bearer` on a gRPC call to the optional Flight service. Checked on every call by the same lookup | Reading the samples of one series of the token's workspace per call (`do_get`, `get_flight_info`), raw or corrected. Nothing is written and nothing else is offered. Any token that may read; sessions and share links do not work there |

There is no password sign-in. A service account (a user row of kind `service`) cannot sign
in at all: it has no email and no identity, and the database refuses it a session.

## Session policy

- A session is an opaque 256-bit token in the cookie `__Host-tby_session` (`HttpOnly`,
  `Secure`, `SameSite=Lax`); Postgres holds its HMAC.
- It ends after 12 hours without a request (`TABAYYUN_SESSION_IDLE`) and at the latest
  after 30 days (`TABAYYUN_SESSION_ABSOLUTE`). Keycloak's SSO session has the same two
  values in the realm template, and its back-channel logout ends the api's sessions.
- A new sign-in in a browser ends the session that browser had.
- **Parallel sessions are not limited.** A user sees every signed-in device under
  Settings, Account, and can end each or all others. An admin ends a person's sessions in
  the org by removing the member; a disabled user's sessions end at their next request;
  rotating the session secret ends every session and every share link.
- The 30 days are a convenience choice for a tool people open daily; they have no written
  justification against NIST's guidance (G10). Admin actions do not rest on them: they need
  a passkey sign-in from the last 12 hours.

## Cryptography inventory

| Purpose | Algorithm and parameters | Key or secret | Rotation |
|---|---|---|---|
| Session, flow, link and API tokens at rest | HMAC-SHA256 of a 256-bit random token | `TABAYYUN_SESSION_SECRET` | Changing it ends all sessions, links and API tokens |
| Embed keys' secrets (spec 088, ADR-0035) | Derived, never stored: `base64url(HMAC-SHA256(session secret, "tabayyun-embed-key-v1:" + key id))`, 256 bits | `TABAYYUN_SESSION_SECRET` | Changing it ends every embed key; one key is replaced by revoking it and making another |
| Embed tokens | JWT with HS256 only, signed by the customer's server with a key's secret; `alg` compared with the literal before anything else, the signature compared in constant time; at most `TABAYYUN_EMBED_MAX_SECONDS` (an hour) from `iat` to `exp` | The key's derived secret | Per token |
| Connector credentials at rest | AES-256-GCM, 96-bit random nonce, org and source as associated data | `TABAYYUN_MASTER_KEY` (32 random bytes) | `TABAYYUN_MASTER_KEY_PREVIOUS` plus `python -m tabayyun.secrets rotate` |
| Link passwords | scrypt `n=2^15, r=8, p=1`, 16-byte salt, 32-byte key, parameters stored with the hash | none | A new hash on the next change (G20: below OWASP's current minimum) |
| ID and logout tokens | RS256 or ES256 only, verified against the issuer's JWKS | Keycloak's realm key (RSA-2048 by default, G20) | In Keycloak; the api refetches the JWKS on an unknown key id |
| Sign-in flow | PKCE S256, `state`, `nonce`: 256-bit random each | none | Per sign-in |
| OPC UA | A client certificate per source (RSA-2048, SHA-256, G20); the server's certificate pinned by SHA-256 thumbprint | Generated in the api, stored sealed | A new certificate per source on request |
| Transport | TLS at the edge (Caddy or nginx defaults); TLS to the identity provider, PI Web API, S3 and SMTP (STARTTLS) with the system's trust or a source's own CA | Certificates by ACME | Automatic |
| Images | cosign keyless signature (Fulcio certificate for the release workflow's identity, Rekor entry) | none kept | Per release |
| Licence file (spec 095, ADR-0042; only with `TABAYYUN_LICENCE_PUBLIC_KEYS` set) | Ed25519 over the ASCII bytes `TBY1.<payload>`; one fixed algorithm, no header to negotiate; the key a licence names (`key_id`) must be configured; verified with `cryptography` before any other field is read | The vendor's private key, which is on no install and in no repository; an install holds the public keys (not secret) | Key ids: a new key is configured beside the old one while licences of both are in use; a licence ends with its `expires_at` |
| Random numbers | `secrets` (the operating system's generator) | none | |

MD5 is not used. SHA-1 appears once, to show an OPC UA certificate's thumbprint the way OPC
UA servers list it; the pin itself is SHA-256.

## Outbound communication

| From | To | Why | Who chooses the destination |
|---|---|---|---|
| api | The identity provider (`TABAYYUN_OIDC_ISSUER`) | Discovery, JWKS, code exchange | Operator |
| worker | PI Web API, OPC UA servers | Fetching observations, point search | A workspace admin, inside the network policy (`TABAYYUN_CONNECTOR_ALLOWED_NETWORKS`, `TABAYYUN_CONNECTOR_ALLOW_PUBLIC`) |
| worker | Alert webhooks (Slack, Teams, generic) | Notifications | A workspace admin, inside the same policy |
| worker | The SMTP relay (`TABAYYUN_SMTP_HOST`) | Invitations, alerts, reports | Operator; recipients by workspace admins |
| api, worker | S3-compatible storage (`TABAYYUN_S3_ENDPOINT`) | The Parquet cache | Operator |
| api, worker | Postgres | Everything | Operator |

The application calls nothing else: no telemetry, no update check, no third-party script in
the browser (the CSP allows `'self'` only).

## Logging inventory

| What | Where it goes | Holds |
|---|---|---|
| Application log of the api and the worker (spec 055: one JSON object per line in prod, with a UTC `timestamp`, `level`, `event`, `logger`, `service`, the build's `commit` and the `request_id` or `job_id` the line belongs to; the lines of uvicorn, Procrastinate, Alembic and `warnings` in the same form) | The container's standard output; the host or CapRover keeps it, and the operator's log driver ships it (`deploy/README.md`, "Logs") | Ids of users, orgs, runs and sources; addresses on rate-limit lines; reasons of refused sign-ins; never tokens, passwords, cookies, headers, query strings or credentials |
| Application log of the Flight service (spec 091), in the same format with `service: flight` and `node` | Standard output of the flight container | `flight.get` per stream: the token's id, the series, the layer, the window, the rows sent, the duration and the outcome. `flight.rejected` for a refused token: the reason and the token's id when one was found, never the token. No address of the client |
| Access line of the api (`http.request`, written by the api; uvicorn's own access log is off) | The same | Method, path (a share link's token replaced, no query string, so never the token of an embed frame), status, duration, the request id, the user id of a signed-in request; for a request with an API token the service account's user id and the token's id (`token_id`), never the token |
| Access log of the edge | The edge container; CapRover's nginx on CapRover | Paths as requested: **a share link's token is in it** (R6), and where the proxy logs query strings, **the token of an embed frame** (R12) |
| `audit_events` | Postgres, append-only for the app login; kept without limit unless `TABAYYUN_AUDIT_RETENTION_DAYS` is set (spec 094), then purged by age, each purge an event `audit.purged` | Who (user, address, agent) changed which membership, role, team, workspace, invitation, source, credential, suite, alert rule, report, share or publish target, every view of a share link, and since spec 055 who signed in and out, whose session was ended and why, which sign-ins failed and which requests of a signed-in user were refused |
| Keycloak's events | Keycloak; on in the realm template since spec 055 (user and admin events, 90 days). A realm imported from an earlier file needs them set by hand (`deploy/caprover.md`, 4a step 9) | Sign-ins and their failures, changes in the admin console without the changed representation |

Nothing is shipped off the host by Tabayyun itself, no install has a log driver or a
retention set (G4), and there are no traces (G5).

### Security events

The events an investigation looks for, in one list (spec 055). "Audit" is a row of
`audit_events` with actor, address and agent; "log" is a line of the application log with
the request's id. Every request is also one `http.request` line with its status.

| Event | Where | When |
|---|---|---|
| `auth.signed_in` | audit, log (`auth.login`) | A sign-in ended in a session: the user and the method |
| `auth.signed_out` | audit, log (`auth.logout`) | The user signed out of this browser |
| `auth.session_revoked` | audit, log | Sessions were ended otherwise: `device`, `others` (the user, from another browser), `replaced` (a new sign-in in the same browser), `backchannel` (the identity provider), `user_disabled`, `member_removed` (an admin); who ended them and how many |
| `auth.sign_in_failed` | audit, log (`auth.rejected`) | A sign-in did not end in a session: `login_expired`, `login_cancelled`, `idp_error`, `idp_unavailable`, `invalid_token`, `passkey_required`, `account_disabled` |
| `auth.refused` | audit (at most one per user, route, method and minute), log (every one) | A 403 for a signed-in caller: the route, the method, what was required. For an API token on a route closed to tokens: reason `token_not_allowed`, the service account as actor, the token's id in the details |
| `auth.rejected` with `token_malformed`, `token_unknown`, `token_expired`, `token_revoked`, `token_disabled`, `token_no_secret` | log | An API token that could not be used; the token's id when one was found, never the token. The client gets the same 401 for each |
| `service_account.created`, `.updated`, `.deleted`; `api_token.created`, `.revoked` | audit | A workspace admin managed a service account or a token: names, roles, the token's prefix and expiry, never the token or its hash |
| `embed_key.created`, `.updated`, `.revoked` | audit | A workspace admin made, changed or revoked an embed key: its name and origins, never its secret |
| `embed.refused`; `embed.viewed` | log | A frame that was refused: the reason (`signature`, `expired`, `too_long_lived`, `algorithm`, `unknown_key`, `revoked`, `series`, …) and the key's id when a live key was named, never the token; the client gets the same 404 page for each, or that page with 429 once its address is over the limit for refused tokens. A frame that was served: the key and the series |
| `auth.rejected` with `csrf_header`, `csrf_origin`, `invalid_logout_token` | log | An unsafe request without the CSRF header or from a foreign origin; a back-channel logout token that does not verify |
| `rate.limited`, `rate.unavailable`, `rate.disabled` | log | A request over its limit (bucket `auth.token`: an address with more than 30 failed token authentications in a minute; `embed.refused`: the same for refused embed tokens); the counter could not be written; limits switched off in prod |
| `request.too_large` | log | A body over its route's limit |
| `share.refused`; `share.viewed` | log; audit | A link that is expired, revoked, switched off or has a wrong password; a link opened (without an actor) |
| `db.rls_violation`, `db.rls_bypassed` | log, at `error` | A write outside the request's org; a database login that bypasses row-level security |
| `auth.idp_unavailable`, `mail.failed`, `run.crashed`, an unhandled error (`Exception in ASGI application`) | log | A control or a dependency failed; the traceback is the line's `exception` field |
| Membership, role, team, workspace, invitation, source, credential, suite, alert, report, share and publish changes | audit | Every change, in its transaction |
| `licence.changed`; `licence.state`, `licence.read` (spec 095) | audit, in every org, without an actor; log | The api saw another licence state or another licence id than the one last recorded (at its start, or at the first request after the change): the state, the licence's id, the key id, the end of the period, and what it was before. `licence.read` is each process's own line when what it read changes, with the reason for a file that was refused. Never the licence's text or its signature |
| `licence.refused`, `licence.limit`, `licence.skipped`, `licence.expiring`, `licence.state_unrecorded` | log | A request the licence does not allow (a feature, or a limit with what is allowed and used); an invitation or a dropped file left for lack of a seat or of room; a periodic tick that was skipped (once a day per feature and worker); the licence is in its last 30 days or its grace days (once a day); a state the database could not record. None is an `auth.refused` event: a licence grants no right and takes none |

A 404 is not a security event of its own: it is also the answer for another tenant's rows
and for a mistyped id, and is found as the request's access line with its user id.

## STRIDE per component

Evidence paths are under `api/src/tabayyun/` or `api/tests/` unless they start elsewhere.

### Browser and SPA

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| S: another site acts as the signed-in user (CSRF) | The `X-Tabayyun-Request` header on every unsafe method and the `Origin` check (`auth/csrf.py`, `tests/auth/test_csrf.py`); `SameSite=Lax` | Two GET routes change state harmlessly (the user's own invitations, a link's view count) | Accepted (G15) |
| T, E: script injection (XSS) | React text rendering, no `dangerouslySetInnerHTML` (ESLint), a CSP without inline or foreign script (`tests/test_edge_headers.py::test_csp_is_strict`) | A flaw in a dependency's DOM code; the web code was not reviewed for prototype pollution | Pen test (G14) |
| I: data left in the browser | `no-store` on api responses; `localStorage` holds a workspace id only; the service worker caches the shell only (ADR-0024) | An expired session leaves the last page on screen | G22 |
| S: clickjacking | `frame-ancestors 'none'` and `X-Frame-Options: DENY` on every path but `/api/embed/*` (`tests/test_edge_headers.py::test_the_edge_leaves_framing_to_the_api_under_the_embed_path`); the one answer that may be framed (spec 088) has no script, no form and no link, so there is nothing in it to click | None known | |
| I: the session cookie is stolen | `HttpOnly`, `Secure`, `__Host-`; the token is hashed at rest; the user can end devices | Malware on the user's machine | Out of scope |

### Edge (Caddy, or CapRover's nginx in front of it)

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| S: a client forges its address to dodge per-address limits | The edge sets `X-Real-IP` from the address it trusts; trusted proxies are configured (`tests/test_edge_headers.py::test_the_edge_sets_the_client_ip`, `::test_compose_trusts_no_proxy_by_default`) | An api reachable without the edge believes any `X-Real-IP` | Assumption A3 |
| T, I: traffic read or changed | TLS with automatic certificates, redirect to HTTPS, HSTS for a year | The TLS versions and suites are the proxy's defaults, not scanned; no `preload` | Pen test (G14); owner (G17) |
| T: request smuggling between edge and api | Standard proxy and server | Not tested | Pen test (G14) |
| D: floods and large bodies | The api refuses bodies over its limit before reading them (`body_limit.py`, `tests/test_body_limit.py`); rate limits on sign-in, admin, sources and shares | No limit at the edge itself; no per-tenant limit on data routes; a volumetric attack is the hoster's problem | G6 |
| I: tokens in the edge's access log | The api's own logs redact a link's token and drop every query string | The edge's access log holds the full path of a share link, and the query of an embed frame where it logs queries | R6, R12 below |
| T, E: the edge's exception for embeds widens | The three framing headers are set in one block whose matcher is every path but `/api/embed/*`; a test fails if another block sets one of them or the matcher changes | Another proxy in front that sets or strips these headers itself | `deploy/README.md`, "Embedding a chart" |

### api

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| S: sign-in as somebody else | OIDC code flow with PKCE, `state`, `nonce`; signature, issuer, audience and a verified email checked (`auth/oidc.py`, `tests/auth/test_oidc.py`, `tests/db/test_auth_flow.py`) | Accounts are linked by verified email across Google and GitHub; ordinary users have no enforced second factor | Accepted (G15); G2 |
| S: session fixation or reuse | A new random token per sign-in, the browser's previous session revoked, idle and absolute expiry, revocation on the server | 30 days absolute lifetime | G10 |
| T: a member changes what their role does not allow | One `authorize()` path with deny by default; row-level security below it (`authz/policy.py`, `tests/db/test_rls.py`) | A route that forgets its dependency: caught for every route with a path id (`test_every_route_with_a_path_id_is_covered`), not for a route without one | Pen test |
| S: an API token is guessed or replayed | 256 random bits, looked up by keyed hash; one 401 for every unusable token, after the same lookup; failures limited per address (`auth.token`); expiry is mandatory, revocation and disabling take effect on the next request (`tests/db/test_api_tokens.py::test_every_unusable_token_gets_the_same_401`, `::test_failed_authentications_are_limited_per_address`) | A token is a bearer secret: whoever copies it from the program's configuration uses it until it expires or is revoked. There is no binding to an address or a client certificate, and no alert on use from a new address | R11 |
| E: an API token does more than its job | A token is a service account's, in one workspace, at most editor; the lower of the account's role and the token's decides in `authorize()`; a dependency of the whole app refuses a token on every route without a `require()` open to tokens, so a new route is closed by default; a walk over every route with an editor token against a written-out allow list (`authz/deps.py::token_gate`, `tests/db/test_api_tokens.py::test_the_walk_over_every_route`, `::test_a_route_added_without_require_is_closed_to_tokens`); the cookie is never read on a bearer request (`::test_bearer_never_falls_back_to_the_cookie`) | An editor token can upload, run suites, propose corrections, change findings and suites, and start fetches through the workspace's sources: a leak can spoil or flood one workspace's data. No scope finer than the role | R11; ADR-0034 |
| E: a service account becomes a person or an admin | No email, so no sign-in can match it; a database trigger refuses it a session, an identity, a team, an org role above member and a workspace role above editor or outside its workspace (migration 0041, `tests/db/test_migrations.py::test_0041_adds_service_accounts_and_api_tokens_and_downgrades`); people pickers leave it out (`tests/db/test_api_tokens.py::test_a_service_user_is_no_person`) | The owner of the database can write any row | Out of scope |
| R: a change cannot be traced | `audit_events` for membership, role, share, credential, source, suite, report and publish changes, and since spec 055 for sign-ins, sign-outs, ended sessions, failed sign-ins and refused requests, append-only; every log line names its request | Logs are not shipped and the audit log has no export; a refusal is one audit event per user, route and minute (every one is a log line) | G4 |
| I: another tenant's data | `org_id` on every tenant table with a policy; the app login cannot bypass it, and prod refuses a login that can (`tests/db/test_app_role.py`); other orgs get 404 on every route (`tests/db/test_rls.py`), also with another org's API token (`::test_a_token_of_another_org_reaches_nothing_of_this_org`) | A bug inside a `SECURITY DEFINER` function, which runs as the owner outside row-level security: about twenty `tabayyun_*` functions (login, invitations, the share lookup, the API-token lookup, the embed-key lookup, the trigger that keeps a service account's user row, the jobs that claim work across orgs, and since spec 095 the licence's usage counts and the record of its state). The share lookup is tested to return ids only (`tests/db/test_shares.py::test_the_functions_tell_nothing_but_the_share_and_its_org`), the token lookup to return the token's id, its account's org, workspace and user, its role and three flags (`tests/db/test_rls.py::test_the_app_login_reads_a_token_of_another_org_only_through_the_lookup`); the others were not reviewed one by one in this pass | Pen test |
| I: internals in errors or docs | A fixed text for unhandled errors; no docs or schema in prod; `/healthz` and `/api/version` show the queue depth and the commit on purpose | Version disclosure helps an attacker pick an exploit | Accepted |
| D: expensive requests | Body limit, row caps per request (`settings.py`), a cap on live streams, pagination caps | A tenant can queue many runs; a dataset run's memory grows with the dataset | G6; open in `TASKS.md` |
| E: injection | Bound SQL parameters, no shell, no template engine, safe YAML behind a guard (`yamlguard.py`) | Parsers of uploaded CSV and Parquet (Arrow) are large native code | Dependency audits |

### Share doors (`/api/share/{token}`, `/api/shared/{id}`)

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| S: guessing a link | A 256-bit token, looked up by keyed hash; one 404 for unknown, revoked, expired and switched-off links; limits per address and per share | None practical | |
| S: guessing a link's password | scrypt; 10 wrong attempts a minute per share and address, counted before checking (`tests/db/test_shares.py::test_password_attempts_made_at_once_cannot_pass_the_limit_together`) | A weak password chosen by the admin; scrypt below current guidance | Accepted (G15); G20 |
| I: the link leaks | It always expires; `no-referrer`, `no-store`, `noindex`; redacted in the api's logs; revocable; links can be switched off per workspace | Whoever has the URL reads the scope until it ends: browser history, chat logs, the edge's access log | Inherent to links (ADR-0020); R6 |
| E: a link opens more than its scope | Its own read-only routes; the scope is fixed at creation and clamped (`authz/shares.py`, `tests/db/test_shares.py::test_link_cannot_widen_the_window`, `::test_link_door_needs_no_session_and_opens_nothing_else`) | A new shareable type whose route forgets the door's checks | Review rule above |
| D: scrypt as an amplifier | The password is only hashed for a link that exists and has one; limits per address and share | Many addresses against one protected link | G6 |

### Worker and connectors

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| S, I: the worker is pointed at an internal service (SSRF) | Every resolved address checked, loopback and metadata always refused, private ranges only when allow-listed, connection pinned, no redirects, TLS verified (`connectors/net.py`, `tests/test_net_policy.py`); webhooks go through the same client | Public addresses are open by default; a workspace admin can make the worker call any public host | Assumption A4 (G13) |
| T: a source returns hostile data | Values are numbers and timestamps, parsed and normalised; PI link URLs are never followed; OPC UA servers are pinned by certificate | A historian that lies produces wrong scores, not a compromise | Out of scope |
| I: credentials leak | Sealed at rest, never returned, never logged (`tests/test_secrets.py`, `tests/db/test_sources_api.py::test_credentials_are_write_only_and_encrypted`) | They are in the worker's memory while a fetch runs; the master key is in its environment | Assumption A2 |
| T: files written outside their folder | Publish paths and file-source paths are resolved and confined, links out are refused (`tests/test_publish_paths.py`, `tests/test_csv_dir.py`) | None known | |
| D: a job that never ends | Budgets and time-outs per fetch, a reaper for stale runs | A slow source ties a worker slot | |
| T: mail abused | Messages are built field by field; a header cannot hold a line break; invitations are limited per org | A workspace admin can send report and alert mail to any address they enter | Accepted (A9) |

### Plugin child process

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| E, I: plugin code reads other tenants' data, secrets or the network | An empty environment, no inherited descriptors, a Landlock allow-list of readable paths and none writable, seccomp without new sockets, `execve` or `ptrace`; refused in prod unless every layer is active (`plugins/sandbox.py`, `tests/test_plugins_sandbox.py`, 51 tests) | A kernel flaw; the sandbox is "as good as the kernel" and is not a boundary for hostile code from the internet (ADR-0025) | The operator chooses what to install (A6) |
| T: a plugin forges findings or breaks the protocol | Every answer is JSON, validated and capped; a bad answer rejects that check on that series only | A plugin can report misleading findings for the series it is given | By design |
| D: a plugin eats the host | Address-space, CPU and wall-clock limits per child; memory, CPU and process limits on the plugin worker's container (`deploy/compose.yaml`) | On CapRover the container limits are the operator's to set | A6 |
| S: somebody installs a plugin | Plugins come from the filesystem only (`TABAYYUN_PLUGIN_DIR`); the API reads manifests and never imports plugin code | Whoever can write that folder runs code in the sandbox | A6 |

### Postgres

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| I, T: cross-tenant access through the app login | Row-level security on every tenant table (`tests/db/test_rls.py::test_every_tenant_table_has_rls`); without a context nothing is visible | The owner login used by migrations bypasses it by nature | It is a separate URL, used only by the migration command |
| T, R: the audit trail is edited | `UPDATE`, `DELETE` and `TRUNCATE` on `audit_events` are revoked from the app login (migration 0006). The retention purge (spec 094, ADR-0041) goes through `tabayyun_purge_audit_events` (migration 0046), which the app login may only execute: it removes events of the org named by the transaction's tenant context (which the app login sets itself), never one younger than 90 days, and writes `audit.purged` in the same statement (`tests/db/test_audit_retention.py`) | The database owner and the host's root can edit it; it is not exported. An app login that is taken over can remove any org's events older than 90 days, whether or not a retention period is set; each removal leaves `audit.purged` behind in that org, and the events are then only in backups | G4 |
| I: a copy of the database leaks | Tokens are keyed hashes, credentials are sealed, passwords are scrypt | Series, findings, emails and stored ID tokens are plain; disk encryption is the operator's | A5 |
| I, T: traffic to the database | It stays on the install's private network | Not encrypted on that network | A3 (G12) |
| D: loss of data | None yet | No backups are built | G8 |

### Parquet cache and folders

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| I: reading another tenant's series | The cache is reached only through the api and the worker, which read by series ids taken from rows that row-level security let them see | The store itself has no tenant boundary: its credentials read everything | A2, A3 |
| T: raw data overwritten | Raw is append-only and corrections are versioned layers (ADR-0010) | Whoever holds the store's credentials can rewrite files | A2 |
| I: plain HTTP to S3 | Off unless `TABAYYUN_S3_ALLOW_HTTP=true` | An operator switches it on across hosts | A3 |

### Identity provider

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| S: a forged or replayed token | Signature against the issuer's keys, an algorithm allow-list, issuer, audience, `nonce`, expiry; the discovery document must name its issuer | RSA-2048 realm keys by default | G20 |
| D: forced sign-out by a forged or replayed logout token | Signature, issuer, audience, the logout event; 60 a minute per address | No `typ`, `exp` or `jti` check: a captured logout token can be replayed, which signs a user out and nothing more | G11 |
| S: takeover of the identity provider | Its own host, its own admin credentials (ADR-0016) | Whoever controls the realm controls every account; Google and GitHub decide who owns an email | A7 |
| E: the client is misused | A confidential client, one exact redirect URI, PKCE required, only the code flow (the realm template) | Keycloak defaults this project does not pin | G23 |

### Build and release

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| T: a dependency is compromised | Lock files and `--locked` builds; `cargo audit`, `cargo deny`, `pip-audit`, `pnpm audit` on every pull request and weekly; Dependabot waits seven days before proposing a new release | A compromise that outlives the cooldown; pull requests merge without a person reading the diff (ADR-0017) | Production needs the owner's approval (ADR-0016) |
| T: an image is replaced in the registry | Images are signed by digest with the release workflow's identity; the signature, the SBOM and the provenance are checked before a tag is set; promotion deploys the digest staging ran | An operator who does not verify | `deploy/README.md`, "Verifying an image" |
| E: a workflow is abused | Least permissions per job; `id-token: write` on the image job only; deploy secrets on protected environments; `release.yml` and `audit.yml` pin actions by commit | `ci.yml`, `cut-release.yml`, `promote.yml` and `automerge.yml` name action tags | G21 |
| T: a licence that cannot ship | `cargo deny` and the web licence step fail the build | No gate for the Python lock file | G18 |

## Assumptions

What the operator must provide. If one does not hold, the rows above that name it do not
hold either.

| Id | Assumption |
|---|---|
| A1 | **TLS.** The edge serves HTTPS: Caddy with `TABAYYUN_DOMAIN`, or the operator's own proxy in front of it with a certificate browsers trust. |
| A2 | **Secrets.** The environment of the containers is readable only by the operator. Secrets are generated (`openssl rand`), differ between staging and production, and the master key and session secret are kept somewhere that survives the host. |
| A3 | **Network.** Only the edge is reachable from outside. The api, the worker, Postgres and the cache store talk on a private network of one host or one trusted cluster; traffic on it is not encrypted. The api is never published without the edge, because it believes `X-Real-IP`. |
| A4 | **Egress.** The operator sets `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS` to the networks of its historians and switches `TABAYYUN_CONNECTOR_ALLOW_PUBLIC` off where connectors need no public address; a firewall on the host is the second line. |
| A5 | **Storage.** Disks and buckets are encrypted and backed up by the operator. Backups and a restore drill are not part of the bundle yet (G8). |
| A6 | **Host.** The kernel is recent enough for the plugin sandbox (Landlock: Linux 5.13 or later, ADR-0025), the host is patched, and only the operator can write `TABAYYUN_PLUGIN_DIR`, the publish folder and the file-source folder. |
| A7 | **Identity.** Keycloak is run and patched by the operator or a party it trusts, set up from the realm template, with its admin console protected. Google's and GitHub's statement that an email is verified is believed. |
| A8 | **Time.** The hosts' clocks are synchronised; token expiry and rate-limit windows rest on them. |
| A9 | **People.** Org owners and workspace admins are trusted with what their role allows: they can point a connector at any allowed address, share any series of their workspace by link, and invite anybody. |
| A10 | **The licence is not a defence.** Where licensing is on (spec 095), nothing in this document rests on it: a licence grants no access and no role, and an install without a usable one still signs people in and serves what exists. The operator is trusted with it as with the rest of the host (see "Licence" below). |

### Embed frame (`/api/embed/frame`, spec 088, ADR-0035)

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| S: a token is forged | HS256 with a 256-bit secret per key; `alg` is compared with the literal `HS256` before any verification and never taken from the token, so `none` and algorithm confusion are refused first; the signature is compared in constant time (`tests/test_embeds.py::test_any_other_algorithm_is_refused_before_anything_else`, `::test_an_unsigned_token_is_refused`, `tests/db/test_embeds.py::test_every_refusal_is_the_same_page`) | Whoever holds the session secret can derive every key's secret (as they can forge sessions and test link tokens) | A2; ADR-0035 |
| T: a signed token is changed to show something else | The token names the series and every parameter; the route reads nothing else of the request; unknown claims, header members and parameters are refused; a repeated JSON member is refused (`tests/test_embeds.py::test_each_claim_is_checked`, `tests/db/test_embeds.py::test_a_signed_token_shows_the_chart_and_nothing_else_changes_it`) | None known | |
| S: a token is replayed | `exp` is required and at most an hour after `iat`; a revoked key refuses on the next request | Within its life a token can be copied from the customer's page and opened again, or framed on another of the key's origins; there is no per-viewer claim and no single use | R12 |
| I: another workspace's or org's series | The series is read in the key's org under row-level security and matched against the key's workspace; a key of another workspace or org gets the same 404 (`tests/db/test_embeds.py::test_a_key_shows_its_own_workspace_only`, `tests/db/test_rls.py::test_the_app_login_reads_an_embed_key_of_another_org_only_through_the_lookup`) | A bug in `tabayyun_embed_key`, a `SECURITY DEFINER` function: it is tested to return the key's org, workspace, origins and one flag | Pen test |
| I: which keys exist, and for which origins | One 404 page for every refused token (the same page with 429 over a limit); an unknown key and a wrong signature take the same steps | A refusal for a token whose `kid` names a live key carries that key's `frame-ancestors` (so that an expired token shows the fixed page in the customer's page): whoever knows a key's id, which every viewer of the customer's page can read from the token, learns that the key is live and which origins it lists | Accepted (spec 088, behaviour 3) |
| E: the frame becomes a way into the app's origin | The page has no script and its policy is `default-src 'none'`; everything from the workspace is escaped (`tests/test_embed_chart.py::test_a_hostile_name_unit_and_check_stay_text`); the reader is no principal, the token is accepted by no other route, and an API token never reaches the route | A browser bug in SVG or CSS parsing | Out of scope |
| T: a hostile origin gets into the header | An origin is matched whole against a fixed grammar when it is saved and again when the header is built (`tests/test_embeds.py::test_origins_that_are_refused`) | None known | |
| S: a page that is not listed frames the chart | `frame-ancestors` with the key's origins, enforced by the viewer's browser; no `X-Frame-Options` to contradict it | A client that is no browser ignores it: with a valid token it reads the page from anywhere, which is what a token is | Inherent |
| D: frames as a flood, or guessing | 120 frames a minute per address, 600 per key, 30 refused tokens per address (`tests/db/test_embeds.py::test_frames_are_limited_per_address_and_per_key`, `::test_refused_tokens_are_limited_per_address`); a window is refused above `TABAYYUN_CHART_MAX_ROWS` | Many addresses with valid tokens of many keys; each frame reads the cache | G6 |
| I: the token leaks | `no-store`, `no-referrer`, `noindex`; the api logs the path without its query; no row holds a token (`tests/db/test_embeds.py::test_no_log_line_holds_a_token_or_a_secret`, `::test_the_database_holds_no_secret_and_no_token`) | The token is in a URL: the viewer's history, and a proxy's access log that keeps queries | R12 |

### Flight service (`python -m tabayyun.flight`, spec 091, ADR-0038)

Optional: a process of its own on its own port, off unless it is started.

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| S: a token is guessed, or a caller comes without one | Every call is authenticated by a server middleware before its handler runs, with the REST API's own lookup and `authorize()`; every refusal is the same `Unauthenticated`; the methods the service does not offer answer `Unauthenticated` without a token and `Unimplemented` with one (`tests/db/test_flight.py::test_a_missing_revoked_expired_or_foreign_token_is_unauthenticated`, `::test_what_the_service_does_not_offer_is_unimplemented`) | Failed tokens are **not** limited per address here, as they are in the REST API: behind a proxy every client has the proxy's address. A token has 256 random bits; the port should be reachable from the clients' networks only | ADR-0038; R11 |
| I: the token is read on the wire | Prod refuses to start the service without TLS unless `TABAYYUN_FLIGHT_ALLOW_PLAINTEXT` says a proxy terminates it (`tests/test_flight_tickets.py::test_production_refuses_plaintext_flight`, `tests/db/test_flight.py::test_tls_in_the_service`) | The service cannot see whether that proxy exists: the setting on a port open to a network is plaintext tokens | Operator; `deploy/README.md`, "Arrow Flight" |
| I: another workspace's or org's series | The series is selected in the token's workspace, inside the org's row-level security; anything else is `NotFound` (`::test_a_series_of_another_workspace_or_an_unknown_one_is_not_found`) | A token revoked while its stream runs still gets the rest of that stream: the check is per call | |
| I: an error tells more than its status | Refusals carry fixed texts; the store's own error goes to the log only. pyarrow sends `NotFound` and `InvalidArgument` with the traceback of the server's `raise` as detail, which is raised where it names one line of `flight/server.py` | An error nobody foresaw reaches the client with its traceback (file names and the exception's text) | ADR-0038 |
| D: streams exhaust the service | At most `TABAYYUN_FLIGHT_MAX_STREAMS` at a time, one more gets `Unavailable`; a stream holds one slice of about `TABAYYUN_FLIGHT_SLICE_ROWS` rows; the process is separate from the api, so its load is not the api's | The slice is sized from coverage and can be larger over a dense burst; a client that opens a stream and reads slowly holds its slot | |
| R: who read what | `flight.get` per stream with the token's id, the series, the window and the rows | A log line, not an audit event; reads are not audited in the REST API either | |

Workers on several nodes (spec 091) add no way in: a node needs the database login and the
cache, as the one worker did. New in the worker's rows: a worker that is cut off from the
database for longer than `TABAYYUN_WORKER_STALLED_AFTER_S` has its jobs given to another
node while it may still run them, so work can be done twice (results are stored once;
emails are at-least-once), and whoever can write `procrastinate_workers` or
`procrastinate_jobs` as the app login can cause that for any job.

### Licence (spec 095, ADR-0042; only with `TABAYYUN_LICENCE_PUBLIC_KEYS` set)

A licence is a commercial control: it says what an install may grow to and which optional
features it has. This table says what the signature gives and what nothing gives.

| Threat | What counters it | Residual risk | Follow-up |
|---|---|---|---|
| S, T: a licence is forged, or its period or limits are edited | The file is verified against the configured public key with Ed25519 before any field but `key_id` is read; a changed payload, another key, an unknown key id, another version and a malformed or oversized file are the state `invalid` with a reason (`tests/test_licence_file.py`); the private key is read by the issuing command from a file only (`tests/test_licence_cli.py`) | Whoever holds the vendor's private key issues what they like: its custody is the vendor's, outside this repository | Owner (`TASKS.md`) |
| T: the operator sets the clock back, rebuilds the image without the check, edits `licence_state` or the rows the limits count, or sets the seat limit's transaction setting as the app login | Nothing. The source is open, the operator owns the host and the database, and the state comes from the system clock; none of this is detected | By design: a licence binds an honest operator. It is not bound to a machine or an install id, there is no revocation list and no activation, so a copied file works elsewhere until it ends | Out of scope of spec 095 |
| D: a missing, broken or ended licence takes an install down | It does not: the process starts in every state; sign-in, every read, runs of existing suites, alerts and the admin area stay; only growth and the optional features are refused (`tests/db/test_licence_enforcement.py::test_without_entitlements_what_exists_stays_usable_and_nothing_grows`). `DELETE` on a feature's routes passes in every state, so a token or an embed key can always be revoked | A licence without `api_tokens` refuses requests that come with a token, and one without `embeds` the frames: programs and pages that used them stop at the end of the grace days. The banner warns from 30 days before | Operators renew in time |
| I: the licence's text or the customer's name leaks | No route, log line or audit event holds the text or the signature (`tests/db/test_licence_api.py::test_no_log_line_and_no_event_holds_the_licence`); the customer and the limits are shown to org admins only, behind the admin gate; every signed-in user sees the state and the dates; an API token reaches neither route | The text is in the environment or in a file the operator mounts, readable by whoever reads those (A2) | |
| E: a licence changes who may do what | It cannot: refusals by a licence come after the caller's own authorisation and are separate answers (`licence_required`, `licence_limit`); the three functions of migration 0047 are `SECURITY DEFINER` and return counts or a boolean, never a tenant's row | A bug in one of those functions runs as the owner (the row on `SECURITY DEFINER` functions under "api") | Pen test |

## Residual risks

Ranked by what would hurt a pilot most. None is hidden in a row above; this is the list to
read first.

| Id | Risk | Why it is left | Follow-up |
|---|---|---|---|
| R1 | An account is taken over through a phished or reused Google or GitHub sign-in, because no second factor is enforced for ordinary users | Enforcement per org comes with enterprise SSO | G2 |
| R2 | An incident cannot be reconstructed once the host is lost or its logs are rotated away: the lines are structured and joined by request id, and sign-ins are in the audit log (spec 055), but nothing leaves the host and no retention is set | Shipping and retention are per install and not decided; the audit export is its own story | G4 |
| R3 | Data is lost for good: no backups yet | Being built with the production server | G8 |
| R4 | One tenant slows the install for all: runs, uploads and exports have no per-tenant limit | Planned with quotas | G6 |
| R5 | A flaw nobody on the project sees: no outside test yet; a change reaches staging without a person reading the diff | Owner decision on the pen test; production stays behind the owner's approval | G16 |
| R6 | A share link's token is read from somewhere it was copied to: a chat, a browser history, the edge's access log | Links are bearer secrets by design; they expire, can be revoked and can carry a password | Operators keep the edge's access log as protected as the database |
| R7 | The plugin sandbox is broken by a kernel flaw | It is defence against a faulty plugin, not against hostile code | A6 |
| R8 | Data kept longer than anybody needs: only audit events can be given a retention period (spec 094, off by default); findings, uploads, series data and the cache are deleted on no schedule | The audit log's period is the operator's decision (`docs/compliance/data-retention-and-disposal-policy.md`); the rest is its own story | G3 |
| R9 | A workspace admin uses a connector or a webhook to reach a public host from the server | Open by default so that cloud historians work | A4, G13 |
| R10 | Keys below 128 bits of strength (RSA-2048) and scrypt below current guidance | Defaults of Keycloak and of ADR-0020 | G20 |
| R13 | Where licensing is on: the limits and the period of a licence are not enforced against the operator (clock set back, a rebuilt image, an edited database), and a licence file works on any install that has the key | Stated in spec 095 and ADR-0042: a licence is not bound to a machine and not checked online, so that an air-gapped site can use it | None planned |
| R11 | An API token is read from where the program that uses it keeps it (a CI variable, a script, a shell history) and used by someone else until it expires or is revoked | Tokens are bearer secrets; they are bound to one workspace and at most editor, expire within `TABAYYUN_API_TOKEN_MAX_DAYS`, show their last use, and are revoked or their account disabled in one step. There is no binding to an address and no alert on unusual use | Operators give a job the viewer role unless it writes, a short life, and keep the token where secrets are kept; an address allow list per token would be a later story |
| R12 | An embed token is read from where its URL was seen (the customer's page source, a browser history, a proxy's access log that keeps query strings) and used until it expires; or an embed key's secret is read from the customer's server | A token is a bearer secret that names one chart and lives at most an hour (`TABAYYUN_EMBED_MAX_SECONDS`); a key's secret signs only for series of its own workspace and is revoked in one step. There is no per-viewer claim, no single use and no alert on unusual use | Customers sign tokens for minutes, not the hour, and keep the secret on the server; operators keep proxy logs as protected as the database |

## Out of scope

- A compromised host, hypervisor or container runtime, and an operator who is the attacker.
- Compromise of Google, GitHub or the Keycloak host itself.
- The security of the historians and OPC UA servers Tabayyun reads from, and the truth of
  the data they return.
- Malware on a user's device, and a user who shares their own session or link.
- Enforcing a licence against the operator of the host: a clock that was set back, a
  rebuilt image, an edited database (spec 095).
- Volumetric denial of service against the hoster's network.
- A multi-tenant service for mutually hostile customers with their own plugins (ADR-0009
  reserves gVisor or Firecracker for that).
- Physical attacks and the supply chain of the hardware.
- Level 3 of ASVS.

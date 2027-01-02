# OWASP ASVS 5.0 Level 2: self-assessment

- **Assessed:** 16 December 2026, commit `d9cbde2` plus the changes of spec 051 (the same
  pull request as this document). The rows of V16 and the gaps G4, G5 and G7 were assessed
  again on 18 December 2026 with spec 055 (structured logs, sign-in events in the audit
  log); nothing else was looked at then. The rows V3.5.3, V13.2.2, V14.1.2, V14.2.4 and V16.4.2 and
  the gaps G3 and G4 were assessed again on 31 December 2026 with spec 094 (a retention
  period for the audit log, the access review); their verdicts did not change, so the
  numbers of the summary are as before.
- **Standard:** OWASP Application Security Verification Standard 5.0.0, Level 1 and Level 2
  requirements. The requirement list was read from the OWASP/ASVS repository (tag
  `v5.0.0`, `5.0/docs_en/OWASP_Application_Security_Verification_Standard_5.0.0_en.csv`):
  345 requirements, of which 70 are Level 1 and 183 Level 2. This document has **one row per
  requirement of Level 1 and 2** (253 rows), with the standard's id and a short paraphrase in
  our words. The standard's own text is not reproduced; read it there. Level 3 is not
  assessed.
- **By:** the project itself (spec 051). This is a self-assessment, not an audit and not a
  penetration test: nobody outside the project has checked it. The pen test is an owner item
  (`docs/security/pentest-prep.md`).
- **Next review:** with the threat model, at each minor release, and whenever a row's
  evidence changes.

## How to read it

A verdict is one of:

| Verdict | Meaning |
|---|---|
| `met` | Holds, and the evidence in the row was looked at for this assessment: the file was read, the test was run, the command was run. "The baseline says so" is not evidence. |
| `partly` | Part holds with evidence; the row says what does not, or what was not verified. |
| `not met` | Does not hold. |
| `not applicable` | The application has no such feature; the row says why. |

Every row that is not `met` names its gap (`G1` to `G24`, the table at the end), and the gap
says where it closes: fixed in spec 051, an existing story, a line for `TASKS.md`, an owner
decision, or accepted with the reason.

Evidence is given as a path (under `api/src/tabayyun/` when it starts with a package name
such as `auth/` or `services/`, otherwise from the repository root), a test
(`file::test_name`; files under `api/tests/`, those starting with `db/` need the test
database) or a setting. To check a row yourself:

```bash
cd api && uv sync --extra dev
uv run pytest -q tests --ignore=tests/db          # tests without a database
make -C .. dev-infra && TABAYYUN_TEST_DATABASE_URL=postgresql+psycopg://tabayyun:tabayyun@localhost:5432/tabayyun \
  uv run pytest -q tests/db                       # tests named db/…
cd ../core && cargo deny check                    # licences, advisories, sources
```

What ran for this assessment: the whole test suite of `api/` (with and without the
database), `mypy`, `ruff`, `cargo deny check`, `pip-audit`, `pnpm audit`, and `docker buildx
imagetools inspect` on the two published images. What did **not** run: anything against a
deployed install (staging's headers, its TLS configuration, its Keycloak), the web app in a
browser, and the release workflow's new signing steps, which first run on the merge of this
pull request. Rows that depend on those say so.

Identity is delegated: accounts, their credentials and the authorization server are
Keycloak (ADR-0006), configured by `deploy/keycloak/tabayyun-realm.json`. Where a
requirement is about the authorization server, the row judges that template; behaviour that
is Keycloak's default and that this project neither sets nor tests is `partly` (G23).

## Summary

| Chapter | Requirements (L1 + L2) | met | partly | not met | not applicable |
|---|---:|---:|---:|---:|---:|
| V1 Encoding and Sanitization | 27 | 16 | 2 | 0 | 9 |
| V2 Validation and Business Logic | 11 | 5 | 6 | 0 | 0 |
| V3 Web Frontend Security | 19 | 18 | 1 | 0 | 0 |
| V4 API and Web Service | 10 | 2 | 2 | 0 | 6 |
| V5 File Handling | 9 | 4 | 4 | 0 | 1 |
| V6 Authentication | 35 | 16 | 2 | 2 | 15 |
| V7 Session Management | 18 | 13 | 5 | 0 | 0 |
| V8 Authorization | 7 | 6 | 1 | 0 | 0 |
| V9 Self-contained Tokens | 7 | 6 | 1 | 0 | 0 |
| V10 OAuth and OIDC | 29 | 14 | 7 | 0 | 8 |
| V11 Cryptography | 14 | 8 | 5 | 0 | 1 |
| V12 Secure Communication | 9 | 3 | 3 | 1 | 2 |
| V13 Configuration | 13 | 8 | 5 | 0 | 0 |
| V14 Data Protection | 9 | 4 | 5 | 0 | 0 |
| V15 Secure Coding and Architecture | 13 | 8 | 4 | 1 | 0 |
| V16 Security Logging and Error Handling | 16 | 11 | 4 | 1 | 0 |
| V17 WebRTC | 7 | 0 | 0 | 0 | 7 |
| **Total** | **253** | **142** | **57** | **5** | **49** |

Of the 204 requirements that apply, 142 are met (70 %), 57 partly and 5 not. The five that
are not met: breached- and common-password checks for the optional password of a share link
(V6.2.4, V6.2.12, accepted), TLS between the edge and the api inside the container network
(V12.3.3, accepted for one host), documented remediation time frames (V15.1.1, owner
decision), and logs shipped to a separate system (V16.4.3, G4). The numbers of V16 are
those after spec 055 (structured logs, sign-in events in the audit log), which moved six of
its rows to met; the other chapters are as spec 051 left them.

The gaps that matter most before a pilot, in our order:

1. **No second factor for ordinary users** (G2). Only admin routes need a passkey.
2. **Logs stay on the host** (G4). Since spec 055 the lines are JSON with a UTC stamp and
   the id of their request or job, and sign-ins, sign-outs, ended sessions and refused
   access are audit events (G5 and G7 are closed but for traces). Still open: no install
   ships its logs anywhere or has decided how long to keep them, and the audit log has no
   export.
3. **No retention or deletion** of findings, uploads or the cache (G3; audit events can be
   given a retention period since spec 094, off by default), and
   **no backups yet** (G8).
4. **No per-tenant limit on data routes** (G6): uploads, runs and exports are bounded per
   request, not per tenant.
5. **Nobody outside has tested it** (G16), and several rows rest on defaults that were not
   verified on an install (G14, G23).

## Requirements

### V1 Encoding and Sanitization

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V1.1.1 | 2 | Input is decoded once, into canonical form, before it is validated | met | Starlette and Pydantic decode each request once; the only manual decoding in `api/src` is the share password header (`authz/shares.py`, `unquote(..., errors="strict")`, once, before hashing); grep for `unquote`/`unescape` shows nothing else |  |
| V1.1.2 | 2 | Output is encoded as the last step, or by the interpreter that consumes it | met | React renders text nodes; the two HTML pages the api writes use `html.escape` (`routers/auth.py::_failure`, `limits.py::response_for`); SQL goes through bound parameters; the PDF escapes text for ReportLab (`services/report_pdf.py`, `xml.sax.saxutils.escape`) |  |
| V1.2.1 | 1 | Output encoding fits the HTML, XML or HTTP header context | met | As V1.1.2; ESLint forbids `dangerouslySetInnerHTML` (`web/eslint.config.js`, `no-restricted-syntax`); download names in `Content-Disposition` are slugs of `[a-z0-9-]` (`services/publish_files.py::download_name`, `services/reports.py::file_name`) |  |
| V1.2.2 | 1 | URLs are built with context encoding and only safe schemes | met | OIDC URLs are built with `urlencode` (`auth/oidc.py`); the one link taken from data is shown only when it is `http(s)` (`web/src/pages/RunReport.tsx::safeUrl`); `next` is a path on this site (`auth/test_tokens.py::test_next_param_is_relative_only`) |  |
| V1.2.3 | 1 | JavaScript and JSON are built by encoders, not by string concatenation | met | JSON comes from FastAPI/Pydantic serialisers; there is no inline script, and the CSP forbids one (`test_edge_headers.py::test_csp_is_strict`) |  |
| V1.2.4 | 1 | Database queries are parameterised | met | SQLAlchemy ORM and Core with bound parameters throughout; a grep for f-string SQL finds only migrations with constants and `LISTEN {CHANNEL}` (a constant, `events/listener.py`); `LIKE` patterns are escaped (`escape="\\"` in `services/series.py`, `findings.py`, `shares.py`, `admin/members.py`, `admin/audit.py`); role names and passwords in `db/roles.py` go through `psycopg.sql` composition |  |
| V1.2.5 | 1 | No OS command injection | met | The only process start is the plugin host running the project's own interpreter with an argument list and no shell (`plugins/host.py`, `plugins/sandbox.py`); grep for `shell=True`, `os.system`: none |  |
| V1.2.6 | 2 | LDAP injection is prevented | not applicable | No LDAP anywhere in the code base |  |
| V1.2.7 | 2 | XPath injection is prevented | not applicable | No XPath or XML queries |  |
| V1.2.8 | 2 | LaTeX processing is locked down | not applicable | No LaTeX; PDFs are drawn with ReportLab (ADR-0026) |  |
| V1.2.9 | 2 | Untrusted text is escaped before it becomes part of a regular expression | met | No request value is compiled into a regular expression (grep of `re.` calls with variables: none); a file source's `pattern` is a glob of at most 200 characters matched with `fnmatch.fnmatchcase` (`connectors/csv_dir/files.py`, `config.py`) |  |
| V1.3.1 | 1 | HTML from rich-text editors is sanitised | not applicable | The application takes no HTML or rich text and renders none |  |
| V1.3.2 | 1 | No `eval` or dynamic code execution on user input | met | grep for `eval(`, `exec(`, `pickle`, `yaml.load(` in `api/src`: none; the web CSP has no `unsafe-eval`. Plugin checks are code by design: installed by the operator on the filesystem, never uploaded, run in the sandbox (ADR-0025) |  |
| V1.3.3 | 2 | Data headed for a dangerous context is restricted to safe characters and length | met | Publish folders and file names (`test_publish_paths.py`), file-source paths (`test_csv_dir.py::test_paths_outside_or_odd_are_refused`), plugin and check ids (`test_plugins_manifest.py`), the stored name of an upload (`test_body_limit.py::test_an_upload_is_stored_under_a_plain_name`, this spec) |  |
| V1.3.4 | 2 | User-supplied SVG is sanitised | not applicable | No user SVG is accepted |  |
| V1.3.5 | 2 | User-supplied template, Markdown or stylesheet content is sanitised or disabled | not applicable | Nothing of the kind is rendered; a suite's YAML is data, checked by `yamlguard.py` |  |
| V1.3.6 | 2 | Server-side requests are protected against SSRF by allow-lists | partly | `connectors/net.py::NetPolicy`: loopback, link-local, metadata and reserved addresses always refused, private ranges only inside `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS`, every DNS answer checked, connection pinned to the checked address, no redirects (`test_net_policy.py`, 11 tests); alert webhooks use the same client (`alerts/delivery.py`) | Public destinations are allowed by default and there is no allow-list of hosts or ports. G13 |
| V1.3.7 | 2 | Templates are not built from untrusted input | met | No template engine in the api (grep for jinja, `Template(`: only ReportLab's document class); emails are plain text built from fields (`mail.py`) |  |
| V1.3.8 | 2 | JNDI lookups are safe | not applicable | No Java |  |
| V1.3.9 | 2 | Content sent to memcache is sanitised | not applicable | No memcache |  |
| V1.3.10 | 2 | Format strings cannot be controlled by input | met | grep for `.format(` and `%` formatting in `api/src`: naming conventions and `psycopg.sql` composition only; log calls pass key-values to structlog |  |
| V1.3.11 | 2 | Input cannot inject into SMTP or IMAP | met | Messages are `email.message.EmailMessage` objects (`mail.py`); a header value with CR or LF raises `ValueError` (checked in this session with the standard library), the report subject is collapsed to one line; `test_mail.py`, `test_invitation_validation.py` |  |
| V1.4.1 | 2 | Memory-safe string and buffer handling | met | Python, TypeScript and Rust without `unsafe` (grep of `core/tabayyun-*/src`: none) |  |
| V1.4.2 | 2 | Integer overflow is prevented by range checks | partly | Timestamps are bounded at the API (`CORE_NS_MIN`/`CORE_NS_MAX` on `now_ns`, `routers/runs.py`, `routers/checks.py`); Rust release builds wrap on overflow and the workspace sets no `overflow-checks` | Arithmetic in the kernels was not reviewed for overflow in this pass. G14 |
| V1.4.3 | 2 | Memory is released and not used after free | met | Managed memory in all three languages; no `unsafe` Rust |  |
| V1.5.1 | 1 | XML parsers have external entities disabled | not applicable | No XML is parsed from untrusted input (the only `xml` import is `saxutils.escape`) |  |
| V1.5.2 | 2 | Deserialisation of untrusted data is restricted to safe types | met | JSON through Pydantic; YAML through `SafeLoader` after `yamlguard.plain_yaml` refuses anchors, tags and merge keys (`test_suite_yaml.py::test_a_billion_laughs_is_refused_before_anything_is_built`, `test_plugins_manifest.py::test_yaml_is_loaded_safely`); a plugin's answer is JSON and validated (`test_plugins_sandbox.py::test_json_constants_in_an_answer_are_refused`); no pickle |  |

### V2 Validation and Business Logic

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V2.1.1 | 1 | Documentation defines the validation rules for input data | partly | Per feature: specs (`docs/specs/`), `docs/suites-yaml.md`, `docs/plugins.md`, and the OpenAPI schema outside prod | No single document; an operator-facing reference is missing. G10 |
| V2.1.2 | 2 | Documentation defines how combined data items must be consistent | partly | As V2.1.1 (windows, share expiry against its ceiling, physical limits) | G10 |
| V2.1.3 | 2 | Business-logic limits are documented, per user and global | partly | Rate-limit table in spec 015, share limits in `04-authz-and-sharing.md`, row caps in the settings' descriptions (`settings.py`) | Not gathered in one place; no per-tenant quotas defined. G10, G6 |
| V2.2.1 | 1 | Input is validated against allow-lists, patterns and ranges | met | Route parameters and bodies carry bounds (`max_length`, `ge`/`le`, enumerations; grep over `routers/*.py`), settings have validators (`test_settings.py`), shares (`db/test_shares.py::test_validation_errors`), invitations (`test_invitation_validation.py`). Models coerce types (Pydantic's default), they are not `strict` |  |
| V2.2.2 | 1 | Validation is enforced on the server | met | All of V2.2.1 runs in the api; authorization again in Postgres |  |
| V2.2.3 | 2 | Combinations of related values are checked | met | Share windows (`db/test_shares.py::test_link_cannot_widen_the_window`), share durations (`settings.py::_share_ttls`, `test_settings.py::test_share_link_durations`), an upload's limits against the stored series (`routers/runs.py`, `merged_for_run`) |  |
| V2.3.1 | 1 | Multi-step flows run in order, no step skipped | partly | Sign-in: the flow is single use and bound to its cookie and state (`db/test_auth_flow.py::test_login_flow_is_single_use`); admin gate in order (`db/test_admin_gate.py::test_the_gate_in_order`) | The correction lifecycle (propose, compute, approve, publish) was not re-reviewed in this pass. G14 |
| V2.3.2 | 2 | Business limits are enforced as documented | partly | Every documented bucket is on a route (`db/test_rate_limits.py::test_every_bucket_is_used_by_a_route`); row caps per request (`settings.py`) | Data routes (uploads, runs, exports) have no per-tenant limit. G6 |
| V2.3.3 | 2 | Business operations are transactional | met | One transaction per request (`authz/deps.py::get_session`); a run and its job commit together (`services/runs.py`, ADR-0004; `db/test_events.py::test_rolled_back_run_publishes_nothing`); deleting a report ends its shares in the same transaction (`db/test_report_shares.py::test_deleting_the_report_ends_its_shares`) |  |
| V2.3.4 | 2 | Limited resources cannot be taken twice through races | met | Nothing is bookable; the races that exist are closed: wrong-password attempts made at once (`db/test_shares.py::test_password_attempts_made_at_once_cannot_pass_the_limit_together`), a share against its report's deletion (`db/test_report_shares.py::test_a_share_made_while_its_report_is_deleted_does_not_outlive_it`) |  |
| V2.4.1 | 2 | Anti-automation limits excessive calls | partly | Fixed-window limits in Postgres on sign-in, admin writes, invitations, sources and shares (`services/rate_limits.py::RULES`; `db/test_rate_limits.py`, 12 tests); a size limit on every request body (`body_limit.py`, this spec) | No limit on uploads, runs, exports or chart reads per tenant. G6 |

### V3 Web Frontend Security

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V3.2.1 | 1 | Responses cannot be rendered in a wrong context | met | `X-Content-Type-Options: nosniff` on every api response (`headers.py`; `db/test_security_headers.py`) and at the edge; downloads are `attachment`; the api's HTML pages carry `default-src 'none'`; uploads are never served back |  |
| V3.2.2 | 1 | Text is rendered as text | met | React; no `innerHTML` or `dangerouslySetInnerHTML` in `web/src` (grep; ESLint rule) |  |
| V3.3.1 | 1 | Cookies are `Secure` and carry a `__Host-` or `__Secure-` prefix | met | `routers/auth.py::_set_cookie` (`secure=True`), names `__Host-tby_session` and `__Host-tby_login` (`auth/deps.py`) |  |
| V3.3.2 | 2 | `SameSite` fits each cookie's purpose | met | `SameSite=Lax` on both cookies, plus the CSRF header on unsafe methods |  |
| V3.3.3 | 2 | Cookies use the `__Host-` prefix | met | As V3.3.1 |  |
| V3.3.4 | 2 | Session cookies are `HttpOnly` and their value travels only in `Set-Cookie` | met | `httponly=True`; no response body carries a token (`routers/auth.py::DeviceOut`) |  |
| V3.4.1 | 1 | HSTS on all responses, one year, sub-domains included | met | `deploy/caddy/Caddyfile` (`max-age=31536000; includeSubDomains`); `test_edge_headers.py::test_required_headers_are_set`. The header on the live staging host was not fetched in this session | `preload` is open (owner, G17); not required by this row |
| V3.4.2 | 1 | CORS allow-origin is fixed or validated | met | The api has no CORS middleware (grep for `CORSMiddleware`: none), so it sends no `Access-Control-Allow-Origin` |  |
| V3.4.3 | 2 | A Content-Security-Policy limits what the browser loads and runs | met | Edge CSP with `script-src 'self'`, `object-src 'none'`, `base-uri 'none'`, no `unsafe-inline` (`test_edge_headers.py::test_csp_is_strict`). The frame of an embedded chart (spec 088, ADR-0035) carries the api's own, stricter policy in its place: `default-src 'none'; style-src 'unsafe-inline'` on a page without script (`db/test_embeds.py::test_a_signed_token_shows_the_chart_and_nothing_else_changes_it`) |  |
| V3.4.4 | 2 | `nosniff` on all responses | met | Edge and api (V3.2.1) |  |
| V3.4.5 | 2 | A referrer policy keeps URLs from third parties | met | Edge: `strict-origin-when-cross-origin`, `no-referrer` on share pages (`test_edge_headers.py::test_the_share_page_is_not_referred_indexed_or_cached`); api: `no-referrer`; the frame of an embedded chart keeps the api's `no-referrer` (its URL holds a token) |  |
| V3.4.6 | 2 | `frame-ancestors` on every response | met | Edge CSP `frame-ancestors 'none'` and `X-Frame-Options: DENY` on every response; the api's HTML pages carry their own. One exception, on purpose (spec 088, ADR-0035): under `/api/embed/*` the edge sets neither, and the api answers with `frame-ancestors` naming the origins of the embed key, or `'none'` for a token that names no live key and for a 429 of the address's limits (the key's 429 and the 503 of an unreadable store carry the key's origins), and without `X-Frame-Options` (`test_edge_headers.py::test_the_edge_leaves_framing_to_the_api_under_the_embed_path`, `db/test_embeds.py::test_every_refusal_is_the_same_page`). Origins are validated against a fixed grammar when saved and when the header is built (`test_embeds.py::test_origins_that_are_refused`) |  |
| V3.5.1 | 1 | Cross-origin requests to sensitive functions are refused without relying on preflight alone | met | `auth/csrf.py`: custom header on every unsafe method and an `Origin` check; `auth/test_csrf.py`, `db/test_auth_flow.py::test_csrf_on_the_app`, `db/test_admin_gate.py::test_unsafe_admin_requests_need_the_csrf_header` |  |
| V3.5.2 | 1 | Sensitive functions cannot be called by a request that skips preflight | met | The header is required whatever the content type (multipart uploads included) |  |
| V3.5.3 | 1 | Sensitive functions use unsafe HTTP methods | partly | All writes are POST, PUT, PATCH or DELETE (route list in `main.py`) | `GET /api/auth/me` accepts the caller's own open invitations, and `GET /api/share/{token}` counts a view. Accepted: neither can be turned against the user (G15). Since spec 094 `GET /api/admin/access-review` writes the audit event of its own read (`access_review.exported`) and changes nothing else; a link that makes an org admin with a fresh passkey open it adds one such event under their name and shows the attacker nothing (the api has no CORS, so another origin cannot read the answer) |
| V3.5.4 | 2 | Separate applications live on separate hostnames | met | Keycloak has its own host (`deploy/caprover.md`, 4a); staging and production are separate hosts (ADR-0016); SPA and api share one origin by design (ADR-0005) |  |
| V3.5.5 | 2 | `postMessage` receivers check origin and syntax | met | The only receiver is the service worker (`web/src/sw.ts`), which can only be messaged by same-origin clients and acts on one literal message type |  |
| V3.7.1 | 2 | Only supported client-side technologies are used | met | Six production dependencies, all current (`pnpm ls --prod`: React 19, TanStack, uPlot); `pnpm audit --audit-level high`: no known vulnerabilities (run in this session) |  |
| V3.7.2 | 2 | Redirects to other hosts go only to allow-listed destinations | met | Only to the configured identity provider, whose discovery document must name the configured issuer (`auth/test_oidc.py::test_discovery_must_name_its_issuer`); `next` is local (V1.2.2) |  |

### V4 API and Web Service

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V4.1.1 | 1 | Every response body has a matching Content-Type with a charset | met | JSON from FastAPI, `text/html; charset=utf-8` pages, `text/csv; charset=utf-8` (`routers/findings.py`, `routers/reports.py`, `services/publish_files.py`), `application/pdf` |  |
| V4.1.2 | 2 | Only browser-facing endpoints redirect HTTP to HTTPS | partly | Caddy redirects every path on port 80, `/api` included | Accepted: the api is only called by the same-origin app, which HSTS keeps on HTTPS (G15) |
| V4.1.3 | 2 | Headers set by intermediaries cannot be overridden by the client | met | The edge sets `X-Real-IP` from the address it trusts (`test_edge_headers.py::test_the_edge_sets_the_client_ip`, `::test_compose_trusts_no_proxy_by_default`); the compose bundle publishes only the edge's ports (`deploy/compose.yaml`) |  |
| V4.2.1 | 2 | Message boundaries are determined consistently (no request smuggling) | partly | Caddy and uvicorn defaults; the body limit refuses a malformed `Content-Length` (`test_body_limit.py::test_a_body_within_the_limit_passes_and_a_bad_length_is_400`) | Not tested against smuggling; on the pen tester's list. G14 |
| V4.3.1 | 2 | GraphQL queries are bounded | not applicable | No GraphQL |  |
| V4.3.2 | 2 | GraphQL introspection is off in production | not applicable | No GraphQL |  |
| V4.4.1 | 1 | WebSockets use TLS | not applicable | No WebSockets; live updates are server-sent events on the cookie session (`routers/events.py`) |  |
| V4.4.2 | 2 | The WebSocket handshake checks `Origin` | not applicable | No WebSockets |  |
| V4.4.3 | 2 | WebSocket tokens meet the session requirements | not applicable | No WebSockets |  |
| V4.4.4 | 2 | WebSocket tokens are obtained through the authenticated session | not applicable | No WebSockets |  |

### V5 File Handling

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V5.1.1 | 2 | Documentation defines accepted file types, sizes and the handling of a malicious file | partly | Spec 002: CSV, 50 MiB | Not in the operator documentation; G10 |
| V5.2.1 | 1 | Only files of a size the application can process are accepted | partly | 50 MiB per upload (`services/runs.py::MAX_UPLOAD_BYTES`); the body limit answers 413 before anything is read when the request declares more than 51 MiB (50 MiB plus 1 MiB of framing), and cuts off a body sent without a length at the same limit (`body_limit.py`; `test_body_limit.py`, this spec); file sources skip large files (`test_csv_dir.py::test_large_files_and_links_out_of_the_root_are_skipped`) | A multipart body between 50 and 51 MiB is spooled by the framework before the route's 50 MiB file check answers 413, so the file limit is not enforced *before* spooling; at most 51 MiB ever reaches disk. G24 |
| V5.2.2 | 1 | Extension and content of an accepted file match the expected type | partly | The content must parse as CSV with the named columns, else 422 (`services/runs.py::parse_upload`) | The extension and the declared type are not checked, only recorded. Accepted: the bytes are parsed, never served or executed (G15) |
| V5.2.3 | 2 | Compressed files are checked against uncompressed size and file count | partly | Uploads are plain CSV; no archive is accepted | A file source reads Parquet from the operator's folder with a cap on the file's size, not on its decompressed size. Accepted for an operator-controlled folder (G15) |
| V5.3.1 | 1 | Uploaded files are not executed when requested | met | Uploads are rows in Postgres (`db/models.py`, `Upload.data`), never files under the web root; Caddy serves only the built SPA (`deploy/caddy/Caddyfile`) |  |
| V5.3.2 | 1 | File paths are built from trusted data, never from submitted names | met | Publish paths (`test_publish_paths.py::test_path_stays_under_the_workspace_folder`, `::test_a_redirected_workspace_folder_is_refused`), file sources (`test_csv_dir.py::test_a_link_to_a_folder_outside_the_root_is_refused`), plugin entries (`test_plugins_manifest.py::test_entry_whose_module_is_a_link_out_of_the_folder`); an upload's name is stored for display only |  |
| V5.4.1 | 2 | Submitted file names are validated or ignored; downloads name their file | met | `services/runs.py::stored_filename` keeps a plain name of at most 255 characters (this spec); every download sets `Content-Disposition` with a server-made name (`db/test_export.py`) |  |
| V5.4.2 | 2 | Served file names are encoded or sanitised | met | Names are reduced to `[a-z0-9-]` plus a fixed extension (V1.2.1; `test_report_rules.py` checks the attachment names) |  |
| V5.4.3 | 2 | Files from untrusted sources are virus-scanned before they are served | not applicable | No uploaded file is served to anybody; exports are generated by the server |  |

### V6 Authentication

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V6.1.1 | 1 | Documentation says how rate limiting and anti-automation defend sign-in | met | Spec 015 (buckets and limits), `04-authz-and-sharing.md` ("Share by link"), `deploy/README.md`; the realm template turns on Keycloak's brute-force detection (`bruteForceProtected: true`) |  |
| V6.1.2 | 2 | A list of context-specific words barred from passwords is documented | not applicable | Accounts have no password: sign-in is Google, GitHub or a passkey through Keycloak (realm template: `resetPasswordAllowed: false`, `registrationAllowed: false`) |  |
| V6.1.3 | 2 | All authentication pathways are documented together with their strength | met | `deploy/caprover.md` 4a and `docs/architecture/threat-model.md` ("Sign-in pathways"): Google, GitHub, passkey; the `dev` mode that prod refuses; share links, which sign nobody in |  |
| V6.2.1 | 1 | Passwords are at least 8 characters | met | The only password is the optional one on a share link: 8 to 200 characters (`services/share_secrets.py`; `test_share_secrets.py::test_a_password_has_8_to_200_characters_and_no_control_character`). Accounts have no password: sign-in is Google, GitHub or a passkey through Keycloak (realm template: `resetPasswordAllowed: false`, `registrationAllowed: false`) |  |
| V6.2.2 | 1 | Users can change their password | not applicable | Accounts have no password: sign-in is Google, GitHub or a passkey through Keycloak (realm template: `resetPasswordAllowed: false`, `registrationAllowed: false`). A link's password is changed by a workspace admin (`db/test_shares.py::test_patch_label_expiry_password`) |  |
| V6.2.3 | 1 | Changing a password needs the current and the new one | not applicable | Accounts have no password: sign-in is Google, GitHub or a passkey through Keycloak (realm template: `resetPasswordAllowed: false`, `registrationAllowed: false`) |  |
| V6.2.4 | 1 | New passwords are checked against the 3000 most common | not met | Share-link passwords are checked for length and control characters only | Accepted for link passwords: the link's secret is its 256-bit token, the password is a second lock, and wrong attempts are limited to 10 a minute per share and address (G15) |
| V6.2.5 | 1 | Any composition is allowed | met | No composition rule; only control characters are refused, because the password travels in a header (`services/share_secrets.py::password_acceptable`) |  |
| V6.2.6 | 1 | Password fields mask their input | met | `type={visible ? "text" : "password"}` on the link page and in the share dialog (`web/src/pages/share/LinkPage.tsx`, `ShareDialog.tsx`) |  |
| V6.2.7 | 1 | Paste and password managers are allowed | met | Plain `<input>` elements without paste handlers (same files) |  |
| V6.2.8 | 1 | The password is verified exactly as received | met | Percent-decoded once from its header, then hashed; no trimming or case change (`authz/shares.py`; `test_share_secrets.py::test_unicode_passwords_round_trip`) |  |
| V6.2.9 | 2 | Passwords of 64 characters and more are allowed | met | Up to 200 (`PASSWORD_MAX`) |  |
| V6.2.10 | 2 | No forced periodic password change | met | A link's password never expires on its own; the link does |  |
| V6.2.11 | 2 | The documented word list is applied | not applicable | Accounts have no password: sign-in is Google, GitHub or a passkey through Keycloak (realm template: `resetPasswordAllowed: false`, `registrationAllowed: false`); no list exists (V6.1.2) |  |
| V6.2.12 | 2 | New passwords are checked against breached passwords | not met | Not done for link passwords | Accepted as V6.2.4 (G15) |
| V6.3.1 | 1 | The documented brute-force controls are implemented | met | `db/test_rate_limits.py::test_login_is_limited_per_ip_with_a_page`, `db/test_shares.py::test_password_attempts_are_rate_limited`; realm template `bruteForceProtected: true` |  |
| V6.3.2 | 1 | No default accounts | met | The realm template has no users; the bootstrap user has no login and `TABAYYUN_AUTH_MODE=dev` is refused in prod (`test_settings.py::test_prod_refuses_dev_mode_and_missing_oidc_settings`, `db/test_auth_flow.py::test_dev_mode_has_no_login`) |  |
| V6.3.3 | 2 | Multi-factor authentication is required to use the application | partly | A passkey with user verification (realm template: `webAuthnPolicyPasswordlessUserVerificationRequirement: required`) is required for every `/api/admin` route (`db/test_admin_gate.py`) | Everything else accepts a Google or GitHub sign-in, whose second factor is the user's own choice. G2 |
| V6.3.4 | 2 | No undocumented pathway; strength enforced consistently | met | Pathways as V6.1.3; the method a session claims is proven from the ID token (`auth/test_oidc.py::test_sign_in_method_from_claims`) |  |
| V6.4.1 | 1 | Initial passwords and activation codes are random and short-lived | not applicable | An invitation carries no secret: the invitee signs in with the invited address (`mail.py::invitation_message`); it expires after `TABAYYUN_INVITATION_TTL` |  |
| V6.4.2 | 1 | No password hints or secret questions | met | No such feature exists (route list in `main.py`) |  |
| V6.4.3 | 2 | Password reset does not bypass multi-factor authentication | not applicable | Accounts have no password: sign-in is Google, GitHub or a passkey through Keycloak (realm template: `resetPasswordAllowed: false`, `registrationAllowed: false`) |  |
| V6.4.4 | 2 | A lost factor is replaced only after identity proofing as strong as enrolment | met | Operator procedure in `deploy/caprover.md` ("Recovering an admin who lost every passkey"): identity confirmed out of band, passkey credentials deleted in Keycloak, new passkey set up after a federated sign-in, as at enrolment. A procedure, not a control the code enforces |  |
| V6.5.1 | 2 | Lookup secrets, out-of-band codes and TOTPs are single use | not applicable | None of these factors is offered (realm template flows: browser, passkey, first broker login) |  |
| V6.5.2 | 2 | Low-entropy lookup secrets are hashed | not applicable | As V6.5.1 |  |
| V6.5.3 | 2 | Lookup secrets and seeds come from a CSPRNG | not applicable | As V6.5.1 |  |
| V6.5.4 | 2 | Lookup secrets and out-of-band codes have at least 20 bits of entropy | not applicable | As V6.5.1 |  |
| V6.5.5 | 2 | Out-of-band codes and TOTPs have a defined, short lifetime | not applicable | As V6.5.1 |  |
| V6.6.1 | 2 | Telephone-based codes are offered only with safeguards | not applicable | No SMS or telephone factor |  |
| V6.6.2 | 2 | Out-of-band codes are bound to their authentication request | not applicable | No out-of-band factor |  |
| V6.6.3 | 2 | Out-of-band codes are rate-limited | not applicable | No out-of-band factor |  |
| V6.8.1 | 2 | With several identity providers, one cannot be used to take over an identity of another | partly | The api keys a user on issuer and subject of the one Keycloak realm (`auth/store.py::login`, `revoke_by_idp`); only a verified email is accepted (`auth/oidc.py::validate_id_token`) | Keycloak links Google and GitHub accounts by verified email (`trustEmail: true` in the realm template; spec 013's decision). Whoever controls a verified address at either provider is that user. Accepted (G15) |
| V6.8.2 | 2 | Signatures on authentication assertions are always validated | met | `auth/oidc.py::_decode` with an algorithm allow-list; `auth/test_oidc.py::test_id_token_validation`, `db/test_auth_flow.py::test_callback_rejects_tokens` |  |
| V6.8.3 | 2 | SAML assertions are used once | not applicable | No SAML |  |
| V6.8.4 | 2 | The strength, method and recentness the application expects are verified from the identity provider's answer | met | `routers/auth.py::method_proven` (`amr` holds `passkey`, or the `identity_provider` claim), `prompt=login` for passkeys, `require_recent_passkey` (`db/test_auth_flow.py::test_require_recent_passkey_gate`) |  |

### V7 Session Management

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V7.1.1 | 2 | Idle and absolute session lifetimes are documented and justified | partly | 12 h idle, 30 d absolute, both settings (`settings.py`, spec 013, `threat-model.md` "Session policy") | No written justification against NIST's guidance for the 30 days. G10 |
| V7.1.2 | 2 | The number of parallel sessions and what happens at the limit is documented | met | `threat-model.md`, "Session policy": no limit; the user sees every device and can end each (`db/test_auth_flow.py::test_devices_list_and_revoke`) |  |
| V7.1.3 | 2 | Federated session systems and how their lifetimes are coordinated are documented | met | `deploy/caprover.md` 4a and `threat-model.md` "Session policy": Keycloak's SSO session has the same 12 h and 30 d (realm template), back-channel logout ends the api's sessions |  |
| V7.2.1 | 1 | Session tokens are verified by the backend | met | `auth/deps.py::current_session` looks the token's HMAC up in Postgres on every request |  |
| V7.2.2 | 1 | Session tokens are generated per session, not static secrets | met | `auth/tokens.py::new_token` per sign-in |  |
| V7.2.3 | 1 | Reference tokens are unique, from a CSPRNG, with at least 128 bits | met | `secrets.token_urlsafe(32)`: 256 bits (`auth/test_tokens.py`, `test_share_secrets.py::test_a_token_is_32_random_bytes_in_base64url`) |  |
| V7.2.4 | 1 | Authentication issues a new token and ends the current one | met | A new token on every sign-in; the session the browser's cookie named before is revoked in the same transaction (`routers/auth.py::callback`, this spec; `db/test_auth_flow.py::test_a_new_sign_in_ends_the_browsers_previous_session`) |  |
| V7.3.1 | 2 | An inactivity timeout forces re-authentication | met | `db/test_auth_flow.py::test_idle_and_absolute_expiry` |  |
| V7.3.2 | 2 | An absolute lifetime forces re-authentication | met | Same test |  |
| V7.4.1 | 1 | A terminated session cannot be used again | met | Revocation is a server-side timestamp (`auth/store.py`); `db/test_auth_flow.py::test_logout_revokes_and_returns_end_session` |  |
| V7.4.2 | 1 | All sessions end when an account is disabled or deleted | met | `db/test_auth_flow.py::test_disabled_user_loses_sessions`; removing a member revokes their sessions in the org (`services/admin/members.py`) |  |
| V7.4.3 | 2 | After a factor changes, the user is offered to end all other sessions | partly | "Sign out all other devices" exists (`web/src/pages/Account.tsx`; `db/test_auth_flow.py::test_devices_list_and_revoke`) | Factors change in Keycloak, which does not tell the api; nothing prompts the user. G22 |
| V7.4.4 | 2 | Sign-out is visible on every authenticated page | met | In the layout and the mobile navigation (`web/src/pages/Layout.tsx`, `MobileNav.tsx`), and on "No access yet" |  |
| V7.4.5 | 2 | Administrators can end the sessions of one user or of all | partly | Removing a member ends their sessions in the org; rotating `TABAYYUN_SESSION_SECRET` ends all (`04-authz-and-sharing.md`) | No "sign this user out" without removing them. G22 |
| V7.5.1 | 2 | Changes to attributes that affect authentication need re-authentication | partly | The api changes none: email and passkeys are managed in Keycloak's account console (`routers/auth.py::manage_passkeys`) | Keycloak's own re-authentication for these actions was not verified. G23 |
| V7.5.2 | 2 | Users can see their sessions and, after re-authenticating, end them | partly | List and revoke (`routers/auth.py`, `db/test_auth_flow.py::test_devices_list_and_revoke`) | Revoking asks for no fresh authentication. G22 |
| V7.6.1 | 2 | Session lifetime between relying party and identity provider behaves as documented | met | Equal lifetimes (V7.1.3); `db/test_auth_flow.py::test_backchannel_logout_revokes_by_sid`; admin actions need a passkey sign-in from the last 12 h |  |
| V7.6.2 | 2 | A session is only created by an explicit user action | met | A sign-in starts only at `GET /api/auth/login?method=…`, behind a button; the passkey method always asks (`prompt=login`, `auth/test_oidc.py::test_authorization_url_per_method`) |  |

### V8 Authorization

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V8.1.1 | 1 | Authorization rules for functions and data are documented | met | `docs/architecture/04-authz-and-sharing.md` (roles, actions, enforcement, shares) |  |
| V8.1.2 | 2 | Field-level access rules are documented | partly | For shares ("What stays in the workspace") and credentials (write-only, baseline) | No general statement per resource. G10 |
| V8.2.1 | 1 | Function-level access needs explicit permission | met | `authz/deps.py::require(Action)`; `db/test_rls.py::test_viewer_reads_but_cannot_write`, `::test_team_editor_writes`, `db/test_shares.py::test_roles_on_management_routes`, `db/test_admin_gate.py` |  |
| V8.2.2 | 1 | Access to specific data items needs explicit permission (no IDOR) | met | `db/test_rls.py::test_every_route_with_a_path_id_is_covered`, `::test_other_org_gets_404_for_every_route`, `::test_no_role_in_the_workspace_is_404`, `::test_other_org_cannot_read_a_grant_by_id` (run in this session) |  |
| V8.2.3 | 2 | Field-level access is enforced | met | The rules that exist are tested: credentials are never returned (`db/test_sources_api.py`), a share's door leaves the private fields out (`db/test_report_shares.py::test_door_leaves_out_private_fields`), users are read-only to the app login (`db/test_rls.py::test_users_are_read_only_to_the_app_login`) |  |
| V8.3.1 | 1 | Authorization is enforced at a trusted layer | met | In the api and again in Postgres: `db/test_rls.py::test_every_tenant_table_has_rls`, `::test_policy_without_context_hides_and_rejects`; prod refuses a login that bypasses RLS (`db/test_app_role.py::test_api_and_worker_refuse_an_owner_login_in_prod`) |  |
| V8.4.1 | 2 | Tenants cannot affect each other | met | `db/test_rls.py` (23 tests), `db/test_auth_flow.py::test_cross_tenant_isolation_with_sessions`, `db/test_shares.py::test_the_functions_tell_nothing_but_the_share_and_its_org` |  |

### V9 Self-contained Tokens

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V9.1.1 | 1 | Self-contained tokens are verified by signature before use | met | ID and logout tokens: `auth/oidc.py::_decode`; `auth/test_oidc.py::test_id_token_validation`, `::test_logout_token_validation`. Embed tokens (spec 088): `services/embeds.py::signature_ok` before any claim is read (`test_embeds.py::test_the_signature_comes_before_the_claims`) |  |
| V9.1.2 | 1 | Only allow-listed algorithms; never `none` | met | `ALGORITHMS = ("RS256", "ES256")`; an unsigned token is refused (`db/test_auth_flow.py::test_callback_rejects_tokens`). Embed tokens: `alg` must be the literal `HS256`, compared before any verification and never taken from the token (`test_embeds.py::test_any_other_algorithm_is_refused_before_anything_else`, `::test_an_unsigned_token_is_refused`) |  |
| V9.1.3 | 1 | Verification keys come from a pre-configured, trusted source | met | The JWKS of the configured issuer only; key ids that are unknown trigger at most one refetch a minute (`auth/test_oidc.py::test_key_rotation_refetches_the_jwks_once`). Embed tokens: the key is the secret derived for the embed key the token's `kid` names; no header member (`jku`, `jwk`, `x5u`) is accepted |  |
| V9.2.1 | 1 | A token is accepted only inside its validity period | met | `exp` and `iat` are required on ID tokens, with 60 s leeway (`auth/test_oidc.py::test_expiry_has_leeway`); a logout token's `exp` is checked when present. Embed tokens: `iat` and `exp` are required, `exp` in the future, `iat` at most 60 s ahead, at most `TABAYYUN_EMBED_MAX_SECONDS` apart (`test_embeds.py::test_the_life_of_a_token`) |  |
| V9.2.2 | 2 | The token's type fits its purpose | partly | ID and logout tokens cannot stand in for each other: one needs `nonce`, the other must not have it and needs the logout event (`auth/test_oidc.py::test_logout_token_validation`). Embed tokens: `typ`, when present, must be `JWT`, the audience is their own, and no other route accepts one | The `typ` header is not checked. G11 |
| V9.2.3 | 2 | Only tokens for this audience are accepted | met | `aud` must be the client id, `azp` too with several audiences (`auth/oidc.py::_validate`). Embed tokens: `aud` must be `tabayyun-embed` |  |
| V9.2.4 | 2 | Tokens from an issuer serving several audiences carry an audience restriction | met | Required by V9.2.3: a token without this client's `aud` is refused |  |

### V10 OAuth and OIDC

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V10.1.1 | 2 | Tokens reach only the components that need them | met | Backend for frontend (ADR-0005): the browser gets a session cookie, never a token; the access token is dropped, the ID token is kept server-side for the logout hint (`routers/auth.py::callback`) |  |
| V10.1.2 | 2 | The client accepts a code or token only from the flow the same browser started | met | Flow cookie, `state`, `nonce` and PKCE verifier (`db/test_auth_flow.py::test_login_flow_is_single_use`, `::test_callback_rejects_tokens`) |  |
| V10.2.1 | 2 | The code flow is protected against request forgery | met | `state` and PKCE S256 (`auth/test_oidc.py::test_authorization_url_per_method`, `::test_code_exchange_checks_the_verifier`) |  |
| V10.2.2 | 2 | Defence against mix-up with several authorization servers | not applicable | One issuer per install (`TABAYYUN_OIDC_ISSUER`) |  |
| V10.3.1 | 2 | The resource server accepts only access tokens meant for it | not applicable | The api accepts no OAuth access tokens: a browser's requests carry the session cookie. The API tokens of spec 087 are not OAuth tokens: opaque random values the api issued itself, looked up by keyed hash, each bound to one workspace and a role, and usable only where the database holds its hash and the session secret keys it (an install restored with both accepts the same tokens) (`auth/api_tokens.py`, `db/test_api_tokens.py`); no authorization server, audience or claim is involved |  |
| V10.3.2 | 2 | The resource server decides from the token's delegated-authorization claims | not applicable | As V10.3.1 |  |
| V10.3.3 | 2 | The resource server identifies the user from claims that cannot be reassigned | not applicable | As V10.3.1 |  |
| V10.3.4 | 2 | The resource server checks authentication strength from the token | not applicable | As V10.3.1 |  |
| V10.4.1 | 1 | The authorization server compares redirect URIs exactly against a pre-registered list | met | Realm template: one redirect URI, `<public>/api/auth/callback`, no wildcard (`deploy/keycloak/tabayyun-realm.json`) |  |
| V10.4.2 | 1 | An authorization code works once | partly | Keycloak's behaviour | Not configured or tested by this project. G23 |
| V10.4.3 | 1 | Authorization codes are short-lived | partly | Keycloak's default; the template sets no code lifetime | G23 |
| V10.4.4 | 1 | A client may use only the grants it needs | met | Realm template: `standardFlowEnabled: true`; implicit, direct access and service accounts `false` |  |
| V10.4.5 | 1 | Refresh-token replay is mitigated for public clients | not applicable | The client is confidential and uses no refresh token |  |
| V10.4.6 | 2 | The authorization server requires PKCE | met | Realm template: `pkce.code.challenge.method: S256` on the client; the api always sends it |  |
| V10.4.7 | 2 | Unauthenticated dynamic client registration is safe | partly | Not used by this project | Keycloak's registration policies are its defaults, not reviewed. G23 |
| V10.4.8 | 2 | Refresh tokens have an absolute expiry | met | Bounded by the SSO session's 30 days in the realm template (`ssoSessionMaxLifespan: 2592000`); the api keeps none |  |
| V10.4.9 | 2 | Users can revoke tokens in the authorization server's interface | partly | Keycloak's account console | Not verified on an install. G23 |
| V10.4.10 | 2 | Confidential clients authenticate on back-channel requests | met | Client secret by HTTP Basic at the token endpoint (`auth/oidc.py::exchange_code`; the fake provider checks it, `tests/fake_idp.py`); realm template `publicClient: false` |  |
| V10.4.11 | 2 | The client is assigned only the scopes it needs | met | Realm template: `basic`, `email`, `profile`; the api asks for `openid email profile` |  |
| V10.5.1 | 2 | ID-token replay is prevented | met | `nonce` is required and compared (`auth/oidc.py::validate_id_token`) |  |
| V10.5.2 | 2 | The user is identified by a claim that cannot be reassigned | met | Issuer and `sub` (`auth/store.py::login`); the email only links a first sign-in and must be verified |  |
| V10.5.3 | 2 | Metadata of another issuer is rejected | met | `auth/test_oidc.py::test_discovery_must_name_its_issuer` |  |
| V10.5.4 | 2 | The ID token's audience is this client | met | As V9.2.3 |  |
| V10.5.5 | 2 | Back-channel logout resists forced logout and token confusion | partly | Signature, issuer, audience, the logout event, no `nonce`, `sid` or `sub` (`auth/test_oidc.py::test_logout_token_validation`); 60 calls a minute per address (`db/test_rate_limits.py::test_backchannel_is_limited_with_json`) | `typ: logout+jwt` and `exp` are not required and a token can be replayed while its signing key lives; a replay signs out, nothing else. G11 |
| V10.6.1 | 2 | The OpenID Provider allows only code-based response types | met | Realm template: implicit flow off for the only client |  |
| V10.6.2 | 2 | The OpenID Provider resists forced logout | partly | The post-logout redirect is allow-listed in the realm template and the api sends `id_token_hint` | Keycloak's confirmation behaviour not verified. G23 |
| V10.7.1 | 2 | The user consents to each authorization request | partly | `consentRequired: false`: the client is the install's own confidential backend | Accepted for a first-party client (G15) |
| V10.7.2 | 2 | The consent prompt says clearly what is granted | not applicable | No consent prompt (V10.7.1); no third-party client exists |  |
| V10.7.3 | 2 | Users can review and revoke consents | not applicable | As V10.7.2 |  |

### V11 Cryptography

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V11.1.1 | 2 | A key-management policy and key lifecycle are documented | partly | `threat-model.md` "Cryptography inventory" names every key, where it lives and how it is rotated; `deploy/caprover.md` ("Connector credentials: rotating the master key") | No policy on lifetimes, custody and destruction. G10 |
| V11.1.2 | 2 | A cryptographic inventory is kept | met | `docs/architecture/threat-model.md`, "Cryptography inventory" (written from the code for this assessment, reviewed with each release) |  |
| V11.2.1 | 2 | Industry-validated implementations are used | met | `cryptography` (AES-GCM, X.509, and since spec 095 Ed25519 for the licence file), the standard library (`hmac`, `hashlib.scrypt`, `secrets`), joserfc for JOSE, rustls in the core (`core/Cargo.lock`); no home-made primitive |  |
| V11.2.2 | 2 | Algorithms and parameters can be changed (crypto agility) | partly | Sealed credentials name their key (`secrets/__init__.py`, `test_secrets.py::test_previous_key_still_opens_and_new_rows_use_the_current`); a password hash stores its parameters (`test_share_secrets.py::test_other_parameters_within_bounds_still_verify`) | Token hashing (HMAC-SHA256) and the cipher are fixed in code; changing the token hash ends sessions and links. Accepted (G15) |
| V11.2.3 | 2 | All primitives give at least 128 bits of security | partly | AES-256-GCM, HMAC-SHA256, 256-bit random tokens | RSA-2048 (about 112 bits) in two places: Keycloak's default realm key signs the ID tokens, and an OPC UA source's client key (`connectors/opc_ua/config.py`, `MIN_RSA_BITS = 2048`). G20 |
| V11.3.1 | 1 | No insecure block modes or padding | met | The only cipher is AES-GCM (grep of `api/src` for cipher use) |  |
| V11.3.2 | 1 | Only approved ciphers and modes | met | As V11.3.1 |  |
| V11.3.3 | 2 | Encrypted data is protected against modification | met | GCM with the org and source as associated data (`test_secrets.py::test_bound_to_org_and_source`, `::test_tampered_and_wrong_key`) |  |
| V11.4.1 | 1 | Only approved hash functions for cryptographic use | met | SHA-256 throughout; SHA-1 appears once, to show an OPC UA certificate's thumbprint beside the SHA-256 one that is pinned (`connectors/opc_ua/config.py`), not as a control |  |
| V11.4.2 | 2 | Passwords are stored with an approved, slow key-derivation function at current parameters | partly | scrypt with a 16-byte salt, parameters stored with the hash, constant-time comparison (`services/share_secrets.py`; `test_share_secrets.py`, 12 tests) | `n=2^15, r=8, p=1` (ADR-0020) is below OWASP's current minimum for scrypt (`n=2^17` with `p=1`). G20 |
| V11.4.3 | 2 | Hashes used for signatures and integrity are collision-resistant | met | SHA-256 (HMAC, certificate signatures, file-source content hashes: `test_csv_dir.py::test_sha256_is_of_the_content`) |  |
| V11.4.4 | 2 | Keys derived from passwords use an approved stretching function | not applicable | No key is derived from a password; the master key is 32 random bytes (`settings.py::_master_key`) |  |
| V11.5.1 | 2 | Unguessable values come from a CSPRNG with at least 128 bits | met | `secrets.token_urlsafe(32)` for session, flow and link tokens, `state`, `nonce` and the PKCE verifier; `secrets.token_bytes` for salts (`auth/tokens.py`, `services/share_secrets.py`). Row ids are UUIDv4 and are identifiers, not secrets |  |
| V11.6.1 | 2 | Key generation and signatures use approved algorithms and safe parameters | partly | OPC UA client keys: RSA with exponent 65537, certificates signed with SHA-256 (`connectors/opc_ua/config.py`). Licence files (spec 095, only where licensing is on): Ed25519, one fixed algorithm, keys made by `cryptography` in `python -m tabayyun.licence keygen` and written with mode 0600 (`licence/file.py`, `test_licence_file.py`, `test_licence_cli.py::test_keygen_writes_a_private_key_only_its_owner_reads_and_prints_the_public_line`) | 2048 bits for the OPC UA keys (V11.2.3). G20 |

### V12 Secure Communication

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V12.1.1 | 1 | Only TLS 1.2 and 1.3, the newest preferred | partly | Caddy's defaults at the edge when `TABAYYUN_DOMAIN` is set; on CapRover its nginx terminates TLS | Not configured explicitly and not scanned from here. G14 |
| V12.1.2 | 2 | Only recommended cipher suites, strongest first | partly | As V12.1.1 | G14 |
| V12.1.3 | 2 | Client certificates are validated before their identity is used | not applicable | No inbound mutual TLS |  |
| V12.2.1 | 1 | TLS for all traffic between clients and external-facing services, without fallback | met | Caddy obtains certificates and redirects to HTTPS (`deploy/README.md`), HSTS (V3.4.1); prod refuses a public URL or issuer that is not `https` (`settings.py::_oidc_problems`, `test_settings.py::test_prod_refuses_dev_mode_and_missing_oidc_settings`). Without `TABAYYUN_DOMAIN` the operator's own load balancer must do it (assumption A1 of the threat model) |  |
| V12.2.2 | 1 | External-facing services use publicly trusted certificates | met | ACME through Caddy or CapRover (`deploy/README.md`, `deploy/caprover.md`). The certificate of the live staging host was not inspected in this session |  |
| V12.3.1 | 2 | Every inbound and outbound connection is encrypted | partly | Outbound: OIDC `https` required in prod, SMTP with STARTTLS by default (`settings.py::smtp_starttls`), PI Web API `https` only, OPC UA signed or encrypted unless `allow_insecure` | Postgres and the edge-to-api hop are plain inside the container network; S3 may be plain with `TABAYYUN_S3_ALLOW_HTTP`. G12 |
| V12.3.2 | 2 | TLS clients validate the server's certificate | met | httpx and aiosmtplib defaults; the connector client never turns verification off (`test_net_policy.py::test_verify_context_reaches_the_transport`); grep for `verify=False`, `CERT_NONE`: none |  |
| V12.3.3 | 2 | Internal HTTP services talk over TLS | not met | The edge reaches the api over plain HTTP on the compose network (`deploy/caddy/Caddyfile`, `reverse_proxy api:8000`) | Accepted for one host; a multi-host install needs it. G12 |
| V12.3.4 | 2 | Internal TLS uses trusted certificates | not applicable | There is no internal TLS to judge (V12.3.3) |  |

### V13 Configuration

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V13.1.1 | 2 | All communication needs of the application are documented | met | `docs/architecture/threat-model.md`: the data-flow diagram and "Outbound communication"; `docs/architecture/03-system-architecture.md` |  |
| V13.2.1 | 2 | Backend components authenticate to each other | met | Postgres logins with passwords (`deploy/README.md`, "Database logins and row-level security"), S3 keys, the OIDC client secret; SMTP by credentials or by the relay's address rule. The api trusts the edge by network position |  |
| V13.2.2 | 2 | Backend accounts have least privilege | met | The app login is no owner and cannot bypass RLS (`db/test_app_role.py`, 9 tests); `audit_events` is append-only for it (migration 0006: `REVOKE UPDATE, DELETE, TRUNCATE`; `db/test_audit_retention.py::test_the_app_role_cannot_delete_update_or_truncate`), and what removes old events when a retention period is set is one function it may only execute, with a floor of 90 days and its own org (spec 094, ADR-0041, migration 0046: `db/test_audit_retention.py::test_the_floor_holds_in_the_database`, `::test_the_function_purges_its_own_org_only`); the containers run as an unprivileged user (`api/Dockerfile`, `USER tabayyun`) |  |
| V13.2.3 | 2 | No default credentials between services | met | Prod refuses `tabayyun:tabayyun@` and placeholder secrets (`settings.py::require_secrets_in_prod`; `test_settings.py`) |  |
| V13.2.4 | 2 | An allow-list defines the external systems the application may reach | partly | `NetPolicy` for connectors and webhooks (V1.3.6) | Public addresses are open by default and the hosts have no egress firewall of their own in the bundle. G13 |
| V13.2.5 | 2 | The server is configured with an allow-list for outbound requests | partly | As V13.2.4 | G13 |
| V13.3.1 | 2 | A secrets-management solution holds backend secrets | partly | Secrets come from environment variables only, per environment (ADR-0016); connector credentials are encrypted under `TABAYYUN_MASTER_KEY` (`test_secrets.py`) | No vault; the operator's platform keeps the environment. Accepted for a self-hosted bundle, stated as assumption A2 (G15) |
| V13.3.2 | 2 | Access to secrets follows least privilege | partly | A plugin's child process gets an empty environment (`test_plugins_sandbox.py::test_environment_and_descriptors_are_not_inherited`); deploy secrets sit on GitHub environments (ADR-0016) | The api and the worker see the same secrets; the repository's settings cannot be read from here. G14 |
| V13.4.1 | 1 | No source-control metadata is deployed | met | `.dockerignore` excludes `.git`; the Dockerfiles copy named folders only (`api/Dockerfile`) |  |
| V13.4.2 | 2 | Debug modes are off in production | met | FastAPI's debug is never set; prod serves neither the interactive docs nor the schema (`test_body_limit.py::test_prod_serves_neither_the_docs_nor_the_schema`, this spec); an unhandled error answers a fixed text (`headers.py::server_error`) |  |
| V13.4.3 | 2 | No directory listings | met | Caddy's `file_server` without `browse`, with `try_files` to the SPA (`deploy/caddy/Caddyfile`) |  |
| V13.4.4 | 2 | HTTP TRACE is not supported | partly | The api answers `TRACE /api/version` with 405 (tried in this session against the app in process) | The edge's answer to TRACE on a static path was not tested. G14 |
| V13.4.5 | 2 | Documentation and monitoring endpoints are not exposed unless intended | met | Docs and schema are closed in prod (V13.4.2). `/healthz` (database state, queue depth) and `/api/version` (commit, environment, schema revision) are public on purpose: the deploy checks read them (`release.yml`, `wait-live.sh`); named in the pen-test page |  |

### V14 Data Protection

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V14.1.1 | 2 | Sensitive data is identified and classified | partly | `threat-model.md`, "Assets and classification" (first version, written with this spec) | Not yet reviewed by the owner. G10 |
| V14.1.2 | 2 | Each protection level has documented requirements | partly | The same table names encryption, access and logging per class; for audit events a retention period can be set (spec 094, `TABAYYUN_AUDIT_RETENTION_DAYS`; `docs/compliance/data-retention-and-disposal-policy.md` lists what is kept how long) | For every other class retention is undefined, and the audit log's is off until the operator sets it. G3 |
| V14.2.1 | 1 | Sensitive data travels in bodies and headers, not in URLs | partly | Session in a cookie, a link's password in a header, credentials in bodies | A share link's token is in its URL by design (ADR-0020), with `no-referrer`, `no-store`, `noindex` and redaction in the api's logs (`test_share_log_redaction.py`, `db/test_report_shares.py::test_the_token_is_in_no_log_line_of_the_report_routes`). Accepted (G15) |
| V14.2.2 | 2 | Sensitive data is not cached by server components | met | `Cache-Control: no-store` on every api response (`headers.py`; `db/test_security_headers.py`); the edge does not cache |  |
| V14.2.3 | 2 | Sensitive data is not sent to untrusted parties | met | No third-party script, font or tracker: the CSP is `default-src 'self'` with `connect-src 'self'` (`test_edge_headers.py::test_csp_is_strict`) |  |
| V14.2.4 | 2 | The documented controls per protection level are implemented | partly | Encryption of credentials, keyed hashes of tokens, RLS; the audit log's retention purge (spec 094: `db/test_audit_retention.py::test_the_purge_removes_by_age_per_org_and_writes_its_event`) | Retention and deletion are implemented for audit events only. G3 |
| V14.3.1 | 1 | Authenticated data is cleared from the client when the session ends | partly | Sign-out leaves the page for the identity provider's logout (`web/src/auth.ts::signOut`), which drops the in-memory cache; the service worker caches the shell only (ADR-0024) | No `Clear-Site-Data`; a session that expires leaves the page as it is until the next request. G22 |
| V14.3.2 | 2 | Anti-caching headers keep sensitive data out of browser caches | met | As V14.2.2 |  |
| V14.3.3 | 2 | Browser storage holds no sensitive data | met | `localStorage` holds the chosen workspace's id only (`web/src/workspace.ts`; grep of `web/src` for storage APIs) |  |

### V15 Secure Coding and Architecture

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V15.1.1 | 1 | Remediation time frames for vulnerable components are documented | not met | A known advisory blocks every pull request and the weekly audit (`ci.yml`, `audit.yml`), Dependabot proposes updates weekly | No stated time frames by risk. G19 |
| V15.1.2 | 2 | An inventory of third-party components (SBOM) exists and they come from trusted repositories | met | Three lock files; an SPDX 2.3 SBOM and SLSA provenance on the published images (read in this session from `ghcr.io/sira-labs/tabayyun-api:latest` and `-web:latest` with `docker buildx imagetools inspect`); `cargo deny check`: sources ok, crates.io only (`core/deny.toml`). The baseline names CycloneDX; buildx writes SPDX |  |
| V15.1.3 | 2 | Resource-heavy functionality and how its overuse is prevented are documented | partly | `docs/performance.md`, ADR-0027, the row caps in `settings.py` | No single statement; the dataset run's memory grows with the dataset (`03-system-architecture.md`). G10 |
| V15.2.1 | 1 | No component is past its remediation time frame | partly | Run in this session: `cargo deny check` passes with one recorded exception (chrono, unmaintained, no vulnerability), `pip-audit --skip-editable` and `pnpm audit --audit-level high` find nothing | No time frames to measure against (V15.1.1). G19, G21 |
| V15.2.2 | 2 | Defences against loss of availability are implemented | partly | Body limit, row caps, plugin limits (`test_plugins_sandbox.py::test_memory_limit_fails_the_allocation_not_the_worker`, `::test_timeout_kills_the_child_and_a_new_one_serves_the_rest`), a cap on live streams (`settings.py::events_max_streams`) | No per-tenant quota on runs and uploads. G6 |
| V15.2.3 | 2 | Production holds only what it needs | met | Images install without dev dependencies (`api/Dockerfile`, `uv export --no-dev`); the dev sign-in is refused in prod; docs are off (V13.4.2) |  |
| V15.3.1 | 1 | Responses carry only the fields the caller needs | met | Explicit response models per route (e.g. `routers/auth.py::DeviceOut`); `db/test_sources_api.py::test_credentials_are_write_only_and_encrypted`, `db/test_report_shares.py::test_door_leaves_out_private_fields` |  |
| V15.3.2 | 2 | Backend HTTP calls do not follow redirects | met | `test_net_policy.py::test_http_client_is_pinned_and_does_not_follow_redirects`; the OIDC client is httpx with its default (no redirects) |  |
| V15.3.3 | 2 | No mass assignment | met | Input models name their fields and services assign them one by one; unknown keys of a share's scope are refused (`db/test_shares.py::test_validation_errors`), of a plugin manifest too (`test_plugins_manifest.py::test_unknown_key`) |  |
| V15.3.4 | 2 | The client's address reaches the application through fields the client cannot set | met | As V4.1.3 |  |
| V15.3.5 | 2 | Types are explicit and comparisons strict | met | `mypy` in strict mode passes (`api/pyproject.toml`, run in this session); TypeScript with ESLint |  |
| V15.3.6 | 2 | JavaScript is written to prevent prototype pollution | partly | TypeScript, six production dependencies, no deep-merge helper among them | The web code was not reviewed for objects keyed by untrusted input. G14 |
| V15.3.7 | 2 | HTTP parameter pollution is prevented | met | Each parameter is declared with its one source (`Query`, `Form`, `Header`, path) in the routers; nothing merges sources |  |

### V16 Security Logging and Error Handling

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V16.1.1 | 2 | A logging inventory exists | partly | `threat-model.md`, "Logging inventory" (what each layer logs, in which format, what it holds) and its "Security events" list; `deploy/README.md`, "Logs" and `deploy/caprover.md`, 4b say where the lines go and that shipping and retention are the operator's (spec 055) | No install has decided where its logs are kept, for how long and who reads them: the pages name the decision, nobody has made it for staging or production. G4 |
| V16.2.1 | 2 | Each entry says when, where, who and what | met | Audit events: actor, address, agent, action, target (`db/test_audit.py::test_an_event_records_actor_ip_and_agent`). Log lines (spec 055): `timestamp`, `service` and `logger`, the event with its fields, the id of the request or job on every line and the user id on a signed-in request's (`test_logging.py::test_a_json_line_has_the_keys_in_order_and_a_utc_stamp`, `test_request_id.py::test_one_access_line_per_request_with_the_id_on_every_line_of_it`, `db/test_auth_audit.py::test_the_access_line_names_the_signed_in_user`, `::test_a_job_deferred_in_a_request_logs_the_requests_id`) |  |
| V16.2.2 | 2 | Clocks are synchronised and timestamps are UTC or carry an offset | partly | Audit events are `timestamptz` set by Postgres; every log line carries a UTC stamp with milliseconds and `Z` (`logs.py::_timestamp`, `test_logging.py::test_a_json_line_has_the_keys_in_order_and_a_utc_stamp`; in the hand run of spec 055 all lines of the api and the worker did) | Whether the hosts' clocks are synchronised (the api's, the worker's and the database's stamps come from three clocks) is the host's and was not checked on an install. G14 |
| V16.2.3 | 2 | Logs go only to the documented destinations | met | The containers' standard output and the `audit_events` table; no other sink in the code (grep for file handlers, syslog, Sentry: none) |  |
| V16.2.4 | 2 | Logs are in a format a log processor reads | met | With `TABAYYUN_ENV=prod` (or `TABAYYUN_LOG_FORMAT=json`) every line of the api, the worker and the migration step is one JSON object with the same leading keys, the lines of uvicorn, Procrastinate, Alembic and `warnings` included (`logs.py::configure`, `test_logging.py::test_a_library_line_goes_through_the_same_renderer`, `::test_a_procrastinate_line_names_its_job_and_the_request_that_deferred_it`); the hand run of spec 055 parsed every line an api and a worker process wrote (its implementation notes) |  |
| V16.2.5 | 2 | Sensitive data is logged according to its protection level | met | Link tokens are cut from the api's own lines and its access line, in both formats (`test_share_log_redaction.py`, `::test_no_written_line_holds_a_secret_in_either_format`, `db/test_report_shares.py::test_the_token_is_in_no_written_line_of_the_report_routes`); no line has a field for a header, a cookie, a query string or a body; credentials and passwords are never logged (grep of the log calls: ids, reasons and error types); HTTP client libraries are kept at `warning`, so a webhook's URL is not logged (`test_logging.py::test_libraries_are_quiet_below_warning_except_the_server_the_jobs_and_the_migrations`); lines name the address or the user id, as the inventory says |  |
| V16.3.1 | 2 | Every authentication operation is logged, failures included | met | Audit events since spec 055, each with address and agent: `auth.signed_in`, `auth.signed_out`, `auth.session_revoked` with its reason and who ended it, `auth.sign_in_failed` with its reason (`db/test_auth_audit.py`: a sign-in per method, sign-out, the six reasons a session ends, the failures of a callback), beside the log lines (`routers/auth.py`). An invalid back-channel logout token is a log line (`auth.rejected`), not an audit event. The identity provider's side: the realm template switches user and admin events on for 90 days (`deploy/keycloak/tabayyun-realm.json`); imported into Keycloak 26.4.7 in a throwaway container for spec 055, the realm reported both on, and a refused authorization request and a group made in the console came back from its two event lists, the admin event without a representation |  |
| V16.3.2 | 2 | Failed authorization is logged | met | A 403 of a signed-in caller is the log line and the audit event `auth.refused` with route, method and what was required, at most one event per user, route, method and minute and a line for every one (`db/test_auth_audit.py::test_a_403_of_a_signed_in_caller_is_an_event_with_route_method_and_role`, `::test_refusals_are_limited_to_one_per_user_route_method_and_minute`, `::test_the_limit_holds_for_refusals_that_arrive_together`). A 404 from `authorize()` is deliberately no event (it is also the answer for a mistyped id, `::test_a_404_and_a_refusal_of_nobody_are_no_events`); it is the request's access line with status, path and user id. CSRF refusals, rate limits and RLS violations are log lines (`auth/csrf.py`, `services/rate_limits.py`, `main.py`). A refusal by the licence (spec 095: `licence_required`, `licence_limit`) is no failed authorization and no `auth.refused` event: the caller's rights were enough; it is the log line `licence.refused` (`db/test_licence_enforcement.py::test_an_upload_that_would_make_one_series_too_many_is_refused`) |  |
| V16.3.3 | 2 | Defined security events and bypass attempts are logged | met | The events are listed in one place: `threat-model.md`, "Security events" (spec 055). Attempts to get past a control are among them: invalid tokens (`auth.rejected`, `auth.sign_in_failed`), CSRF refusals, rate limits (`rate.limited`), oversized bodies (`request.too_large`), refused access (`auth.refused`); a request refused by validation is its access line with status 422 (`test_request_id.py::test_one_access_line_per_request_with_the_id_on_every_line_of_it`). Which field failed validation is not logged: the 422's body tells the client, the line tells the route |  |
| V16.3.4 | 2 | Unexpected errors and failures of security controls are logged | met | Unhandled errors reach the server log as one line with the traceback and the request's id (`headers.py::server_error`, `test_request_id.py::test_the_lines_of_a_request_as_they_are_written`), `rate.unavailable`, `auth.idp_unavailable`, `mail.failed`, `run.crashed`, `db.rls_violation` |  |
| V16.4.1 | 2 | Log output is encoded against injection | met | Values are fields, never formatted into the message; the JSON renderer escapes every control character and everything outside ASCII, for our lines and for a library's message alike (`logs.py::render_json`, `test_logging.py::test_a_value_with_a_line_break_or_a_control_character_stays_on_its_line`: line breaks, a forged JSON line, U+2028, escape sequences, each in a field and in a uvicorn message). The request id a client sends is taken only as 8 to 64 characters of `[A-Za-z0-9._-]` (`test_request_id.py::test_a_malformed_id_is_replaced_never_echoed`). The `console` format, for development, writes a traceback on several lines; prod uses `json` |  |
| V16.4.2 | 2 | Logs are protected against access and change | partly | `audit_events` cannot be updated or deleted by the app login (migration 0006), and since spec 055 holds the sign-in events too, so they do not depend on the container log. Since spec 094 an event can leave by age, only through `tabayyun_purge_audit_events` (ADR-0041): the events of the org in the transaction's tenant context, never younger than 90 days, with `audit.purged` written in the same statement (`db/test_audit_retention.py`). The worker calls it only when the operator set a period; the function does not read that setting, and the app login sets the tenant context itself, so a login that is taken over can purge any org's events older than 90 days | Container logs are as protected as the host. A purged event is not archived first. G4 |
| V16.4.3 | 2 | Logs are sent to a separate system | not met | The lines are ready for it (JSON on stdout, spec 055) and the deploy pages say how to point the container runtime's log driver at a collector (`deploy/README.md`, "Logs"; `deploy/caprover.md`, 4b) | Nothing ships them on staging or production, Tabayyun has no shipper of its own, and the audit log has no export. G4 |
| V16.5.1 | 2 | Errors answer with a generic message | met | An unhandled error answers a fixed text and the id of its request, nothing of the error (`test_request_id.py::test_a_500_names_the_id_in_its_body_and_nothing_of_the_error`, `db/test_security_headers.py::test_an_unhandled_error_has_them`), as does `main.py::rls_violation` ("internal error", `db/test_app.py::test_rls_violation_is_logged_and_answers_500`); sign-in failures show a code. A 422 for a file that does not parse repeats the parser's message, which names columns and rows, not internals |  |
| V16.5.2 | 2 | The application keeps working safely when an external resource fails | met | `test_health.py::test_healthz_degraded_when_db_unreachable`, `db/test_auth_flow.py::test_idp_unavailable_only_affects_login`, mail and fetch failures are recorded and retried (`mail.py`, `services/fetches.py`) |  |
| V16.5.3 | 2 | Failures are closed, not open | partly | Sign-in, RLS without a context (`db/test_rls.py::test_policy_without_context_hides_and_rejects`) and the plugin sandbox (`test_plugins_sandbox.py::test_missing_layer_skips_with_required_and_runs_with_relaxed`) fail closed | The rate limiter lets requests through when its counter cannot be written (spec 015, decision 3; `db/test_rate_limits.py::test_a_broken_counter_lets_requests_through`). Accepted (G15) |

### V17 WebRTC

| Id | L | Requirement (paraphrase) | Verdict | Evidence | Gap, and where it closes |
|---|---|---|---|---|---|
| V17.1.1 | 2 | The TURN service refuses reserved addresses | not applicable | No WebRTC |  |
| V17.2.1 | 2 | DTLS certificate keys are managed by policy | not applicable | No WebRTC |  |
| V17.2.2 | 2 | The media server uses approved DTLS cipher suites | not applicable | No WebRTC |  |
| V17.2.3 | 2 | SRTP authentication is checked | not applicable | No WebRTC |  |
| V17.2.4 | 2 | The media server survives malformed SRTP | not applicable | No WebRTC |  |
| V17.3.1 | 2 | The signalling server survives a flood | not applicable | No WebRTC |  |
| V17.3.2 | 2 | The signalling server survives malformed messages | not applicable | No WebRTC |  |

## Gaps and where they close

"Line for `TASKS.md`" means the line is proposed with spec 051 and added there when the
spec is recorded; "owner" means only the owner can decide or do it.

| Gap | What is missing | Rows | Where it closes |
|---|---|---|---|
| G1 | Closed by spec 087 (ADR-0034): API tokens of service accounts, random, stored as a keyed hash, bound to one workspace and to viewer or editor, expiring, revocable, refused on every route not authorised through `require()` (`db/test_api_tokens.py`). What is left is by decision, not a gap of a requirement: no scopes finer than the role, no OAuth client credentials, no binding of a token to an address | none open (V10.3.x stay not applicable: the tokens are not OAuth access tokens) | Closed; an address allow list per token would be a later story |
| G2 | A second factor for every user, enforced per organisation. Today a passkey is required on `/api/admin` only | V6.3.3 | Line for `TASKS.md`; planned with enterprise SSO (release R3) |
| G3 | Retention and deletion per workspace: findings, metrics, uploads, cache, sessions, ended shares. Closed for audit events by spec 094 (S22-1), per install rather than per workspace: `TABAYYUN_AUDIT_RETENTION_DAYS`, 0 (keep everything, the default) or 90 to 3650 days | V14.1.2, V14.2.4 | Line for `TASKS.md` for the rest |
| G4 | Logs kept apart from the host: no install ships its container logs to a separate system or has set how long they are kept and who reads them (spec 055 made the lines shippable, JSON on stdout, and the deploy pages describe the log driver; the decision and the set-up are per install); the audit log has no export (webhook or syslog); container logs are only as protected as the host | V16.1.1, V16.4.2, V16.4.3 | The audit export was not part of spec 094 (S22-1 became the retention period and the access review): a line for `TASKS.md`; the log driver and the retention on staging and production are the owner's (`deploy/caprover.md`, 4b) |
| G5 | Closed by spec 055 for the logs: JSON, UTC timestamps, the id of the request or job on every line, one renderer for the libraries' lines. What is left: OpenTelemetry traces and metrics (out of that spec's scope); where logs are kept and for how long moved to G4 | none open (V16.2.1, V16.2.4 and V16.4.1 are met; V16.1.1 is G4's, V16.2.2's rest is G14's) | Line for `TASKS.md` (traces and metrics, with the observability stories) |
| G6 | Per-tenant limits on data routes: uploads, runs, exports, chart reads | V2.1.3, V2.3.2, V2.4.1, V15.2.2 | Line for `TASKS.md` |
| G7 | Closed by spec 055: sign-in, sign-out, session revocation, failed sign-ins and refused access are audit events; the realm template switches Keycloak's user and admin events on; the security events are listed in `threat-model.md`. The template was imported into Keycloak 26.4.7 and its events read back (spec 055, implementation notes). What is left is the owner's: a realm imported from an earlier file, staging's among them, has events off until they are set by hand | none open (V16.3.1, V16.3.2, V16.3.3 are met) | `deploy/caprover.md` 4a step 9 on staging's realm (owner) |
| G8 | Backups of production Postgres and the cache bucket, and a timed restore drill | none in ASVS; baseline "Multi-tenancy and data" | Story S13-5 and the open "Production backups" line in `TASKS.md` |
| G9 | Alerts on spikes of sign-in failures, RLS violations and job failures; error reporting | none in ASVS; baseline "Logging, audit, monitoring" | Open `TASKS.md` line (GlitchTip); line for `TASKS.md` for the alerts |
| G10 | Documentation: one reference for validation rules and limits, file handling, field-level access and resource-heavy functions; the justification of the session lifetimes; a key-management policy; the owner's review of the data classification | V2.1.1, V2.1.2, V2.1.3, V5.1.1, V7.1.1, V8.1.2, V11.1.1, V14.1.1, V15.1.3 | Line for `TASKS.md` (a `docs/security/` reference) |
| G11 | Back-channel logout: require `typ: logout+jwt` and `exp`, remember `jti` for the token's lifetime | V9.2.2, V10.5.5 | Line for `TASKS.md`; needs a check of what the deployed Keycloak sends before the api insists on it |
| G12 | TLS inside the install: api to Postgres, edge to api, S3 without `TABAYYUN_S3_ALLOW_HTTP` | V12.3.1, V12.3.3 | Accepted for the one-host compose bundle (assumption A3 of the threat model); line for `TASKS.md` with the Helm chart (S13-5) |
| G13 | An allow-list of destinations for connectors and alert webhooks; today public addresses are open unless `TABAYYUN_CONNECTOR_ALLOW_PUBLIC=false` | V1.3.6, V13.2.4, V13.2.5 | Accepted as the default (connectors exist to reach the operator's systems); the operator closes it with the two settings (assumption A4) |
| G14 | Not verified in this pass: request smuggling through the edge, the TLS configuration of a live host, TRACE at the edge, overflow in kernel arithmetic, the correction lifecycle against step-skipping, prototype pollution in the web code, the repository's secret settings, clock synchronisation of the hosts | V1.4.2, V2.3.1, V4.2.1, V12.1.1, V12.1.2, V13.3.2, V13.4.4, V15.3.6, V16.2.2 | The pen test (`pentest-prep.md` lists them); G16 |
| G15 | Accepted deviations, each with its reason in the row: no HTTPS-redirect exception for `/api`, upload type by content only, Parquet size in an operator folder, link-password quality, linking Google and GitHub by verified email, two state-changing GETs (and a third that records its own read, spec 094), the token of a share link in its URL, fixed token hash, no vault, no consent screen for the own client, the rate limiter failing open | V3.5.3, V4.1.2, V5.2.2, V5.2.3, V6.2.4, V6.2.12, V6.8.1, V10.7.1, V11.2.2, V13.3.1, V14.2.1, V16.5.3 | Accepted; reviewed with the threat model at each release |
| G16 | A penetration test by somebody outside the project | all | Owner: commissioned before the first paying customer |
| G17 | HSTS `preload` for the production domain | V3.4.1 (met without it) | Owner: submits the registered domain |
| G18 | A licence gate for the Python lock file (the Rust and web ones run in CI) | none in ASVS; baseline "Supply chain and build" | Owner decision on psycopg (LGPL-3.0) and certifi (MPL-2.0), then one CI step (spec 051, implementation notes) |
| G19 | Documented time frames for fixing a vulnerable dependency, by severity | V15.1.1, V15.2.1 | Owner decision; then a paragraph in `SECURITY.md` |
| G20 | Key strength and password hashing: RSA-2048 for Keycloak's realm key and for OPC UA client keys; scrypt at `n=2^15` for link passwords (ADR-0020) | V11.2.3, V11.4.2, V11.6.1 | Line for `TASKS.md`: a realm key of 3072 bits or ES256, 3072-bit client keys, and an ADR amendment for scrypt `n=2^17` (memory per check rises from 32 MiB to 128 MiB on a door without login, so it is a decision) |
| G21 | Supply chain rest: `ci.yml`, `cut-release.yml`, `promote.yml` and `automerge.yml` still name action tags, not commits; chrono, chrono-tz and humantime are marked unmaintained and stay until Arrow and object_store drop them (ignored in `core/deny.toml` with their RUSTSEC ids and a review date; `cargo deny` with `unmaintained = "all"` fails on any other); the wheel is not reproducible | V15.2.1 | Line for `TASKS.md`; reproducible builds are out of scope of spec 051 |
| G22 | Session details: ask for a fresh sign-in before ending other devices, an admin action "sign this user out", a prompt to end other sessions after a passkey change, `Clear-Site-Data` on sign-out | V7.4.3, V7.4.5, V7.5.2, V14.3.1 | Line for `TASKS.md` |
| G23 | Keycloak behaviour this project relies on without setting or testing it: single use and lifetime of authorization codes, registration policies, token revocation in the account console, logout confirmation, re-authentication in the account console | V7.5.1, V10.4.2, V10.4.3, V10.4.7, V10.4.9, V10.6.2 | Line for `TASKS.md`: check on staging's Keycloak and pin what matters in the realm template; also on the pen tester's list |
| G24 | The per-file upload limit is not a streaming per-part limit: a multipart body up to 51 MiB is spooled before the route's 50 MiB check answers 413 | V5.2.1 | Accepted: at most 51 MiB per request ever reaches disk; a per-part limit that bites while streaming is a line for `TASKS.md` |

## Fixed with this assessment (spec 051)

| What was found | Fix | Test |
|---|---|---|
| No limit on request bodies: a multipart upload was spooled to disk in full before the 50 MiB check, and a JSON body was read whole | `api/src/tabayyun/body_limit.py`: 413 from the declared length, and a cut-off for bodies sent without one; 51 MiB on the two upload routes, 2 MiB elsewhere. A body between 50 and 51 MiB is still spooled before the route's own 50 MiB file check answers 413 (never more than 51 MiB; see V5.2.1, G24) | `api/tests/test_body_limit.py` |
| Prod served `/api/openapi.json` to anyone, although the interactive docs were already off | `main.py`: no schema URL in prod | `test_body_limit.py::test_prod_serves_neither_the_docs_nor_the_schema` |
| An upload's file name and content type were stored as sent, whatever their length or content | `services/runs.py::stored_filename`, `stored_content_type` | `test_body_limit.py::test_an_upload_is_stored_under_a_plain_name`, `::test_the_stored_content_type_is_short_and_printable` |
| A new sign-in left the browser's previous session valid until it idled out | `routers/auth.py::callback` revokes it | `db/test_auth_flow.py::test_a_new_sign_in_ends_the_browsers_previous_session` |
| Images were published unsigned, and nothing checked that the SBOM and provenance were there | `release.yml`: cosign keyless signature, verified with the SBOM and the provenance before any tag | The release of this pull request (not runnable before the merge) |
| No licence or source gate on dependencies | `core/deny.toml` with `cargo deny check` in CI and the weekly audit; a licence check of the web bundle's dependencies in CI; a Dependabot cooldown of seven days | `cargo deny check` (run); the CI step's command (run locally) |

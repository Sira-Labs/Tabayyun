# Spec 055 — Structured logs with a request id, and sign-in events in the audit log

Follow-up of spec 051 (security pass 2): the gaps G5 and G7 of
`docs/security/asvs-l2-self-assessment.md`, and the part of G4 that needs no new system.
Depends on:
- spec 014 (audit events, `audit.record`, `audit.Nobody`), spec 013 (sign-in, sign-out,
  back-channel logout, session revocation),
- spec 040 (the token of a share link is never written to a log: `headers.py`),
- spec 046 (the plugin child's own logging stays as it is).

Packages: `api/src/tabayyun/` (`logging.py` or the like, `main.py`, the worker's start,
settings, `routers/auth.py`, `auth/`, `audit`), `deploy/` (compose, CapRover notes, the
Keycloak realm template), `docs/`.

## Goal

Every line the api and the worker write is one JSON object with a UTC time stamp, a level,
the event and its fields, and the id of the request or job it belongs to, so that an
operator can ship the container's output to whatever collects logs and follow one request
through it. Who signed in, who signed out, whose session was ended and who was refused are
audit events, not only log lines.

## User story

As the operator of an installation (persona 5) I search my log system for the request id a
user reads off an error message and see every line of that request, from the edge to the
job it started; and as the security officer I see in the audit log who signed in and when.

## Interface

### Settings

| Key | Default | Meaning |
|---|---|---|
| `TABAYYUN_LOG_FORMAT` | `json` in `prod`, `console` otherwise | `json` or `console` |
| `TABAYYUN_LOG_LEVEL` | `info` | `debug`, `info`, `warning`, `error` |

*Edited during implementation:* both are read in any letter case (the setting existed with
the default `INFO`, and `api/.env.example` set it so), and a blank value is the default.
The level is for the api's and the worker's own lines. Libraries are written from `warning`
up, except uvicorn, Procrastinate and Alembic's migrations, which are written from `info`
(or from `warning`, when that is the level set): an HTTP client at `info` logs every URL it
calls, and the URL of an alert's webhook is a secret.

### A log line (`json`)

One object per line on stdout: `timestamp` (UTC, ISO 8601 with `Z`, milliseconds), `level`,
`event`, `logger`, `service` (`api` or `worker`), `commit` (when the build has one), then
`request_id` or `job_id` when there is one, then the event's own fields. Lines of libraries
that use the standard `logging` module (uvicorn, Procrastinate, SQLAlchemy warnings,
asyncio) go through the same renderer and have the same keys. An exception is one field
(`exception`, the traceback as a string), never extra lines.

### Request id

- The api takes `X-Request-ID` from the request when it is 8 to 64 characters of
  `[A-Za-z0-9._-]`, otherwise it makes one (a UUID). It is bound for the whole request,
  returned as `X-Request-ID` on every response (errors included), and is in the body of a
  500 as `request_id`. *Edited during implementation:* so the 500 of an unhandled error is
  JSON now, `{"detail": "Internal Server Error", "request_id": "…"}`, where it was that
  text alone; the 500 of a row-level-security violation gains the key beside its `detail`.
- One access line per request, written by the api itself (uvicorn's own access log is
  switched off): `http.request` with method, path (a share link's token masked exactly as
  today), status, duration in ms, and the user id when the request was signed in. Health
  checks are logged at `debug`.
- A job deferred during a request carries the request id; the worker binds `job_id`, the
  task name and that `request_id` for the job's lines. A periodic job has no request id.
  *Edited during implementation:* the id travels in the job's `queueing_lock`
  (`req:<request id>:<random>`), not in its arguments. The api is deployed before the
  worker, and a worker of the release before this one would fail every job that carried an
  argument it does not know; the lock column it ignores. A job a job defers carries the id
  on.
- The web shows the request id with a failed request's error where it shows the error
  today ("… (request 1f3a…)"), so that a user can pass it on. *Edited during
  implementation:* with a server error (5xx), and in full. Pages compare the text of a 4xx
  with the api's codes (`no_data`, `folder_taken`, `window_too_large`), so that text stays
  as it is; every `ApiError` carries the id as `requestId`.

### Audit events

`auth.signed_in` (user, method: the IdP or a passkey, the session's id hash prefix is not
recorded), `auth.signed_out`, `auth.session_revoked` (by whom and why: sign-out elsewhere,
a new sign-in in the same browser, the IdP's back-channel logout, an admin's removal),
`auth.sign_in_failed` (no user: the reason, the address) and `auth.refused` for a 403 on a
route the caller was signed in for (route, method, required role), limited so that a client
in a loop cannot fill the table (at most one per user, route and minute). Each with address
and user agent as other events have them. The audit page's filter lists the new types.

*Edited during implementation:*

- The limit is per user, route, **method** and minute, the route being its template
  (`/api/series-groups/{group_id}`), so the ids in a path do not multiply it. It is a row
  of `rate_limits` (spec 015), not a new table: no migration.
- An audit event belongs to an org, and a failed sign-in or a user who is no member yet has
  none: such events are recorded in the default org (one install holds one organisation,
  spec 014).
- `auth.session_revoked` also has the reason `user_disabled` (the sessions of a disabled
  account end at its next request or sign-in), with no actor. An event counts the sessions
  ended (`count`); one that ended none is not written.
- `auth.sign_in_failed` names the account as its target when the failure is about one (a
  disabled user), still without an actor. "The address" is the client's network address.
- A 403 of the CSRF guard, and one for a request without a session, is nobody's: a log
  line, no event. The `no_access` that `/api/auth/me` answers for the "No access yet" page
  is no refusal of a route and is not recorded; the same user's other requests are.

### Deploy

- `deploy/README.md` and `deploy/caprover.md`: logs are JSON on stdout; how to ship them
  (the container runtime's log driver; nothing in Tabayyun), which fields to index, how long
  to keep them is the operator's decision and the page says so.
- The Keycloak realm template switches on login events and admin events with a retention,
  so that the IdP's side of a sign-in is recorded too. *Edited during implementation:* 90
  days for both, admin events without the changed representation (it can hold a client's
  secret). A realm imported from an earlier file keeps its settings: the deploy page has
  the steps to switch them on by hand.

## Behaviour

1. **No secret in a line.** A share token, a password, a session cookie, an `Authorization`
   header, connector credentials and a mail's recipients beyond their count never appear;
   the existing redaction tests keep passing unchanged and get the JSON form as well.
2. **A line is one line.** A value with a line break or a control character is escaped by
   the JSON encoder; a test logs such a value and parses the output.
3. **Console format** is for development: the same fields, readable; tests that read log
   output keep working in both formats.
4. **The plugin child** keeps its own logging to stderr (spec 046); the worker logs what the
   child reported as fields of its own line.
5. **Failure to log is not a failure of the request**: a value that cannot be encoded is
   written as its `repr`.
6. **`auth.refused` is not written for a 404** (the answer for another tenant's rows): that
   would record every mistyped id; RLS denials stay log lines (`db.rls_violation`).

## Acceptance criteria

- [x] With `json`, every line of the api and the worker under test parses as one JSON object
      with the keys above; a library's line (uvicorn's start-up, a Procrastinate job line)
      does too.
- [x] `X-Request-ID` is taken when well-formed, replaced when not, returned on 200, 404, 422,
      500 and 429, and bound to every line of the request and of a job it deferred.
- [x] The access line masks a share token; no line of the redaction tests' scenarios holds a
      secret in either format.
- [x] The four `auth.*` events and `auth.refused` are written with the fields named, the
      limit holds, and the audit page lists the types.
- [x] The web shows the request id with a failed request.
- [x] The realm template has events on; the deploy pages describe shipping logs.
- [x] The self-assessment's rows for V16 and the gaps G5 and G7 are updated to what is now
      true; G4 says what is still open.
- [x] `make lint` and `make test` pass.

## Test cases

Unit (`api/tests/test_logging.py`): json line shape, UTC stamp, exception as one field,
line break in a value, stdlib line through the renderer, console format, level filter,
request id validation. Middleware (`test_request_id.py`): header in and out per status,
access line, masked share path, health at debug. Database (`tests/db/test_auth_audit.py`):
each event, the refusal limit, no event for 404; a job deferred in a request logs the
request id. Web: the error with the request id.

## Out of scope

- OpenTelemetry traces and metrics; a log shipper or a syslog/webhook export built into
  Tabayyun (G4 stays open for the audit export: S22-1).
- Alerts on auth failures (G9).

## Implementation notes

Written on 18 December 2026.

### What was built

- **`api/src/tabayyun/logs.py`** (new). `configure(service, fmt, level, commit)` sends
  structlog's events and the records of the standard `logging` module through one handler
  on stdout and one renderer: `timestamp` (UTC, milliseconds, `Z`), `level`, `event`,
  `logger`, `service`, `commit` (left out when the build has none, or `unknown`),
  `request_id`, `job_id`, then the event's fields. `json` is one object per line with every
  control character and everything outside ASCII escaped, a traceback as `exception`;
  `console` is structlog's console renderer over the same fields. Also here: the validation
  of a request id, the id a deferred job carries (`job_trace`, `JOB_TRACE`,
  `request_id_of_job`) and the worker middleware `bind_job`.
- **`api/src/tabayyun/request_log.py`** (new). `RequestLogMiddleware`, outermost: binds the
  id, sets `X-Request-ID` on every answer, writes `http.request` (method, path through
  `loggable_path`, status, `duration_ms`; `/healthz` at `debug`; the query string never).
  `user_id` is bound where the session is found (`auth/deps.py::current_session`) and so
  is on the access line and on every later line of the request.
- **`headers.py`**: `server_error` answers `{"detail", "request_id"}` with the header;
  `internal_error` is shared with the 500 of an RLS violation. `redact_access_log` and its
  filter stay as they were.
- **`main.py`**: `logs.configure(service="api", …)` first thing in `create_app`; the
  middleware; a handler for `HTTPException` and the one for `AdminError` record a 403.
- **`jobs/__init__.py`**: `worker_defaults={"worker_middleware": [bind_job]}`, so every
  worker of the job app binds `job_id`, `task` and the `request_id`.
  **`jobs/__main__.py`** and **`db/migrate.py`** (`main`) call `logs.configure`, as
  `worker` and as `api`: the migration step of the api container writes the same lines.
- **Deferring**: `DEFER_JOB_SQL` (`services/runs.py`), `DEFER_LOCKED_SQL`
  (`services/fetches.py`) and `DEFER_AT_SQL` (`alerts/evaluate.py`), the three statements
  through which every job but Procrastinate's own periodic ones is queued, take a `:trace`
  parameter for the `queueing_lock` that SQLAlchemy fills when the statement runs
  (`bindparam(callable_=…)`). No caller changed. The code never calls Procrastinate's own
  `defer`.
- **Settings**: `log_format` (`resolved_log_format`: `json` in `prod`, else `console`) and
  `log_level` as a choice of four.
- **`auth/events.py`** (new): the five events, `write` (names the org for the rest of a
  transaction without tenant context, records, flushes), `sessions_revoked`,
  `sign_in_failed`, `refused`. **`auth/store.py`**: `revoke_by_hash`,
  `revoke_user_sessions` and `revoke_by_idp` return whose sessions ended (`Revoked`: user
  and org) where they returned a user id or a count. **`routers/auth.py`**, **`auth/deps.py`**
  and **`services/admin/members.py`** write the events.
- **Refusals**: `auth.deps.Forbidden` (a 403 with what the route required, kept from the
  client), `remember_caller` and `caller_of`; `authz/deps.py`, `routers/events.py`,
  `routers/admin.py` and `services/admin/rules.py` say what was required;
  `services/rate_limits.py::first_in_window` with the bucket `audit.refused`.
- **Start commands**: `api/docker-entrypoint.sh` and `make api-dev` pass
  `--no-access-log`; the handler also drops records of `uvicorn.access`, for a start that
  does not. Compose and CapRover run the image's command; the tests call the app in
  process, where there is no uvicorn.
- **Web**: `api.ts` (`ApiError.requestId`, `requestIdOf`, `shownMessage`), the audit page's
  areas and `actorText` ("nobody" for a failed sign-in, "identity provider" for a
  back-channel logout).
- **Deploy and docs**: `deploy/README.md` "Logs", `deploy/caprover.md` 4b and 4a step 9,
  the realm template (`eventsEnabled`, `eventsExpiration` and the `adminEventsExpiration`
  attribute at 90 days, `adminEventsEnabled`, `adminEventsDetailsEnabled: false`;
  `render.py` needed no change), `api/.env.example`, the self-assessment (V16: 11 met, 4
  partly, 1 not met, was 5, 9, 2; gaps G4, G5, G7, and V16.2.2 added to G14), the threat
  model's logging inventory with one list of the security events, the baseline's two
  logging items (both still unticked: export and traces), `pentest-prep.md`, the
  architecture's observability paragraph.

No migration: the newest is still 0029. No route was added, so the route list of
`tests/db/test_rls.py` is as it was.

### Decisions and deviations

Those that change what the spec said are marked "edited during implementation" in its text
above; all are listed here.

1. **The request id reaches the worker in `queueing_lock`, not in the job's arguments.**
   `release.yml` deploys the api, then the worker. A task called with an argument it does
   not declare raises `TypeError`, so between the two deploys every job of the new api would
   fail on the old worker (a run stays queued until the reaper fails it after 30 minutes).
   The lock column is ignored by an old worker. Procrastinate allows one waiting job per
   queueing lock, hence the random part. Cost: the column is not available for its own
   purpose without sharing the format; nothing uses it today (all three statements passed
   `NULL`).
2. **The 500 of an unhandled error is JSON**, because the spec wants the id in its body.
   Two existing assertions name a body: `db/test_app.py` pinned `{"detail": "internal
   error"}` for the RLS violation and now expects the `request_id` beside it;
   `db/test_security_headers.py` did not pin the text and is unchanged.
3. **The refusal limit is per user, route template, method and minute**, counted in
   `rate_limits` with the statement spec 015's limits use: of refusals that arrive together
   the one whose insert makes the window's row writes the event
   (`test_the_limit_holds_for_refusals_that_arrive_together`: 40 at once over two apps,
   one event per window). The key is a hash of the three, so the table holds no path. If
   the counter cannot be written the request answers 500: unlike a rate limit, which lets
   the request through, there is nothing here that should happen "anyway".
4. **Audit writes follow spec 014: in the transaction of their change.** Sign-in, sign-out
   and every ended session are written in the transaction that made or ended the session,
   so a failed write rolls the change back and the request fails; no event is best effort.
   A failed sign-in and a refusal change nothing, so each is a transaction of its own after
   the fact; an error there is a 500 too. The login's transactions have no tenant context,
   so `events.write` sets `app.org_id` for the rest of that transaction
   (`set_config(…, true)`, as `db/__init__.py` does at its start) and flushes.
5. **Events without an org go to the default org** (a failed sign-in; a user who is no
   member yet; the session of such a user ended). Otherwise they could not be written at
   all: `audit_events.org_id` is not null and the table is under row-level security.
6. **Existing tests changed, each to assert more, none to assert less:**
   `db/test_app.py::test_rls_violation_is_logged_and_answers_500` (the body, see 2);
   `db/test_audit.py::test_refused_changes_and_no_ops_write_nothing` (the refused change
   still writes no event of a change; the 403 itself is now `auth.refused`, and the test
   checks its actor, its route and that it names nothing of the change);
   `db/test_admin_gate.py::test_a_fresh_passkey_owner_passes` and
   `db/test_admin_invitations.py::test_signed_in_without_access_joins_on_me` (the sign-in
   and, in the second, the refused request are events before the one they asserted alone);
   `web/src/__tests__/AdminAudit.test.tsx` (the list of areas has six more).
   `test_share_log_redaction.py` keeps its three tests untouched and gains two.
7. **Libraries below `warning` are not written**, except uvicorn, Procrastinate and
   Alembic's migrations at `info`. With a handler on the root logger at `info`, httpx would
   log every URL it calls, an alert's webhook among them
   (`test_libraries_are_quiet_below_warning_except_the_server_the_jobs_and_the_migrations`).
   Before this spec nothing below `warning` of any library was written at all.
8. **A library record's `extra` is not copied into the line.** From Procrastinate's records
   the line takes the job's id, task, queue, attempts, the action and the duration, and the
   request id from the job's lock; its message still names the job's arguments, which are
   ids. Nobody has read what other libraries put in `extra`.
9. **After an unhandled error the request's id stays bound** to the task's context:
   Starlette answers the 500 and uvicorn logs the traceback after the middleware has
   returned, and that line is the one to search for. Under uvicorn a request has a task of
   its own, so nothing leaks; the next request of a test client unbinds it first.
10. **`warnings` are captured** (`logging.captureWarnings`) so that they are lines too.
11. **The web shows the id with 5xx only** (see the edit above): about fifty places render
    `error.message`, nine compare it with a code of a 4xx (`second-factor-required`,
    `stale`, `no_data`, …), and more look it up in a table of texts.
12. **`auth.sign_in_failed` is not limited by itself.** The callback is limited to 20 a
    minute per address (spec 015), which bounds it; with `TABAYYUN_RATE_LIMITS=false` (load
    tests) it is not bounded.
13. **`logs.py`, not `logging.py`**: a module of that name beside code that imports the
    standard one invites mistakes.
14. **Not built, though one could read the spec that way:** an edge that makes the id. The
    Caddyfile is unchanged; it passes a client's `X-Request-ID` on and the api's back.
    "From the edge" holds for an edge that sets the header and logs it.

### Suppressions

None added: no `type: ignore`, no `noqa`, no eslint-disable, no skipped or expected-to-fail
test, no blanket `except Exception`. The renderer catches `(TypeError, ValueError,
RecursionError)`, which is what `json.dumps` raises for a value it cannot write, and falls
back to `repr`. `request_log.py` uses `try/finally`, not a catch. One test needs
`cast(JobContext, …)` for a stand-in object.

### Tests

New: `tests/test_logging.py` (50 with parameters), `tests/test_request_id.py` (26),
`tests/db/test_auth_audit.py` (23), two in `tests/test_share_log_redaction.py` (4 with
both formats), one in `tests/db/test_report_shares.py` (2), `tests/logs_support.py`
(helpers); web: three in `api.test.ts`, two in `AdminAudit.test.tsx`, one in
`RunsList.test.tsx`.

On the final code (18 December 2026):

```
uv run ruff check .                              All checks passed!
uv run ruff format --check .                     294 files already formatted
uv run mypy                                      Success: no issues found in 177 source files
uv run pytest -q tests --ignore=tests/db         1447 passed in 85.39s (0:01:25)
dbtest.sh tests/db (touched files: test_auth_audit, test_app, test_audit, test_admin_gate,
  test_admin_invitations, test_report_shares, test_auth_flow, test_jobs)
                                                 103 passed in 196.21s (0:03:16)
dbtest.sh tests/db (all)                         948 passed, 1 skipped, 19 warnings in 1592.54s (0:26:32)
pnpm lint                                        1 problem (0 errors, 1 warning)   # FindingsTable.tsx, as before
pnpm test                                        Test Files 72 passed (72), Tests 583 passed (583)
pnpm build                                       built in 531ms
```

Before this spec the database suite was 922 passed, 1 skipped, 19 warnings: the skip
(not one of this spec's tests; the S3 cache test, which needs `TABAYYUN_TEST_S3_URL`, is
the one conditional skip at that place in the run) and the warnings (SQLAlchemy's
`distinct` in `alerts/rules.py`) were there before. `make lint` and `make test` were not run as such: the
commands above are their api and web halves; nothing in `core/` changed.

### One run by hand (2026-12-18)

Local Postgres 17 (the dev compose file), a fresh database, then as the image does it:
`python -m tabayyun.db.migrate upgrade head`, `uvicorn tabayyun.main:app --host 127.0.0.1
--port 8011 --proxy-headers --forwarded-allow-ips "*" --no-access-log`, and a real worker
process, `python -m tabayyun.jobs`; `TABAYYUN_LOG_FORMAT=json`, `TABAYYUN_AUTH_MODE=dev`,
`TABAYYUN_INLINE_JOBS=false`, `TABAYYUN_COMMIT=hand055`. Stdout and stderr of each process
went to files; a script made the requests and read the files back.

```
ok200      200  x-request-id: eab7dd63-fad0-4647-aca1-d1a3ec8ec7bc
given      200  x-request-id: hand-run-request-0001          # sent as X-Request-ID
bad_id     200  x-request-id: df5e862a-47e8-4567-b1f4-dc802af92e35   # sent: "bad id <script>"
nf404      404  x-request-id: aa21701f-892f-45fc-9ce4-6c48a18cc7bc
inv422     422  x-request-id: 9418881e-01f9-4449-9601-7d2b08ae7c2c
csrf403    403  x-request-id: 6793f078-fe6c-4db9-a47c-9e989f72fe77
share      404  x-request-id: 6a82b957-ce3f-4883-9a4c-0075f1493fd8
run202     202  x-request-id: hand-run-upload-0002           # an upload: defers a job
run 47d4e91b-…: succeeded

migrate  stdout lines  34  not JSON objects 0  stderr bytes 0  secrets found []
api      stdout lines  27  not JSON objects 0  stderr bytes 0  secrets found []
worker   stdout lines  36  not JSON objects 0  stderr bytes 0  secrets found []
api2     stdout lines  17  not JSON objects 0  stderr bytes 0  secrets found []

GET /api/share/[token]/series 404 6a82b957-…      # the access line; token, password header
                                                  # and query string are in no file
-- lines of request hand-run-upload-0002, api then worker
api     tabayyun.services.runs       run.queued
api     tabayyun.request_log         http.request  status 202
worker  procrastinate.worker.worker  Starting job tabayyun.run_checks[8](…)  job_id 8  start_job
worker  tabayyun.services.runs       run.started            job_id 8  task tabayyun.run_checks
worker  tabayyun.services.series     series.metadata_saved  job_id 8
worker  tabayyun.services.findings   findings.persisted     job_id 8
worker  tabayyun.services.runs       run.finished           job_id 8
worker  procrastinate.worker         Job tabayyun.run_checks[8](…) ended with status: Success  job_success
-- worker lines with a job id: 27   with a request id: 6   periodic (none): 21
job 8 tabayyun.run_checks succeeded lock=req:hand-run-upload-0002:9f4ff3f2f99e41e5a029420fedfa4dce
job 1 tabayyun.reap_stale_runs succeeded lock=NULL          # periodic: no request
-- api2 (the api started without --no-access-log): http.request lines 2, uvicorn.access lines 0
```

Every line of the four outputs parsed as a JSON object with `timestamp` (ending in `Z`),
`level`, `event`, `logger` and `service`; nothing was written to stderr. The lines of
uvicorn ("Started server process", "Uvicorn running on …"), of Alembic ("Running upgrade
0028 -> 0029, …") and of Procrastinate were among them. `/healthz` was requested and is
not in the output: it is logged at `debug`.

**What dev auth cannot show:** there is no sign-in, no session and the one user is owner of
everything, so no `auth.*` audit row can come about by hand (`audit auth.* rows: 0`), and
no line has a `user_id`. The events, the limit and the `user_id` of the access line rest on
`tests/db/test_auth_audit.py`, which signs in through the fake identity provider of spec
013. A 500 was not provoked by hand either; `test_request_id.py` covers it.

**Keycloak:** the rendered realm file was imported into `quay.io/keycloak/keycloak:26.4`
(26.4.7, `start-dev --import-realm`, a throwaway container). The realm reported
`eventsEnabled: true, eventsExpiration: 7776000, adminEventsEnabled: true,
adminEventsDetailsEnabled: false` and the attribute `adminEventsExpiration: 7776000`. An
authorization request with a foreign redirect URI came back from `/events` as
`LOGIN_ERROR invalid_redirect_uri`, and a group made through the admin API from
`/admin-events` as `CREATE GROUP` without a representation.

### Not verified

- **The image itself.** No image was built: the entry point's command line was run by hand
  on the host, and `sh -n` passes on the script. That uvicorn in the image writes nothing
  before it imports the app rests on the hand run with the same uvicorn version.
- **A deployed install**: CapRover's app logs, a log driver, the "Service Update Override"
  of `deploy/caprover.md` 4b (the YAML follows Docker's service spec and was not applied to
  a CapRover), a log collector parsing the lines.
- **The upgrade between releases**: an old worker with a new api (the reason for decision
  1) was reasoned from Procrastinate's code, where `queueing_lock` is not passed to a task;
  no old worker was run.
- **The sign-in events against a real Keycloak and a real browser.** The fake identity
  provider of the tests stands in; Keycloak's own events were read on a throwaway container
  without a sign-in through Google, GitHub or a passkey.
- **Staging's realm**, which was imported from the earlier file: its events are off until
  step 9 of `deploy/caprover.md` 4a is done by hand.
- **The web in a browser.** The request id under an error and the audit page's new areas
  were checked by the component tests, not by eye.
- **Load.** One access line and one context binding per request were not measured; nor was
  the cost of structlog finding the caller's module for each line.
- **`uvicorn --reload`** (`make api-dev`): the reloader's parent process logs a few lines
  in uvicorn's own format before the app exists. Development only, console format.
- **Log lines of the plugin child** are untouched (spec 046) and were not looked at again;
  the worker's own line about a failed child (`plugins.child_failed`, with the end of its
  stderr as a field) goes through the renderer like any other.

### For the owner

- Staging's Keycloak realm: switch the events on (`deploy/caprover.md` 4a step 9).
- Decide where staging's and production's container logs go and how long they are kept
  (`deploy/caprover.md` 4b); until then they are Docker's `json-file` without a limit.

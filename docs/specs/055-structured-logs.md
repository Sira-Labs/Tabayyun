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
  500 as `request_id`.
- One access line per request, written by the api itself (uvicorn's own access log is
  switched off): `http.request` with method, path (a share link's token masked exactly as
  today), status, duration in ms, and the user id when the request was signed in. Health
  checks are logged at `debug`.
- A job deferred during a request carries the request id; the worker binds `job_id`, the
  task name and that `request_id` for the job's lines. A periodic job has no request id.
- The web shows the request id with a failed request's error where it shows the error
  today ("… (request 1f3a…)"), so that a user can pass it on.

### Audit events

`auth.signed_in` (user, method: the IdP or a passkey, the session's id hash prefix is not
recorded), `auth.signed_out`, `auth.session_revoked` (by whom and why: sign-out elsewhere,
a new sign-in in the same browser, the IdP's back-channel logout, an admin's removal),
`auth.sign_in_failed` (no user: the reason, the address) and `auth.refused` for a 403 on a
route the caller was signed in for (route, method, required role), limited so that a client
in a loop cannot fill the table (at most one per user, route and minute). Each with address
and user agent as other events have them. The audit page's filter lists the new types.

### Deploy

- `deploy/README.md` and `deploy/caprover.md`: logs are JSON on stdout; how to ship them
  (the container runtime's log driver; nothing in Tabayyun), which fields to index, how long
  to keep them is the operator's decision and the page says so.
- The Keycloak realm template switches on login events and admin events with a retention,
  so that the IdP's side of a sign-in is recorded too.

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

- [ ] With `json`, every line of the api and the worker under test parses as one JSON object
      with the keys above; a library's line (uvicorn's start-up, a Procrastinate job line)
      does too.
- [ ] `X-Request-ID` is taken when well-formed, replaced when not, returned on 200, 404, 422,
      500 and 429, and bound to every line of the request and of a job it deferred.
- [ ] The access line masks a share token; no line of the redaction tests' scenarios holds a
      secret in either format.
- [ ] The four `auth.*` events and `auth.refused` are written with the fields named, the
      limit holds, and the audit page lists the types.
- [ ] The web shows the request id with a failed request.
- [ ] The realm template has events on; the deploy pages describe shipping logs.
- [ ] The self-assessment's rows for V16 and the gaps G5 and G7 are updated to what is now
      true; G4 says what is still open.
- [ ] `make lint` and `make test` pass.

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

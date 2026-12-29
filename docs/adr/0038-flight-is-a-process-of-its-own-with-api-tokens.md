# ADR-0038: Flight is a process of its own with API tokens, and the run queue is partitioned by workspace

- **Status:** Accepted
- **Date:** 2026-12-28
- **Deciders:** maintainers (standing decision on technical design)

## Context

Spec 091 lets a large deployment do three things: run its job workers on more than one
node, give nodes to parts of the run queue so that one workspace's backlog does not hold
back every other, and let analysts pull a year of a series into their own tools without
paging through JSON. Five things had to be decided before code.

1. **Where the Flight service runs.** `pyarrow.flight` is a gRPC server: HTTP/2 with
   trailers, long-lived streams, its own threads. The api is an ASGI application behind
   uvicorn and Caddy, written async throughout, with a budget of seconds per request.
2. **How a Flight client proves who it is.** The REST API knows three kinds of caller:
   a browser session (OIDC, cookie, CSRF header), a share link, and since spec 087
   (ADR-0034) an API token of a service account.
3. **How pyarrow's synchronous, threaded server calls the async database code.** The
   models, row-level security (`for_org`), the token lookup and `authorize()` are all
   written for SQLAlchemy's async engine.
4. **What a partition is keyed on**, and
5. **which queues a worker that is told to serve `runs` listens to** once there are
   partitions.

The queue itself was decided in ADR-0004 (Procrastinate, in Postgres). Procrastinate 3.12
has worker heartbeats, `get_stalled_jobs`, `prune_stalled_workers` and `retry_job`; it
stores an id and a heartbeat per worker and no name, and it does not record which queues
a worker serves.

## Decision

- **Flight is a third role of the api image, a process of its own:**
  `TABAYYUN_ROLE=flight`, `python -m tabayyun.flight`, in the compose bundle under the
  profile `flight`. The api and the worker never import `pyarrow.flight` (a test starts
  both module trees and looks). The service has its own port (8815), its own TLS setting
  and its own limit on streams, and it is off unless someone starts it.

- **A Flight call is authenticated by an API token, on every call.** The header is
  `authorization: Bearer <token>`, as for REST. A server middleware factory checks it
  before any handler runs, with the code REST uses: `auth.api_tokens.authenticate` (keyed
  hash, the same answer for malformed, unknown, expired, revoked and disabled) and then
  `authz.authorize(principal with the token's grant, read, the token's workspace)`. A
  series is looked up in the token's workspace only; another workspace's series is
  `NotFound`, as a row that does not exist. Nothing of this is copied: the service imports
  it. Sessions and share links do not work here.

- **One event loop in one thread carries all async code of the service**
  (`flight.bridge.LoopThread`). gRPC calls each handler, and pulls each stream's
  generator, on a thread of its pool. Such a thread hands a coroutine to the loop with
  `asyncio.run_coroutine_threadsafe` and blocks on the result. The async engine is created
  for that loop and used on it only, because an engine's connections belong to the loop
  that opened them. The blocking reads of the Parquet cache and the composition of the
  corrected layer over the raw rows leave the loop for its executor (`asyncio.to_thread`,
  as everywhere else in the api), so a slow read or a large slice of one stream does not
  delay the token check of another. A `SystemExit` raised on the loop (the
  schema guard's exit code 3) is carried back to the calling thread, since an exit inside
  a task would end the loop's thread and leave the caller waiting. The main thread does not
  call pyarrow's blocking `serve()`: the server listens from the moment it is constructed,
  and the main thread waits for SIGINT or SIGTERM, which Python can only deliver to it
  while it runs Python code.

- **A stream holds one slice of time.** `do_get` cuts the window into slices that hold at
  most `TABAYYUN_FLIGHT_SLICE_ROWS` rows by the series' coverage records, reads one slice
  when the client has taken the batches of the one before (the generator is pulled by
  gRPC's flow control), and sends it in record batches of at most 65 536 rows. A slice is
  read exactly as the chart route reads a window (`series_chart.read_window`; for the
  corrected layer `corrections.read_composed` with the approved corrections of the version
  that was the highest when the stream opened, read once at the opening). Before each
  slice the stream asks whether the call was cancelled, so a client that is gone does not
  hold its slot while empty slices are scanned.

- **The run queue is partitioned by a hash of the workspace's id:**
  `runs.<crc32(id as 16 bytes) mod N>`, N from 1 to 16 (`TABAYYUN_RUN_PARTITIONS`). With
  N = 1 every name is as before. Every job the services defer to the run queue goes to
  its workspace's partition: runs, and the corrections, re-scorings, publications and
  repair flows that follow them.

- **`runs` in `TABAYYUN_WORKER_QUEUES` means the unpartitioned queue and all sixteen
  partitions, whatever N is.** A worker that names partitions (`runs.1,runs.3`) serves
  those and not `runs`.

- **A dead worker's jobs are put back by a periodic task, and each task says what its
  second execution does.** `tabayyun.requeue_stalled_jobs` runs every minute on the
  `maintenance` queue. It reads the stalled jobs and prunes the workers with
  Procrastinate's own functions and `TABAYYUN_WORKER_STALLED_AFTER_S`; the worker passes
  the same number as its `stalled_worker_timeout`, so that a worker that starts does not
  prune by Procrastinate's default of 30 seconds. It does not put a job back with
  Procrastinate's `retry_job`, which asks for the job's id and its status: two passes that
  overlap would put back an execution a live worker took in between. One conditional
  statement names the execution that was read (job, `doing`, worker, attempts) and writes
  what `procrastinate_retry_job_v2` (3.12.0) writes. The stale-run reaper (migration 0044)
  never fails a run whose job waits for recovery or for its restart: a job that is `todo`,
  or `doing` under a worker that is gone or has missed three heartbeats. An age counted
  from the run's start could not give that: a worker that dies late in a run leaves a run
  that is already old. A run is claimed by one conditional statement, so an execution that
  was stalled after it read the run cannot take a run another execution has finished. Jobs on one object carry that object's Procrastinate lock. A task
  that is not retried learns from its job's attempts that it runs a second time
  (`jobs.attempt`). Where a second computation could store something twice it does not
  compute: a correction still `proposed` and a repair-flow run still `running` end as
  failed with "worker lost".

## Alternatives considered

| Option | Pros | Cons | Why not now |
|---|---|---|---|
| Flight inside the ASGI api (a gRPC app mounted beside FastAPI, or a thread started by the api process) | one process to deploy; the api's engine, settings and middleware are there | uvicorn serves ASGI, and Flight's protocol is pyarrow's C++ gRPC server, which is not an ASGI app: "inside" could only mean a second server in a thread of the api process, on a second port anyway. Its streams run for minutes where a request runs for seconds, so one analyst's export would share the api's memory, its connection pool and its GIL with every browser. The api would import `pyarrow.flight` and open a port in every install, including those that never use it. gRPC needs HTTP/2 end to end with trailers; the bundle's Caddy site is tuned for the SPA, SSE and security headers, and an `h2c` upstream is another site block either way | a role of the same image costs one compose service, can be scaled, limited and firewalled on its own, and fails on its own |
| Flight in the worker | the worker already reads the cache and has no HTTP | the worker's job is the queue; a node that is busy with runs would serve streams badly, and a worker would open a listening port | the same reasons, and the worker must stay a process that only talks outwards |
| Authenticate Flight with the browser session, or Flight's own handshake (basic auth exchanged for a bearer token) | no new credential for a person at a notebook | a session is a cookie bound to a browser, an origin and a CSRF header, and its owner may be an org admin: a script would hold everything that person may do. A handshake needs passwords, which Tabayyun does not store (ADR-0006), or a second token store with its own expiry and revocation | an API token is the credential for programs that exists: one workspace, read or write, revocable, expiring, audited at issue. Any token that may read may use Flight |
| Share links as Flight tickets | a link already names one series and a window | a link is a secret in a URL meant to be opened by a person without an account, rate limited and counted as a view; as a ticket it would be an unauthenticated bulk export | shares have their own door (ADR-0020), and it stays the only one |
| Run each async call with `asyncio.run` on the handler's thread | no extra thread | a new loop per call cannot reuse the engine's pooled connections (they belong to another loop), so every call would open and close its own connections, or need an engine per thread | one loop keeps one pool, and the pool's size bounds the service's connections |
| A synchronous second database stack for Flight (psycopg directly, or SQLAlchemy sync sessions) | no bridge | the token lookup, row-level security context and `authorize()` would exist twice, and the second copy would be the one that drifts. The spec says to reuse the token code | the rule is one authorization path (ADR-0007) |
| Partition by org, or by a hash of the run or the series | org: one tenant's work stays together; run: perfectly even | by run, a workspace's backlog is spread over every partition, which is exactly what partitions are to prevent. By org, a deployment with one org (most on-premises installs) has one partition whatever N is. The id of a series is not known when a dataset run is queued | the workspace is the unit that has datasets, suites and schedules, and the unit an operator thinks in when one team's backfill is in the way |
| Partition by a hash that Python computes for itself (`hash(uuid)`), or a table that assigns workspaces to partitions | a table could pin a named workspace and give it weight | Python's `hash` of a string differs per process; of a UUID it is stable but not specified. A table needs a migration, an admin surface and a rule for workspaces without a row | crc32 of the 16 bytes is stable across processes, releases and languages, and an operator can compute it. Pinning and weights are out of scope of spec 091 |
| `runs` means only the unpartitioned queue once N > 1 (a worker names every partition it serves) | the setting says exactly what is served | an install that raises N from 1 with the bundle's default (`runs,maintenance,mail,fetch`) would queue every new run on a partition nobody serves, and one that lowers N would strand the jobs of the partitions that went away | `runs` as "all of them, whatever N is" makes the default safe in both directions; naming partitions is the explicit act. A worker then listens on 17 channels instead of one, which costs nothing measurable |
| Requeue by how long a job has been running | no heartbeat needed | a run of a large dataset is long by design; any limit either kills healthy runs or waits hours for dead ones. Procrastinate deprecates this form | the heartbeat says whether the worker lives, which is the question |
| Always restart every task from the beginning after a requeue | one rule | a correction writes its rows to a layer of the cache before it is stored, and the cache keeps rows a second write does not replace; a repair flow approves corrections step by step, and the steps run again would lay new versions over them | "worker lost" on these two is a visible, harmless end: the user proposes again, the flow fires again |

## Consequences

- A new package `tabayyun.flight` and a third role of the image. `pyarrow.flight` is in
  the wheel the api already depends on; no dependency is added.
- The Flight service holds database connections (its pool, as the api's:
  `TABAYYUN_DB_POOL_SIZE`) and one slice per stream in memory:
  `TABAYYUN_FLIGHT_MAX_STREAMS` × `TABAYYUN_FLIGHT_SLICE_ROWS` rows of 17 bytes, plus what
  the cache reader needs. The slice is sized from the coverage, which spreads the rows of
  a write evenly over its range: a slice over a dense burst holds more, and is logged
  (`flight.slice_larger`). The limit is a target, not a bound; a bound needs a reader in
  the core that stops at a row count.
- The token is checked once per call. A `do_get` is one call: a token revoked while its
  stream runs still gets the rest of that stream.
- The service does not count failed tokens per address as the REST API does (spec 087).
  Behind a proxy every client has the proxy's address, so the count would lock all clients
  out together, and a token has 256 random bits. The port should be reachable from the
  clients' networks only.
- pyarrow has error classes for `Unauthenticated` and `Unavailable` but none for
  `NotFound` and `InvalidArgument`: it sends `ArrowKeyError` and `ArrowInvalid` as those
  statuses, with the Python traceback of the raise as the status detail. The server raises
  them outside any `except` block, so the detail names a line of `flight/server.py` and no
  cause. Errors of the database and the cache become `Unavailable` with a fixed text; an
  error nobody foresaw reaches the client as pyarrow sends it, with its traceback.
- Production refuses plaintext Flight unless `TABAYYUN_FLIGHT_ALLOW_PLAINTEXT=true`, which
  an operator sets when a proxy terminates TLS. The service cannot verify that the proxy
  exists.
- The api and every worker must be given the same `TABAYYUN_RUN_PARTITIONS`. Nothing
  checks it: an api with 4 and a worker fleet that names partitions for 2 leaves `runs.2`
  and `runs.3` unserved, which `queue.unserved` reports after
  `TABAYYUN_QUEUE_UNSERVED_AFTER_S`. That warning goes by the age of the oldest job alone,
  so a queue that is served and overloaded is named too.
- The number of partitions is read from the process's settings where a job is deferred
  (`jobs.partitions`), not passed through every service call.
- Jobs on one object are ordered by its lock. A job in `doing` under a dead worker holds
  its lock until the recovery puts it back: later jobs on that object wait up to
  `TABAYYUN_WORKER_STALLED_AFTER_S` plus a minute.
- A worker whose heartbeat stops while it lives (its node cut off from the database for
  longer than the limit) has its jobs given to another node while it may still work on
  them. The lock does not prevent this: the job that is put back is the same job. Results
  are stored once where a claim decides it: a run completes only from `running`, a
  publication is written under its row's lock and only while `queued`, and
  `publish_correction` reads and makes its publications under the correction's row lock in
  every execution, so whichever execution comes second, in either order, finds the other's
  rows and makes none again. Not everything is
  single: two executions of one fetch both write the samples they read (the cache keeps the
  later write of a timestamp, and the values are the source's), a re-scoring stores one
  more score row, and an email can go out twice. The work is done twice in every case.
- `jobs.requeued` names the dead worker by Procrastinate's id, not by a name: the worker
  table has none. Every line a job writes carries `worker_id` and `node`, which is how the
  id leads to a node.
- Emails are at-least-once across a requeue: a job that died between the SMTP send and the
  record of it sends again.

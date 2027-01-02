# Spec 091 — Multi-node workers, queue partitions and an Arrow Flight option

Sprint 20, story S20-3. Depends on: 006 (cache store, local or S3), 010 (job queue),
046 (the `plugins` queue and its worker), 055 (logs), 077 (API tokens).
Packages: `api`, `deploy`, `docs`.

## Goal

A deployment can run its job workers on more than one node: the nodes share the queues, no
job runs twice, and the jobs of a node that died are taken up by the others. The run queue
can be split into partitions by workspace, so that an operator gives nodes to partitions and
one workspace's backlog does not hold back every other. As an option, a Flight service
streams a series' samples as Arrow record batches to clients that read much data.

## User story

As an operator of a large deployment I want to add worker nodes and decide which node serves
which part of the run queue, and I want my analysts to pull a year of a series into their
own tools without paging through JSON.

## Interface

### Workers on several nodes

- **Node name.** `TABAYYUN_NODE_NAME` (default: the host name; at most 63 characters of
  letters, digits, `.`, `_`, `-`) names the worker in Procrastinate (`worker_name`) and is
  the field `node` of every log line of the worker (spec 055).
  *Edited during implementation:* a host name that is no node name (other characters, or
  longer than 63) is made one for the default (`-` for each such character, cut to 63); a
  name that is set and does not fit is refused. The Flight service writes `node` too.
- **No job twice.** Procrastinate hands a job to one worker (`FOR UPDATE SKIP LOCKED`); this
  spec adds the test that proves it for two workers on one queue, and gives every job that
  works on one run, fetch, publication or baseline a Procrastinate `lock` of that object
  (`run:<id>`, …), so that a job put back by the recovery below never runs beside its first
  execution.
  *Edited during implementation:* the locks are `run:<id>` (`run_checks`),
  `correction:<id>` (`apply_repair`, and `publish_correction` after it),
  `publication:<id>` (`publish_series`), `flow_run:<id>` (`run_repair_flow`) and
  `rescore:<series id>` (`rescore_corrected`). Fetch, check and ingest jobs keep the lock
  they had, `source:<source id>`, which is the wider one (one job per source), and baseline
  jobs keep `baselines`; a job has one lock. Mail jobs, alert deliveries and
  `generate_report` get none: their own rows decide (see the table below), and spec 048
  chose no lock for reports. Reason for the correction to the sentence above: a lock orders
  the *jobs* on one object. A job that is put back is the same job as its first execution,
  so the lock cannot keep it from a first execution that still runs on a worker which only
  seemed dead; what keeps the results single is each task's own claim (the table below, and
  ADR-0038, consequences).
- **Recovery.** Workers send Procrastinate's heartbeat. A periodic task on the
  `maintenance` queue, `tabayyun.requeue_stalled_jobs` (every minute), puts back every job
  in state `doing` whose worker has sent no heartbeat for `TABAYYUN_WORKER_STALLED_AFTER_S`
  (default 120, from 30 to 3600), and prunes the dead workers. It logs `jobs.requeued` with
  the task, the queue, the job id and the dead worker's name. Every task must stand being
  run again: the implementation checks each task and records in this spec what a second
  execution does (nothing for a finished object; a restart from the beginning for one that
  was under way), and fixes a task that does not.
  *Edited during implementation:* `jobs.requeued` names the dead worker by `worker_id`,
  Procrastinate's id of it, not by a name: Procrastinate's worker table holds an id and a
  heartbeat and nothing else. Every line a job writes now carries `worker_id` beside
  `node`, so the id leads to the node in the logs. The worker is started with the same
  number as its `stalled_worker_timeout`, because a starting worker prunes stalled workers
  itself and Procrastinate's default for that is 30 seconds; a job whose worker row is
  already gone is put back whatever the limit. Heartbeats go out every 10 seconds.
  A job is not put back with `retry_job`, which asks for the job's id and its status only:
  when two passes overlap, the second would put back an execution that a live worker has
  taken in between. One conditional statement puts back the execution that was read (the
  same job, still `doing`, the same worker, the same attempts) and writes what
  `procrastinate_retry_job_v2` of Procrastinate 3.12.0 writes; when it matches no row the
  job is left alone and `jobs.requeue_skipped` is logged.

  **What a second execution of each task does** (*added during implementation*). A job
  runs a second time when the recovery put it back; a task learns that from its job's
  attempts (`jobs.attempt.again()`). "Changed" marks the tasks that did not stand being run
  again and were fixed.

  | Task | Its object is finished | Its object was under way | |
  |---|---|---|---|
  | `run_checks` | nothing (`run.skipped`) | the run, left `running`, is executed from the beginning (`run.restarted`); a run stores its results only in the transaction that completes it, so nothing is stored twice. The claim is one conditional statement (`queued`, or `running` too for a job that was put back), so an execution that was stalled after it read the run cannot set a finished run back to `running`. The reaper (`reap_stale_runs`, migration 0044) fails a run `running` for 30 minutes as before, but never one whose job (lock `run:<id>`) waits for recovery or for its restart: `todo`, `doing` under a worker that is gone or has missed three heartbeats (30 s), or `doing` again after it was put back and taken less than 30 minutes ago (the moment before the restart resets the run's start). A run whose job a worker with a fresh heartbeat holds, and a run without such a job, are failed by age as before | changed: it was skipped and failed by the reaper after 30 minutes |
  | `fetch_window` | nothing (`fetch.skipped`) | the fetch, left `running`, is planned again from the coverage and goes on where the last recorded write ended | changed: it stayed `running` for ever |
  | `check_source` | nothing | the check, search or metadata import, left `running`, is done again from the beginning | changed: as above |
  | `ingest_source` | nothing | the scan, left `running`, is done again; files the dead worker read are known and skipped, and what it recorded for them under this fetch (ingested, or failed and why) is part of the result and the outcome, so a file that failed before the worker died still makes the scan `partial`. Such a file is listed and not counted as `known` as well; one this execution never met (gone from the folder) was never counted | changed: as above; and without the dead worker's outcomes a resumed scan could end `succeeded` over a failed file |
  | `profile_series` | the baseline is computed again and stored only if it differs from the current version | the same | |
  | `apply_repair` | nothing (the correction is not `proposed`) | the correction, still `proposed`, ends as `failed` with "the worker was lost while this was computed; propose it again". Not a restart: the first execution may have written rows to the version's layer, and the cache keeps rows that a second write does not replace | changed: it would have been computed a second time over the first write |
  | `rescore_corrected` | the series is scored again and one more `scores` row with the same numbers is stored (the job has no row of its own that says it is done); nothing when an approval came in between | the same, from the beginning; nothing had been stored | |
  | `publish_correction` | nothing: every target has its publication of this correction | the publications the dead worker left `queued` are done now, and a target without one gets one. The correction's row is locked while publications are made, and every execution reads the publications that exist under that lock: one that runs while another's transaction is open waits for its commit, and a target that has a publication of this correction gets no second one, whichever execution commits first. Only an execution that runs again finishes those left `queued` | changed: every target got a second publication, and the queued ones stayed queued |
  | `publish_series` | nothing (the publication is not `queued`) | the publication, still `queued`, is done from the beginning: the file is replaced, the table's rows are replaced in one transaction, a historian's values are written again | |
  | `run_repair_flow` | nothing (the run is not `running`) | the run, still `running`, ends as `failed` with `worker lost`. Not a restart: the first execution may have approved corrections, and the steps run again would lay new ones over them. What it approved stays; the next firing makes the next run | changed: it would have run every step again |
  | `generate_report` | nothing (one issue per window) | the issue is made; the first execution stored none | |
  | `send_invitation_email` | nothing (the email is not `queued`) | the email is sent. If the worker died between the SMTP send and the record of it, it is sent twice | changed: a job run again after the send was recorded sent the email again |
  | `send_report_email` | nothing (the issue's email is not `queued`) | as the invitation: sent, twice in that one case | |
  | `deliver_alert` | nothing | a notification left `sending` is not taken (another worker may have it); `requeue_stuck_alerts` puts it back after 10 minutes, as before this spec, and it is then delivered, twice if the worker died after the send | |
  | the periodic tasks (`requeue_stalled_jobs`, `reap_stale_runs`, `prune_rate_limits`, `poll_sources`, `run_due_suites`, `run_due_reports`, `run_due_repair_flows`, `reopen_expired_mutes`, `expire_shares`, `refresh_baselines`, `prune_source_fetches`, `requeue_stuck_alerts`, `suggest_thresholds`, `purge_audit_events`, `licence_expiring`) | one more tick: each claims what is due under a lock, so a second tick finds nothing that the first one did | the tick runs again and does what is due then; what the dead tick had claimed and not finished is not repeated by it and waits for its own next due time. `purge_audit_events` claims nothing: the purge of the org the worker died in rolled back with its `audit.purged` event, and the tick that runs again purges that org and those after it. `licence_expiring` (spec 095) writes one log line and nothing else, so a second tick writes the line again | |

  Known and left as it is: fetches that a dataset run makes inside its own job are rows
  without a job; when the worker dies they stay `running`, and the restarted run makes its
  own.
- **Shared cache.** Nodes must see the same Parquet cache: `TABAYYUN_CACHE_URL` is `s3://…`
  or a path on a volume all nodes mount. A worker cannot tell the two apart from a private
  folder; the deployment guide says so, and the worker logs `cache_url`'s scheme and the
  node name at start.

### Queue partitions

- `TABAYYUN_RUN_PARTITIONS` (default 1, from 1 to 16) on the api and the workers. With 1
  nothing changes. With N > 1 a run of workspace W is enqueued on `runs.<k>`,
  `k = crc32(W's id as 16 bytes) mod N`; a run with a plugin check still goes to `plugins`.
  Re-scorings and repair flows that follow a run use the same partition.
  *Edited during implementation:* every job the services defer to the run queue goes to
  the workspace's partition, so also `apply_repair`, `publish_correction` and
  `publish_series`. Left on `runs` they would never run in a deployment whose workers all
  name partitions, since such a worker does not serve `runs`. The number of partitions is
  read from the process's settings where a job is deferred (`jobs.partitions.run_queue`).
- `TABAYYUN_WORKER_QUEUES` accepts, beside the names it knows, `runs.<k>` for k from 0 to
  15. The name `runs` means the unpartitioned queue and every partition (`runs`, `runs.0` …
  `runs.15`), whatever N is, so that a worker that serves `runs` never leaves a job behind
  when N changes. A worker that names partitions serves those and not `runs`.
- A partition nobody serves keeps its jobs queued. Procrastinate does not record which
  queues a worker serves, so the periodic task above warns on age alone: `queue.unserved`
  with `queue` and `oldest_s` for a queue whose oldest job in state `todo` (and due) has
  waited more than `TABAYYUN_QUEUE_UNSERVED_AFTER_S` (default 900).
  *Edited during implementation:* the setting takes 60 to 86 400. A job waits since it last
  came to `todo` (deferred, or put back for a retry), or since it became due. A job that
  waits behind a running job holding its lock is not counted: it waits for that job, not
  for a worker (the baseline jobs share one lock and would otherwise name `maintenance`
  every hour). A queue that is served but overloaded for that long is named too.
- The partition of a workspace is shown nowhere in the web; `GET /api/admin/queues` is out
  of scope.

### Arrow Flight service (optional)

- A process of its own: `TABAYYUN_ROLE=flight` (`python -m tabayyun.flight`), the same image
  as the api. It listens on `TABAYYUN_FLIGHT_HOST` (default `0.0.0.0`) and
  `TABAYYUN_FLIGHT_PORT` (default 8815). With `TABAYYUN_FLIGHT_TLS_CERT` and
  `TABAYYUN_FLIGHT_TLS_KEY` (paths to PEM files) it serves TLS. Without them it serves
  plaintext, which production refuses unless `TABAYYUN_FLIGHT_ALLOW_PLAINTEXT=true` (a
  proxy in front terminates TLS). It refuses to start on a schema that is not at head.
  *Edited during implementation:* the certificate and the key are set together or not at
  all (one alone is refused in every environment). In production the service also refuses
  to start without `TABAYYUN_SESSION_SECRET`, under which the tokens are hashed, and with
  a placeholder database URL. It stops on SIGINT and SIGTERM.
- **Authentication:** an API token (spec 077) as `authorization: Bearer <token>` on every
  call. The token is checked on every call as the REST API checks it (revoked, expired,
  scope); any token that may read may use Flight. No token, or one that is refused:
  `Unauthenticated`. Sessions and share links do not work here.
- **`do_get(ticket)`:** the ticket is JSON, `{"series_id": "<uuid>", "from": <ns>, "to":
  <ns>, "layer": "raw"}`. `from` and `to` are optional (default: the series' whole extent);
  `layer` is `raw` (default) or `corrected` (the current corrected layer, ADR-0010). The
  answer is a stream of record batches with the schema `ts: timestamp[ns, UTC]`, `value:
  float64`, `quality: uint8`, in time order, each of at most 65 536 rows. The service reads
  the window in slices of time so that it never holds more than
  `TABAYYUN_FLIGHT_SLICE_ROWS` (default 1 000 000) rows. A series of another workspace or
  an unknown one: `NotFound`. A ticket that is not this JSON, or `from >= to`:
  `InvalidArgument`.
  *Edited during implementation:*
  - "Never holds more than `TABAYYUN_FLIGHT_SLICE_ROWS` rows" cannot be kept exactly: the
    cache reads a time range and has no read that stops at a row count. The slices hold at
    most that many rows *by the series' coverage records*, which spread the rows of a write
    evenly over its time range; a slice over a dense burst holds more, is streamed all the
    same and is logged as `flight.slice_larger`. A bound needs a reader in the core that
    stops at a count (follow-up). The setting takes 1000 to 50 000 000.
  - "Not this JSON" includes a field the ticket does not have, a `from` or `to` that is no
    integer of nanoseconds in the 64-bit range, and a ticket over 1024 bytes. A `null`
    field counts as left out.
  - With only one of `from` and `to`, the other is that end of the extent; when no instant
    is left (a `from` after the extent's end), the stream is empty, as it is for a series
    the cache holds nothing of. The extent is the raw layer's coverage for both layers, as
    for charts.
  - `corrected` reads the highest version approved when the stream opens, for the whole
    stream: the approved corrections that touch the window are read once, at the opening,
    and every slice is built from that list, so an approval that comes while the stream
    runs is in none of its slices. For a series without an approved correction it is the
    raw rows.
  - `from == to` is refused as `from >= to`, except at the core's end of time
    (`from == to == 9223372036854775807`), which as a range end is included: that window is
    the one instant, and a sample there is streamed.
  - A stream whose client has gone away ends before its next slice is read (the call's
    cancellation is asked before each read) and gives its slot back.
  - A valid token whose service account has no role in the workspace any more is
    `Unauthenticated`, like every other token that may not read.
  - The token is checked once per call; a `do_get` is one call, so a token revoked while
    its stream runs still gets the rest of that stream.
  - Failed tokens are not limited per address as in the REST API (spec 087): behind a
    proxy all clients share the proxy's address (ADR-0038).
  - pyarrow sends `NotFound` and `InvalidArgument` with the traceback of the server's
    `raise` as the status detail; the server raises them where that names one line of its
    own and no cause (ADR-0038).
- **`get_flight_info(descriptor)`:** a path descriptor of one element, the series id.
  Returns the schema, one endpoint with the ticket of the whole extent, and `total_records`
  −1 (not counted).
  *Edited during implementation:* that ticket is `{"series_id": "<uuid>", "layer": "raw"}`
  without `from` and `to`, which `do_get` reads as the whole extent at the time of the
  read; the endpoint names no location (the service the client is connected to). Any other
  descriptor (a command, a path of another length, no UUID) is `InvalidArgument`; a series
  that is not the caller's is `NotFound`.
- **`list_flights`, `do_put`, `do_exchange`, `do_action`:** `Unimplemented`.
- **Limits:** at most `TABAYYUN_FLIGHT_MAX_STREAMS` (default 8) streams at a time; a call
  beyond that gets `Unavailable`. Each call logs `flight.get` with the token's id, the
  series, the window, the rows sent and the duration.
  *Edited during implementation:* `Unavailable` is also the answer when the cache or the
  database cannot be read. `flight.get` is written when the stream ends, with an `outcome` (`ok`,
  `cancelled` when the client went away, or the refusal); a refused token writes
  `flight.rejected` with the reason and never the token.
- **Deployment:** `deploy/compose.yaml` gets a `flight` service under the profile `flight`,
  and the Caddyfile is not changed (gRPC is published on its own port; the guide shows both
  TLS in the service and h2c behind a proxy).

## Behaviour

1. Two workers on the queue `runs` and 40 jobs: every job is executed exactly once.
2. A job whose worker stops sending heartbeats is back in `todo` within
   `TABAYYUN_WORKER_STALLED_AFTER_S` plus one minute, and another worker runs it.
3. A run job that is executed again for a run that is finished changes nothing.
4. With `TABAYYUN_RUN_PARTITIONS=1` every queue name and every enqueue is as before.
5. With 4 partitions the runs of one workspace always land on the same `runs.<k>`, and a
   worker with `TABAYYUN_WORKER_QUEUES=runs` serves all of them.
6. The Flight service streams exactly the samples the chart route's raw read returns for
   the same window, in order.
7. The Flight service is off unless its process is started; the api and the worker do not
   import `pyarrow.flight`.

## Acceptance criteria

- [x] Two workers share a queue without a duplicate execution (database test).
- [x] A stalled job is put back and its dead worker pruned (database test); the spec lists
      what a second execution of each task does.
- [x] Jobs on one object carry a lock of that object.
- [x] `TABAYYUN_NODE_NAME` names the worker and is in its log lines.
- [x] `TABAYYUN_RUN_PARTITIONS` routes runs by workspace; `TABAYYUN_WORKER_QUEUES`
      accepts partitions, and `runs` covers all of them; with 1 partition nothing changes.
- [x] `python -m tabayyun.flight` streams a series over Flight to a client with a valid
      token (test with a server on a local port) and refuses a missing, revoked or foreign
      token and a series of another workspace.
- [x] Production refuses plaintext Flight without the explicit setting.
- [x] Compose profile `flight`, deployment guide (multi-node, shared cache, partitions,
      Flight), architecture document and ADR-0038.
- [x] `make lint` and `make test` pass.

## Test cases

- Settings: node name validation; partitions 0 and 17 refused; `runs.16` refused;
  `served_queues` for `runs`, for `runs.1,runs.3`, for unset.
- Partition of a workspace is stable and within range; distribution over 1000 ids uses
  every partition.
- Two Procrastinate workers in one test process on one queue; a counter table records
  executions.
- A job set to `doing` under a worker row with an old heartbeat is requeued by the task.
- Flight: whole extent, a window, the corrected layer, more rows than one slice, an empty
  window (schema, no batch), bad ticket, bad token, foreign series, too many streams.

## Out of scope

- A view of nodes and queues in the web, and `GET /api/admin/queues`.
- Pinning a named workspace to a partition, and weights.
- Flight SQL, `do_put` (ingest over Flight), group or dataset tickets.
- Autoscaling (the Helm chart's HPA is its own story).

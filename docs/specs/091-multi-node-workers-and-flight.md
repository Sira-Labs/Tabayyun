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
- **No job twice.** Procrastinate hands a job to one worker (`FOR UPDATE SKIP LOCKED`); this
  spec adds the test that proves it for two workers on one queue, and gives every job that
  works on one run, fetch, publication or baseline a Procrastinate `lock` of that object
  (`run:<id>`, …), so that a job put back by the recovery below never runs beside its first
  execution.
- **Recovery.** Workers send Procrastinate's heartbeat. A periodic task on the
  `maintenance` queue, `tabayyun.requeue_stalled_jobs` (every minute), puts back every job
  in state `doing` whose worker has sent no heartbeat for `TABAYYUN_WORKER_STALLED_AFTER_S`
  (default 120, from 30 to 3600), and prunes the dead workers. It logs `jobs.requeued` with
  the task, the queue, the job id and the dead worker's name. Every task must stand being
  run again: the implementation checks each task and records in this spec what a second
  execution does (nothing for a finished object; a restart from the beginning for one that
  was under way), and fixes a task that does not.
- **Shared cache.** Nodes must see the same Parquet cache: `TABAYYUN_CACHE_URL` is `s3://…`
  or a path on a volume all nodes mount. A worker cannot tell the two apart from a private
  folder; the deployment guide says so, and the worker logs `cache_url`'s scheme and the
  node name at start.

### Queue partitions

- `TABAYYUN_RUN_PARTITIONS` (default 1, from 1 to 16) on the api and the workers. With 1
  nothing changes. With N > 1 a run of workspace W is enqueued on `runs.<k>`,
  `k = crc32(W's id as 16 bytes) mod N`; a run with a plugin check still goes to `plugins`.
  Re-scorings and repair flows that follow a run use the same partition.
- `TABAYYUN_WORKER_QUEUES` accepts, beside the names it knows, `runs.<k>` for k from 0 to
  15. The name `runs` means the unpartitioned queue and every partition (`runs`, `runs.0` …
  `runs.15`), whatever N is, so that a worker that serves `runs` never leaves a job behind
  when N changes. A worker that names partitions serves those and not `runs`.
- A partition nobody serves keeps its jobs queued. Procrastinate does not record which
  queues a worker serves, so the periodic task above warns on age alone: `queue.unserved`
  with `queue` and `oldest_s` for a queue whose oldest job in state `todo` (and due) has
  waited more than `TABAYYUN_QUEUE_UNSERVED_AFTER_S` (default 900).
- The partition of a workspace is shown nowhere in the web; `GET /api/admin/queues` is out
  of scope.

### Arrow Flight service (optional)

- A process of its own: `TABAYYUN_ROLE=flight` (`python -m tabayyun.flight`), the same image
  as the api. It listens on `TABAYYUN_FLIGHT_HOST` (default `0.0.0.0`) and
  `TABAYYUN_FLIGHT_PORT` (default 8815). With `TABAYYUN_FLIGHT_TLS_CERT` and
  `TABAYYUN_FLIGHT_TLS_KEY` (paths to PEM files) it serves TLS. Without them it serves
  plaintext, which production refuses unless `TABAYYUN_FLIGHT_ALLOW_PLAINTEXT=true` (a
  proxy in front terminates TLS). It refuses to start on a schema that is not at head.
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
- **`get_flight_info(descriptor)`:** a path descriptor of one element, the series id.
  Returns the schema, one endpoint with the ticket of the whole extent, and `total_records`
  −1 (not counted).
- **`list_flights`, `do_put`, `do_exchange`, `do_action`:** `Unimplemented`.
- **Limits:** at most `TABAYYUN_FLIGHT_MAX_STREAMS` (default 8) streams at a time; a call
  beyond that gets `Unavailable`. Each call logs `flight.get` with the token's id, the
  series, the window, the rows sent and the duration.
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

- [ ] Two workers share a queue without a duplicate execution (database test).
- [ ] A stalled job is put back and its dead worker pruned (database test); the spec lists
      what a second execution of each task does.
- [ ] Jobs on one object carry a lock of that object.
- [ ] `TABAYYUN_NODE_NAME` names the worker and is in its log lines.
- [ ] `TABAYYUN_RUN_PARTITIONS` routes runs by workspace; `TABAYYUN_WORKER_QUEUES`
      accepts partitions, and `runs` covers all of them; with 1 partition nothing changes.
- [ ] `python -m tabayyun.flight` streams a series over Flight to a client with a valid
      token (test with a server on a local port) and refuses a missing, revoked or foreign
      token and a series of another workspace.
- [ ] Production refuses plaintext Flight without the explicit setting.
- [ ] Compose profile `flight`, deployment guide (multi-node, shared cache, partitions,
      Flight), architecture document and ADR-0038.
- [ ] `make lint` and `make test` pass.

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

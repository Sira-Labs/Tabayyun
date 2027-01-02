# System architecture

Decisions are recorded in `docs/adr/`. This document is the map. Research backing is in
`docs/research/03-frontend-auth-security.md` and `docs/research/04-backend-core-stack.md`.

## Overview

```mermaid
flowchart TB
    subgraph client["Browser / PWA"]
        spa["Vite + React 19 SPA<br/>TanStack Router / Query · Tailwind CSS<br/>uPlot (time series)"]
    end

    proxy["Caddy / nginx<br/>TLS · static files · security headers · rate limit"]

    subgraph external["External systems"]
        idp["Identity: Keycloak (or Zitadel)<br/>Google · Entra · SAML · passkeys"]
        sources["Sources: PI Web API · OPC UA · Parquet / CSV<br/>ClickHouse · Cognite Data Fusion · AWS IoT SiteWise<br/>SQL / ODBC · MQTT / Sparkplug · Modbus / SunSpec<br/>Kafka · IEC 60870-5-104"]
    end

    analyst["Analyst's tools<br/>pandas · Polars · DuckDB · Spark"]

    subgraph apiapp["tabayyun-api (Python 3.12, FastAPI, SQLAlchemy 2 async, Pydantic v2)"]
        rest["REST / OpenAPI · SSE · admin · share links<br/>auth (OIDC BFF) · authorize()"]
        worker["Procrastinate worker(s), on one or more nodes<br/>upload and dataset runs · connectors · scheduler<br/>plugin host on the plugins queue<br/>(sandboxed child process per plugin)"]
        flight["Arrow Flight service (optional, own process)<br/>do_get of one series · API token on every call"]
        core["tabayyun_core (Rust, PyO3 wheel, Arrow at the boundary)<br/>check kernels and cross-series checks (ADR-0015)<br/>profiling · scoring · M4 · Parquet cache"]
    end

    subgraph storage["Storage"]
        pg[("PostgreSQL 17 + TimescaleDB<br/>metadata · RBAC · audit<br/>findings, metrics, scores (hypertables)<br/>job queue")]
        cache[("Parquet cache<br/>local disk or S3 (RustFS)<br/>layer / source / bucket / year / month<br/>raw observations, immutable")]
    end

    spa -- "HTTPS (cookie session)" --> proxy
    proxy -. "SSE live updates" .-> spa
    proxy --> rest
    rest -- "OIDC" --> idp
    rest -- "runs, findings, admin" --> pg
    rest -- "charts, checks" --> core
    pg -- "jobs (LISTEN / NOTIFY)" --> worker
    worker -- "results" --> pg
    sources -- "connectors, Arrow batches" --> worker
    worker --> core
    core <-- "read / write" --> cache
    analyst -- "gRPC (TLS), Bearer API token" --> flight
    flight -- "token, series, coverage" --> pg
    flight -- "read, slice by slice" --> core
```

The api image runs as one of three roles (`TABAYYUN_ROLE`): `api`, `worker` and `flight`.
Workers on several nodes share the queues in Postgres and one Parquet cache; the Flight
service is off unless its process is started (spec 091, "Workers on several nodes, queue
partitions and Flight" below).


## Components

### 1. `tabayyun_core` (Rust)

| Module | Responsibility |
|---|---|
| `frame` | `SeriesFrame` type: `Vec`-backed ts (ns, UTC), values, quality and optional ingest times plus metadata; conversion from and to Arrow record batches at the boundary; sorting and de-duplication. |
| `profile` | Per-series profile: sampling interval (mode of IAT), value stats (robust), unique-value count, resolution, quality-flag mix, seasonal strength (`seasonal`), autocorrelation. Profiles are the *baseline* for adaptive thresholds. A series with operating modes also gets the profile of its running and of its idle samples (`by_mode`, spec 090). |
| `modes` | Operating modes of a series (spec 090, ADR-0037): `Modes::segment` turns the definition in `SeriesMeta.operating_modes` (idle by a threshold on the series' own value, maintenance by listed windows) and a frame into the frame's idle and maintenance windows; everything else is running. The registry segments once per series: the mode-aware checks get the frame with every sample that is not running as NaN and the running profile, every finding gets `evidence.mode`, and the run gets the metrics `idle_fraction` and `maintenance_fraction`. |
| `checks` | One module per check; each implements `Check::run(&SeriesFrame, &CheckContext) -> CheckOutput` (findings, metrics, skips) as a pure kernel (ADR-0015); cross-series checks implement `CrossCheck` over a series group (spec 008). Registry maps `check_id` to implementation. |
| `score` | Dimension and overall scores from findings; versioned by `method_version`. |
| `repair` | Repair operations over `SeriesFrame`s: drop/mask, clamp, linear and seasonal interpolation, like-day estimation, Kalman smoothing, clear-sky and power-curve estimation, resample/align, offset/scale correction; each returns the new values plus a lineage frame. |
| `downsample` | M4 and MinMaxLTTB for chart endpoints. |
| `cache` | Parquet cache on local disk or S3-compatible storage through `object_store`: layout, writer (append-only, sorted row groups, zstd), reader (pruning by series and time). Spec 006. |
| `py` | PyO3 bindings. Accepts and returns Arrow C stream capsules; releases the GIL for compute; converts Rust errors into typed Python exceptions. |
| `cli` | `tabayyun-core` binary for offline batch runs and benchmarks (no Python needed). `tabayyun bench run` profiles, checks and scores many synthetic series, one at a time per thread (ADR-0027), and prints the time per stage and the projection for 100 000 series on 8 cores (spec 050, `docs/performance.md`). |
| `benches` | Criterion benchmarks of the kernels (`cargo bench -p tabayyun-core`): one per built-in check, taken from the registry, plus profile, score, normalisation, M4, alignment and the cache's encode and decode. CI compiles them and does not run them; a test fails when a check is neither benchmarked nor listed with a reason. |

Rules: no I/O in `checks`; every check has synthetic-data unit tests; the repair kernels also
have property tests; every kernel (profile, score, downsample, align, the cache codec and every
built-in check) has a criterion benchmark (spec 050). The target of ADR-0027 is that a run
holds one series (or one group) per worker at a time, never a dataset. The kernels and
`tabayyun bench run` work that way; the API's dataset run does not yet: it reads all series
of the dataset before the checks start, so its memory grows with the dataset (open in
`TASKS.md`).

### 2. `tabayyun-api` (Python)

The table names areas of the API. The code is in `routers/` (HTTP routes), `services/`
(logic called by the routers and jobs) and `db/` (models, RLS), with `auth/`, `authz/`,
`connectors/`, `alerts/`, `plugins/`, `licence/` and `jobs/` as packages of their own.

| Package | Responsibility |
|---|---|
| `auth` | OIDC Authorization Code + PKCE client against the IdP, server-side session store, `__Host-` cookie, CSRF header check, back-channel logout. API tokens (spec 087, ADR-0034, `auth/api_tokens.py`): a request with `Authorization: Bearer` is a token request and nothing else; the token is looked up by keyed hash before any org is known, every unusable one gets the same 401, and failures are limited per address. |
| `authz` | `authorize(principal, action, resource)`, `visible_ids(principal, resource_type)`, role hierarchy, RLS context (`SET LOCAL app.org_id`). Share resolution (`authz/shares.py`: who reads through a link or a grant, and in which locked scope) stands beside `authorize()`, not inside it (ADR-0020). A principal that came with an API token carries a grant (one workspace, viewer or editor), which `authorize()` holds it to; `token_gate`, a dependency of the whole app, refuses a token on every route that is not authorised through a `require()` open to tokens (ADR-0034). |
| `orgs`, `workspaces`, `members`, `teams`, `invitations` | Tenant model and admin panel APIs. |
| `sources`, `series`, `datasets` | Connector configuration, series catalogue, metadata import (PI AF, OPC UA address space, CSV). |
| `connectors` | Plugin-style connector framework; each connector yields Arrow batches; runs in the job worker, never in the request path. Built in: `synthetic` (spec 021), `pi_web_api` (spec 022), `opc_ua` (spec 023, asyncua per ADR-0018), `csv_dir` (spec 026), and `clickhouse`, `cognite` and `sitewise` (spec 092), with point search and metadata import as worker jobs. The connectors to systems with an HTTP API use `httpx` through the network policy and no vendor SDK (ADR-0039, "Connectors to HTTP systems" below). Every connector has to pass one contract (`api/tests/connector_contract.py`): the batch schema, the window's bounds, time order, point failures, which errors are retryable, pages, the network policy and credentials that stay out of messages. |
| `checks`, `suites`, `runs`, `findings`, `scores` | Check registry (built-in from core + plugin manifests), suite scheduling, run execution, results persistence. A suite's check can carry rules per series, and the suite has a YAML form that parameterises checks without defining any (spec 047, tier 1 of ADR-0009; `docs/suites-yaml.md`). Asset types (spec 089, ADR-0036) carry thresholds for the series of one kind across suites: `services/suite_rules.py` resolves each parameter of a check on a series from the matching rule, the suite's check, the series' asset type and the core, in that order, without I/O; a run stores the asset types' values it was created with in `runs.checks[].templates`, and a re-scoring resolves from there. `GET /api/suites/{id}/thresholds?series_id=` names the source of every value. |
| `alerts` | Rules, channels (email, webhook, Slack/Teams), throttling. |
| `reports` | Quality reports (spec 048): the overview of the last full days, made on request or on a schedule and stored as an issue that does not change; the issue as a page, as PDF (drawn with ReportLab from the stored content, ADR-0026) and as CSV; the email with both files. Operator guide: `docs/reports.md`. |
| `api_tokens`, `service_accounts` | Service accounts of a workspace and their API tokens (spec 087, ADR-0034): the management API for workspace admins (`routers/service_accounts.py`, `services/api_tokens.py`). A service account is a user row of kind `service`, kept by a trigger of `service_accounts`. |
| `embeds` | Embedded charts (spec 088, ADR-0035): the keys a workspace admin manages (`routers/embeds.py`, `services/embeds.py`; no secret is stored, it is derived from the session secret and the key's id), and the frame, `GET /api/embed/frame`, which answers a signed short-lived JWT with one series chart as a page without script (`services/embed_chart.py`, a pure renderer to SVG). The frame has no caller and is the one answer another site may put in an iframe: its `frame-ancestors` are the key's origins. |
| `shares` | Share grants and link tokens (spec 040; of a report with its issues, spec 049): the management API for workspace admins, and the two read-only doors, `/api/share/{token}` without login and `/api/shared/{share_id}` for the grantee. |
| `repairs` | Repair flows, corrections, approval, corrected-layer versions, publish targets and write-back jobs. |
| `audit` | Append-only audit events (`services/admin/audit.py`): the app login adds and reads them and changes none. With `TABAYYUN_AUDIT_RETENTION_DAYS` set (spec 094, ADR-0041) the worker's daily `purge_audit_events` job removes each org's events older than the period through the database function `tabayyun_purge_audit_events`, which refuses anything younger than 90 days and writes `audit.purged` (`services/admin/retention.py`). The access review (spec 094): `GET /api/admin/access-review` lists members, workspace access, teams, service accounts, API tokens, embed keys, open invitations and live shares from one snapshot, as JSON or CSV with one SHA-256, and `POST /api/admin/access-review/attestations` records that it was reviewed (`services/admin/access_review.py`); org admins only, never an API token. The policies and the procedure around both: `docs/compliance/`. |
| `plugins` | Plugin checks (spec 046, ADR-0025): manifest loading from `TABAYYUN_PLUGIN_DIR` (the api and the worker read `plugin.yaml`; neither imports plugin code), the plugin host that runs each plugin in a child process of the worker over a framed pipe protocol (samples in as Arrow IPC, findings back as JSON, every answer validated), and the sandbox the child puts on itself before it loads the plugin (resource limits, Landlock, seccomp). Runs with a plugin check go to the `plugins` queue, served by a worker of its own (`plugin-worker` in the compose bundle); their findings are scored by the core with its own. Author guide: `docs/plugins.md`. |
| `flight` | The Arrow Flight service (spec 091, ADR-0038), a process of its own (`python -m tabayyun.flight`) and the only code that imports `pyarrow.flight`: `tickets` (the ticket, the stream's schema, the slices of time; pure), `service` (the token through `auth/api_tokens.py` and `authorize()`, the series, the rows of a slice; async), `bridge` (one event loop in a thread for the server's threads), `server` (the `pyarrow.flight` server). |
| `explorer` | SQL over the cache (spec 093, ADR-0040): `routers/explorer.py` and `services/explorer.py` validate a request, find its series in the workspace, bound the rows by coverage and read them as the chart route does; `explorer/runner.py` writes them as Arrow IPC files and starts `explorer/child.py`, a process per query and the only code that imports `datafusion`, which it kills at the timeout; `explorer/values.py` turns the result into JSON values. |
| `licence` | Offline licensing (spec 095, ADR-0042), off unless a public key is configured: `file` (the format `TBY1.<payload>.<signature>`, the Ed25519 signature, the fields), `state` (`Licensing`, one per process, which reads the licence at start and again when its file changes, and the `Status` it gives for the clock's now), `enforce` (the refusals `licence_required` and `licence_limit`, the dependency of a feature's routes, the series and seat limits, the checks a run may not run), `record` (the last state the api saw, in `licence_state`, with the audit event `licence.changed` in every org), and `python -m tabayyun.licence` for the vendor. Routes: `GET /api/licence` (`routers/licence.py`) and `GET /api/admin/licence` (`routers/admin.py`). Counts of the whole install and the seat limit are database functions (migration 0047). |
| `jobs` | Workers on several nodes (spec 091): `partitions` (the run queue of a workspace), `recovery` (`requeue_stalled_jobs`, every minute: the jobs of a dead worker go back to the queue, a queue nobody serves is logged) and `attempt` (a task learns that its job ran before). Procrastinate tasks: `fetch_window`, `profile_series`, `run_suite`, `compute_scores`, `deliver_alert`, `expire_shares` (every 15 minutes, across orgs through a `SECURITY DEFINER` function: ends the shares that have expired and those whose series or report is gone, and clears their hashes; specs 040 and 049), `publish_correction` (after an approval) and `publish_series` (a publication by hand; spec 038), `suggest_thresholds` (once a day, org by org; spec 039), `run_due_reports` (every minute, across orgs through a `SECURITY DEFINER` function), `generate_report` and `send_report_email` (spec 048). |

### 3. Frontend (TypeScript)

Single-page app. Routes: `/login`, `/` (overview), `/runs`, `/runs/new`, `/runs/:runId`,
`/series`, `/series/:seriesId`, `/compare`, `/sources`, `/suites`, `/asset-types`, `/asset-types/:typeId`, `/reports`, `/alerts`,
`/findings`, `/settings/account`, `/admin`, `/shared/:shareId`, `/share/:token`. Details in
`docs/frontend/01-frontend-design.md` (written earlier; where it differs, the routes in
`web/src/router.tsx` are the current ones).

### 4. Identity provider

Keycloak (Apache-2.0) is the default in the compose bundle; Zitadel is a supported
alternative. Tabayyun never stores passwords. Google login is a brokered identity provider
in the IdP; enterprise SSO is a per-organisation OIDC/SAML connection.

## Data flow of a run

```mermaid
sequenceDiagram
    autonumber
    actor U as User or scheduler
    participant API as tabayyun-api
    participant PG as PostgreSQL
    participant W as Worker
    participant C as Parquet cache
    participant K as tabayyun_core
    participant X as External system

    U->>API: POST /api/runs {dataset_id} (or a suite schedule)
    API->>PG: queued run with stats.window, job deferred in the same transaction
    API-->>U: 202 {id, status: queued}
    PG-->>W: job via LISTEN / NOTIFY
    W->>PG: claim the run, load series, groups and coverage
    opt missing ranges of connector sources (spec 021)
        W->>X: connector calls, paced per source, within the run's fetch budget
        X-->>W: observations (Arrow batches)
        W->>C: new observations written, coverage recorded up to now minus settle
    end
    W->>C: read the dataset's series for the window
    W->>K: run_checks_multi(series, metas, groups, window)
    K-->>W: one report per series, skipped groups
    W->>PG: scores, metrics, deduplicated findings, stats, succeeded
    Note over W,PG: alerts (S10-5) and SSE events follow on the new findings
```

1. Scheduler enqueues `run_suite(suite_id, window)`; a user starts one with `POST /api/runs
   {dataset_id}` (spec 008, trigger `manual`).
2. Worker resolves the dataset to a series list and checks the Parquet cache for coverage.
   For series of connector sources it fetches the missing ranges itself, through the same
   engine as the `fetch_window` job (spec 021): calls cut to the connector's limits, paced per
   source, within `TABAYYUN_RUN_FETCH_BUDGET_S`. Polling (`poll_sources`) keeps sources current
   between runs.
3. The fetch engine writes new observations to the cache (append-only; a later write of the
   same `(series, ts)` wins) and records coverage up to `now - settle_s`. A fetch that fails
   is listed in `stats.fetch_errors`; the run checks what is cached.
4. For a suite with rules per series or with series of an asset type that has thresholds,
   the worker first resolves the checks per series (spec 047, spec 089, ADR-0036): per
   parameter the first matching rule of the suite's check, else the check's own value, else
   the series' asset type's (from the run's snapshot, `runs.checks[].templates`), else the
   core's. The core gets the result as `series_configs`, the plugin host as parameters per
   series; `stats.rules` and `stats.templates` count what decided.
   Worker calls `core.run_checks_multi(series_batches, metas, groups, window)`; Rust runs each
   check as a kernel over each series with its own profile and each cross-series check over
   every series group whose members all have data, on one grid (`align`), and returns one
   report per series plus the skipped groups (spec 008, ADR-0015).
5. Python persists findings (deduplicating against open findings with overlapping windows,
   and of the same group for cross-series findings; ADR-0013), metrics (hypertable), and
   updated scores, per series in one transaction.
6. Alert rules are evaluated on the new findings; notifications are enqueued.
7. SSE publishes `run.completed` and `finding.created` events to connected clients.

## Data flow of a correction

The stages of one correction. Its statuses are `proposed`, `computed`, `failed`, `approved`
and `rejected`; publishing is not one of them (ADR-0019): it is a separate step after an
approval, recorded as one `publications` row per target and attempt.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> Proposed: window on a chart or a finding,<br/>or a RepairFlow after a suite run
    Proposed --> Computed: apply_repair writes corrected layer vN<br/>and lineage, raw stays untouched
    Proposed --> Failed: the repair is refused<br/>or the window is too large
    Proposed --> Rejected: editor rejects
    Computed --> Approved: editor approves,<br/>or the flow auto-approves
    Computed --> Rejected: editor rejects
    Failed --> [*]
    Approved --> [*]
    Rejected --> [*]
```

After an approval, and whenever an editor asks for it, the series' corrected layer is
published (spec 038):

```mermaid
flowchart LR
    A["Correction approved"] -->|publish_correction job| P{"each enabled PublishTarget<br/>of the workspace"}
    H["Editor: Publish now"] -->|publish_series job| P
    P -->|parquet| F["Parquet file under the publish root,<br/>one per series in the target's folder"]
    P -->|sql_table| T["Rows in published_samples"]
    P -->|"pi_web_api, opc_ua"| G{"tag from the target's mapping;<br/>is it a tag a series is read from?"}
    G -->|no| W["Source's connector writes the tag:<br/>PI recorded values, OPC UA HistoryUpdate"]
    G -->|yes| X["Nothing is sent: would_write_source"]
    F --> R["publications row: published or failed,<br/>with the version and the rows"]
    T --> R
    W --> R
    X --> R
```

A historian target (spec 085, ADR-0033) writes through the connection of a PI or OPC UA
source, with that source's credentials and the install's network policy, into a tag the
target's suffix or tag map names. The tag a series is read from is never written.

1. A user selects a window on a series chart (or a finding's window) and picks an operation,
   or a RepairFlow runs after a suite run over the findings it is configured to handle.
2. The API creates a `Correction` in status *proposed* and enqueues `apply_repair`.
3. The worker loads the raw layer plus the current corrected layer, calls
   `core.repair(op, params)` and receives new values and a lineage frame; it writes a new
   corrected-layer version to the cache (`layer=corrected, version=n`) and the lineage rows
   to Postgres. Raw data is never modified.
4. The UI shows raw vs corrected with a diff; the corrected layer is re-scored so the user
   sees the quality gain. Per the workspace approval policy, an editor approves or the flow
   auto-approves.
5. On approval, `publish_correction` writes the whole series as composed when the
   job reads it to every enabled PublishTarget of the workspace: a Parquet
   file named by the series' id in the target's folder under
   `TABAYYUN_PUBLISH_ROOT`, or rows in Tabayyun's own `published_samples` table (spec 038;
   PI/OPC write-back to a *separate* tag and targets outside Tabayyun come later). Each
   attempt is a `publications` row (`queued`, `published`, `failed` with a code); a failure
   never fails the approval, and the correction's status does not change (ADR-0019).
   Publishing to the original source tag is never done.
6. Accepted and rejected corrections are audit-logged with the finding they answer, its
   check, the reason and the decision's note. Once a day the `suggest_thresholds` job (spec
   039) reads, org by org and inside each org's row-level security, the decisions of the
   last `TABAYYUN_SUGGESTION_WINDOW_DAYS` days: findings marked as a false positive, and
   rejected or approved corrections that answer a finding. Where a check on a series has at
   least `TABAYYUN_SUGGESTION_MIN_SIGNALS` contradicting signals (false positives and
   rejections) and more of them than approvals, it writes one open `threshold_suggestions`
   row with the counts, keeps the counts current, and deletes the row when it no longer
   holds. It reads no samples and changes no suite; the series page shows the open
   suggestions and an editor dismisses one (audit-logged).

## Connectors to HTTP systems

Spec 092, ADR-0039. `pi_web_api`, `clickhouse`, `cognite` and `sitewise` reach their system
over HTTPS with `httpx`; none imports a vendor's SDK or driver. What they share is small:
the pinned client of the network policy (`connectors/net.py`), a paced sender that maps
transport failures and waits out a short `Retry-After` (`connectors/http.py`, used by the
three connectors of spec 092), and a collector that keeps a series' rows inside the window,
in time order and one per instant (`connectors/rows.py`).

```mermaid
sequenceDiagram
    autonumber
    participant E as Fetch engine (worker)
    participant C as Connector
    participant N as NetPolicy
    participant T as Token endpoint (Cognite only)
    participant X as External system

    E->>C: fetch(points, start, end)
    C->>N: http_client(base URL)
    N->>N: resolve once, check every address, pin the client to it
    opt cognite, when there is no token or it is about to expire
        C->>N: http_client(token URL), checked the same way
        C->>T: POST client credentials
        T-->>C: access token and its lifetime
    end
    loop pages, paced to requests_per_second
        C->>X: request with the credentials (headers, a bearer token, or a SigV4 signature)
        alt 429 or 5xx with a short Retry-After
            X-->>C: come back later
            C->>C: wait, at most twice, then send again
        else an answer
            X-->>C: one page and where the next one starts
        end
        C-->>E: FetchedBatch per series, or PointFailure
    end
    Note over C,E: errors reach the engine as ConnectorError (retryable or not), without credentials
```

| Connector | Request | Authentication | Page | A point the system does not know |
|---|---|---|---|---|
| `clickhouse` | `POST /` with a `SELECT … FORMAT ArrowStream`; identifiers validated and in backticks, every value a `param_*` query parameter; `readonly=1` and `max_execution_time`, until ClickHouse refuses settings with exception 164 (a user with a read-only profile): from then on without them, relying on that profile | `X-ClickHouse-User`, `X-ClickHouse-Key` | 100 000 rows, keyset on point and time | not in the answer of one `IN` query per call |
| `cognite` | `POST /api/v1/projects/{project}/timeseries/data/list` with status codes | OAuth 2 client credentials; the bearer token is renewed a minute before it expires and once after a 401 | 100 000 datapoints a request over at most 100 items, `nextCursor` per item | left out of the answer (`ignoreUnknownIds`) |
| `sitewise` | `GET /properties/history` on the data plane, `GET /timeseries/` on the control plane | Signature Version 4 by `connectors/aws_sigv4.py`, made for each request as it is sent | 20 000 values, `nextToken` | `ResourceNotFoundException` |

A plain `http://` URL is accepted by the ClickHouse connector only, and only for a private
address inside `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS` (a public address is refused for it
even when an allowed network contains it). No connector of spec 092 writes (spec 085 is
PI and OPC UA only), and only `cognite` imports metadata.

## Workers on several nodes, queue partitions and Flight

Spec 091. The queue is in Postgres, so a worker on another node needs the database and the
cache and nothing else. Postgres hands a job to one worker (`FOR UPDATE SKIP LOCKED`), and
the jobs on one object carry its Procrastinate lock, so they run one after the other.

```mermaid
flowchart LR
    api["api<br/>defers a run of workspace W to<br/>runs, or runs.k with k = crc32(W) mod N"]

    subgraph queues["Queues in PostgreSQL (Procrastinate)"]
        direction TB
        q0["runs.0"]
        q1["runs.1"]
        q2["runs.2 … runs.N-1"]
        qm["maintenance · mail · fetch"]
        qp["plugins"]
    end

    subgraph nodea["Node A (TABAYYUN_NODE_NAME=node-a)"]
        wa["worker<br/>queues: runs.0, runs.1,<br/>maintenance, mail, fetch"]
    end
    subgraph nodeb["Node B (node-b)"]
        wb["worker<br/>queues: runs<br/>(the run queue and every partition)"]
    end
    subgraph nodec["Node C (node-c)"]
        wc["plugin worker<br/>queues: plugins"]
    end

    cache[("One Parquet cache for all nodes<br/>S3, or a volume every node mounts")]

    api --> queues
    q0 --> wa
    q1 --> wa
    qm --> wa
    q0 --> wb
    q1 --> wb
    q2 --> wb
    qp --> wc
    wa <--> cache
    wb <--> cache
    wc <--> cache
```

**Partitions.** `TABAYYUN_RUN_PARTITIONS` (1 to 16, the same on the api and the workers)
splits the run queue by workspace: `jobs.partitions.run_queue` gives `runs` for 1 and
`runs.<crc32(workspace id as 16 bytes) mod N>` otherwise, for every job the services
defer to the run queue (runs, corrections, re-scorings, publications, repair flows). In
`TABAYYUN_WORKER_QUEUES` the name `runs` stands for the unpartitioned queue and all
sixteen partitions, whatever N is; a worker that names partitions serves those only.

**Recovery.** A worker is named by `TABAYYUN_NODE_NAME` and sends Procrastinate's
heartbeat every ten seconds. `tabayyun.requeue_stalled_jobs` runs every minute on the
`maintenance` queue:

```mermaid
sequenceDiagram
    autonumber
    participant A as Worker on node A
    participant PG as PostgreSQL (queue)
    participant B as Worker on node B

    A->>PG: fetch job J (doing, worker_id = A), lock run:R held
    A->>PG: heartbeat every 10 s
    Note over A: node A dies
    loop every minute, on the maintenance queue
        B->>PG: requeue_stalled_jobs: jobs in doing whose worker<br/>sent no heartbeat for TABAYYUN_WORKER_STALLED_AFTER_S
    end
    B->>PG: J back to todo (attempts + 1), worker row A deleted
    Note over B,PG: log jobs.requeued with task, queue, job_id, worker_id
    PG-->>B: job J, second execution
    B->>PG: run R was left running: start it from the beginning
```

A job that is put back runs a second time. A task that is not retried otherwise sees its
job's attempts above zero only then (`jobs.attempt.again()`), and acts on it: a finished
object is left alone; a run and a fetch that were under way start again; a correction and
a repair-flow run that were under way end as failed with "worker lost", because a second
computation would write a layer twice or lay corrections over those already approved. The
table of every task is in the spec. The stale-run reaper (migration 0044) leaves a run alone
while its job waits for this: `todo`, or `doing` under a worker that is gone or has missed
three heartbeats. The same pass logs `queue.unserved` for a queue whose
oldest job that could run has waited longer than `TABAYYUN_QUEUE_UNSERVED_AFTER_S`.

**Flight.** `python -m tabayyun.flight` (ADR-0038) serves `do_get` and `get_flight_info`
for one series per call. Its gRPC threads are synchronous; they run the async database
code on one event loop in a thread of its own:

```mermaid
sequenceDiagram
    autonumber
    actor C as Client (pyarrow.flight)
    participant F as Flight server (gRPC thread)
    participant L as Event loop thread
    participant PG as PostgreSQL
    participant K as Parquet cache

    C->>F: do_get(ticket) with authorization: Bearer token
    F->>L: authenticate (every call)
    L->>PG: tabayyun_api_token(hash): revoked, expired, disabled?
    F->>L: open: authorize(read), series in the token's workspace, coverage
    L->>PG: series, coverage, highest approved version
    loop slices of time of at most TABAYYUN_FLIGHT_SLICE_ROWS rows by the coverage
        F->>L: read_slice
        L->>K: read (in the loop's executor)
        F-->>C: record batches of at most 65 536 rows (ts, value, quality)
    end
    Note over F: log flight.get with token_id, series_id, window, rows, duration_ms
```

## Explorer: SQL over the cache

`POST /api/explorer/query` (spec 093, ADR-0040) runs one `SELECT` a user wrote over up to
eight series in a time window. The api never executes or parses the SQL. It reads the rows
and hands them to a child process that holds nothing else: no environment of the api's, no
database driver, no store configuration, a private temporary directory as its only place.

```mermaid
sequenceDiagram
    autonumber
    actor U as Member or API token
    participant A as api (route and runner)
    participant PG as PostgreSQL
    participant K as Parquet cache
    participant C as Child process (DataFusion)

    U->>A: POST /api/explorer/query (sql, tables, window)
    A->>PG: authorize(read), the series in the workspace, coverage, approved corrections
    Note over A: rows by coverage over TABAYYUN_EXPLORER_MAX_INPUT_ROWS: 422, nothing read
    Note over A: no free slot of TABAYYUN_EXPLORER_MAX_CONCURRENT: 429
    A->>K: read each table (raw, or raw with the approved corrections), in a thread
    A->>C: start python -I -m tabayyun.explorer.child (empty environment, own process group)
    Note over A,C: the tables as Arrow IPC files in a private directory, the request on stdin
    C->>C: resource limits, session with a bounded memory pool, tables registered by name
    C->>C: plan with SQLOptions (no DDL, DML, statements), the root must be a query
    alt answered within TABAYYUN_EXPLORER_TIMEOUT_S
        C-->>A: status line, result as an Arrow IPC file (at most the row limit plus one)
        A-->>U: 200 columns, rows, truncated, elapsed_ms
    else still running, or the client is gone
        A->>C: SIGKILL to the process group
        A-->>U: 408 explorer_timeout
    end
    Note over A: the directory is removed, explorer.query is logged with the SQL's SHA-256
```

What the child refuses, and what DataFusion refuses by itself, is listed with the tests
that hold it in ADR-0040. A table has the columns `ts` (`Timestamp(ns, UTC)`), `value`
(`Float64`, null where the cache holds NaN) and `quality` (`good`, `uncertain`, `bad`,
`estimated`). The web page (`/explorer`) picks the series, the layer and the window, sends
the SQL and shows the rows; the CSV of a result is made in the browser.

## Storage layout

- **Postgres:** `orgs`, `workspaces`, `users`, `memberships`, `teams`, `sources`, `series`,
  `asset_types`, `datasets`, `series_groups`, `checks`, `check_configs`, `suites`, `runs`, `findings` (hypertable on
  `window_start`), `metrics` (hypertable), `scores` (hypertable), `alert_rules`,
  `notifications`, `shares`, `service_accounts`, `api_tokens`, `embed_keys`, `audit_events`, `corrections`, `corrected_ranges`, `publish_targets`,
  `publications`, `published_samples`, `threshold_suggestions`, `procrastinate_*`.
- **Parquet cache:** `cache/{layer}/{source_id}/{tag_bucket}/{year}/{month}/part-*.parquet` where `layer` is `raw` or `corrected/v{n}`, columns
  `series_id, ts, value_f64, value_i64, value_bool, value_str, quality`, sorted by
  `(series_id, ts)`, row groups ~1M rows, zstd. A `coverage` table in Postgres records which
  ranges are present so fetches are incremental.

## Deployment shapes

| Shape | Contents | Use |
|---|---|---|
| `docker compose` bundle | api, worker(s), frontend (static in Caddy), Postgres+Timescale, Keycloak, optional S3-compatible store (any; the bundle uses RustFS since MinIO community builds ended in 2025), optional plugin worker (profile `plugins`) and Arrow Flight service (profile `flight`). Workers on further hosts run the same `worker` service against the same database and cache (spec 091) | default, air-gapped tarball |
| Helm chart | same, with HPA for workers | Kubernetes customers |
| `tabayyun-core` CLI | Rust binary | offline profiling, CI checks, benchmarks (`tabayyun bench run`, `docs/performance.md`), edge pre-checks |

## Cross-cutting

- **Observability:** OpenTelemetry traces/metrics in both languages; Prometheus endpoint;
  structured JSON logs without PII; per-run metrics (series/sec, cache hit ratio). Built so
  far (spec 055): the logs. The api, the worker and the Flight service write one JSON object
  per line to stdout (`TABAYYUN_LOG_FORMAT`, `json` in prod), with a UTC stamp, the service,
  in a worker and in the Flight service the node (`TABAYYUN_NODE_NAME`, spec 091), and the id of the
  request, which the api takes from `X-Request-ID` or makes, returns on every answer and
  hands to the jobs the request queues; shipping the lines is the container runtime's.
  Sign-ins, sign-outs, ended sessions and refused access are audit events; how long audit
  events are kept is `TABAYYUN_AUDIT_RETENTION_DAYS` (spec 094; every event by default). Traces, metrics
  and the Prometheus endpoint are not built.
- **Configuration:** environment variables and mounted secret files only; `.env.example`
  documents every variable; startup validates config and refuses to run with defaults for
  secrets.
- **Security:** the threat model with its data-flow diagram and trust boundaries is
  `threat-model.md`; where the project stands against OWASP ASVS 5.0 Level 2 is
  `docs/security/asvs-l2-self-assessment.md`, with `docs/security/pentest-prep.md` for a
  tester and `docs/frontend/02-security-baseline.md` as the short checklist (spec 051). In
  front of every route: a size limit on the request body (`body_limit.py`), the CSRF guard,
  then rate limits and the session. Images are signed and carry an SBOM and provenance,
  which the release checks before it tags them (`deploy/README.md`, "Verifying an image");
  `cargo deny` gates the core's licences, advisories and sources. For an operator who
  prepares a SOC 2 examination, `docs/compliance/` holds policy templates, a control matrix
  and the access-review procedure (spec 094): readiness material, not a report.
- **Licensing** (spec 095, ADR-0042): an Ed25519-signed offline licence file
  (`TBY1.<payload>.<signature>`) with entitlements: series count, seats, check packs and
  optional features (`explorer`, `embeds`, `flight`, `plugins`, `api_tokens`, `reports`,
  `repair_flows`). It is verified in the api package (`tabayyun.licence`, with
  `cryptography`), not in the core: every decision it drives is taken in Python, and the
  core and the `tabayyun` binary gate nothing. An install holds public keys only
  (`TABAYYUN_LICENCE_PUBLIC_KEYS`); with none configured, the default, licensing is off and
  nothing is checked, gated or counted. The api, the worker and the Flight service each
  read the licence (`TABAYYUN_LICENCE_FILE` or `TABAYYUN_LICENCE`) at start and again when
  the file changes. Enforced in `licence/enforce.py`: a dependency on the routers of each
  feature, the series limit where a series is made (upload, registration of points, a
  file-drop scan), the seat limit where an invitation is accepted (the database function of
  migration 0047), check packs where a run starts (a check that is not allowed is skipped
  with the reason `licence`), and the ticks of reports and repair flows. A licence that is
  missing, invalid or ended narrows an install to what exists (no growth, no optional
  feature); it never stops it and never hides or deletes anything. State and usage:
  `GET /api/licence` (every signed-in user: state and warning) and `GET /api/admin/licence`
  (org admins); a change of state is the audit event `licence.changed` in every org.
  Issuing is `python -m tabayyun.licence keygen | issue | show | verify`, on a machine that
  holds the private key, which is no install. It is a commercial control, not a security
  control (`threat-model.md`).
- **Versioning:** check semantics and score method are versioned; runs record the versions
  used so historic scores remain interpretable.

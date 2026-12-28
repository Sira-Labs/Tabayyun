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
        sources["Sources: PI Web API · OPC UA · Parquet / CSV<br/>SQL / ODBC · MQTT / Sparkplug · Modbus / SunSpec<br/>Kafka · IEC 60870-5-104 · cloud historians"]
    end

    subgraph apiapp["tabayyun-api (Python 3.12, FastAPI, SQLAlchemy 2 async, Pydantic v2)"]
        rest["REST / OpenAPI · SSE · admin · share links<br/>auth (OIDC BFF) · authorize()"]
        worker["Procrastinate worker(s)<br/>upload and dataset runs · connectors · scheduler<br/>plugin host on the plugins queue<br/>(sandboxed child process per plugin)"]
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
```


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
`connectors/`, `alerts/`, `plugins/` and `jobs/` as packages of their own.

| Package | Responsibility |
|---|---|
| `auth` | OIDC Authorization Code + PKCE client against the IdP, server-side session store, `__Host-` cookie, CSRF header check, back-channel logout. API tokens (spec 087, ADR-0034, `auth/api_tokens.py`): a request with `Authorization: Bearer` is a token request and nothing else; the token is looked up by keyed hash before any org is known, every unusable one gets the same 401, and failures are limited per address. |
| `authz` | `authorize(principal, action, resource)`, `visible_ids(principal, resource_type)`, role hierarchy, RLS context (`SET LOCAL app.org_id`). Share resolution (`authz/shares.py`: who reads through a link or a grant, and in which locked scope) stands beside `authorize()`, not inside it (ADR-0020). A principal that came with an API token carries a grant (one workspace, viewer or editor), which `authorize()` holds it to; `token_gate`, a dependency of the whole app, refuses a token on every route that is not authorised through a `require()` open to tokens (ADR-0034). |
| `orgs`, `workspaces`, `members`, `teams`, `invitations` | Tenant model and admin panel APIs. |
| `sources`, `series`, `datasets` | Connector configuration, series catalogue, metadata import (PI AF, OPC UA address space, CSV). |
| `connectors` | Plugin-style connector framework; each connector yields Arrow batches; runs in the job worker, never in the request path. Built in: `synthetic` (spec 021), `pi_web_api` (spec 022) and `opc_ua` (spec 023, asyncua per ADR-0018), with point search and metadata import as worker jobs. |
| `checks`, `suites`, `runs`, `findings`, `scores` | Check registry (built-in from core + plugin manifests), suite scheduling, run execution, results persistence. A suite's check can carry rules per series, and the suite has a YAML form that parameterises checks without defining any (spec 047, tier 1 of ADR-0009; `docs/suites-yaml.md`). Asset types (spec 089, ADR-0036) carry thresholds for the series of one kind across suites: `services/suite_rules.py` resolves each parameter of a check on a series from the matching rule, the suite's check, the series' asset type and the core, in that order, without I/O; a run stores the asset types' values it was created with in `runs.checks[].templates`, and a re-scoring resolves from there. `GET /api/suites/{id}/thresholds?series_id=` names the source of every value. |
| `alerts` | Rules, channels (email, webhook, Slack/Teams), throttling. |
| `reports` | Quality reports (spec 048): the overview of the last full days, made on request or on a schedule and stored as an issue that does not change; the issue as a page, as PDF (drawn with ReportLab from the stored content, ADR-0026) and as CSV; the email with both files. Operator guide: `docs/reports.md`. |
| `api_tokens`, `service_accounts` | Service accounts of a workspace and their API tokens (spec 087, ADR-0034): the management API for workspace admins (`routers/service_accounts.py`, `services/api_tokens.py`). A service account is a user row of kind `service`, kept by a trigger of `service_accounts`. |
| `embeds` | Embedded charts (spec 088, ADR-0035): the keys a workspace admin manages (`routers/embeds.py`, `services/embeds.py`; no secret is stored, it is derived from the session secret and the key's id), and the frame, `GET /api/embed/frame`, which answers a signed short-lived JWT with one series chart as a page without script (`services/embed_chart.py`, a pure renderer to SVG). The frame has no caller and is the one answer another site may put in an iframe: its `frame-ancestors` are the key's origins. |
| `shares` | Share grants and link tokens (spec 040; of a report with its issues, spec 049): the management API for workspace admins, and the two read-only doors, `/api/share/{token}` without login and `/api/shared/{share_id}` for the grantee. |
| `repairs` | Repair flows, corrections, approval, corrected-layer versions, publish targets and write-back jobs. |
| `audit` | Append-only audit events. |
| `plugins` | Plugin checks (spec 046, ADR-0025): manifest loading from `TABAYYUN_PLUGIN_DIR` (the api and the worker read `plugin.yaml`; neither imports plugin code), the plugin host that runs each plugin in a child process of the worker over a framed pipe protocol (samples in as Arrow IPC, findings back as JSON, every answer validated), and the sandbox the child puts on itself before it loads the plugin (resource limits, Landlock, seccomp). Runs with a plugin check go to the `plugins` queue, served by a worker of its own (`plugin-worker` in the compose bundle); their findings are scored by the core with its own. Author guide: `docs/plugins.md`. |
| `jobs` | Procrastinate tasks: `fetch_window`, `profile_series`, `run_suite`, `compute_scores`, `deliver_alert`, `expire_shares` (every 15 minutes, across orgs through a `SECURITY DEFINER` function: ends the shares that have expired and those whose series or report is gone, and clears their hashes; specs 040 and 049), `publish_correction` (after an approval) and `publish_series` (a publication by hand; spec 038), `suggest_thresholds` (once a day, org by org; spec 039), `run_due_reports` (every minute, across orgs through a `SECURITY DEFINER` function), `generate_report` and `send_report_email` (spec 048). |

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
| `docker compose` bundle | api, worker(s), frontend (static in Caddy), Postgres+Timescale, Keycloak, optional S3-compatible store (any; the bundle uses RustFS since MinIO community builds ended in 2025) | default, air-gapped tarball |
| Helm chart | same, with HPA for workers | Kubernetes customers |
| `tabayyun-core` CLI | Rust binary | offline profiling, CI checks, benchmarks (`tabayyun bench run`, `docs/performance.md`), edge pre-checks |

## Cross-cutting

- **Observability:** OpenTelemetry traces/metrics in both languages; Prometheus endpoint;
  structured JSON logs without PII; per-run metrics (series/sec, cache hit ratio). Built so
  far (spec 055): the logs. The api and the worker write one JSON object per line to stdout
  (`TABAYYUN_LOG_FORMAT`, `json` in prod), with a UTC stamp, the service and the id of the
  request, which the api takes from `X-Request-ID` or makes, returns on every answer and
  hands to the jobs the request queues; shipping the lines is the container runtime's.
  Sign-ins, sign-outs, ended sessions and refused access are audit events. Traces, metrics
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
  `cargo deny` gates the core's licences, advisories and sources.
- **Licensing:** Ed25519-signed offline licence file with entitlements (series count, check
  packs, seats); verified in core.
- **Versioning:** check semantics and score method are versioned; runs record the versions
  used so historic scores remain interpretable.

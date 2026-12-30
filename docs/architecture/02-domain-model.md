# Domain model

The vocabulary used across core, API, UI and docs. Names are deliberately boring.

```mermaid
erDiagram
    ORGANISATION ||--o{ WORKSPACE : has
    ORGANISATION ||--o{ MEMBER : "has (user x role)"
    ORGANISATION ||--o{ AUDIT_EVENT : records
    WORKSPACE ||--o{ SOURCE : connects
    SOURCE ||--o{ SERIES : provides
    WORKSPACE ||--o{ ASSET_TYPE : defines
    ASSET_TYPE |o--o{ SERIES : "is the kind of, with thresholds"
    SERIES ||--o{ OBSERVATION : "cached as"
    WORKSPACE ||--o{ SERIES_GROUP : defines
    SERIES_GROUP }o--o{ SERIES : "related, redundant, balance, metering, irradiance or turbine"
    WORKSPACE ||--o{ DATASET : defines
    DATASET }o--o{ SERIES : "selects, with a window policy"
    WORKSPACE ||--o{ CHECK_SUITE : schedules
    CHECK_SUITE }o--|| DATASET : "runs over"
    CHECK_SUITE ||--o{ CHECK_CONFIG : contains
    CHECK_CONFIG }o--|| CHECK : configures
    WORKSPACE ||--o{ RUN : runs
    RUN }o--o| DATASET : covers
    RUN ||--o{ FINDING : "first or last seen in"
    SERIES ||--o{ FINDING : has
    FINDING ||--|| EVIDENCE : carries
    SERIES ||--o{ SCORE : "per run and dimension"
    WORKSPACE ||--o{ ALERT_RULE : has
    ALERT_RULE ||--o{ NOTIFICATION : sends
    WORKSPACE ||--o{ REPAIR_FLOW : has
    REPAIR_FLOW ||--o{ REPAIR_STEP : "ordered steps"
    SERIES ||--o{ CORRECTION : "corrected layer versions"
    CORRECTION ||--o{ CORRECTED_RANGE : lineage
    CORRECTED_RANGE }o--o| FINDING : "motivated by"
    WORKSPACE ||--o{ PUBLISH_TARGET : has
    SERIES ||--o{ THRESHOLD_SUGGESTION : "per check, from feedback"
    WORKSPACE ||--o{ SHARE : "grants on a series, findings list or overview"
    WORKSPACE ||--o{ SERVICE_ACCOUNT : "has (a user of kind service x viewer or editor)"
    SERVICE_ACCOUNT ||--o{ API_TOKEN : "issues (hash, prefix, role, expiry)"
```

## Entities

| Entity | Meaning | Key attributes |
|---|---|---|
| **Organisation** | Tenant. Billing, SSO, global admins. | id, name, sso_config, plan |
| **Workspace** | Isolation unit inside an organisation (a plant, a fleet, a team). | id, org_id, name, timezone |
| **ServiceAccount** | A principal that is no person (spec 087, ADR-0034): a user row of kind `service`, without email or sign-in, with one role in one workspace. What a program does with one of its tokens is done by it. | user_id, workspace_id, name, role (viewer / editor, its workspace membership), disabled_at |
| **ApiToken** | A secret of a service account, sent as `Authorization: Bearer`; only its keyed hash and a prefix are stored, and it is shown once. | service_account_id, name, role (at most the account's), prefix, expires_at, last_used_at, revoked_at |
| **EmbedKey** | A key of a workspace for embedded charts (spec 088, ADR-0035): the origins whose pages may frame them. Its secret, with which a customer's server signs short-lived tokens, is derived from the session secret and the key's id, shown once and stored nowhere. | workspace_id, name, origins (1 to 10), last_used_at, revoked_at |
| **Source** | A connector instance to an external system. | type (pi_web_api, opc_ua, clickhouse, cognite, sitewise, parquet, csv, sql, mqtt...), credentials_ref (secret store key), poll_policy, health |
| **Series** | One time series ("tag", "point", "channel"). | source_id, external_id, name, unit, dtype, expected_interval, physical_min/max, operational_min/max, asset_path, kind (measurement, setpoint, counter, status), quality_semantics, metadata (a free JSON object; its keys `latitude` and `longitude` are the site's location and `irradiance_component` says which irradiance a W/m² series measures, ADR-0022; `ac_capacity` is the AC capacity of the PV plant a power series belongs to, in the series' unit, ADR-0023; `compression` says how the historian compressed the series, ADR-0031; `operating_modes` says when the asset is idle (`idle`: at or `below` or `above` a value for a `min_duration`) and when it is in maintenance (`maintenance`: windows `{from, to, note}`), ADR-0037; they are passed to the checks) |
| **Observation** | A (timestamp, value, quality) triple. Never stored long-term by Tabayyun except as a cache. | ts, value, quality_flag |
| **SeriesGroup** | Series that belong together, and how: `related` (usually move together), `redundant` (measure the same quantity), `balance` (inputs and outputs that should close) , `metering` (the interval, register and reactive series of one meter; spec 042), `irradiance` (the global, direct and diffuse irradiance of one site; spec 043) or `turbine` (the power of a wind turbine and the wind speed at it, with `rated_power`, `cut_in` and `cut_out` as params; spec 044). Cross-series checks run per group (spec 008). | name, kind, members (series_id, role: member / input / output / interval / register / reactive / ghi / dni / dhi / power / wind_speed), params |
| **Dataset** | Named group of Series with a time-range and resampling policy used by a check suite. | series selection (explicit or query), window policy |
| **Check** | A *definition* shipped by Tabayyun or a plugin: id, category, dimension, parameters schema, evidence schema, default thresholds, docs. | id (`tby.stale_data`), version, dimension, severity_default |
| **CheckConfig** | A Check bound to a Dataset/Series with concrete parameters. | check_id, params, severity, enabled |
| **CheckSuite** | Ordered set of CheckConfigs with a schedule. | schedule (cron / on-arrival), dataset_id |
| **AssetType** | A kind of series of a workspace ("Centrifugal pump, discharge pressure") with thresholds: values for parameters of single-series checks (spec 089, ADR-0036). A Series is of at most one; deleting the type leaves its series without one. Every suite run lays the type's values under the suite's own for the series of the type: a matching rule of the suite, then the suite's check, then the asset type, then the core (metadata, baseline, default). A Run stores the values it used (`checks[].templates`); `version` counts the changes of the thresholds. | name (unique in the workspace, whatever the case), description, thresholds (`{check_id: {param: value}}`), version, updated_by; `series.asset_type_id` |
| **Run** | One execution of a suite over a window. | started_at, window, status, stats |
| **Finding** | One detected issue on one Series in one Run. | check_id, series_id, window [start,end), severity, score_impact, summary, evidence_ref, status (open/acked/resolved/muted) |
| **Evidence** | Machine-readable facts backing a finding (statistic, threshold, baseline window, sample points). | JSON blob following the check's evidence schema |
| **Score** | 0–100 per Series per dimension and overall, plus roll-ups. | dimension, value, computed_at, method_version |
| **AlertRule** | Condition over findings/scores → notification channel. | condition, channel (email, webhook, slack, teams), throttle |
| **RepairFlow** | Ordered steps applied to a Dataset (spec 059): the core's repair operations in order — `mask`, `clamp`, `dedupe`, `transform.affine` (filter), `impute.*` (impute), `align.resample` (align) — and optionally a last `publish` step naming publish targets. Triggered by `manual` request, a `schedule` (cron) or a successful run of a suite (`after_suite`); `approval_policy` `auto` (the flow approves and publishes) or `editor` (an editor decides). The model sketch below speaks of filter, resample, replace and custom Python; the built steps are the core's operations. | steps[] (`{op, params}`), schedule, after_suite_id, approval_policy, trigger |
| **Correction** | One applied repair (manual or from a flow) creating a new version of a Series' corrected layer. Never mutates raw data. | series_id, version, method (`linear`, `like_day`, `kalman`, `drop`, `clamp`, `manual_value`...), source (user / flow / finding), status (proposed / computed / failed / approved / rejected; publishing is not a status, see Publication and ADR-0019), approved_by, reason |
| **CorrectedRange** | Point-level lineage inside a Correction: which timestamps changed, from what, to what, why. | correction_id, window, original_values_ref, new_values_ref, finding_id?, method_params |
| **PublishTarget** | A workspace's destination for corrected series (spec 038): a folder of Parquet files under the publish root (one file per series, named by the series' id; a folder belongs to one target of a workspace), the `published_samples` table in Tabayyun's database, or (spec 085, ADR-0033) a PI or OPC UA source of the workspace, where a series goes into a tag of its own named by the target's suffix or tag map. Never the tag a series is read from: an entry of the tag map that names one is refused when the target is saved (a suffix is not checked then: what it gives depends on the series), and the tag resolved for a series, from the map or the suffix, is checked against all series of the source immediately before every write. Later: targets outside Tabayyun (S3, external SQL). | name (unique per workspace), type (`parquet` / `sql_table` / `pi_web_api` / `opc_ua`), config, enabled |
| **Publication** | One attempt to write a Series' corrected layer (the whole series as composed when the publication reads it) to one PublishTarget, after an approval or by hand (ADR-0019). It records the version it read, not which corrections were in it, and neither versions nor times are used to infer that; `correction_id` only names the approval that caused the attempt (which may be queued or failed, and whose layer may have that correction's rows covered by a later overlapping one). | target_id, series_id, correction_id?, version, status (queued / published / failed), rows, location, error, requested_by |
| **ThresholdSuggestion** | "This check looks too sensitive on this series" (spec 039): written by the daily `suggest_thresholds` job where people contradicted a check often enough within the window (findings marked as a false positive, rejected Corrections that answer a Finding; approved ones count against), with the counts behind it. One open suggestion per Series and check; an editor dismisses it, and it returns only after as many newer signals. It changes no suite; the parameter and a suggested value come with S18-3. | series_id, check_id, direction (`loosen`), status (open / dismissed), evidence (window_days, false_positives, rejected_corrections, approved_corrections, last_signal_at), param?, current_value?, suggested_value?, decided_by, decided_at, decision_note |
| **Share** | Lets somebody read one thing of a Workspace without a role in it (spec 040, ADR-0020): a Series, a findings list, the overview or a Report with its issues (spec 049), to a user or a team of the org, or to whoever holds a link. What it shows is its scope, fixed at creation. It is read through its own routes and is no part of the effective role. Of a link's token and password only hashes are stored (the token's keyed with the session secret); an ended share keeps its row and loses them. | resource_type (`series` / `findings` / `overview` / `report`), resource_id? (the series or the report), subject_type (`user` / `team` / `link`), subject_id?, role (`viewer`), scope, label, expires_at (always for a link), token_hash?, password_hash?, view_count, last_viewed_at, created_by, ended_at, ended_reason (`revoked` / `expired` / `resource_deleted`) |
| **AuditEvent** | Immutable who/what/when. | actor, action, target, ip, ua, ts |

## Raw vs corrected layers

A Series has an immutable **raw layer** (what the source delivered) and zero or more
**corrected layers** (versions). Reads specify a layer: `raw`, `corrected@latest`, or
`corrected@v3`. Scores are computed for both layers so the effect of a correction is
visible ("raw 61 → corrected 94"). Every corrected point carries lineage back to a
Correction and optionally to the Finding that motivated it.

## Quality dimensions

Every check declares exactly one primary dimension. Scores roll up per dimension.

| Dimension | Question | Example checks |
|---|---|---|
| **Completeness** | Is data there when it should be? | gaps, missing intervals, coverage ratio, NaN ratio |
| **Timeliness** | Is data fresh and on time? | staleness, latency, expected-interval violations |
| **Validity** | Is each value structurally and physically possible? | range limits, unit/scale, dtype, NaN/Inf, negative for non-negative quantities |
| **Accuracy** | Does the value reflect reality? | sensor drift vs redundancy, bias vs reference/clear-sky, calibration shift |
| **Consistency** | Do related signals agree? | correlation breaks, energy balance, interval sum vs register, status vs value |
| **Plausibility (behavioural)** | Does the series behave like it used to? | stuck/flatline, spikes, variance drift, distribution drift, seasonality break, changepoints |
| **Uniqueness / integrity** | Are timestamps and identities sound? | duplicates, out-of-order, DST artefacts, clock skew |

## Scoring (v2)

- Each Finding has `score_impact ∈ [0,1]` = severity weight × fraction of window affected.
- Within a dimension, findings are merged on the time axis: impact = ∫ max severity weight
  over the evaluation window ÷ window duration, so two checks flagging the same minute count
  once at the higher severity. Point findings (single samples) add their own impact.
- Series dimension score = `100 × (1 − clip(impact, 0, 1))`.
- Series overall = weighted mean of dimension scores (default weights editable per workspace).
- Dataset / workspace score = mean of series overall, plus "worst 5%" shown next to it,
  because averages hide the tags people actually care about.
- Scores are versioned by `method_version` so historical scores stay comparable when the
  method changes.

# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/). Until 1.0, minor versions may break APIs.

## [Unreleased]

### Added
- **Offline licensing (spec 095, ADR-0042):** an install can be given a signed licence file
  (`TBY1.<payload>.<signature>`, Ed25519) that is checked without network access. It names
  a customer, a period and entitlements: a number of series, a number of seats, check
  packs and optional features (`explorer`, `embeds`, `flight`, `plugins`, `api_tokens`,
  `reports`, `repair_flows`). Licensing is **off unless `TABAYYUN_LICENCE_PUBLIC_KEYS` is
  set**, which no build of this repository does: an existing install changes in nothing.
  With it on, every signed-in user sees a warning from 30 days before the end, what the
  licence allows holds for `TABAYYUN_LICENCE_GRACE_DAYS` (default 14) after it, and then
  growth and the licensed features are refused (403 `licence_limit` / `licence_required`)
  while everything that exists stays readable; nothing is deleted or hidden. Checks of a
  pack the licence does not name are skipped with the reason `licence`. Admin → Licence
  shows the period, the entitlements and the usage; `GET /api/licence` and
  `GET /api/admin/licence`; audit event `licence.changed`. Embed keys, service accounts
  and tokens stay listed without their feature, so that they can be revoked or deleted. `python -m tabayyun.licence
  keygen | issue | show | verify` makes keys and licences; the private key never belongs
  on an install. Migration `0047`. The compose bundle mounts `${TABAYYUN_LICENCE_DIR:-./licence}`
  read-only at `/licence`.
- **SOC 2 readiness pack (spec 094, ADR-0041):** `docs/compliance/` holds a control matrix
  for the common criteria CC1.1 to CC9.2 plus Availability and Confidentiality, ten policy
  templates written for this product, and the procedure for a quarterly access review.
  Each row and rule says what the software does, where the evidence is in the repository
  and what stays the operator's. It is readiness material: not a SOC 2 report, not legal
  advice, and no examination has taken place.
  - **Audit-log retention:** `TABAYYUN_AUDIT_RETENTION_DAYS` (default 0: keep every event;
    otherwise 90 to 3650). A daily job removes older events per org and leaves an
    `audit.purged` event. The application's role still cannot delete from `audit_events`:
    removal goes through one database function that refuses a cutoff younger than 90 days
    and writes the event itself (migration 0046). Purged events are gone unless a backup
    holds them.
  - **Access review:** `GET /api/admin/access-review` (JSON or CSV, org admins only, not
    API tokens) lists members, workspace access, teams, service accounts, API tokens, embed
    keys, open invitations and live shares, without any secret, with one SHA-256 for both
    formats. `POST /api/admin/access-review/attestations` records a sign-off for an export
    of the last 30 days; export and sign-off are audit events. The admin area has a new
    "Access review" tab.
- **Explorer, SQL over the cache (spec 093, ADR-0040):** the new `/explorer` page and
  `POST /api/explorer/query` run one `SELECT` over up to eight series of a workspace in a
  time window; each series is a table with `ts`, `value` and `quality`, raw or with the
  approved corrections. The engine is DataFusion (`datafusion` 56, the one new dependency).
  Every query runs in a process of its own, started without a shell and with none of the
  api's environment, so user SQL has no way to PostgreSQL or to the store; anything but a
  single query is refused (`CREATE`, `INSERT`, `COPY`, `SET`, `EXPLAIN`, several statements,
  paths and URLs as tables), and a query over the timeout (`TABAYYUN_EXPLORER_TIMEOUT_S`,
  default 10 s) is killed with its process group and answers 408. Input rows, result rows,
  memory and queries at a time are bounded by five more `TABAYYUN_EXPLORER_*` settings;
  results download as CSV in the browser. Open to every member and to API tokens with `read`.
  The core's cache reader gains an optional row limit (`Cache::read_limited`,
  `Cache.read(..., max_rows=)` in the wheel) that stops decoding and fetching once a window
  holds more rows than allowed; the Explorer reads through it.
- **ClickHouse, Cognite Data Fusion and AWS IoT SiteWise connectors (spec 092, ADR-0039):**
  three new source types, `clickhouse` (HTTP interface, read-only, Arrow answers; table and
  column names are validated, every value is a query parameter), `cognite` (REST v1 with
  OAuth client credentials, search and metadata import) and `sitewise` (REST with
  Signature Version 4, property alias or `<assetId>/<propertyId>`). They speak HTTP through
  the network policy and need no vendor SDK. A contract test suite
  (`api/tests/connector_contract.py`) states what every connector must do; the synthetic
  connector and the three new ones pass it. The fixtures are written from the vendors' API
  references: none of the three has run against a live system yet. Migration 0045 widens
  the source type check. Plain `http://` to ClickHouse is accepted only inside
  `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS`.

## [0.8.0] - 2026-12-29

### Added
- **Workers on several nodes, queue partitions and an Arrow Flight option (spec 091,
  ADR-0038):** worker nodes share the queues, each named by `TABAYYUN_NODE_NAME`; the jobs
  of a worker that stops sending heartbeats go back to the queue after
  `TABAYYUN_WORKER_STALLED_AFTER_S` (`tabayyun.requeue_stalled_jobs`, every minute), and
  every task now stands being run a second time. `TABAYYUN_RUN_PARTITIONS` (1 to 16)
  splits the run queue by workspace into `runs.<k>`, which `TABAYYUN_WORKER_QUEUES` can
  name; a worker that serves `runs` serves every partition. `TABAYYUN_ROLE=flight` starts
  an optional Arrow Flight service (compose profile `flight`, port 8815) that streams a
  series' raw or corrected samples as record batches to a caller with an API token.
  Migration 0044 makes the reaper of stale runs leave a run whose job waits for that
  recovery. Nodes must share the Parquet cache (S3 or a common volume). With one node and one
  partition nothing changes.
- **Operating-mode segmentation (spec 090, ADR-0037):** a series says in
  `metadata.operating_modes` when its asset is idle (a threshold on its own value, held for
  a minimum duration) and when it was in maintenance (listed windows); everything else is
  running. On such a series the twelve checks that judge values against what is usual
  (`mode_aware` in the catalogue: flatline, operational range, spikes, rate of change, drift
  and the like) see the running samples only and compare them with the baseline's running
  profile, every finding carries `evidence.mode`, a profile holds `by_mode.running` and
  `by_mode.idle`, and a run reports `idle_fraction` and `maintenance_fraction`.
  `GET /api/series/{id}/modes` returns the shares and the windows; the series page edits
  the definition and lists them. A change of the definition makes the baseline due. A
  series without `operating_modes` is checked exactly as before.
- **Fleet baselines by asset type (spec 089, ADR-0036):** a workspace defines asset types
  ("Centrifugal pump, discharge pressure") that carry thresholds for single-series checks
  (`/api/asset-types`, "Asset types" page, migration 0043), and a series is of at most one
  type (`PATCH /api/series/{id}` with `asset_type_id`, or in bulk). In a suite run each
  parameter comes from the first of: a rule of the suite that matches the series, the
  suite's own value, the series' asset type, the core (metadata, baseline or default). A
  change of an asset type reaches the next run of every suite on its series; a run keeps
  the types' values as they were, and a re-scoring resolves them from there (which type a
  series is of is read again, like its unit and kind). Rules can ask for
  `asset_type` in `where`, `GET /api/suites/{id}/thresholds?series_id=` and "Why this
  threshold" on the suite page name the source of every value for one series, and
  `runs.stats.templates` counts the series each asset type decided.
- **Embedded charts with a signed token (spec 088, ADR-0035):** a workspace admin creates an
  embed key and names the origins that may frame its charts (`/api/embed-keys`, "Embeds" tab
  in the admin area, migration 0042). The customer's server signs a JWT (HS256, at most
  `TABAYYUN_EMBED_MAX_SECONDS`, 3600 by default) that names one series and every parameter
  of its chart; `GET /api/embed/frame?token=…` answers with a page that holds the chart as
  inline SVG and no script, framable only by the key's origins (`frame-ancestors`). Every
  refused token gets the same 404 page; a request over a limit gets that page with 429, and
  an unreadable store with 503. A key's secret is shown once and not stored: it is derived
  from the session secret and the key's id. The edge leaves `Content-Security-Policy`,
  `X-Frame-Options` and `Cross-Origin-Resource-Policy` to the api under `/api/embed/*`; an
  operator's own proxy has to do the same (`deploy/README.md`).
- **API tokens and service accounts (spec 087, ADR-0034):** a workspace admin creates a
  service account with the role `viewer` or `editor` and issues tokens for it
  (`/api/service-accounts`, "API tokens" tab in the admin area, migration 0041). A token is
  sent as `Authorization: Bearer tby_…`, is shown once, always expires
  (`TABAYYUN_API_TOKEN_DEFAULT_DAYS` 90, `TABAYYUN_API_TOKEN_MAX_DAYS` 366) and can be
  revoked; the database holds only its keyed hash. It acts in its one workspace with the
  lower of the account's and its own role, and only on routes that read or write the
  workspace's data: the admin API, the caller's own account, shares, source credentials,
  publish targets, publishing, approving a correction and managing tokens stay with a
  signed-in person (403 `token_not_allowed`). Every unusable token gets the same 401
  `invalid_token`; failures are limited per client address. `deploy/README.md` ("API
  tokens") has an example. Not yet tried behind staging's proxy.
- **Threshold suggestions with a value (spec 086):** for `tby.spikes` (`t`), `tby.flatline`
  (`min_duration`), `tby.completeness` (`min_gap`) and `tby.value_type` (`max_nan`) a
  suggestion now names the parameter, its current value for the series and the smallest
  loosening that would not have raised the findings marked as false positives, with what
  that costs (how many of the series' recent findings it silences and how many of those
  were confirmed by a correction), capped so that one extreme case cannot switch a check
  off. An editor accepts it (`POST /api/threshold-suggestions/{id}/accept`), which writes a
  rule for that one series into the suite the findings came from; nothing changes without
  that. `GET /api/threshold-suggestions` and a "Suggestions" page under the findings inbox
  list the workspace's suggestions. Migration 0040.
- **Write-back to a historian (spec 085, ADR-0033):** a publish target can be a PI Web API
  or OPC UA source of the workspace (`type` `pi_web_api` or `opc_ua`, migration 0039). A
  publication then writes the series' corrected layer through that source's connection into
  a tag of its own, named by the target's `suffix` (`FI-101` → `FI-101.CORR`) or its `tags`
  map. A tag any series of the source is read from is refused when the target is saved
  (`maps_to_source`) and again right before the write (`would_write_source`); PI points and
  OPC UA nodes are not created, and an OPC UA node takes values only through the
  HistoryUpdate service. Tested against the repository's fake PI server and an OPC UA
  fixture; not yet run against a real PI or OPC UA historian. `deploy/README.md` ("Writing
  back to a historian") says which rights the historian account needs.
- **Redundant sensors: SIS discrepancy override and growing deviations (spec 078):**
  `tby.redundant_disagreement` takes `sis_discrepancy`, the discrepancy limit the loop's SIS
  is configured with: it overrides the learned tolerance (`tolerance_source: sis`; an
  explicit `tolerance` still wins). A member whose deviation stays within the tolerance but
  grows steadily over the trailing `growth_window` (default 24 h; Theil–Sen slope, Kendall's
  τ ≥ 0.6) by at least `growth_min` (default a quarter of the tolerance) gives a medium
  `growing_deviation` finding before it crosses the limit the SIS trips at; a pair's growing
  difference is one finding on the first member with `suspect` null. No new check id
  (catalogue stays at 41 ids).

- **Choke-vs-flow consistency and the pressure/temperature preset (spec 077):** a `well`
  group takes the optional roles `choke` (opening, %) and `flow` (the flow it controls),
  at most one of each (migration 0038). Check 40 `tby.choke_flow` aligns the pair, leaves
  out the group's shut-in windows and reports runs of `choke_open_no_flow` (choke above
  `open_at` 0.5 % with |flow| at or below `zero_flow`) and `flow_while_closed` (choke at or
  below `closed_at` with |flow| above `zero_flow`) of at least `min_duration` (1h) as one
  finding per run on the choke's series, with a daily `choke_open_no_flow_samples` /
  `flow_while_closed_samples` metric; a throttled opening, a missing value and a shut-in
  bin end a run, and a group without both members is not judged. `tby.correlation_break`
  gains `preset`: `pressure_temperature` expects the pair to move together (the reference
  magnitude, positive) and reports an inverted pair as `moved against`. The catalogue has
  42 ids (28 series, 14 group).
- **Linear runs as episodes (spec 074):** `tby.interpolation_artifacts` keeps its run
  detection and `max_share` gate and reports them per ADR-0011: linear runs that start
  within `merge_gap` (`"auto"` = max(1 h, 10 × interval)) of an episode's end are one
  finding (`samples`, `run_samples`, `runs`, `duration_ns`, `from`, `to`), and more episodes
  than `max_findings` (5) collapse into one low summary finding with `summary_of`,
  `largest_episodes` (at most `max_listed`, 10) and the linear share. The affected fraction of
  an episode, and of the summary, is the linear share (`samples / n`), never the span that
  includes the non-linear gaps, so scores do not change (ADR-0011). `max_run_findings` is
  dropped (a stored config that carries it still loads). Parameters are validated when the
  check is built (`InvalidParams` naming the check). The 43 straight stretches of a 3W
  P-TPT series become at most 5 findings. No new check id (catalogue stays 41).
- **Quality-code sub-findings for OPC UA status codes (spec 076):** the `opc_ua` connector
  now keeps the raw OPC UA `StatusCode` of every sample as an optional `quality_code` column
  beside `(ts, value, quality)`, the fetch engine carries it into the Parquet cache (a
  nullable column; objects written before have none) and the core frame keeps it. `tby.quality_flags`
  reports one sub-finding per run of samples flagged `Good_LocalOverride` ("manual override"),
  `Good_Clamped` ("clamped at limit") or an `Uncertain_*` code other than `SubstituteValue`
  ("uncertain status"), severity medium, with the raw status code in the evidence, independent
  of the share limits; frames without codes give exactly the findings they gave before. No
  new check id (the catalogue stays at 41).
- **Historian compression (spec 075, ADR-0031):** a series' metadata can say how its
  historian compressed it (`compression`: `exc_dev`, `comp_dev`, `comp_max_s`); for a PI
  point the settings the connector stored (`ExcDev`, `CompDev`, `CompMax`, `Compressing`)
  are used without anyone setting them. On such a series `tby.flatline` holds back flat runs
  within CompMax, `tby.interpolation_artifacts` the straight lines retrieval draws between
  archived points and `tby.resolution_loss` steps of the dead band's size: each gives at
  most one finding of low severity that names the settings, and a run longer than CompMax
  is still reported as stuck. On a synthetic compressed pressure signal a run goes from 69
  findings to 8. `"compression": {}` in a series' metadata switches the rule off.
- **A well's shut-in state masks flatline, negative and range findings (spec 073):** a new
  group kind `well` names a well's measured `signal` series and the `state` series that says
  whether it is shut in (exactly one state, at least one signal; migration 0037). A usable
  state sample at or below the group's `state_max` (default 0; 0.5 also counts a half-open
  valve) masks the signals from its timestamp to the next usable state sample, at most `hold`
  (default 5m); a longer gap is unknown, not closed, and quality bad or uncertain does not
  speak. `tby.flatline`, `tby.non_negative` and `tby.physical_range` skip masked samples, a
  masked sample breaks a run (a stuck run that starts before the shut-in is reported for its
  open part) and each reports a `shut_in_fraction` metric; the frozen-frame rule counts only
  unmasked samples. No new check id (the catalogue stays at 41 ids). Bad `state_max` or
  `hold` are refused naming the group before any check runs; a run that does not include the
  state series has no mask.
- **Turbine stoppages matched against the event log (spec 072):** a `turbine` group takes
  the optional member `event_log` (a sparse series of integer event codes at their own
  timestamps; no unit; at most one; API role `event_log`, migration 0036) and check 39
  `energy.wind.event_log` matches every stoppage episode (power at or below 1 % of rated
  with wind inside `[cut_in, cut_out]` and its wind-speed bin's centre above zero, at least
  `min_duration`) against it. An event with a code in `codes` (any code when empty) within
  `[start − match_before, end + match_after]` explains the episode (no finding,
  `logged_minutes`); an episode the log does not explain is one `unlogged_stop` finding on
  the power series — `unlogged_icing` when the group's temperature member's mean in the
  window is at or below `temp_max` — with `nearby_codes` in the evidence and
  `unlogged_minutes` per day. The catalogue has 41 ids (28 series, 13 group).
- **A signal's statistics against its mean (spec 071):** a new group kind `statistics` names
  a signal's mean and the minimum, maximum and standard deviation channels its source
  records beside it (`mean` and at least one of `min`, `max`, `std`, at most one each, in
  the mean's unit; migration 0035), with the channels optional. Check 38
  `tby.statistics_channels` aligns them on the common grid and reports `min_above_mean`,
  `max_below_mean` and `negative_std` as episodes on the channel's series (`tolerance`
  0.1 % of the mean, `min_duration` one bin), with an `implausible_samples` metric per UTC
  day. The statistics rule that checks 30, 33 and 34 named as not built (migration 0035).
- **Declining performance ratio over the window (spec 070):** check 37
  `energy.pv.performance_trend` runs on a `reference` group with a `power` member (the
  judged solar days of check 36, shared in `performance_ratio::judged_days`). With at least
  14 judged days the Theil–Sen slope of the daily PR against the day offset since the first
  judged day gives the fitted drop (`−slope × span`); a drop of at least 0.05 (`max_drop`)
  is one `declining_pr` finding on the power series with the judged days, slope per day,
  drop, first and last PR, limit and interval. A constant or rising PR gives no finding and
  one bad day does not move the median slope. No metric (the daily PR is check 36's `pr`
  metric); the catalogue has 39 ids (28 series, 11 group).
- **IEC 61400-12-1 filter presets for the turbine power curve (spec 069):** check 30
  (`energy.wind.power_curve_outlier`) gains an opt-in `iec_filter`. A turbine group may carry
  the optional members `air_pressure` (Pa, hPa, mbar or kPa), `wind_direction` (°) and
  `status` (a code, no unit) beside `temperature`; with the filter on, wind speed is
  normalised to `ref_air_density` (1.225 kg/m³) by air density ρ = p / (287.058 × (t +
  273.15)), a wake sector around `sector_centre` (half-width `sector_width`, wrapping at
  north) and status codes outside `status_ok` are excluded before the bins, the day's
  `filtered_share` metric counts them, and findings name the filter and the normalised wind
  speed. A missing member skips the group naming it. The new roles are in the core, the
  bindings, the API and migration 0034; the catalogue stays at 38 checks.
- **Daily performance ratio against the reference and its gap bias (spec 068):** a
  `reference` group takes an optional `power` member (one series in a unit of power, with
  `ac_capacity` in its metadata) and check 36 `energy.pv.performance_ratio` compares the
  reference with the power aligned on the coarser interval. Per solar day
  `PR = 1000 × energy / (ac_capacity × reference insolation of the pairs)`, judged with at
  least 6 pairs; the gap bias — the share of the day's reference insolation whose bin has no
  power — is reported per day as `gap_pct` and a day with more than 10 % unpaired is not
  judged. `low_pr` reports a run of at least 7 judged days at or below 0.70 as one finding
  on the power series (with `gap_pct`); every judged day gets a `pr` and a `gap_pct` metric.
  The catalogue has 38 ids (28 series, 10 group).
- **Soiling and pyranometer drift against a reference (spec 067):** a new group kind
  `reference` pairs a plant's irradiance sensor (`plant`) with a reference measurement of
  the same quantity (`reference`, both in W/m²; migration 0033) and check 35
  `energy.pv.reference_ratio` compares them. Per solar day the daily ratio of the plant's
  sum to the reference's sum is judged (at least 6 pairs above 100 W/m²); a day 1 % above the
  previous judged day is a cleaning cycle. `soiling` reports a run of at least 7 judged days
  at or below 3 % under the cycle's clean level; `pyranometer_drift` reports a Theil–Sen
  change of at least 2 % over at least 28 judged days that never recovered. A `ratio`
  metric is written per judged day; the catalogue has 37 ids (28 series, 9 group).
- **Physics-aware imputation (spec 066):** two more repair operations. `impute.clear_sky`
  fills a gap in a PV plant's power or in an irradiance series with the site's clear-sky
  curve, scaled by what the neighbouring days gave at the same solar time and by the level
  of the rest of the day (the series needs a location). `impute.power_curve` fills a gap in
  a turbine's power from the wind speed at it through the turbine's own power curve; the
  wind speed is the `wind_speed` member of the series' `turbine` group, and the correction
  records which series it was. On synthetic data a three-hour gap on an overcast day comes
  back within 1 % of the day's energy (like-day: 29 to 36 %), a whole day among days of
  like weather within 4 %, a turbine's withheld day within 2 %; not yet run on PVDAQ or
  Kelmarsh data. Both are corrections in the API and the web form, steps of
  `impute.precedence` and steps of a repair flow.
- **Clear-sky and daily insolation limits, capacity data shifts (spec 064):** two PV checks.
  `energy.pv.clearsky` (check 31) compares global horizontal irradiance with the Haurwitz
  clear-sky model, averaged over the sample's interval (so 15-minute or hourly interval means
  are not above the model for the sun's movement within the interval): samples above
  `csi_max` (1.1) for `min_duration`, and solar days whose
  measured insolation is below 0.4 or above 1.25 of the clear-sky day of the positions that
  hold a sample (`insolation_low`,
  `insolation_high`; days need 80 % of their expected daylight samples). It needs
  `latitude`/`longitude` (without them it is skipped as missing metadata). `energy.pv.capacity_shift`
  (check 32) looks for a lasting step in a plant's daily peak over `ac_capacity` (binary
  segmentation over the judged solar days, the 80 % upper quantile of the `2 × min_days` days
  on each side of a cut, so a cloudy week at the cut does not lower a lasting level, a step
  whose lower level lasts — the 90 % upper quantile of the `2 × min_days` days on
  its side of the cut stays at or below the midpoint, at most one of fourteen days above it,
  and that side is not clipped shorter than the fortnight — so scattered cloudy days are no
  step while a plateau of two weeks between steady stretches counts,
  at least 10 % change; among the cuts within 2 % of the largest
  change the day of the step is the one with the fewest judged days on the wrong side of
  the midpoint in its two `2 × min_days` neighbourhoods, so noise on the plateaus does not
  move it); its days are solar
  days with a location and UTC days without one. Neither needs a migration; the catalogue
  has 36 ids.
- **Wind-speed limits and the turbine icing signature (spec 065):** two wind checks.
  `energy.wind.speed_limits` (check 33) flags a wind-speed series in m/s below `min` (−0.5)
  or above `max` (60 m/s) in episodes of 30 minutes (`below_min`, `above_max`).
  `energy.wind.icing` (check 34) runs on a `turbine` group with an optional `temperature`
  member in °C (new role `temperature`, migration 0032): `icing_stop` when a turbine gives no
  power for 2 h with wind inside `[cut_in, cut_out]` at or below `temp_max` (0 °C), and
  `icing_derate` when its power sits at least 25 % below its wind-speed bin's centre while
  cold. The catalogue has 36 ids.
- **Estimation presets and substitution codes in the corrections form (spec 063):** the
  "Correct a window" form offers the estimation presets of `GET /api/corrections/presets`
  (UBP, AEMO) in an **Estimation preset** select; choosing one shows the standard's summary
  and its steps with their substitution codes and citations, and previews and proposes with
  `{preset, from, to}`. The repair select gains `impute.zero` and `impute.previous_year`
  ("Years back", 1 to 4), and a correction's `substitution` shows in the list and the detail
  ("AEMO preset, codes 17, 15"). Web only; no API change.
- **Estimated share in the browser (spec 062):** the series page of a meter's interval series
  (the `interval` member of a `metering` group) shows the monthly estimated share that
  `GET /api/series-groups/{id}/estimated-share` answers — per local month of the workspace's
  timezone the intervals, the estimated ones and their share as a percentage, for the layer
  the page shows (raw or `corrected@latest`), with previous/next year. Any other series
  shows no panel; no API changed.

### Changed
- **A `null` in a suite rule sets nothing (ADR-0036):** a rule's `params` with `null` for a
  parameter used to send the series back to the core's decision even where the suite's
  check set a value; the suite's value now applies. Only parameters the core decides at
  run time accept `null` at all.

## [0.7.0] - 2026-12-20

### Added
- **`impute.seasonal` and `impute.kalman` (spec 061):** two more repair operations.
  `impute.seasonal` fills holes and missing timestamps with the series' rhythm (the mean of
  the samples a whole number of periods away) at the level the series has at the edges of
  the gap; `impute.kalman` takes the level from a local-level Kalman smoother over the
  samples around the window, with the rhythm taken out when a period is given, and never
  extrapolates. On a synthetic daily cycle whose level drifts, both fill gaps of 6 and 24
  hours within 2.1 % of the series' range (like-day: 9 to 22 %). Both are corrections in the
  API and the web form and can be steps of `impute.precedence`.
- **Repair flows (spec 059, ADR-0010):** a workspace defines a scheduled pipeline of 1 to 8
  repair steps over a dataset — the core's operations in order (filter: `mask`, `clamp`,
  `dedupe`, `transform.affine`; impute: `impute.*` including precedence; align:
  `align.resample`) and an optional last `publish` step naming publish targets — triggered by
  a cron schedule, on request or after a successful run of a suite, under an approval policy
  `auto` (the flow approves and publishes what it computed) or `editor` (an editor decides;
  one repair step per `editor` flow, a pipeline of several steps runs with `auto`).
  `/api/repair-flows` with run history and `.../{id}/run`; migration 0031 adds `repair_flows`,
  `repair_flow_runs` and the claim function. An unexpected error in one series stays on its
  summary entry and the other series still run; a flow that cannot be queued does not stop
  the other due flows of that tick.
- **Estimation methods and substitution codes (spec 057):** `impute.zero`,
  `impute.previous_year` and `impute.precedence` in the core's repair module; the precedence
  tries imputing operations in order, each filling what the earlier ones left and none
  building on what an earlier one wrote. `GET /api/corrections/presets` lists the estimation
  presets `ubp` and `aemo` (AEMO's substitution types 17, 14, 15, 51 and 19 in their
  published order); a correction proposed with `preset` stores the precedence and carries
  `substitution: {"preset": "aemo", "codes": [...]}` with the codes of the steps that wrote
  samples. Migration 0030 adds `corrections.substitution`. The corrections form does not
  offer presets or the new methods yet.
- **Structured logs (spec 055):** the api, the worker and the migration step write one line
  per event on stdout with the same keys (`timestamp` in UTC, `level`, `event`, `logger`,
  `service`, `commit`, `request_id` or `job_id`); `TABAYYUN_LOG_FORMAT=json` (the default in
  `prod`) makes each line one JSON object, uvicorn's, Procrastinate's and Alembic's lines
  included. `TABAYYUN_LOG_LEVEL` sets the level and is now read: `debug`, `info`, `warning`
  or `error` in any case (`notset`, `warn`, `critical` and `fatal` are taken as the nearest of the four);
  any other value stops the api, the worker and the migration at start.
- Every response carries `X-Request-ID` (a well-formed id of the client is kept, anything
  else replaced); the id is on every log line of the request and of the jobs it queued, and
  in the body of a 500. The web shows it with a server error.
- The audit log records sign-ins, sign-outs, ended sessions with the reason, failed sign-ins
  and refused requests of a signed-in user (`auth.signed_in`, `auth.signed_out`,
  `auth.session_revoked`, `auth.sign_in_failed`, `auth.refused`; a refusal at most once per
  user, route, method and minute). The audit page filters by them.
- The Keycloak realm template keeps user and admin events for 90 days; `deploy/README.md`
  ("Logs") and `deploy/caprover.md` say how to collect the lines. A realm imported from the
  earlier template needs the events switched on by hand (`deploy/caprover.md`, 4a step 9).
- **Install paths (spec 053):** a draft Helm chart for Kubernetes (`deploy/helm/tabayyun/`: api,
  worker, optional plugin worker, web, the pinned TimescaleDB image as a StatefulSet or an
  external database, optional Ingress; reads an existing Secret and creates none), an air-gap
  bundle (`deploy/airgap/bundle.sh` saves the three images with a manifest and checksums,
  `install.sh` verifies, loads and waits for the API) and backup/restore scripts
  (`deploy/backup/`: `pg_dump -Fc` plus the cache archive, restore onto an empty database or
  with `--force` for a plain PostgreSQL dump; a TimescaleDB dump only into an empty database)
  with the runbooks `docs/runbooks/backup-and-restore.md` and
  `air-gapped-install.md`.
- **VEE rule presets (spec 056):** a new suite can start from the published thresholds of a
  metering standard: `ubp`, `aemo`, `elexon-weekly`, `elexon-daily` and `mhhs` set the
  parameters of the register reconciliation, usage plausibility, reactive-without-active and
  redundant-disagreement checks, each value with its publication and section
  (`GET /api/suites/presets`; `POST /api/suites` with `preset`). On `/suites/new` the **Rule
  preset** select fills the checks and shows every value with its citation. A preset is a
  template: the suite's checks are its own afterwards.
- **Estimation methods and substitution codes (spec 057):** `impute.zero`,
  `impute.previous_year` and `impute.precedence` in the core's repair module; the precedence
  tries imputing operations in order, each filling what the earlier ones left and none
  building on what an earlier one wrote. `GET /api/corrections/presets` lists the estimation
  presets `ubp` and `aemo` (AEMO's substitution types 17, 14, 15, 51 and 19 in their
  published order); a correction proposed with `preset` stores the precedence and carries
  `substitution: {"preset": "aemo", "codes": [...]}` with the codes of the steps that wrote
  samples. Migration 0030 adds `corrections.substitution`. The corrections form does not
  offer presets or the new methods yet.
- **DST interval count and the monthly estimated share (spec 058):** check 5
  (`tby.sampling_regularity`) judges the expected samples per local day of its new `timezone`
  parameter (default `UTC`): 92/96/100 quarter-hours on a clock-change day pass, any other
  day count is a finding; an unknown zone is refused when the check is built.
  `GET /api/series-groups/{id}/estimated-share?year=…` returns, for a metering group's
  interval series, the intervals, estimated samples and their share per local calendar month
  of the workspace's timezone, from the raw layer or a corrected layer. Part (c) is on by
  default (`timezone` UTC) for every suite that has check 5: from the next run, a day with a
  missing sample also raises a check 5 finding and lowers the integrity score beside the
  completeness finding. A day holds no sample only if none of its grid positions does (a
  sample belongs to the nearest grid position), and `min_regularity` 0 still switches part
  (a) off as before.
- **Check 5 takes the workspace's timezone (spec 060):** a suite created in a workspace whose
  zone is not `UTC` stores `timezone` on check 5 (`tby.sampling_regularity`) as that zone,
  unless the suite's own checks name one; the zone is the suite's own afterwards, so a later
  change of the workspace's zone touches no stored suite (`PATCH` fills nothing), and a `UTC`
  workspace stores no override; a zone the core refuses (`Factory`) is left out and check 5
  stays on `UTC`.
- **Security pass 2 (spec 051):** an OWASP ASVS 5.0 Level 2 self-assessment with a verdict
  and evidence per requirement (`docs/security/asvs-l2-self-assessment.md`: of the 204 that
  apply, 136 met, 62 partly, 6 not met), a threat model (`docs/architecture/threat-model.md`)
  and a page for a pen tester (`docs/security/pentest-prep.md`).
- Release images are signed with cosign (keyless), and the release verifies the signature,
  the SBOM and the provenance of each image before it gets a tag; `deploy/README.md` says how
  to verify an image. The first release after this change is the one that shows it (the
  spec's criterion stays open until then).
- `cargo deny` (advisories, licences, bans, sources) and a licence check of the web's
  production dependencies run in CI; Dependabot waits seven days before it proposes a release.
- **Performance run (spec 050, ADR-0027):** `tabayyun bench run` generates synthetic series
  and measures profile, every built-in single-series check and the score, optionally through
  the Parquet cache, with time per stage, memory and a projection for 100 000 series on 8
  cores. Every built-in check, profile, score, downsample, alignment and the cache codec have
  a criterion benchmark (`cargo bench -p tabayyun-core`). Measured on 4 cores: 100 000
  series of one year at 15 minutes in 9.2 minutes with 21 MiB; `docs/performance.md` has the
  numbers and what was not measured.
- **Detection benchmark (spec 052):** `tabayyun bench detect` injects one fault per check
  into synthetic series (100 faulted and 100 clean per scenario) and prints detection and
  false-positive rates per check; the published table is `docs/detection-benchmark.md`.
  All 21 covered checks detect their fault in 100 of 100 series, and 20 of 21 are silent
  on clean series; `tby.spikes` raises a spurious spike on 11 of 100 clean series
  (0.004 % of samples, follow-up in `TASKS.md`). The four domain single-series checks and
  the seven group checks have no scenario yet.
- **Sharing a report (spec 049):** a report can be shared like a series or the overview, to
  a user or a team of the org or by a link with expiry and optional password. The reader
  sees the report's kept issues, each on the page and as PDF and CSV, and nothing of its
  recipients, schedule or emails; an issue made later is part of the share. Deleting a
  report ends its shares at once. "Share" on the report page; the link page and "Shared
  with me" show a report. Migration 0029.
- **Quality reports (spec 048, ADR-0026):** a report is the overview of the last 7, 30 or 90
  full UTC days, for the workspace or narrowed to an asset path or a source. Each issue is
  stored as made and can be read in the web app, as a PDF summary and as a CSV with one row
  per series (up to 5 000); the newest 30 issues of a report are kept. A report can have a
  schedule (at most once a day) and up to ten recipients, who get the issue by email with
  both files attached. `/api/reports` with its issues, `series.csv` and `report.pdf`; pages
  under `/reports`; `docs/reports.md` for operators. Migration 0028.
- **Plugin checks (spec 046, ADR-0025):** an operator puts a directory with a `plugin.yaml`
  and a Python file under `TABAYYUN_PLUGIN_DIR`; its checks appear in the catalogue as
  `plugin.<plugin>.<check>`, can be added to a suite with parameters, and their findings are
  stored and scored like those of built-in checks. They run in a child process of a worker
  that serves the `plugins` queue, behind resource limits, Landlock and a seccomp filter: no
  network, no file writes, no reading outside the Python installation and the plugin's own
  directory, no starting of programs. Without every layer the checks are skipped with the
  reason, unless `TABAYYUN_PLUGIN_SANDBOX=relaxed` (refused in prod). A plugin that crashes,
  hangs or answers nonsense costs that check on that series only.
- `GET /api/plugins` lists the installed plugins, manifests that failed to load and the
  sandbox layers of the host; `python -m tabayyun.plugins check <dir>` runs a plugin in the
  sandbox on a synthetic day. Guide: `docs/plugins.md`; example:
  `deploy/examples/plugins/example`.
- Compose: a `plugin-worker` service behind the `plugins` profile, with its own memory, CPU
  and process limits.
- **Rules per series and suites as YAML (spec 047, ADR-0009 tier 1):** a check in a suite
  can carry rules ("where the name matches `feeder-*` and the unit is kW or MW, use `t: 8`;
  where the kind is status, do not run it"); a run and a re-scoring resolve them per series,
  the first matching rule wins, and the run report says how many series each rule decided.
  The whole suite has a YAML form: `GET`/`PUT /api/suites/{id}/yaml`,
  `POST /api/suites/yaml`, and a YAML section on the suite's page with Copy, Edit and Save.
  A refused document answers 422 with the place (`checks[1].for_each[0].where.unit`).
  Rules apply to plugin checks too. Reference: `docs/suites-yaml.md`.

### Changed
- Request bodies are limited: 51 MiB on the two upload routes and 2 MiB elsewhere, answered
  with 413 `request_too_large` from the declared length before the body is read, and cut off
  at the limit when it is sent without one (a multipart body between 50 and 51 MiB is spooled
  and then refused by the route's 50 MiB file check).
- In prod the API serves neither the docs nor `/api/openapi.json`.
- An upload's file name and content type are stored as a plain name and a short printable
  type, whatever was sent.
- A new sign-in ends the session the browser held before.
- Faster with the same results: `tby.spikes` (about 3× on a year at 15 minutes),
  `tby.timestamp_integrity` (a pass when the series is in order, a sorted index otherwise,
  instead of a hash map; 17× on a year at 1 s), normalising a series that is already in
  order, and cache reads (two copies fewer, 40 % less memory on a large series).
- A narrowed overview or report lists only the sources it reads, with the series the
  filters match in each, so a report shared by link no longer shows the workspace's other
  sources; a PDF of a report whose filter matches no source says so instead of claiming
  the workspace has none. A manual issue of a report locks the report's row while it is
  made, so two at once cannot both prune the oldest issue.
- `tabayyun bench run` reports core-seconds from the stage times (not wall time × threads),
  starts at most one thread per series, calls a run a projection unless it was 100 000
  series on 8 threads of a machine with at least 8 cores, and refuses more than 63.2
  million samples per series (peak memory is about 80 bytes per sample per thread) with a
  sentence instead of building the frame.
- An email address with a control character is refused for alert rules as well (it passed
  the pattern before and failed at the database).
- The default `worker` service names its queues; a suite's checks in the API carry `origin`
  and `installed`.
- A suite's checks in the API carry `rules`; a suite name with a NUL character is refused;
  a schedule is at most 256 characters, and checks that take more than 248 KiB written as
  YAML are refused, so every stored suite can be saved again from its YAML form;
  a plugin check whose parameters the worker's manifest refuses for one series is skipped
  for that series only.

### Fixed
- `tby.distribution_drift` and `tby.noise_level` skip values outside a series' physical
  limits, in the segments and in the baseline (spec 054): fault codes like -9999 are
  `tby.physical_range`'s findings and made every day of Jena's wind speed look drifted.

## [0.6.0] - 2026-12-08

Sprint 12: sharing and the energy pack. Results can be shared with people, teams or by a link
that shows one thing and nothing else; the catalogue's 30 checks are all built, with metering,
PV and wind checks measured on public data; the app works on a phone and can be installed.
The patch releases v0.5.1 to v0.5.8 carried the sprint's earlier changes to staging as they
merged; the phone layout and the installable app arrive with this release.

### Added
- Phone layout and installable app (spec 045, ADR-0024): below 768 px the navigation is a
  bottom bar (Overview, Findings, Series, Runs, More) and a menu; table regions are named and
  can be scrolled with the keyboard. The manifest is complete (id, scope, maskable icon,
  shortcuts), "Install app" is offered where the browser allows it, and a service worker
  caches the application shell only: offline, Tabayyun opens and says it is offline; API
  answers are never cached. A notice offers a reload when a new version is ready.
- PV clipping and the wind power curve (spec 044, ADR-0023): `energy.pv.clipping` (check 29)
  finds the level at which a PV plant's power is cut off, writes the clipped share of each
  day and reports clipping the data does not flag; it runs on power series that carry
  `ac_capacity` in their metadata. `energy.wind.power_curve_outlier` (check 30) compares a
  turbine's power with the wind speed of a series group of the new kind `turbine`: episodes
  off the turbine's own power curve, and stretches with wind but no power. Measured on PVDAQ
  system 4 and Kelmarsh turbine 1; the defaults follow those measurements. All 30 catalogue
  checks are built (check 30 without its statistics rule). Migration 0027.
- PV checks against the sun (spec 043, ADR-0022): the core computes the solar position from
  a site's latitude and longitude, which a series carries in its metadata (`latitude`,
  `longitude`, and `irradiance_component` for irradiance). `energy.pv.irradiance_limits`
  (check 27) flags irradiance beyond the BSRN limits and values at night;
  `energy.pv.irradiance_consistency` (27b) compares global, direct and diffuse irradiance of
  a series group of the new kind `irradiance`; `energy.pv.time_shift` (check 28) finds
  stretches in which a daily curve is shifted against solar noon, as a wrong time zone or
  daylight-saving timestamps make it. Measured on PVDAQ system 4; the defaults follow that
  measurement. Migration 0026.
- Metering checks (spec 042, ADR-0021): a series group of the new kind `metering` names a
  meter's interval series and, where it has them, its register and reactive series.
  `energy.metering.register_reconciliation` (check 25) flags reading periods in which the
  sum of the intervals differs from the register's advance by more than the tolerance, with
  rollover and meter multiplier. `energy.metering.usage_plausibility` (check 26) flags days
  with unusually many zero intervals and average daily usage that left its history;
  `energy.metering.reactive_without_active` (26b) flags reactive energy while active energy
  is zero. The thresholds of UBP, AEMO and Elexon/MHHS are parameter values listed in the
  catalogue. Migration 0025.
- Shares (spec 040, ADR-0020): a workspace admin lets a user or a team of the org, or
  anybody with a link, see one series, one fixed findings list or the overview, without
  making them a member of the workspace. What a share shows is fixed when it is made
  (window, layer, filter) and cannot be widened. A link works without login, always
  expires (`TABAYYUN_SHARE_LINK_TTL`, at most `TABAYYUN_SHARE_LINK_MAX_TTL`), can have a
  password and can be revoked; only a keyed hash of its token is stored. Links can be
  switched off per workspace. Creation, change, revocation and every link view are in the
  audit log; the `expire_shares` job closes shares that have run out.
- Shares in the browser (spec 041): a "Share" button on a series, on the findings list and
  on the overview opens a dialog with People and Link; it says what the share will show
  and shows a new link once, with a copy button. `/share/{token}` is a page without login
  and without navigation, with a banner naming what is shared, by which workspace and
  until when. Grantees find their grants under "Shared with me". Admin → Shares lists and
  revokes a workspace's shares, and a workspace can switch links off. The edge serves
  `/share/*` with `no-referrer`, `noindex` and `no-store`.

### Security
- `serde_json` 1.0.157 in the core (RUSTSEC-2026-0649: a `RawValue` taken from a map skipped
  JSON validation; RUSTSEC-2026-0650: parsing a deeply nested value could overflow the stack).

## [0.5.0] - 2026-12-01

Sprint 11: corrections v1. A window of a series can be repaired as a versioned layer above
the raw data, approved, re-scored, published and learned from. The patch releases v0.4.1 to
v0.4.10 carried these changes to staging as they merged.

### Added
- Threshold suggestions (spec 039): a daily job counts, per series and check, the findings
  marked as false positives and the rejected corrections of the last 90 days against the
  approved ones and, from three contradicting decisions on, records that the check looks too
  sensitive there. The series page shows the open suggestions with their counts; an editor
  can dismiss one. No value is suggested and no suite is changed yet.
  `TABAYYUN_SUGGESTION_WINDOW_DAYS` and `TABAYYUN_SUGGESTION_MIN_SIGNALS` set the rule.
- The audit events of a correction name the finding and check it answered, the proposer's
  reason and the decision's note; the audit log filters by corrections, findings, suites,
  publish targets and suggestions.
- Repair operations in the core (spec 034): `tabayyun_core::repair` applies `mask`, `clamp`,
  `dedupe`, `impute.linear`, `impute.like_day`, `align.resample` or `transform.affine` to a
  window of a series and returns a new frame plus a lineage with one row per sample that
  was changed, added or removed. The raw frame is only read, and the lineage gives the raw
  samples back.
- Corrections (spec 035): an editor proposes a repair for a window of a series with a reason
  (`POST /api/series/{id}/corrections`), the worker computes it on top of the series'
  approved corrections and stores the repaired window as the next version of the corrected
  layer (`corrected/v{n}` in the cache), and an editor approves or rejects it. What a
  correction changed is recorded as ranges with counts; the raw layer is never written. No
  page shows it yet (sprint 11).
- Reading a layer (spec 036): the series chart and profile, the compare chart, the scatter
  and a group's residual take `layer=raw` (the default), `corrected@latest` or, for one
  series, `corrected@v{n}`. Without `layer` every answer is what it was.
- The corrected layer's score (spec 036): approving a correction scores the series'
  corrected layer with the checks of its last run, and its raw layer the same way. The
  series answers both (`corrected_score` with `raw`), and `GET /api/series/{id}/scores`
  filters by `layer`.
- Corrections in the browser (spec 037): on a series' page an editor marks a window on the
  chart (by drag, by typing or from a finding), chooses a repair, previews the curve before
  and after with the counts, and proposes it with a reason; the corrections are listed with
  their state, and an editor approves or rejects a computed one. Everybody can switch the
  chart and the profile to the corrected layer and sees the score pair, "61.0 → 94.0
  corrected". `POST /api/series/{id}/corrections/preview` computes a repair without
  storing anything.
- Publish targets (spec 038): a workspace names where corrected series are published, as
  a Parquet file per series in a folder under `TABAYYUN_PUBLISH_ROOT` or as rows in the
  `published_samples` table. Every approval publishes the series' corrected layer to the
  enabled targets, an editor can publish a series by hand, and each attempt is recorded
  with its state. The source is never written. Admin → Publish targets manages them.
- Download of a series (spec 038): `GET /api/series/{id}/export` returns a window of the
  raw or corrected layer as Parquet or CSV; the series page has a "Download" menu.

### Changed
- Procrastinate 3.12 with migration 0019, which runs its three "pre" schema migrations: jobs
  get a lock mode, a retry that collides with a queued job closes the running one instead
  of keeping its lock, and the lock check of the job fetch has an index. The old defer
  functions and the `(id, lock)` index stay until a later migration, so the worker of the
  previous release keeps working while a deployment upgrades.

## [0.4.0] - 2026-11-22

Sprint 10: suites, triage, alerts, overview. Quality is monitored continuously instead of
run by hand. The patch releases v0.3.1 to v0.3.8 carried these changes to staging as they
merged.

### Added
- Check suites (spec 027):
  - A suite names a dataset, a cron schedule (UTC, at most every five minutes) and the checks
    to run with their parameters. The worker starts a run for every due suite each minute; a
    suite whose previous run has not finished waits for its next time, and downtime is
    followed by one run.
  - `/suites` lists the suites with schedule in words, next and last run; a suite's page
    shows every threshold with where it comes from (override, default, the series' metadata
    or its baseline), "Run now", enable or disable, delete, and the run history.
  - `/api/suites` (create, read, list, change, delete, `POST …/runs`), `GET
    /api/checks/catalogue` with every check's defaults, and `GET /api/runs?suite_id=`. Runs
    carry `suite_id` and `trigger = "suite"`. Changes are written to the audit log.
  - The core gained the check catalogue and `validate` for check configurations; migration
    0012 adds `check_suites` and the runs' suite columns, 0013 the index for a suite's history.
- Baseline profiles (spec 028):
  - Every series with cached data gets a baseline: the profile of its trailing 28 days,
    without bad-quality samples and without the windows of its open critical findings.
    Baselines are stored with a version; the newest 30 are kept.
  - The worker refreshes each series about once a day (an hourly task queues those that are
    due, one job at a time); editors can refresh one at once.
  - The series page shows the baseline: version, window, what was used and left out, and the
    thresholds it gives the checks with the change against the version before.
  - `GET /api/series/{id}/baselines` and `POST /api/series/{id}/baselines`; dataset runs name
    the versions they used in `stats.baselines`. Migration 0014 adds `series_baselines`.
- Findings inbox (spec 029):
  - `/findings` lists the findings of a workspace across all series, filtered by status,
    severity, dimension, check, assignee, feedback and text, with the filter in the URL.
    Findings can be grouped by check, series or asset; the table loads while scrolling and
    draws only the visible rows.
  - Editors acknowledge, mute until a date with a reason, resolve, reopen, assign and mark
    false positives, one finding or many at once; what could not be changed is named. An
    expired mute opens the finding again.
  - Filters can be saved per user, and the current list exported as CSV.
  - Every change of a finding is written to the audit log with the acting user.
  - `GET /api/findings` gained filters and returns series name, asset path, assignee, the end
    of a mute and feedback; new are `/api/findings/groups`, `/bulk`, `/assignees`, `/export`
    and `/api/finding-filters`. Migration 0015 adds the columns and `finding_filters`.
- Live events (spec 030):
  - `GET /api/events` is a server-sent event stream of the workspace: `run.completed` when a
    run succeeded or failed (also when the reaper fails a lost run), `finding.created`
    when a run stored new findings, and `run.updated` when an upload's cache and coverage
    were written after it completed. Events travel through Postgres `LISTEN`/`NOTIFY`, so the
    worker's runs reach the browsers of every api process, and only with the commit that
    stored them.
  - The web app holds one stream per page frame and reloads runs, findings, series and
    suites when their events arrive: the findings inbox and the runs list update without a
    reload. Without the stream the pages work as before.
  - `TABAYYUN_EVENTS_MAX_STREAMS` (200), `TABAYYUN_EVENTS_HEARTBEAT_S` (15) and
    `TABAYYUN_EVENTS_MAX_AGE_S` (900) bound the streams of an api process. Migration 0016
    replaces the reaper function; no table changes.
- Alerts (spec 031):
  - An alert rule tells people outside the app what a run found: new findings from a
    severity upwards (optionally of certain checks, dimensions or assets), or a series whose
    score fell below a threshold. A finding that only recurred, and a score that stays below,
    tell nothing again.
  - Channels are email (needs `TABAYYUN_SMTP_HOST`) and webhook: a JSON `POST` with
    `X-Tabayyun-Event`, `X-Tabayyun-Delivery` and, when the rule has a secret, an HMAC-SHA256
    `X-Tabayyun-Signature` (needs `TABAYYUN_MASTER_KEY`, which seals the secret). Webhooks
    obey the connectors' address policy and follow no redirects.
  - A rule sends at most one notification per throttle time (default 60 minutes); matches in
    between are gathered into the next one. Sends are retried three times; every
    notification is kept with its outcome.
  - `/alerts` lists the rules with their last notification; workspace admins create, edit,
    enable, delete and test them, and everyone with access sees a rule's notifications.
  - `/api/alerts` (list, create, read, change, delete, `/channels`, `POST …/test`,
    `GET …/notifications`). Changes are written to the audit log without the secret or the
    full URL. Migration 0017 adds `alert_rules`, `alert_notifications`,
    `runs.alerts_evaluated_at` and the function that requeues unfinished notifications.
- Overview (spec 032):
  - `/` is the overview of the workspace (it led to the runs before): a tile per quality
    dimension with its mean, its lowest value and a sparkline of the last 7, 30 or 90 days,
    the worst 5 % of the series ranked by their lowest dimension, the new findings per day
    by severity with the unresolved counts, and every source with its health. Filters for
    window, source and asset path prefix live in the URL; the page reloads on live events.
  - `GET /api/overview?days=&asset=&source=` answers in under a second for 10 000 series.
  - Migration 0018 adds `score_days` (the last score of each series per UTC day, filled from
    the existing scores; runs keep it up to date) and an index on `findings`.
- Compare view scatter (spec 033):
  - "Scatter" on `/compare` plots one of the compared series against another: one point per
    bin of the grid the cross-series checks use, coloured by its time, for the chart's
    window. Points inside finding windows are ringed and the selected finding's are drawn
    stronger, so a correlation break shows as a part of the cloud that leaves the rest. The
    pair lives in the URL (`xy=`), and the points are also listed as a table.
  - `GET /api/compare/scatter?x=&y=&from=&to=&grid=&max_points=` returns the points, the
    number of bins and the Pearson correlation over all of them. Above `max_points` (default
    2000) the server returns a selection that keeps the cloud's density over time and the
    points that leave it.
  - The core gained `scatter` (Python: `tabayyun_core.scatter`).

### Changed
- `PATCH /api/findings/{id}` refuses fields it does not know (it ignored them before).
- Dataset runs judge a series against its stored baseline once it has one, no longer against
  the window they are checking. Rate-of-change, spike, noise, drift and resolution findings of
  a series can change with its first baseline. Upload runs are unchanged.
- `tby.spikes` takes the resolution for its scale floor from the baseline when the series
  declares none, no longer from the window under test.
- The api image runs on Python 3.15 (was 3.14) and its build stage on Rust 1.100. CI now
  builds the images on pull requests that touch a Dockerfile and starts the api image once.

### Security
- The core's `url` dependency is 2.5.9 (RUSTSEC-2026-0592, a stack overflow in
  `Url::origin()` on nested `blob:` URLs); it reaches the build through the object store
  client.

## [0.3.0] - 2026-11-15

Sprint 9: connectors and the series screen. The patch releases v0.2.1 to v0.2.10 carried
these changes to staging as they merged.

### Added
- Compare view (spec 018):
  - `/compare` shows 2 to 8 series on one time axis, with the whole view in the URL: one plot
    with two axes for up to two units, stacked lanes that share cursor and zoom for more.
  - Values can be shown raw, scaled to their range, as z-scores or as an index, computed from
    the window's raw samples; the readout keeps raw values and units.
  - Balances and pairs get a residual lane (inputs minus outputs, or A − B) with the loss
    band. Cross-series findings are shaded across all lanes, and a selected finding draws its
    suspect thicker and labelled.
  - A table view with CSV export, a keyboard cursor with a spoken readout, and links from
    findings and the series page ("Compare with…").
  - `GET /api/compare/chart` returns M4 points of the series on identical bins with each
    series' window statistics; `GET /api/series-groups/{id}/residual` returns the residual
    and its band. The core gained `residual`, `residual_chart` and `window_stats`.
- Connector framework (spec 021):
  - Connector sources are created and changed, enabled or disabled, given credentials, given
    series, checked and fetched under `/api/sources`, with a fetch history.
  - `fetch_window` fills coverage gaps: calls cut to the connector's limits, paced per
    source, retried on transient errors, with health per source.
  - Sources poll on their own `poll_interval_s`.
  - Dataset runs fetch what the cache lacks before checking.
  - The built-in `synthetic` connector generates deterministic series with optional faults.
- Connector credentials are write-only and encrypted with AES-256-GCM under
  `TABAYYUN_MASTER_KEY`, with key rotation (`python -m tabayyun.secrets rotate`).
- PI Web API connector (spec 022):
  - A `pi_web_api` source reads an AVEVA PI System over https, with Basic or bearer
    credentials and an optional private certificate authority.
  - Point search by name covers the PI Data Archive and, when configured, the PI Point
    attributes of an AF database.
  - Recorded values are paged past PI's silent `maxCount` cut. PI's quality flags and system
    states map to good, uncertain, bad and estimated.
  - The metadata import fills unit, limits and asset path. It keeps PI's exception and
    compression settings in the series metadata.
- Connector sources gain `POST /api/sources/{id}/search`, `POST /api/sources/{id}/metadata`
  and `GET /api/sources/{id}/fetches/{fetch_id}` (spec 022).
- OPC UA connector (spec 023, `asyncua` under ADR-0018):
  - An `opc_ua` source reads raw history from an OPC UA server, signed or signed and
    encrypted, with a client certificate generated per source
    (`GET /api/sources/{id}/client-certificate`).
  - The server certificate is pinned by its SHA-256 thumbprint.
  - Search browses the address space; history reads follow continuation points.
  - Status codes map to the four qualities: `Good_LocalOverride` and `Good_Clamped` count as
    uncertain, `Uncertain_SubstituteValue` as estimated.
  - The metadata import reads `EngineeringUnits`, `InstrumentRange`, `EURange` and the
    browse path.

- Web pages for connector sources and the series catalogue (spec 024):
  - `/sources` lists sources with health and last fetch, and `/sources/new` creates them.
  - `/sources/:id` checks, fetches, finds and adds points, imports metadata, holds the
    write-only credentials and settings, and pins OPC UA certificates.
  - `/series` searches and filters by source, unit, kind and score, with the filters in the URL.
- `GET /api/series` filters by `unit` and `score_max`. `GET /api/series/units` lists units, and
  `GET /api/sources` includes each source's `last_fetch`.
- Series page with chart (spec 025):
  - `/series/:id` draws the series with uPlot: findings as shaded windows, a quality rug,
    the operating band and the physical limits.
  - Presets, date inputs, drag-to-zoom, Back and the arrow, `+`, `−` and Home keys set the
    range, which lives in the URL.
  - Beside the chart are the series' metadata and its profile.
  - Catalogue rows and run reports link to the page.
- `GET /api/series/{id}/chart` returns M4-downsampled points on bins of the requested window,
  with gap breaks and quality runs, an ETag, and a row cap (`TABAYYUN_CHART_MAX_ROWS`).
  `GET /api/series/{id}/profile` profiles a window without bad samples and gives the operating
  band (spec 025).
- File-drop sources (spec 026):
  - A `csv_dir` source reads CSV and Parquet files dropped into a folder under
    `TABAYYUN_FILE_SOURCES_ROOT`, in a long or a wide layout, for sites without a network path.
  - Scans run on the source's poll interval or from **Scan now**
    (`POST /api/sources/{id}/ingest`). They create the series files name, write them to the
    cache with coverage, skip files already read, and read changed files again.
  - `GET /api/sources/{id}/files` and the source page list every file with its rows, series and
    error.
  - `deploy/compose.yaml` mounts `TABAYYUN_DROP_DIR` read-only into the worker.

### Changed
- A source check stores what it found as the job's `result`; a file drop's check counts its files
  (spec 026).
- A point a connector cannot read no longer fails a fetch. The other points are fetched, and
  the fetch ends `partial` with the failed points in `result.point_errors`. The `synthetic`
  connector reports unconfigured points this way instead of returning nothing (spec 022).
- Dependencies: SQLAlchemy 2.1 (the API no longer uses the deprecated `Result.tuples()` and
  `select().distinct(column)`), Procrastinate 3.11 with migration 0011, which installs its
  faster `procrastinate_fetch_job_v2`, FastAPI 0.163, pydantic 2.14, pyarrow 26 and
  `@vitejs/plugin-react` 6.

### Security
- Connectors only reach addresses the network policy allows. Loopback, link-local and cloud
  metadata addresses are always refused, and private ranges unless listed in
  `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS`. HTTP clients connect to the checked address and do
  not follow redirects.
- OPC UA connections refuse an unpinned or changed server certificate. They are unencrypted
  only with an explicit `allow_insecure`, and the client key never leaves the encrypted
  credentials (spec 023).
- Dependencies with published advisories are updated, so the blocking audits in CI pass
  again (they had failed on every pull request since 19 Oct):
  - Rust: `rustls` 0.23.46, `rustls-webpki`, `quinn-proto`, `zstd` 0.13.5 with `zstd-safe`
    7.4.1, `tokio` 1.54.1, `rustix`, and Arrow and Parquet 59.3.2 (still major 59).
  - Python: `certifi` 2026.10.23 and `joserfc` 1.8.0.
  - Web: `vite` 8.3.8 and, through `jsdom` and the lint plugins, `undici` 8.12.4 and `zod`
    4.6.7, with the other minor and patch updates of the web packages.

### Fixed
- A cache store setting with a space or quotes (for example `"http://…:9000"`) made the S3
  client panic, and series charts answered 500. Store settings are now trimmed and quotes
  refused at start; the core refuses an invalid endpoint or bucket name when it opens the store;
  a panic inside the store client becomes a cache error (503 `cache_unavailable`), and the API
  logs the store's message as `series.cache_read_failed`.
- The PI Web API connector's docstring no longer triggers a `SyntaxWarning` on start.

## [0.2.0] - 2026-10-05

Sprint 8: sign-in, tenants and the first security baseline pass.

### Added
- Rust core with checks 1–20 of the catalogue, baseline profile, scoring v2, M4
  downsampling, synthetic fault generator and the `tabayyun` CLI (CSV/Parquet in, JSON out).
- Python wheel `tabayyun_core` with Arrow PyCapsule in/out (pyarrow and polars).
- FastAPI service with `POST /api/checks/run` on an uploaded CSV; web page listing findings.
- Finding aggregation into episodes for recurring behaviour (ADR-0011).
- PostgreSQL schema with Alembic migrations and optional TimescaleDB hypertables; runs API
  (`POST/GET /api/runs`) executed by a Procrastinate worker (`TABAYYUN_ROLE=worker`).
- Stored findings, metrics and scores per run, with findings deduplicated across runs and a
  status lifecycle (`GET/PATCH /api/findings`, `GET /api/series/{id}/metrics|scores`,
  ADR-0013).
- Series and sources API (`GET /api/sources`, `GET/PATCH /api/series`) with stored metadata
  applied to later uploads; `ts_unit` for epoch-integer timestamps with a plausibility check
  (ADR-0014).
- Web app on persisted runs: runs list, upload form with physical limits and timestamp unit,
  and a run report that polls until done, with score tiles, findings with evidence, skipped
  checks and series metadata.
- Parquet cache of raw observations on local disk or S3-compatible storage (RustFS): upload
  runs write their series and record coverage; `tabayyun_core.Cache` and
  `tabayyun cache write|read|bench` (spec 006).
- Multi-series checks: series groups (`/api/series-groups`, kinds related, redundant and
  balance), datasets (`/api/datasets`) and dataset runs over the Parquet cache
  (`POST /api/runs {dataset_id}`); `tabayyun_core.run_checks_multi` and
  `tabayyun check-multi` (spec 008).
- `tby.correlation_break`: related or redundant series that stop agreeing, or whose lag
  moves, are reported per pair (spec 009, catalogue 22).
- `tby.redundant_disagreement`: redundant sensors that disagree beyond a tolerance, naming the
  one that is off when three or more vote (spec 010, catalogue 23).
- `tby.balance_residual`: a balance group whose residual leaves the expected loss band by more
  than the meters' uncertainty, naming the meter whose share changed (spec 011, catalogue 24).
- Seasonality in the baseline profile (`dominant_period_ns`, `seasonal_strength`) and
  `tby.seasonality_break`: a daily, weekly or yearly rhythm that weakens or changes period
  (spec 012, catalogue 21).
- Organisation admin (spec 014): invitations by email that join at sign-in (with SMTP email
  through the worker), member roles with a last-owner guard, teams, workspaces with access for
  people and teams, and an append-only audit log, under `/api/admin` behind a passkey sign-in
  from the last 12 hours; `GET /api/workspaces` and `X-Tabayyun-Workspace` choose the
  workspace of every data request; the web app's workspace picker and Admin pages.
- Release pipeline publishing `tabayyun-api` and `tabayyun-web` images to GHCR with SBOM and
  provenance; production compose bundle with Caddy.
- Apache-2.0 licence (ADR-0012), contribution guide, security policy, code of conduct, issue
  and pull request templates, Dependabot, CODEOWNERS and the `main` branch ruleset.

### Changed
- The repository moved to the Sira-Labs organisation (`github.com/Sira-Labs/Tabayyun`); images
  are now published as `ghcr.io/sira-labs/tabayyun-api` and `ghcr.io/sira-labs/tabayyun-web`.
  The release workflow spells the owner in lowercase, because GHCR rejects `Sira-Labs`.
- `tby.physical_range` reports one finding per episode of nearby excursions with the exact
  count, and one summary above 20 episodes, instead of one finding per excursion (spec 016).
  Open findings of the old shape do not merge with the new ones.
- The CLI reads epoch-integer timestamps in one unit per column (`--ts-unit`, inferred from the
  median otherwise) and exits 2 on instants outside 1971–2199, as the API does; integer Parquet
  timestamp columns are no longer taken as nanoseconds (spec 017, ADR-0014).
- The CLI reads brotli, gzip and lz4 Parquet as well as snappy and zstd.
- `TABAYYUN_CACHE_DIR` is now `TABAYYUN_CACHE_URL` (the old name is still accepted).
- Checks are Rust kernels without Polars in the core (ADR-0015 supersedes ADR-0002).

### Security
- Rate limits on sign-in and back-channel logout (per client IP), device and sign-out routes
  (per user, else per IP), admin changes (per user) and invitations (per organisation), counted in Postgres so api replicas share
  them; over the limit a request gets 429 with `Retry-After`. `TABAYYUN_RATE_LIMITS=false`
  turns them off for load tests (spec 015).
- The web edge sends HSTS, `Permissions-Policy`, CORP and `X-Frame-Options`, and its CSP no
  longer allows inline styles. API responses carry `nosniff`, `Cache-Control: no-store` and
  `Referrer-Policy: no-referrer` themselves, and the sign-in failure pages a strict CSP.
- The edge sets `X-Real-IP` from the client's address instead of passing on a client's own;
  only the proxies in `TABAYYUN_TRUSTED_PROXIES` may name it (none in the compose bundle).
- In `prod` the api and the worker exit with code 4 on a database login that bypasses
  row-level security (spec 007 warned).
- CI fails on a known advisory from `cargo audit`, `pip-audit` or `pnpm audit` (high and
  above), and runs them weekly; Rust builds use `--locked`; ESLint rejects
  `dangerouslySetInnerHTML`.

### Fixed
- Timestamps near the `i64` limits no longer overflow in the checks, the profile, the scorer,
  M4 or the cross checks; writing a sample at `i64::MAX` to the cache no longer hangs, and a
  group needing more than 20 million grid cells (bins times members) aligns to nothing instead
  of allocating them.
- A cache write whose last sample is at `i64::MAX` reads back in full: a range end of
  `i64::MAX` now has no end (issue #42). Dataset runs whose window or `now` lies after 2262
  run to that end instead of failing, and an upload's `now_ns` outside the `i64` range is a
  422 instead of a 500.
- A dataset window lying wholly outside 1677–2262, fixed or resolved at a run's `now`, is a
  422 instead of a run that fails in the worker.

[Unreleased]: https://github.com/Sira-Labs/Tabayyun/compare/v0.8.0...HEAD
[0.8.0]: https://github.com/Sira-Labs/Tabayyun/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/Sira-Labs/Tabayyun/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/Sira-Labs/Tabayyun/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/Sira-Labs/Tabayyun/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/Sira-Labs/Tabayyun/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/Sira-Labs/Tabayyun/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Sira-Labs/Tabayyun/releases/tag/v0.2.0

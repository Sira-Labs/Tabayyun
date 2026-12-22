# Roadmap

Effort assumes AI-assisted development. "Solo" = one senior engineer full time.

## R0 — Research and design (done 21 Sep 2026)

- Research reports 01–04, product vision, domain model, check specification, first-30
  catalogue, system architecture, authz/sharing design, frontend design, security baseline,
  ADRs 0001–0009.

Sprint breakdown with stories, actual dates and the forecast: `docs/roadmap/sprints.md`.

## R1 — Running core (sprints 1–13; forecast in `sprints.md`)

Progress log:
- **2026-09-21** sprint 1: Rust workspace, frame/profile/score/synth, checks 1, 2, 4, 5, 7,
  8, 9, 11 with tests, `tabayyun` CLI (CSV/Parquet in, JSON out), FastAPI and Vite skeletons, CI.
- **2026-09-21** sprint 2: extended baseline profile (p0.1/p99.9, rate p99.9, noise floor,
  linear fraction), checks 6, 10, 13, 14, 16, 17, M4 downsampling, PyO3 wheel `tabayyun_core`
  (Arrow PyCapsule in/out, pyarrow and polars tested), `POST /api/checks/run` on an uploaded
  CSV, web page that runs checks and lists findings with evidence, CI job for the bindings.
- **2026-09-21** sprint 3: checks 3 (latency, via an ingest-time column), 12, 15, 18, 19, 20
  (PELT on daily medians); scoring v2 merges overlapping findings per dimension; release
  pipeline builds `tabayyun-api` and `tabayyun-web` images to GHCR with SBOM and provenance,
  production compose bundle with Caddy (auto-TLS, security headers), optional SSH deploy job.
- **2026-09-21** sprint 4: release images fixed and deployed to CapRover
  (Hetzner) from GHCR; research 05 (oil and gas); CLI accepts historian-style timestamps and
  negative limits; `flatline` reports a frame frozen for its whole window even when the
  profile is constant; `linear_runs` no longer overlap (linear share was reported above
  100 % on compressed 1 Hz data); test datasets (UCI household, OPSD, Petrobras 3W) with
  measured expectations.
- **2026-09-22** sprint 5: finding aggregation into episodes (ADR-0011, PR #5), Apache-2.0
  licence and governance docs (ADR-0012, PR #7), Node 22 pin after a Dependabot Node 25
  bump broke the web image, weekly sprint plan (`sprints.md`), spec-driven workflow with
  specs 001–005 and `TASKS.md`, physical limits on the upload page.
- **2026-09-22 – 23** sprint 6 (planned for 27 Sep – 3 Oct): Postgres schema with Alembic and
  Timescale hypertables (spec 001), runs API with a Procrastinate worker as a fourth CapRover
  app (002), findings persisted with overlap deduplication and a lifecycle (003, ADR-0013),
  series and sources from uploads with metadata precedence and epoch timestamp units (004,
  ADR-0014, found by the live end-to-end check), web runs list, upload form and run report
  on persisted runs with Vitest in CI (005). Sprints 1–6 took three days, so the sprint plan
  was re-baselined from weekly sprints to scope sprints with a rolling forecast.
- **2026-10-06 – 11-15** sprint 9 (planned for 18–24 Oct): connector framework with encrypted,
  write-only credentials (spec 021), PI Web API and OPC UA connectors (022, 023, ADR-0018),
  sources pages and the series catalogue (024), the series page with its M4 chart (025), the
  file-drop source for air-gapped sites (026) and the compare view with the residual lane
  (018), released as v0.3.0. Six stories merged by 12 Oct; the seventh followed on 15 Nov,
  after the dependency audits were green again (SQLAlchemy 2.1, Procrastinate 3.11).
- **2026-12-08** sprint 12 (v0.6.0): shares with their own read routes, link pages without
  login and the share dialog (specs 040, 041); the energy pack, checks 25 to 30 with metering,
  irradiance and turbine groups, solar position in the core and site metadata on series (specs
  042 to 044), each measured on public data where one could be fetched (PVDAQ, Kelmarsh); phone
  layout, installable app and offline shell (spec 045). All 30 catalogue checks are built.
- **2026-12-18** sprint 13: detection benchmark (spec 052) — `tabayyun bench detect`
  measures detection and false-positive rates per check on synthetic faults; 21 of the 32
  built-in checks covered, table in `docs/detection-benchmark.md`.

Goal: a self-hosted install that ingests from Parquet/CSV, PI Web API and OPC UA, runs the
30 checks on a schedule, scores series, shows findings in a dashboard, lets a user correct a
selected window with lineage and see the corrected layer re-scored, and lets a user log in
with Google.

The table below is the original R0 breakdown by layer. Sequencing, stories and dates now
live in `sprints.md`; the "Week" column is kept only as the design-time estimate.

| Week | Rust core | Python API / workers | Frontend | Platform |
|---|---|---|---|---|
| 1–2 | workspace, `SeriesFrame`, Parquet cache, profile, checks 1,2,4,5,7,8,9,11 with tests + fixtures + criterion | FastAPI skeleton, SQLAlchemy models, Alembic, Procrastinate, OIDC BFF against Keycloak, `authorize()` + RLS | Vite app shell, login, routing, generated client | compose bundle (api, worker, caddy, postgres+timescale, keycloak), CI (fmt, clippy, ruff, mypy, pytest, vitest, cargo audit, pip-audit) |
| 3–4 | baseline profile job; checks 6,10,13,14,16,17; PyO3 wheel with Arrow capsules; M4 downsampling | connector framework; Parquet/CSV and PI Web API connectors; runs, findings, scores persistence; SSE | overview, series catalogue, series detail with uPlot + findings overlay | synthetic data generator (Rust+Python parity); golden fixtures |
| 5–6 | checks 3,12,15,18,19,20 | OPC UA connector (asyncua first, Rust later); alert rules + email/webhook; audit log | findings inbox with triage actions; suites and threshold editing with "why this threshold" | Helm chart draft; air-gap tarball script; SBOM + image signing |
| 7–8 | checks 21–24 (related series, balance groups) | related-series suggestion job; workspace/member/team admin APIs; share by user/team | admin panel (workspaces, members, teams, audit); share dialog | pen-test prep; ASVS L2 self-assessment; threat model |
| 9–10 | energy pack 25–30 (solar position, bins); `repair` ops (mask, clamp, dedupe, impute.linear/like_day, align.resample, transform.affine) with lineage frames | corrections API (propose/approve/reject), corrected-layer versions in cache, re-scoring; share links (hashed tokens, locked scope) | "select window → correct" on the series chart with raw/corrected diff; link viewer; mobile layouts + PWA | performance run: 100k tags × 1 year synthetic; profiling |
| 11–12 | hardening, benchmarks, docs | plugin host (sandboxed Python checks, YAML DSL); Parquet/SQL publish targets for corrected series; reports export (CSV/PDF) | reports; polish, a11y pass, i18n scaffolding | beta install at one pilot site; release 0.1 |

Exit criteria: ≥95 % of injected faults in the synthetic corpus detected with ≤2 % false
positives per check; 100k series profiled in under one hour on 8 cores; all security
baseline items checked; one pilot installation running.

- **100k series in under one hour on 8 cores: met for the core, on 8 cores by projection
  only** (spec 050, measured 2026-12-15). 100 000 synthetic series of one year at 15 minutes
  were profiled, checked with every built-in single-series check and scored in 9.2 minutes
  (551.7 s) on a machine with 4 cores, with 21 MiB of memory; at the measured
  0.022 core-seconds per series that is 4.6 minutes on 8 cores, which is a projection (thread
  scaling was measured as linear from 1 to 4 cores, not beyond). Through the Parquet cache:
  45 000 series in 5.4 minutes on 4 cores, 6.0 minutes for 100 000 on 8 cores by projection.
  Not measured: the API, the queue and the database, and two things found there would stop
  such a run today (a dataset run reads all its series at once; a cache read slows with the
  number of series in a source). Numbers, commands and findings:
  [`docs/performance.md`](../performance.md); the execution model:
  [ADR-0027](../adr/0027-out-of-core-is-one-series-at-a-time.md).

- **≥95 % of injected faults detected at ≤2 % false positives: measured for 21 of 32
  checks** (spec 052, measured 2026-12-18). `tabayyun bench detect` runs 100 faulted and
  100 clean synthetic series per scenario: the 21 covered single-series checks all find
  their fault in 100 of 100 series, 20 of them are silent on every clean series, and
  `tby.spikes` raises a spurious spike on 11 of 100 clean series (0.004 % of samples). The
  four domain single-series checks and the seven group checks have no scenario yet. Table,
  definitions and limits: [`docs/detection-benchmark.md`](../detection-benchmark.md).

## R2 — Energy and oil-and-gas depth (sprints 14–18; forecast in `sprints.md`)

Progress log:
- **2026-12-22** sprint 17 (S17-1): `tby.redundant_disagreement` takes the SIS discrepancy
  limit of the loop (`sis_discrepancy`) as its tolerance and reports a steadily growing
  deviation as its own medium finding before it crosses the limit (spec 078) — no new check
  id.
- **2026-12-21** sprint 15: the statistics rule of the wind pack as check 37
  `tby.statistics_channels` on a new `statistics` group — a signal's mean with its `min`,
  `max` and `std` channels; min above mean, max below mean and a negative standard
  deviation (spec 071, ADR-0028).
- **2026-12-21** sprint 15: the plant's irradiance sensor against a reference (`reference`
  group: `plant` and `reference` in W/m²) and check 35 `energy.pv.reference_ratio` — soiling
  loss with its cleaning, and pyranometer drift that never recovers (spec 067); the daily
  performance ratio against the reference and its gap bias as check 36
  `energy.pv.performance_ratio` over an optional `power` member of the group (spec 068); a
  declining daily PR over the judged days of the window as check 37
  `energy.pv.performance_trend` (spec 070); and the turbine's event log against its
  stoppages (role `event_log`, check 39 `energy.wind.event_log`: `unlogged_stop` /
  `unlogged_icing` with `logged_minutes` and `unlogged_minutes`, spec 072).
- **2026-12-20** sprint 15: wind-speed limits (`energy.wind.speed_limits`, check 33) and the
  turbine icing signature (`energy.wind.icing`, check 34, over a `turbine` group with an
  optional `temperature` member in °C) — spec 065; IEC 61400-12-1 filter presets, event-log
  correlation and the min/max/std statistics rule follow.
- **2026-12-19** sprint 14: VEE rule presets (spec 056) — the UBP, AEMO, Elexon (weekly and
  daily) and MHHS thresholds as suite templates, each value with its section; a **Rule
  preset** select on `/suites/new` and `GET /api/suites/presets`.
- **2026-12-20** sprint 15: clear-sky and daily insolation limits for GHI and capacity data
  shifts for PV power (spec 064) — checks 31 and 32; soiling and pyranometer drift vs a
  reference are check 35 (spec 067), PR gap sensitivity follows.
- **2026-12-20** sprint 14 follow-up: the monthly estimated share of a meter's interval
  series in the browser (spec 062) — an **Estimated share** panel on the series page of the
  `interval` member of a `metering` group, per local month, for the layer the page shows,
  with previous/next year; the number comes from `GET /api/series-groups/{id}/estimated-share`
  (spec 058) and no API changed.

- Metering pack: VEE rule set (UBP/AEMO/Elexon presets), estimation methods with substitution
  types, DST interval-count rules, estimated-share reporting.
- PV pack: clear-sky and daily insolation limits, data shifts (capacity change), soiling and
  pyranometer drift vs reference, PR sensitivity to gaps.
- Wind pack: full IEC 61400-12-1 filtering presets, icing signature, implausible min/max/std,
  event-log correlation.
- Grid pack: PMU STAT-word decoding, completeness attributes per NASPI, state-estimation
  residual import, CGMES SHACL validation hook, market-interval count checks.
- Balance groups UI; **RepairFlows** (scheduled, block-based: filter → impute → align →
  publish) with approval policies; regulatory estimation methods with substitution codes
  (UBP/AEMO/Elexon precedence), `impute.seasonal`, `impute.kalman`, `reconcile.balance`;
  PI/OPC write-back to separate tags; human feedback → threshold suggestions.
- Oil and gas pack (`docs/research/05-oil-gas-domain-quality.md`): shut-in / valve-state
  masking series, PI ExcDev/CompDev/CompMax import with compression-aware `flatline`,
  `interpolation_artifacts` and `resolution_loss`, `redundant_disagreement` with SIS
  discrepancy override, `balance_residual` with VDI 2048-style propagated uncertainty,
  allocation imbalance and well-test-vs-MPFM checks, meter-factor drift from proving history,
  OPC `Good_LocalOverride` / `Good_Clamped` sub-findings, alarm-rate KPIs (EEMUA 191 /
  ISA-18.2).
- Public labelled benchmark corpus of DQ faults (synthetic + open datasets: PVDAQ,
  Kelmarsh/Penmanshiel, OPSD, Elia, Petrobras 3W) published under CC-BY.

## R3 — Platform (sprints 19–22; forecast in `sprints.md`)

- Enterprise SSO per org (OIDC/SAML), SCIM (after IdP preview testing), API tokens.
- Fleet baselines (template-level thresholds), operating-mode segmentation.
- Embeds with signed JWT; Capacitor mobile wrapper with push.
- Multi-node workers, Arrow Flight service option, ClickHouse/Cognite/SiteWise connectors.
- SOC 2 readiness pack; offline licensing.

## Repository layout

As of sprint 6. Directories marked *planned* arrive with the sprint in brackets.

```
Tabayyun/
├── core/                    # Rust workspace
│   ├── tabayyun-core/       # library: frame, profile, checks, score, downsample, synth
│   │                        #   (cache [S7], repair [S11] planned)
│   ├── tabayyun-py/         # PyO3 bindings → wheel `tabayyun_core`
│   └── tabayyun-cli/        # `tabayyun` binary: offline checks, CSV/Parquet in, JSON out
├── api/                     # Python: FastAPI app and the Procrastinate worker (one image)
│   ├── src/tabayyun/        # routers, services, db (models, packaged migrations), jobs
│   └── tests/               # unit tests; tests/db/ runs against Postgres
├── web/                     # Vite + React 19 + TanStack SPA, Vitest tests in src/__tests__/
├── deploy/                  # compose bundles, Caddyfile, CapRover definitions, deploy README
│                            #   (Keycloak realm [S8], Helm and air-gap scripts [S13] planned)
├── docs/                    # research, architecture, ADRs, checks, specs, roadmap, assets
├── TASKS.md                 # spec backlog and session notes
└── (planned) checks/        # check manifests for plugin checks [S13]
```

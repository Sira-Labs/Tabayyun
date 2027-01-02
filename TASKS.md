# Tabayyun — Backlog

Status legend: `[ ]` open, `[~]` in progress, `[x]` done. One spec per session; mark it here
and add one line per non-obvious decision below the entry (these are the session notes the
next session reads). Sprint priorities, actual dates and the forecast live in
`docs/roadmap/sprints.md`; the story ids there (`S6-1`) map to specs here.

## Sprints 1–5 (done before specs existed)

- [x] Research 01–05, vision, domain model, architecture, authz design, frontend design,
      security baseline, roadmap, ADRs 0001–0012, sprint plan.
- [x] Rust core: 20 of 30 checks, profile, scoring v2, downsampling, synth, CLI, PyO3 wheel.
- [x] API: FastAPI skeleton, `POST /api/checks/run` on an uploaded CSV, prod secret guard.
- [x] Web: upload page with score tiles and findings.
- [x] CI (rust core, python bindings, python api, web), release images to GHCR, CapRover
      deploy job, live at the Hetzner CapRover instance.
- [x] Finding aggregation into episodes (ADR-0011), frozen-tag rule, historian timestamps,
      test datasets (UCI, OPSD, Petrobras 3W) with measured expectations.
      - Sprint 5 lesson: a Dependabot Node major bump removed Corepack from the web image;
        Node majors are now ignored by Dependabot and taken by hand on the LTS line.

## Sprint 5 — landing and planning (done 21 – 22 Sep 2026)

- [x] S5-1 web image copies `pnpm-workspace.yaml`, doc corrections (PR #16, with the Node 22
      pin).
- [x] S5-2 sprint plan merged and linked (PR #15); spec-driven workflow, specs 001–005,
      this backlog (PR #22).
- [ ] S5-3 owner: confirm the api app's session secret is generated, delete merged branches.
- [x] S5-4 upload page exposes `physical_min` / `physical_max`.
      - Implemented on the existing page rather than waiting for spec 005's `/runs/new`,
        because the API already accepts the fields; spec 005 keeps them when the form moves.
      - Empty inputs are dropped before submit: FastAPI parses `physical_min=""` as a 422.

## Sprint 6 — persistence and jobs (22 – 23 Sep 2026, planned 27 Sep – 3 Oct)

- [x] **001 Persistence schema and migrations** — `docs/specs/001-persistence-schema.md`
      SQLAlchemy 2 async models, Alembic, hypertables with the Apache-2-only switch, seed
      org/workspace, schema-revision guard at startup, CI Postgres service.
      - Migrations are packaged (`tabayyun/db/migrations`) and the image runs
        `python -m tabayyun.db.migrate upgrade head` on start; `api/alembic.ini` is only the
        developer CLI entry. The wheel has no checkout to read `api/alembic/` from.
      - Enumerated columns are text + named CHECK constraints, not Postgres enums: a later
        spec extends the values with one `ALTER TABLE`, and autogenerate stays clean.
      - Descending indexes are declared as `text("col DESC")` expressions in models and
        migration alike; Alembic reflects them as expressions, and `postgresql_ops` diffs.
      - Hypertables are created with `create_default_indexes => false` so the schema is
        identical in `auto`, `on` and `off` mode and `alembic check` passes in every mode.
      - Window bounds (`findings`, `runs`, `coverage`, `metrics.ts`) are `timestamptz`; core
        findings carry ns since epoch and spec 003 converts at the persistence boundary.
      - The schema guard runs in the lifespan, not in `create_app()`: an unreachable
        database degrades `/healthz` instead of crashing, a revision mismatch exits 3.
      - Deployed-app criterion verified 2026-09-22 after PR #25 (`schema_revision` 0001).
- [x] **002 Runs and the worker** — `docs/specs/002-runs-and-worker.md`
      `POST /api/runs` + Procrastinate worker, uploads in Postgres, inline-jobs mode for
      tests, stale-run reaper, worker container and CapRover app.
      - Transactional enqueue calls Procrastinate's `procrastinate_defer_jobs_v1` on the
        run's own connection; the `_v1` SQL functions are Procrastinate's stable interface,
        so the API needs no open Procrastinate app.
      - Migration 0002 executes Procrastinate's `schema.sql` through the raw driver cursor
        (it contains `%` and dollar-quoted bodies); a Procrastinate upgrade becomes a new
        revision that runs its own migration files. Downgrade drops every `procrastinate_*`
        table, function and type dynamically.
      - One image, `TABAYYUN_ROLE=api|worker`: CapRover apps run the image's CMD, so a
        separate command is impractical. The worker guards the schema and exits 3 until
        the api has migrated; the health check is an entrypoint subcommand.
      - Inline mode commits explicitly before scheduling the background task: FastAPI runs
        background tasks before the yield-dependency teardown, so the worker would not see
        the run otherwise.
      - `runs.stats.window` keeps the exact ns bounds; the `timestamptz` columns truncate to
        microseconds and lose the core's exclusive `+1 ns` end.
      - The worker creates the `Uploads` source and the series row (ON CONFLICT DO NOTHING)
        and persists the score row now; findings and metrics (003) and metadata precedence
        (004) follow. `retry=False` is Procrastinate's `max_attempts=1`.
      - CapRover worker verified 2026-09-22 (release run 26): a run posted to the live API
        went from `queued` to `succeeded`.
- [x] **003 Findings persistence, dedup and API** — `docs/specs/003-findings-persistence.md`
      Persist scores/metrics/findings, overlap dedup with occurrences, status transitions,
      list/filter/paginate, ADR-0013 lifecycle.
      - Dedup also requires the same evidence shape (top-level evidence keys) and a finding
        created by an earlier run; the best overlap ratio wins. `tby.completeness` emits gaps
        plus a whole-window finding over them, which a plain overlap rule would merge.
      - `occurrences` counts runs, not merges; run stats add `n_findings_new` and
        `n_findings_merged`.
      - A union that moves `window_start` earlier is delete + insert under the same id:
        the column is in the primary key and is the hypertable's partition column.
      - A transaction advisory lock per series serialises dedup of concurrent runs.
      - Stored windows round the start down and the end up to the microsecond.
      - `run_id` filters on first or last run; ns and cursor helpers moved to
        `services/timeconv.py` and `services/pagination.py` (runs reuse them).
- [x] **004 Series and sources from uploads** — `docs/specs/004-series-and-sources.md`
      `Uploads` source, series upsert, metadata precedence, `PATCH /api/series/{id}`.
      - Added `ts_unit` for epoch-integer timestamps (ADR-0014): declared or inferred with
        the CLI's thresholds, instants outside 1971–2199 are a 422, runs record the unit.
        Found by the production end-to-end check of spec 003.
      - The worker reads stored metadata before the core and upserts the series only on
        success; form limits are validated against the stored series at request time too.
      - PATCH validates the merged metadata and blames the field the request sent.
      - Operational limits are stored, not sent to the core (it learns the band).
      - `open_findings` = open + acked, matching the default findings list.
      - Follow-ups: CLI per-column inference and range check; `ts_unit` select in the web
        form with spec 005.
- [x] **005 Runs list and report in the web app** — `docs/specs/005-runs-web.md`
      `/runs`, `/runs/new` (with physical limits), `/runs/:id` with polling and evidence.
      - Runs keep `stats.skipped_checks`; score tiles read the run's score row; the series
        link is a metadata panel until the series page (sprint 9).
      - One findings list (buttons in a grid) serves desktop and phone widths.
      - Vitest pinned to `TZ=Asia/Riyadh` to cover the UTC offset; form tests submit
        directly because jsdom ignores user-event files for `required`.
      - Deployed round trip verified 2026-09-23 after PR #29 (series `e2e-web`, findings
        resolved as "test upload").
      - Review round added `?run_id=` on `GET /api/series/{id}/scores`, findings paging in the
        report, plain-text error bodies and a score-row retry.
      - Follow-up (core): `tby.physical_range` reports each excursion as its own finding; a
        limit set inside the normal range gave 34 findings in the local check. ADR-0011's
        episode rule should apply to it as it does to spikes.

## Sprint 7 — Parquet cache and cross-series checks (started 23 Sep 2026)

Branch `sprint/07-cache-cross-series`, one PR per spec, in this order (must-haves first).
Sprint decisions (23 Sep): cache on S3-compatible storage now (RustFS 1.0 live, in dev and
in CI; it replaced an unmaintained MinIO the same day); cross-series checks
reach the API through series groups and dataset runs (S7-8 raised to should); checks stay
Rust kernels, no Polars in the core (ADR-0015 supersedes ADR-0002).
- [x] **006 Parquet cache on local disk or S3, coverage** — `docs/specs/006-parquet-cache.md` (S7-1, S7-2)
      - Store is RustFS 1.0.0 live, in dev and in CI (the unmaintained MinIO was replaced the
        same day; the bucket was still empty).
      - The cache write runs after the completion transaction (no network I/O under the
        series lock); coverage and `stats.cache` follow in a short transaction.
      - Cache keys are series and source UUIDs; object_store 0.14.2 (0.13's quick-xml failed
        `cargo audit`), independent of parquet's version.
      - Done 2026-09-23: CI runs the S3 tests against RustFS; a live two-month upload wrote
        2 objects and its coverage row.
- [x] **008 Multi-series checks, series groups and dataset runs** — `docs/specs/008-multi-series-and-datasets.md` (S7-3, S7-8)
      - `run_multi` takes each series' profile so a dataset run finds what an upload of the
        same data finds (the checks' adaptive thresholds depend on it).
      - Cross checks are injected (`run_multi_with`); the built-in list stays empty until
        009–011, so dataset runs today run the single-series checks and report groups.
      - Groups with a member outside the dataset are reported in `groups_skipped`, not dropped.
      - `POST /api/runs` JSON answers with the upload's `{id, status, created_at}` shape.
      - Cross-series findings merge only within their group (ADR-0013 amendment).
      - Live dataset run verified after PR #32; the cross-series finding after PR #33 (009).
- [x] **009 `tby.correlation_break`** — `docs/specs/009-correlation-break.md` (S7-4)
      - Pair findings attach to the pair's first member with `partner`; metrics carry the
        partner in their name; dedup also matches `partner` (ADR-0013 amendment).
      - Lag is read from first differences with the pair's sign, and judged only where the
        correlation held and the reference lag is stable (both found on 3W WELL-00019).
      - 3W: dead PDG gauges on WELL-00001 skip; WELL-00019 (hydrate) keeps ρ ≈ −1 through the
        event, one short unexplained dip flagged. Follow-up: the CLI cannot read brotli Parquet.
- [x] **010 `tby.redundant_disagreement`** — `docs/specs/010-redundant-disagreement.md` (S7-5)
      - Metric carries the group (`max_abs_diff:<group>`) so a series in two groups keeps both.
      - Auto tolerance for 3+ members from the MAD of deviations from the bin median, floored
        at 2 × the data's estimated resolution when metadata has none.
      - Short runs are dropped before close runs merge (spec order), so blips stay silent.
- [x] **011 `tby.balance_residual`** — `docs/specs/011-balance-residual.md` (S7-6)
      - Flag rule changed: r outside the loss band by more than k σ_r (the spec's raw |r| test
        flagged normal losses); `reason` is `above_band` or `below_band`.
      - Suspect changed: common mode of all shares removed before attributing (the spec's rule
        gave the opposite side half the blame); needs a true median, not `median_mad`'s rank.
      - Episode building and summary formatting now shared in `cross.rs` with spec 010.
- [x] **012 Seasonality in the profile, `tby.seasonality_break`** — `docs/specs/012-seasonality-break.md` (S7-7)
      - ACF after removing the moving-average trend (raw ACF read random walks and wind as daily).
      - Shortest significant candidate, not the highest ACF (harmonics tie); load reads daily.
      - Reference always from the leading segments: the run's profile is its own data.
      - OPSD DE load/wind/solar 2015–2020: silent; a planted flat load week is the one finding.
      - Grid capped at 500 000 bins with checked span arithmetic (a stray far timestamp).
        Follow-up: `frame::modal_interval` (`0 − i64::MIN`) and `Profile::compute`'s
        `3 × interval` gap cut still overflow on timestamps near the i64 limits.
- [x] **016 `tby.physical_range` episodes** — `docs/specs/016-physical-range-episodes.md` (S7-9, could)
      - The spec's `physical_min/max`/`capacity_factor_max` params are `min`/`max`; the
        capacity factor is still unimplemented.
      - Strict "closer than" gap (spikes joins at ≤); single excursions keep today's summary.
- [x] **017 CLI epoch units match the API** — `docs/specs/017-cli-epoch-units.md` (S7-10, could)
      - `--ts-unit` on run, check-multi and cache write (the spec's check/profile do not exist).
      - Integer Parquet timestamp columns follow the rule too; they were read as ns.
      - One case table (`epoch_cases.json`) pins the Rust core and the API.
- [x] **Follow-ups without a spec** (approved as fixes, 24 Sep)
      - Timestamp arithmetic saturates everywhere (from 012); `tests/extreme_timestamps.rs`
        runs every check at both `i64` limits. Found on the way: `Cache::write` hung on
        `i64::MAX`, and `align` had no bin cap (now 20 million cells, bins times members, so
        a pair keeps 10 million bins; empty beyond). Bucket and segment widths of 1 ns are
        tested too; M4's last bucket keeps a sample at `i64::MAX`. Segment and bucket indices
        use the exact `u64` elapsed time: saturating it made a stray sample at `i64::MIN` put
        every later one in its own segment, silencing the segment checks.
      - CLI reads brotli, gzip and lz4 Parquet (from 009); codecs on the CLI only, so the
        wheel stays small; release binary 18.8 → 20.3 MB.
- [x] **Issue #42: the cache's end of time** (approved 24 Sep, no spec)
      - An end of `i64::MAX` has no end (`time::END_OF_TIME`, `before_end`); chosen over an
        optional end in every signature. Recorded in spec 006's implementation edits.
      - Dataset runs clamp window and `now` to `i64` (`to_core_ns`); `now_ns` on uploads is
        bounded (422). A window past 2262 used to fail the run, a `now` past it the request.
      - Follow-up from review: a window wholly outside the core's range is a 422 at dataset
        create/update and at run creation (`check_core_range`); partial overlap still runs.
- [x] **uv kept a stale core wheel** (24 Sep, no spec): `uv run` in api/ rebuilt the core only
      when its pyproject.toml changed, so tests ran an old core; `tool.uv.cache-keys` in
      `core/tabayyun-py/pyproject.toml` now lists every wheel input.
- [x] **CapRover deploys were green while failing** (25 Sep, no spec): CapRover accepts a deploy
      before pulling, so the first org release stayed on the old version (packages still
      private) with a green job. Images now carry `TABAYYUN_COMMIT` (`/api/version`,
      web `/version.json`); with `CAPROVER_WEB_URL` set the job waits for that commit to be live.
      - Worker (no HTTP): its connections' `application_name` is `tabayyun-worker/<commit>`;
        `/api/version` lists them from `pg_stat_activity` (no migration, no heartbeat table).
- [x] **Staging refilled after the database reset** (26 Sep, no spec): `deploy/examples/seed.py`
      loads synthetic series with planted faults, a related, a redundant and a balance group and a
      dataset, and fails when a planted fault goes unfound; the 14 files of the test-dataset
      bundle (UCI, OPSD, synthetic, Petrobras 3W) were re-uploaded and match their expectations.
      - `tby.redundant_disagreement` pooled the median member's exact 0 into its auto tolerance
        (three or more members), halving it: 110–166 findings per healthy meter. Fixed, spec 010
        corrected.
      - The API rejected unpadded text timestamps (`2007-1-1T00:00:00+01:00`, UCI) that the CLI
        reads; it now falls back to lenient formats.
      - `tby.correlation_break` reported random ±30 min lags on smooth, noisy pairs (the
        cross-correlation of first differences is flat near lag 0). A moved lag now needs to
        fit `lag_margin` (0.1) better than the reference lag; spec 009 corrected (owner's go).

## Production server (ADR-0016, Sīra family decision 25 Sep 2026)

- [x] Release guard: publish and deploy only from `main` and `v*` tags on `main` (PR #59);
      `main` deploys to the `-stg` apps (`deploy-staging`, environment `staging`); production
      only through `promote.yml` (environment `production`, owner as required reviewer), which
      deploys the digests staging runs. Tag ruleset in `.github/rulesets/protect-release-tags.json`.
- [ ] Owner: environments `staging` (`main`, `v*`) and `production` (`main`, required
      reviewer), `CAPROVER_*` and `DEPLOY_*` values moved into them and deleted at repository
      level, tag ruleset imported (`deploy/caprover.md`, section 5).
- [ ] Owner: staging on the current server, DNS `tabayyun-stg.siralabs.org`. Either keep the
      current `tabayyun-*` apps (route A, the workflow default: tokens on `staging`, second
      domain on `tabayyun-web`) or create `-stg` apps (route B: `CAPROVER_APP_*` on
      `staging`); `deploy/caprover.md`, section 5.
- [ ] Owner: production server in Germany (CapRover, 2FA, SSH by key, firewall 80/443/22),
      Hetzner DPA, backup location in another Hetzner location, production apps and RustFS
      with their own secrets, `tabayyun.siralabs.org` moved; first `promote.yml` run; on the
      current server, the domain removed from `tabayyun-web` (route A) or the old apps
      deleted (route B).
- [ ] Production backups: WAL archiving on weekly full and daily delta base backups, nightly
      `pg_dump -Fc`, versioned copy of the cache bucket, all encrypted to another location
      (`deploy/caprover.md`, section 7); first timed restore drill into a throwaway database
      on the production server.
- [ ] Production Keycloak before the first real user; error reporting to GlitchTip.

## Sprint 8 — login, tenants and RBAC (forecast end 29 Sep – 1 Oct)

- [x] **007 Row-level security, memberships and roles** — `docs/specs/007-rls-memberships-roles.md`
      (25 Sep). Live on the app login the same day, on a fresh database: the switch was made
      before 0004 was live and a `POSTGRES_*` change restarted a db app without persistent
      data; `deploy/caprover.md` now warns about both.
      - RLS is enabled, not forced: the owner runs migrations and the reaper function; the app
        login is kept off the owner by the startup check (`db.rls_bypassed`).
      - TimescaleDB chunks named directly bypassed the policies; RLS without a policy on every
        chunk, new ones through the `tabayyun_chunk_rls` event trigger.
      - Warn-first rollout (owner's choice): prod logs an error on a bypassing login; spec 015
        turns it into exit code 4.
      - Routes authorize and pass a `Scope`; the workspace is the default one until spec 014.
- [ ] 013 Keycloak realm and OIDC BFF — `docs/specs/013-keycloak-oidc-bff.md` (decisions
      confirmed 26 Sep: Keycloak stays; Google, GitHub and passkeys, admin bootstrap, devices
      and the 12 h passkey gate aligned with Arqam specs 008–012). Implemented 26 Sep; every
      criterion but the staging sign-in is met. The PR stays a draft until the owner steps
      below are done, because staging runs `prod` and the api refuses to start without them.
      - The per-method claim check (`amr` for passkeys, `identity_provider` for Google and
        GitHub) replaces `acr`: within one Keycloak session the other claim can be stale.
      - joserfc and httpx instead of Authlib, which deprecates `authlib.jose` and its httpx
        client in 1.8 in favour of them.
      - `sessions` has a uuid `id` (what devices name) besides the unique `id_hash`.
      - Every router but `/api/auth` requires a principal, so the stateless check run is not
        anonymous either; the CSRF header is required in dev mode too.
      - Callback failures are short HTML pages with the status and a link to `/login`.
      - Checked against Keycloak 26.4 with a virtual passkey authenticator: API and SPA,
        passkey and brokered sign-in, devices, IdP logout and back-channel logout.
- [ ] Owner: roll out spec 013 on staging (`deploy/caprover.md`, section 4a): import the
      realm rendered for `https://tabayyun-stg.siralabs.org` on miftachun, regenerate the
      `tabayyun-api` client secret, paste the Google and GitHub client credentials into the
      realm's identity providers, set `TABAYYUN_PUBLIC_URL`, `TABAYYUN_OIDC_ISSUER`,
      `TABAYYUN_OIDC_CLIENT_SECRET` and `TABAYYUN_ADMIN_EMAIL` on `tabayyun-api`, then merge
      the PR and sign in with Google, GitHub and a passkey.
- [x] **014 Tenant APIs, invitations, audit log and admin panel v1** —
      `docs/specs/014-tenant-apis-admin-panel.md` (3 Oct; owner decisions: join at sign-in,
      SMTP email, one org per install, "view as user" later). Every criterion but the staging
      check is met.
      - `tabayyun_accept_invitations()` returns the orgs joined, so `/api/auth/me` moves a
        session without access into the org: "Check again" needs no new sign-in.
      - Workspace admins may read the member and team lists (to grant access to their
        workspace); changing them stays with org admins (spec edited).
      - Without `X-Tabayyun-Workspace` a request acts in the default workspace when visible,
        else the oldest visible one, so `seed.py` and `public.py` work unchanged.
      - Checked in Chromium against the API with an aiosmtpd sink: workspace, team, access,
        invitation, the email (marked sent), four audit events and the picker switch. It found
        two controls named "Workspace" and a Delete offered for the default workspace (fixed).
- [ ] Owner: set `TABAYYUN_SMTP_HOST=smtp-relay.gmail.com` and `TABAYYUN_SMTP_FROM` on
      `tabayyun-api` and `tabayyun-worker` (`deploy/caprover.md`, section 2), then the
      spec 014 staging check: signed in with a passkey, invite a second Google account as
      viewer of a new workspace; it signs in and sees only that workspace; Admin → Audit log
      shows both steps.
- [x] **015 Security baseline pass 1** — `docs/specs/015-security-baseline-pass-1.md`
      (5 Oct; closes sprint 8, released as v0.2.0). Every criterion but the staging check is
      met.
      - Rate limits count in Postgres (`rate_limits`, fixed windows, pruned after a day) and
        fail open, so api replicas share them and a counter outage never locks out sign-in.
      - The edge sets `X-Real-IP` from `{client_ip}` (trusting `X-Forwarded-For` only from
        private proxies, read from the right): Caddy used to pass a client's own value on,
        which would have dodged every per-IP limit.
      - CSP enforced with `style-src 'self'`, no hashes: the SPA has no inline code. HSTS
        without `preload`, which belongs to the registered domain's owner.
      - pip-audit has no ignore file: an accepted advisory is an `--ignore-vuln` flag with a
        reason next to the step (spec edited).
      - Checked in Chromium through Caddy: runs, a run report, the admin tabs and the account
        page without a CSP violation.
- [ ] Owner: spec 015 staging check after v0.2.0 deploys: `curl -sI
      https://tabayyun-stg.siralabs.org/` shows `Strict-Transport-Security` and the CSP; sign
      in with Google and with a passkey; Admin opens without CSP errors in the console.

Owner prerequisites before sprint 8 starts (Google OAuth client, Keycloak app, SMTP):
`docs/roadmap/sprints.md`, "Owner and external dependencies".
- [x] Keycloak at miftachun.apps.data-and-ai-dude.ch: named admin, OTP and brute-force
      protection in the master realm (23 Sep).
- [x] Google OAuth client (External, redirect `…/realms/tabayyun/broker/google/endpoint`);
      credentials in the owner's password manager, to CapRover env vars in S8-1 (23 Sep).
- [x] SMTP through the Google Workspace relay (`smtp-relay.gmail.com:587`, allowed by the
      server IP); SPF, DKIM and DMARC fixed on data-and-ai-dude.com and .ch (23 Sep).
- [ ] GitHub OAuth app for the Keycloak broker (callback
      `https://miftachun.apps.data-and-ai-dude.ch/realms/tabayyun/broker/github/endpoint`),
      credentials to the realm's GitHub provider at import (spec 013).
- [x] Both DMARC records at `p=quarantine` (9 Oct); the .ch record's reports go to the .com
      mailbox, authorised by TXT `data-and-ai-dude.ch._report._dmarc` = `v=DMARC1` in the
      .com zone.

## Shipping without merge clicks (ADR-0017, 2 Oct 2026)

- [x] `automerge.yml` for every pull request from this repository; a release for every merge
      that reaches staging (`cut-release.yml`, `[minor]`/`[major]` in the merge commit);
      CodeRabbit required in `protect-main.json`; conventions in `CLAUDE.md` ("Shipping").
      Owner's choices: every PR, a mail per published release, a stable minor or major is a
      bigger release with slides and a one-hour slot, all as in Suffa and Thawr.
- [x] "Tabayyun release notifier" routine (08:47 and 20:47 Riyadh): mail per release, deck and
      calendar slot for minor and major releases, to markus@thedatadude.de.
- [x] Owner: allow auto-merge.
- [x] Releases publish with `GITHUB_TOKEN`, as in Suffa (v0.1.1 was skipped on 2 Oct because
      the first version needed `AUTOMATION_TOKEN`); the images get the version tag in GHCR.
- [ ] Owner: activate `protect-main` (with `CodeRabbit`); optionally `AUTOMATION_TOKEN` for
      Dependabot's pull requests (`deploy/caprover.md`, section 5).
- [x] v0.2.0 (`[minor]`) when sprint 8 is live (specs 014 and 015), with the first release
      presentation; patch releases from v0.1.1 until then. (The spec 015 PR carries the
      marker.)

## Public example series (spec 019, 3 Oct 2026, owner request)

- [x] `deploy/examples/public.py`: NAB, ETT, OPSD, UCI household power and Jena weather,
      fetched from their publishers with pinned SHA-256 and converted to `ts,value`. It
      writes the CSVs (`--out`) or uploads them with source and licence in the series metadata,
      runs ETT's loads as a dataset, and reports NAB label windows touched (`--url`).
      - Nothing is vendored: ETT is CC BY-ND 4.0, so the converted files are only for local
        use. NAB and ETT are pinned to a commit, OPSD to its 2020-10-06 release.
      - UCI defaults to the year 2007 (525,600 rows, 14 MB), because the full file is over
        the 50 MiB upload limit.
      - Bug found: runs with more than about 9,400 metric points failed with PostgreSQL's
        65,535-parameter limit (eight years of Jena data). `persist_report` now inserts
        metrics in batches of 5,000.
- [x] Follow-up: `tby.distribution_drift` and `tby.noise_level` should skip values outside the
      physical limits, since Jena's -9999 sentinels cause 103 drift findings on wind speed.
      Done with spec 054 (`docs/specs/054-drift-and-noise-within-physical-limits.md`).
      - Both checks mask values outside the limits as NaN; the baseline is the run's profile
        unless that profile holds them, then the masked series' own (`self_within_limits`).
      - `Profile::compute` is untouched: excluding the values there changes every adaptive
        check and stored baselines, which needs its own spec.
      - Not re-run on Jena (network, full data); the owner's staging run below shows the count.
      - Noise: a masked sample stays as NaN so no difference spans it (CodeRabbit on #165);
        ordinary NaN and bad-quality gaps are still bridged in segments but not in the
        baseline — an older mismatch, left for its own change.
- [ ] Follow-up (spec 054): `level_drift`, `changepoint`, `seasonality_break` and
      `correlation_break` may have the same sentinel problem; check each on Jena's wind speed.
- [ ] Follow-up: `tby.correlation_break` is very chatty on ETT's loads (157 findings over two
      years); review its per-segment thresholds against that data.
- [ ] Owner: run `public.py --url https://tabayyun-stg.siralabs.org` on staging (needs
      `TABAYYUN_SESSION`).

## Run report overview (spec 020, 3 Oct 2026, owner request)

- [x] Run report: the data window's span and sampling step ("2.0 years · hourly", or
      "≈ every 10 minutes" when the series declares none). Below that, a timeline across the
      window with one lane per check (and per series on a dataset run) and a severity-coloured
      mark per finding; a mark opens and focuses its row. The series card shows the sampling
      interval and the `public.py` source, licence, link and notes. Web only, no API change.
      - Ticks fall on whole local calendar units (years down to 5 minutes), at most 12, so an
        8-year window reads by year and a 2-year window by quarter.
      - The row's open state moved up to the findings list, so the timeline can open a row
        without setting state inside an effect (react-hooks lint).
      - The value chart (S9-5) still needs the downsampled series endpoint; this view uses
        only the finding windows the API already returns.

## Dependency upkeep (autonomous runs, from 14 Nov 2026)

- [x] **CI audits red on every pull request** (14 Nov, no spec): `cargo audit`, `pip-audit`
      and `pnpm audit` had failed since 19 Oct on new advisories, so nothing could merge,
      Dependabot's pull requests included. Lockfiles updated within the declared ranges.
      - Python takes only `certifi` and `joserfc`: the full `uv lock --upgrade` (Dependabot's
        python-minor group) fails `mypy` on SQLAlchemy 2.1 and the Procrastinate schema
        snapshot test on 3.11, see the two entries below.
      - `pnpm update` raised the ranges in `web/package.json` to the installed versions, as
        Dependabot does; `jsdom` stays on 30 (31 is a major).
- [x] **Image build in CI and the Python 3.15 base image** (15 Nov, no spec; replaces
      Dependabot #104). CI built no image on pull requests, so a base image that cannot build
      would first have shown as a failed release.
      - The `images` job builds the api and web images only when a pull request touches a
        Dockerfile, the entrypoint, the Caddy config, `.dockerignore` or `ci.yml`, and starts
        the api image once to import the app, the worker and the core.
      - It reads the changed files from the pull request's merge commit (its first parent is
        the base), which needs no extra action and no API token.
- [x] **SQLAlchemy 2.1 and Procrastinate 3.11** (14 Nov, no spec; replaces Dependabot's
      python-minor group #110 and `@vitejs/plugin-react` 6, #99).
      - Statements are annotated `Select[A, B]`; rows unpack without `.tuples()`; the latest
        score per series uses PostgreSQL's `distinct_on` extension. The floor is now
        `sqlalchemy>=2.1`, because the annotations do not type-check on 2.0.
      - Migration 0011 runs a copy of Procrastinate's one migration since 3.9.0. Old and new
        workers run against either function, so deploy order does not matter. Its downgrade
        reads the 3.9.0 function from the snapshot of 0002.
      - The snapshot test now checks that every migration Procrastinate ships after 3.9.0 has
        a copy here, and that the installed schema differs from the snapshot only in that
        function.

## Sprint 13 — hardening and release 0.1 (started 9 Dec 2026)

- [x] **Spec 046, plugin host** (S13-1, first half; 9–11 Dec, interrupted two days by a usage
      limit of the nightly run). Python checks from a manifest, run in a sandboxed child of a
      worker on the `plugins` queue; ADR-0025 amends ADR-0009.
      - S13-1 is two specs: 046 (host, sandbox, registry) and 047 (YAML check DSL, open).
      - The sandbox is rlimits, Landlock and a seccomp deny-list, applied by the child to
        itself: the worker is an ordinary user in a container and can make neither cgroups
        nor namespaces. cgroup limits sit on the `plugin-worker` container.
      - Without every layer plugin checks are skipped (`required`); `relaxed` is refused in prod.
      - Plugins are installed on the filesystem by the operator, never uploaded through the API.
      - The check function takes a `pyarrow.Table` (Polars is not a dependency); findings
        return as JSON, samples go in as Arrow IPC.
      - Plugin findings are scored by the core (`extra_findings`), not in Python.
      - A run with an enabled plugin check goes to the `plugins` queue as a whole; with no
        worker serving it the run stays `queued` (the reaper only ends `running` runs).
      - The compose `worker` names its queues, so it never takes `plugins` by accident.
      - Re-scoring a correction and threshold suggestions leave plugin checks out.
      - Open: not run in the published image, on aarch64, or on a kernel below Landlock
        ABI 7; no time budget for all plugin checks of one run (the reaper's 30 minutes
        apply); a changed plugin needs API and worker restarted; staging has no plugin worker.
- [x] **Spec 047, suites as YAML with rules per series** (S13-1, second half; 12 Dec 2026).
      S13-1 is complete with it.
      - YAML is a second notation of the suite, not a language: no new check ids, no
        expressions, nothing is executed. That is tier 1 of ADR-0009, so no new ADR.
      - Rules are resolved per series in the API and handed to the core as whole check
        lists per series (`series_configs`); the core stays ignorant of rules. Rules are
        refused on group-scope checks.
      - The YAML guard of the plugin manifests (no anchors, merge keys, tags, duplicate
        keys) moved to `tabayyun.yamlguard` and guards suite documents too.
      - Globs know `*` and `?` only and never become a regex; `unit` and `kind` are stored
        as lists; `rules` is stored only on checks that have some, so no migration.
      - `stats.rules[].rule` counts from 0 like the error places; the web shows it from 1.
      - A document names its dataset by name; names are not unique, so an ambiguous name is
        422 unless one match is the suite's current dataset.
      - The spec's first example said `threshold` for `tby.spikes`; the parameter is `t`.
        Corrected in the spec, reason in its notes.
      - Open: the form keeps rules but cannot edit them (YAML only); not tried in a real
        browser, with the scheduler, or on a separate plugin worker; the export's quoting
        was tested against PyYAML only. The full database suite ran before the last two
        small edits (glob fast path, resolution in a thread); 474 tests of the touched
        areas ran after them, CI runs the rest.
- [x] **Spec 048, quality reports** (S13-2, first half): definition, issues, schedule, mail,
      CSV and PDF (ADR-0026). Done.
      - The window is full UTC days ending yesterday, because scores are kept per day; a
        report made on the day of a workspace's first checks says "No series was scored".
      - An issue is a stored copy of the overview and the series rows; PDF and CSV are drawn
        from it on request (same bytes each time), so a renamed series does not change it.
      - One scheduled issue per report and window: that makes `generate_report` safe to run
        twice; a schedule moved to a later time on a day it already fired does not fire again.
      - No Procrastinate lock on the report jobs: a job left "doing" by a dead worker would
        block later firings; the row lock and the window rule do the work.
      - Recipients are read when the mail is sent; file names and the subject use the name
        stored in the issue.
      - Shared instead of copied: `clean_recipients`, `csv_cell`, `validate_schedule` with a
        minimum interval, `latest_scores` and `series_filter`.
      - Sharing a report is split into spec 049.
      - Open: a report job lost with its worker is not requeued (the firing has no issue, or
        the issue stays `queued`); alerts have a requeue task, reports not yet.
      - Not verified: a real worker process and SMTP relay, the Docker image with ReportLab,
        the PDF in Acrobat or in print, the Mermaid diagram rendered. One full local run had
        `test_helper_reports_a_failed_start_instead_of_hanging` (spec 046) fail under load;
        it passes alone.
- [x] **Spec 049, sharing a report** (S13-2, second half): a share of the type `report`.
      Done; S13-2 is complete with it.
      - The share is of the report, not of one issue: the scope is `{}`, an issue made later
        is part of it, and one removed by the limit of 30 is gone for the reader.
      - Deleting a report ends its shares in the same transaction; creating a share reads
        the report `FOR SHARE` and the deletion takes `FOR UPDATE`, so a share made during a
        deletion cannot stay live until the job runs.
      - The door leaves out recipients, schedule, trigger and everything about the email; a
        test asserts the full key set of each answer.
      - Migration 0029 down deletes report shares: the older table cannot hold them.
      - Not verified: the two Mermaid diagrams rendered (read by eye only), a worker
        process running `expire_shares`, a proxy in front of link downloads, the images.
- [x] **Spec 050, performance run** (S13-3): `tabayyun bench run`, criterion benchmarks per
      kernel, the 100k run and its numbers, ADR-0027. Done.
      - The criterion "100k series in under one hour on 8 cores" is met for the core on 4
        cores (9.2 min); the 8-core number is a projection and is called that. API, queue
        and database were not part of the measurement.
      - ADR-0027: a run works on one series (or one group) at a time per thread; no
        streaming engine, no Polars or DataFusion in the check path. A year at 1 s needs
        2.3 to 2.8 GiB per thread.
      - Four fixes with unchanged results (spikes, timestamp integrity, normalising sorted
        input, cache read copies); the two rewritten kernels are tested bit for bit against
        the code they replace.
      - The cache run used 45 000 series: 100 000 need about 59 GB of files.
      - CI compiles the benchmarks through clippy's `--all-targets` and never runs them.
      - Not verified: 8 cores, anything outside the core, a cache on S3, `cargo audit` on
        the new lock file locally (CI runs it).
- [x] **Code review of 17 Dec 2026, part A (main)** — the findings of `default-workspace.md`
      that are on `main` or self-contained: bench core-seconds from the stage times, threads
      capped at the series count, projection flag needs enough cores, a reachable sample
      cap, `rust-version` 1.89, narrowed overview/report source lists, the report row lock
      for manual issues, version from `TABAYYUN_VERSION`, README/architecture/performance
      docs and the bench throughput numbers.
      - Still open, needs a workflow edit (not done from here): `release.yml` passes
        `TABAYYUN_VERSION` as a build argument (the Dockerfile and `tabayyun._version()` are
        ready); `promote.yml` and `cut-release.yml` verify the images with cosign; tagging
        after both matrix legs; the web licence gate fails on an empty list; `cargo deny`
        with `unmaintained = "all"`; the body-limit/SBOM wording.
      - Not verified locally: the database tests (no PostgreSQL in the sandbox); CI runs
        them.
      - L3: the coverage test still only checks that nothing is skipped; a general "must find
        or measure something" assertion was tried and not kept because
        `energy.metering.reactive_without_active` runs its kernel on its fixture but has no
        finding there. `tby.distribution_drift` was really a no-op benchmark (a 15-minute
        day has 96 samples, under the check's `min_samples` of 100, so every segment was
        skipped); it now has a five-minute-year fixture (`dense`).
- [x] **Spec 051, security pass 2** (S13-4): ASVS L2 self-assessment, threat model, pen-test
      page, signed images with verified SBOM and provenance, `cargo deny`. Done, except that
      the signing steps are shown only by the first release after the merge (the spec's
      fourth criterion and the baseline's SBOM box are ticked with the next change).
      - The assessment is per requirement (253 rows of Level 1 and 2, read from the ASVS
        5.0.0 list): 136 met, 62 partly, 6 not met, 49 not applicable. `met` needs evidence
        looked at for it; rows that rest on an install nobody inspected are `partly`.
      - Signing is keyless with the workflow's OIDC identity; an image without signature,
        SBOM or provenance fails before tagging, so there is no half-released state.
      - `core/deny.toml`: `chrono` is ignored as unmaintained (RUSTSEC-2026-0543, no
        vulnerability; arrow needs it), and chrono-tz (RUSTSEC-2026-0555) and humantime
        (RUSTSEC-2026-0542) with it, with `unmaintained = "all"`; cargo deny passes and
        fails on any other unmaintained crate; review date 2027-03-31; licences are judged
        for Linux targets only; path dependencies count as wildcards and are allowed.
      - The body limit is in the API, not at the edge: the Caddyfile could not be validated
        here.
      - A new sign-in revokes the session the browser's cookie named, also on a shared
        browser.
      - All actions in `release.yml` are pinned by commit; the other workflows still name
        tags.
      - No per-address exemption from rate limits was built for a tester; the page names
        `TABAYYUN_RATE_LIMITS=false` for a test install.
- [x] **Spec 053, install paths** (S13-5): Helm chart draft (`deploy/helm/tabayyun/`), air-gap
      bundle (`deploy/airgap/bundle.sh`, `install.sh`) and backup/restore scripts with runbooks
      (`deploy/backup/backup.sh`, `restore.sh`, `docs/runbooks/`). Done, except a rehearsal on a
      fresh server (owner work).
      - The chart renders, lints and has no Secret template: it reads `existingSecret` and the
        database image pinned in `deploy/compose.yaml` (a test keeps the two equal). Not
        installed on a cluster; no ServiceAccount, RBAC, NetworkPolicy, HPA or backup CronJob.
      - The bundle writes `manifest.txt` with each image's reference, registry digest and image
        id; `install.sh` compares image ids after `docker load` (which can lose a digest-only
        reference and is then tagged again from the id) and waits for the api's healthcheck.
      - `backup.sh`/`restore.sh` have a compose mode and a `--direct <url>` mode; the restore
        refuses a non-empty target (exit 2) unless `--force` and checks the dump with
        `pg_restore --list` first. The scripts are tested through a docker shim.
      - Rehearsal (PostgreSQL 16.2, direct mode): dump of 49 tables / 9 rows, restore into a
        fresh database equal in every table, `alembic_version` 0029, the cache folder byte-equal;
        refusal of the non-empty target exit 2. Not rehearsed: a fresh server, compose mode, a
        real `.env` or Keycloak realm.
      - Second review round (18 Dec): the worker imports every `Settings` field it may read
        from the Secret (`TABAYYUN_PUBLIC_URL`, `TABAYYUN_TIMESCALE`,
        `TABAYYUN_MASTER_KEY_PREVIOUS`, `TABAYYUN_AUTH_MODE`, `TABAYYUN_LOG_LEVEL`, the DB pool
        and plugin sandbox settings, session/invitation TTLs), pinned by a test against
        `Settings.model_fields`; the ConfigMap holds only `TABAYYUN_ENV` and
        `TABAYYUN_TRUSTED_PROXIES` so one source per key; `backup.sh` exits 1 on an unwritable
        `--out` instead of looping on the stamp; `restore.sh` uses `--clean --if-exists` only
        with `--force`, checks `--cache` and `SHA256SUMS-<stamp>` before restoring;
        `install.sh` refuses a foreign `TABAYYUN_API_IMAGE`/`TABAYYUN_WEB_IMAGE`;
        `bundle.sh` removes its staging folder with `rm -rf` (dotfiles too).
      - Third review round (Fable 5.2): `restore.sh --force` is refused (exit 2, naming the
        empty database) for a dump that carries TimescaleDB when the target is not empty, and
        `--clean` is never passed for such a dump — `pg_restore --clean` drops and recreates
        the `timescaledb` extension in one session, which TimescaleDB refuses, so the target
        was emptied before the restore failed (`test_restore_force_refuses_a_timescaledb_dump_over_a_non_empty_target`,
        `test_restore_force_never_cleans_a_timescaledb_dump`; spec 053 and the runbook's
        "over a running install" section give the drop/recreate-database route).
      - Fourth review round (CodeRabbit, head `1ac68f1`): the chart no longer defaults the
        images to `Chart.appVersion` — the chart passes `TABAYYUN_DATABASE_PASSWORD` /
        `TABAYYUN_MIGRATION_DATABASE_PASSWORD`, which published images up to v0.6.13 do not
        read, so `helm template` now fails without `api.tag`/`api.digest` (or
        `web.tag`/`web.digest`) (`test_chart_requires_an_image_tag_or_digest`); `appVersion`
        is informational and set to 0.6.13; the settings test names
        `migration_database_url=None` in its rejection case, independent of the shell. The
        runbook now also says that the fresh-host procedure downloads only `compose.yaml` and
        `.env`, so `deploy/backup/` must be copied there too, and that `/api/version` after the
        start shows the image's revision (at least the dump's, as the api migrates on start),
        not necessarily the printed one.
      - Fifth review round (CodeRabbit, head `ce2eb79`): an exported shell variable wins over
        `.env` in Compose, so a literal check of `.env` could not see an exported
        `TABAYYUN_TAG` (or reject a valid `.env` value that interpolates, `${RELEASE_TAG}`).
        `install.sh` skips interpolated values in the text checks and, before loading, compares
        what `docker compose -f compose.yaml config --images` resolves with the three references
        of `manifest.txt` — any other reference exits 1 naming both sets
        (`test_install_refuses_images_compose_resolves_beyond_the_bundle`,
        `test_install_accepts_an_interpolated_tag_that_compose_resolves_to_the_bundle`; the
        docker shim answers `compose config --images`).
      - Sixth review round (CodeRabbit, head `aa73b10`): `compose config --images` prints one
        reference per service, so the api image appears for api, worker and plugin-worker —
        the comparison now uses `sort -u` (repeated bundled references are the bundle's;
        `test_install_accepts_repeated_references_of_the_same_bundle_image`). `restore.sh`
        classifies a TimescaleDB dump by the TOC's own `EXTENSION - timescaledb` entry only
        (a plain dump of a database called `tabayyun_timescaledb` no longer counts;
        `test_restore_only_counts_the_extension_entry_not_the_word`) and reads the TOC with a
        here-string: `printf | grep -q` gave `printf` SIGPIPE on a large TOC and `pipefail`
        read the match as a failure, letting `--force` pass `--clean` for a TimescaleDB dump
        (`test_restore_finds_timescaledb_in_a_large_toc`).
      - Owner: CI does not install `helm`, so the nine Helm-gated tests in
        `api/tests/test_helm_chart.py` (lint, render, toggles, worker Settings coverage) are
        skipped in the `python api` job and only run on a machine with helm (3.16 here).
        Installing helm in `.github/workflows/ci.yml` (e.g. `azure/setup-helm`) is a workflow
        edit the loop does not make.
- [ ] Owner: rehearse a restore on a fresh server (or a fresh VM) with the runbook's steps and
      a real `.env`, then tick the story's "restore rehearsal on a fresh server". Until then
      the compose/TimescaleDB restore path (the default) is untested against TimescaleDB: the
      script now restores an empty target without `--clean` (TimescaleDB's documented sequence);
      rehearse it against the pinned `timescale/timescaledb` image.
- [x] **Code review of 17 Dec 2026, part B (on top of this spec)** — the findings in spec
      051's own text and code: V5.2.1 is `partly` (the 50 MiB file check runs after the
      multipart is spooled; at most 51 MiB ever reaches disk, G24), body-limit and signing
      wording corrected in CHANGELOG and baseline, `cargo deny` with `unmaintained = "all"`
      fails on any other unmaintained crate (chrono-tz and humantime ignored with their
      RUSTSEC ids and a review date), `auth.session_revoked` logs the user of the session
      that was replaced. Counts: 136 met, 62 partly, 6 not met.
- [ ] Owner: workflow edits from the code review of 17 Dec 2026 (not done from here):
      `cosign verify` in `promote.yml` and `cut-release.yml`; tagging only after both matrix
      legs; SBOM check wording and `persist-credentials` in `release.yml`; web licence gate on
      an empty list.
- [x] **Spec 052, detection benchmark** (S13-6): `tabayyun bench detect` injects one fault
      per scenario and measures detection and false positives per check; the table is
      `docs/detection-benchmark.md` (100 series per scenario, seed 42). 20 of the 21 covered
      checks meet both bounds (100 % detection, 0 false positives); `tby.spikes` detects
      100 % and raises a spurious finding on 11 of 100 clean series.
      - Detection: a finding of the check whose window overlaps the fault's window; a false
        positive: any finding of the check on a clean series (the clean twin, with its own
        profile as the baseline).
      - Covered: the 21 core single-series checks. Not covered, see the follow-ups below:
        the four domain single-series checks and the seven group checks.
      - `tby.spikes` at its default `t = 3`: 11 findings over 100 × 2 880 clean samples
        (0.004 % of samples) but 11 % of series. Its unit test accepts "a small
        false-positive rate"; decide whether to raise `t` or the scale floor, or count the
        bound at sample level.
      - Whole-window findings (`tby.timestamp_integrity`) overlap every mark by
        construction; the clean half keeps the row honest.
- [ ] **Detection benchmark, group checks**: scenarios for `tby.correlation_break`,
      `tby.redundant_disagreement`, `tby.balance_residual`,
      `energy.metering.register_reconciliation`, `energy.metering.reactive_without_active`,
      `energy.pv.irradiance_consistency`, `energy.wind.power_curve_outlier` (each needs two
      or more related series and a group definition).
- [ ] **Detection benchmark, domain checks**: scenarios for
      `energy.metering.usage_plausibility` (energy unit, kind not counter),
      `energy.pv.irradiance_limits`, `energy.pv.time_shift`, `energy.pv.clipping` (PV
      metadata: W/m² or power unit, latitude and longitude, ac_capacity).
- [ ] **`tby.spikes` false positives** (from spec 052): 11 of 100 clean 2-day series get a
      spurious spike at the default `t = 3` (0.004 % of samples). Decide whether to raise `t`
      or the scale floor, or accept it at sample level; the check's own test calls this a
      small false-positive rate.
- [ ] Owner: commission a pen test before the first paying customer (costs money). Blocks the
      baseline's "Pen test". Default assumed: not booked; `docs/security/pentest-prep.md` is
      ready, and staging accounts with a second test org are issued by the owner on request.
- [ ] Owner: licences in the Python lock file: `psycopg`, `psycopg-binary` and `psycopg-pool`
      are LGPL-3.0-only (no ADR; `asyncua` has ADR-0018), `certifi` is MPL-2.0; the web bundle
      has one Unlicense package (`isbot`). Blocks the Python licence gate in CI. Default
      assumed: all are acceptable to ship unmodified, the gate is added with them listed.
- [ ] Owner: remediation time frames for vulnerable dependencies (ASVS V15.1.1). Default
      assumed until decided: critical 7 days, high 30 days, the rest in the monthly window.
- [ ] Owner: confirm that GitHub secret scanning and push protection are on (a repository
      setting that cannot be read from a session). Blocks the baseline's "No secrets in code".
- [ ] Owner: HSTS preload for the production domain, and a disclosure mailbox if GitHub's
      private reporting is not enough. Defaults: no preload; private reporting only.
- [ ] Owner: switch on user and admin events in staging's Keycloak realm (it was imported
      from the earlier template; steps in `deploy/caprover.md`, 4a step 9). Blocks nothing in
      the app; until then Keycloak keeps no record of its own of logins. Default: left off.
- [ ] Owner: decide where the container logs of staging and production go and how long they
      are kept (a server setting; today Docker's `json-file` without a size limit). Blocks
      ASVS V16.1.1, V16.4.2, V16.4.3 (G4). Default: they stay on the host as now.
- [x] **Spec 055, structured logs and sign-in events** (G5 but OpenTelemetry, G7). Done
      19 Dec 2026.
      - The request id reaches the worker in the job's `queueing_lock`
        (`req:<id>:<random>`), not in its arguments: the release deploys the api before the
        worker, and an old worker fails a job that has an argument it does not declare. The
        column was unused (NULL in all three defer statements); the random part is needed
        because Procrastinate allows one waiting job per queueing lock.
      - The 500 of an unhandled error is JSON (`detail`, `request_id`), no longer plain text.
      - `auth.refused` is limited per user, route template, method and minute by a row of
        `rate_limits`, counted in the transaction that writes the event (review of #167): a
        write that fails takes its count back and answers 500, so the next refusal of the
        window is recorded. Every refusal is still a log line.
      - Events without an org (a failed sign-in, a user who is no member yet) are recorded in
        the default org: `audit_events.org_id` is NOT NULL under RLS, one install has one org.
      - Not recorded as events: a 403 of the CSRF guard or without a session, the `no_access`
        of `/api/auth/me`, an invalid back-channel logout token (log lines only).
        `auth.sign_in_failed` has no limit of its own beyond the callback's 20 per minute.
      - Libraries log from `warning`, only uvicorn, Procrastinate and Alembic's migrations
        from `info`: httpx at `info` would log every URL it calls, a webhook's included.
      - The web shows the request id with 5xx errors only: many places compare a 4xx
        message with a code, so appending to it would break them.
      - Five existing tests assert more than before (audit rows now include the sign-in and
        the refusal; the 500 body has the request id); none asserts less.
      - Not verified: the image, any deployed install, the old-worker window that motivated
        the queueing lock, sign-in events against a real Keycloak in a browser, the web in a
        browser, the cost of the access line under load.
- [ ] Run the `cosign verify` of `deploy/README.md` ("Verifying an image") by hand against a
      released image, from a machine with cosign: so far only the release workflow's own
      verification is shown (spec 051, "After the merge").
- [ ] **Rest of the observability pass**: OpenTelemetry traces (G5); export and retention of
      logs and of the audit log (G4, with the Owner line above); host clock sync (G14).
- [ ] **Second factor for all users per org** (G2); **retention per workspace** (G3);
      **per-tenant limits on uploads, runs, exports** (G6); **back-channel logout hardening**
      (G11: `typ`, `exp`, `jti`); **key strength** (G20: realm key, OPC UA client keys, scrypt
      n=2^17 needs an amendment of ADR-0020); **Keycloak defaults checked on staging** (G23);
      **session details** (G22); **one security reference in `docs/security/`** (G10, with the
      UUIDv7 wording, since ids are UUIDv4); **alerts on auth and RLS failures** (G9).
- [ ] **Supply chain follow-ups** (G21): pin actions by commit in the other four workflows,
      a body limit at the edge, a secret scanner in CI, the Python licence gate after the
      owner's line above.
- [ ] **Dataset runs read one series at a time** (follows ADR-0027, found by spec 050):
      `services/dataset_runs.py::_read` asks the cache for all series of a dataset in one
      call, about 170 GB for 100 000 series-years (computed). Needs a spec.
- [ ] **Cache reads slow with the series in a source** (found by spec 050): a read fetches
      every file of the bucket and month; 4.4 ms alone, 38 ms at 6 400 series in one source.
      ADR-0027 lists four options; needs a spec and probably an ADR on the layout.
- [ ] **`tby.resolution_loss` on synthetic noise** gives 17 findings per series; look at it
      with the detection benchmark (S13-6).
- [x] **CI flakes (14 Dec):** `python api` failed on main after #152 and `web` on #154.
      - Sandbox test helper: it reported a child that was about to fail; it now waits for
        the check to end before it calls the child running.
      - Web: a navigation that ended after jsdom was gone; the test setup waits for
        rendered routers to come to rest. Not reproduced locally, fixed from the stack.

## Sprint 14 — metering pack and RepairFlows (started 19 Dec 2026; S13-5 and S13-7 still open)

- [x] **Spec 056, VEE rule presets** (S14-1): `GET /api/suites/presets` and `POST /api/suites`
      with `preset` start a suite from the published thresholds of UBP, AEMO, Elexon (weekly
      and daily) and MHHS; the new-suite form has a **Rule preset** select that fills the
      check inputs and shows every value with its citation.
      - The five presets are one table in `api/src/tabayyun/services/presets.py` (values,
        citations, order); the web holds no copy of the values and reads them from the API.
      - A preset is a template, not a link: no column, no migration. The stored suite's checks
        are its own, and a suite created with `checks` or through YAML can express every value
        a preset writes.
      - `preset` with `checks` together and an unknown `preset` are 422 at `preset`; `PATCH`
        and the YAML routes have no preset field.
      - Choosing a preset (or None) on `/suites/new` starts the checks from the defaults, so no
        value of the previous preset stays; a value the user edits afterwards is stored as an
        override like any typed value.
      - Elexon has two presets because App. 4.1.5 differs in period and percentage (0.7 %
        weekly, 5 % daily); `multipliers` 0 switches the multiplier term off where the
        tolerance is a percentage, as the catalogue's table reads the rule.
      - Values are the catalogue's tables' (spec 042): UBP `multipliers` 2, `pct` 0.25 with
        `recent` 30d, `reactive_pulses` 4; AEMO `zeros_quantile` 0.99, `tolerance_pct` 5.0
        (percent of the pair's median magnitude);
        Elexon `pct` 0.007 / `period` 7d and 0.05 / 1d; MHHS `pct` 0.001.
      - Not built (follow-ups below): the time-of-use registers and local-time days that spec
        042's out-of-scope list gave to S14-1, and published rules that no check parameter
        can express yet.
- [x] **Spec 057, estimation methods and substitution codes** (S14-2):
      `docs/specs/057-estimation-methods-and-substitution-codes.md`. Three repair operations
      (`impute.zero`, `impute.previous_year`, the composite `impute.precedence`) and the
      estimation presets `ubp` and `aemo`; a correction proposed with a preset stores the
      precedence and carries `substitution: {"preset": "aemo", "codes": ["17", "15"]}`.
      - A precedence step builds only on the usable samples of the input frame, never on what
        an earlier step wrote (UBP's "never estimate from estimates"); `Repaired.steps`
        reports what each step filled, and only steps that filled something leave a code.
      - AEMO's five substitution types in their published order (17 linear ≤ 2 h, 14 like-day,
        15 average like-day, 51 previous-year, 19 zero); type 14's like-day table is
        approximated by the same weekday and its `source` says so. UBP numbers no types: its
        two steps carry `estimated`.
      - `impute.previous_year` skips over a gap it has no reference for: `hope` jumps to the
        first timestamp a reference year reaches, and `leap_reach` lets a sample of a
        28 February reach the 29th of a leap year (a calendar year is not a fixed shift);
        `time.rs` gained the civil-date helpers it needs (`years_before`, `years_after`).
      - `GET /api/corrections/presets`; `preset` on the propose and preview bodies; migration
        0030 adds `corrections.substitution` (jsonb, null).
      - Open: the corrections form (spec 037) still offers its seven methods and shows no
        preset or code (follow-up below); the DB test ran in CI only, as always.
      - Review of #168 (Fable 5.2, GLM-5.4): `impute.zero`'s lead timestamps are counted before
        they are allocated (a window far before the first sample is refused at `MAX_ADDED` at
        once), and a window that ends before the frame's first sample is filled to its own
        bounds on the first sample's rhythm; the preset test's always-true assertion and the
        `bool` in `to_dict`'s `_ns` conversion are fixed. Fixed since: `previous_year` now
        reaches 29 February through a sample before the search window (`leap_reach`), and
        `MAX_ADDED` counts only added timestamps (`Patch.added`). Review of head 9faf0ca
        (Fable 5.2): a sample within half an interval before 28 February 00:00 reaches
        29 February 00:00 (`leap_reach` looks from half an interval before 28 February on),
        so early-stamped or jittered series no longer skip the midnight of the 29th
        depending on where the window starts; `previous_year_adds_every_timestamp_that_has_a_reference`
        holds the skip against the estimator over leap-day frames, and `imputers_only_estimate`
        now covers `impute.zero`, `impute.previous_year` and a precedence.
      - Review of head 23bc663 (Fable 5.2, GLM-5.4): a window inside an outage wider than the
        read margin left the core with an empty frame and `impute.zero` wrote nothing though
        it reported success. An empty frame with an interval now anchors the grid on the
        window's start and fills the window to its own bounds (`impute.zero`,
        `impute_zero_fills_an_empty_frame_to_the_windows_bounds`; DB test
        `test_impute_zero_fills_a_window_inside_a_long_outage`).
- [x] **Spec 063, estimation in the corrections form** (from spec 057):
      `docs/specs/063-estimation-presets-in-the-corrections-form.md`. The form has an
      **Estimation preset** select (None, UBP, AEMO) from `GET /api/corrections/presets`:
      choosing one shows its summary and the **Preset steps** list (each step's words,
      code and citation) and hides the repair select and its fields; preview and proposal
      send `{preset, from, to}` and no method. The repair select offers **Fill gaps with
      zero** (`impute.zero`) and **Fill gaps from the same date in earlier years**
      (`impute.previous_year`, field "Years back" 1 to 4). The list line and the detail's
      **Substitution** row show "AEMO preset, codes 17, 15" (just "AEMO preset" while no
      code is known; the id when the presets could not be loaded). A stored preset
      correction previews with its preset and "Propose again" fills the preset; a 422 that
      names the preset shows at the select. No API change.
- [ ] **Elexon/MHHS estimation precedence** (from spec 057): its published order starts with
      methods that do not exist yet (copy from the check meter, register-advance
      apportionment, profile-class defaults); add a preset once they do.
- [x] **Spec 058, DST interval count and the monthly estimated share** (S14-3):
      `docs/specs/058-dst-interval-count-and-estimated-share.md`. Check 5
      (`tby.sampling_regularity`) gained its part (c): the expected samples per local day of a
      `timezone` parameter (default `UTC`) — 92/96/100 quarter-hours, 46/48/50 half-hours; a
      clock-change day passes, any other count is a finding with the day's evidence. The API
      answers `GET /api/series-groups/{id}/estimated-share?year=…` per local month of the
      workspace: intervals, estimated, share of the metering group's interval series, from
      the raw or a corrected layer.
      - The local day starts at the first instant whose local date is that day, also where a
        midnight is skipped (Africa/Cairo, 24 Apr 2026) or repeated; a day is judged only when
        the evaluation window covers all its expected grid positions (no finding on the
        partial first or last day of a frame). A sample counts in the day of the grid
        position nearest to it (bucket `[start − interval/2, end − interval/2)`), so jitter
        within `jitter_tol` around midnight cannot make a complete day read 1441 / 1439.
      - `chrono-tz` (already in `Cargo.lock` through arrow-array 59, advisory ignore in
        `deny.toml`) gives the zones in the core; no new crate enters the tree.
      - Open: the check takes its zone as a parameter; a new suite does not take the
        workspace's zone yet (follow-up below); no web page for the share; the register and
        reactive members are not part of it; no breakdown by substitution code. Two CodeRabbit
        notes (minor): a day whose counting bucket starts before the run's window (bucket start
        = window start at local midnight) can read one short when the midnight sample jitters
        back out of the frame; and `_first_instant_ns` can name a later boundary in a zone
        whose fall-back crosses local midnight (America/Goose_Bay, 2009-11-01).
- [x] **Spec 060, the workspace's timezone as the default of check 5** (from spec 058): a
      suite created in a workspace whose zone is not `UTC` stores that zone as `timezone` on
      check 5 (`tby.sampling_regularity`) when the suite's checks leave it out — in `checks`,
      in a preset or in a YAML document (`create_suite` fills it, `PATCH` creates nothing). The
      stored zone is the suite's own: a later change of the workspace's zone touches no suite.
      `docs/specs/060-workspace-timezone-check-5.md`; a `UTC` workspace stores no override.
- [ ] **`clean_timezone` and the core's zone set** (from the spec 060 review): the admin API
      accepts what Python's `zoneinfo` opens (`Factory`, `posixrules` on Debian) and the core's
      chrono-tz refuses them, so the spec 060 fill skips such a workspace zone and check 5
      stays on `UTC`. Tightening `clean_timezone` to the core's set needs a decision about
      existing workspace rows.
- [x] **Spec 062, estimated share in the browser** (from spec 058):
      `docs/specs/062-estimated-share-in-the-browser.md`. The series page of a meter's
      interval series (the `interval` member of a `metering` group) has an **Estimated
      share** panel: per local month of the workspace's timezone the intervals, the
      estimated ones and their share as a percentage, for the layer the page shows (raw or
      `corrected@latest`, with its version), with previous/next year. The first request
      names no year; the answer's year is the one shown. A series that is not such a member,
      a failed groups read or a group with no rows shows nothing (or the error line); the
      panel makes no share request without a metering group. No API change; the web reads
      `GET /api/series-groups?series_id=` and `GET /api/series-groups/{id}/estimated-share`.
- [x] **Spec 061, `impute.seasonal` and `impute.kalman`** (S14-5, the sprint's last story:
      `[minor]`, 0.7.0). Done 20 Dec 2026.
      - The period is a parameter (a day by default for seasonal, none for kalman), not
        detected: the corrections API hands the core a window and a margin, and a period
        detected on that cut would change with the window.
      - Kalman is a local level without a slope; the variance ratio comes from a fixed grid
        of seven values by likelihood, so the result is the same on every machine.
      - Kalman never extrapolates; seasonal does, from the one edge it has.
      - Both take the usable samples from the caller (spec 057's `step`), so as a step of
        `impute.precedence` they do not build on what an earlier step wrote.
      - Kalman's read margin on a series without a stored interval is one day (the spec said
        289 intervals, which is zero there and would hand the smoother nothing).
      - "A second run changes nothing more" does not hold for imputers with references
        (`impute.like_day` included); the property test asserts that a second run never
        touches a usable sample and leaves no more unrepaired. Main's
        `imputers_only_estimate` is kept as it was, the new property stands beside it.
      - The like-day comparison in the acceptance test depends on the test series: its level
        swings over days; a straight drift cancels in like-day's symmetric mean.
      - Not verified: real series, the form in a browser, a precedence with these steps
        through the API (core, binding and margin tests cover it), the margin with a stored
        interval in a database test.
- [ ] **Follow-ups of spec 061**: fold `impute.like_day` onto `repair/reference.rs` (two
      reference lookups now); let the form propose the period the profile detected
      (spec 012); the web form does not offer spec 057's three methods yet (its own
      follow-up); `period_ns` below two intervals on a series without a stored interval is
      only refused when the correction is computed, not when it is proposed.
- [ ] **Time-of-use registers and local-time days** (from S14-1, spec 042 out of scope):
      several registers per meter and days in a local time zone change the `metering` group
      kind, check 25 and the day boundaries of check 26; needs a spec.
- [ ] **Published VEE rules no check can express yet** (from spec 056): UBP's spike ratio (1.8
      against the third highest), AEMO's main-meter denominator for the check-meter tolerance
      (5 % of the main meter; `tolerance_pct` is a share of the members' median magnitude),
      Elexon's 1.5 × class accuracy for main/check meters (an absolute tolerance per meter
      class), the outstation time tolerances (UBP 3 min, Elexon 15 min), the maximum-kWh
      table and the estimated-share guideline (UBP p.105, ≤10 % a month; check 6 counts
      quality flags, not estimation). Each needs a parameter or a check.

## Sprint 15 — PV and wind packs (started 20 Dec 2026)

- [x] **Spec 064, clear-sky and daily insolation limits, capacity data shifts** (S15-1, first
      part): `docs/specs/064-pv-clearsky-and-capacity-shift.md`. Check 31
      `energy.pv.clearsky` (GHI over the Haurwitz clear-sky model; daily measured over
      clear-sky insolation on solar days, days need 80 % of their expected daylight
      samples) and check 32 `energy.pv.capacity_shift` (a lasting step in a power series'
      daily peak over `ac_capacity`, binary segmentation with the 80 % upper quantile of 7
      days each side).
      - Review of #176 (CodeRabbit on 2db4ff9): the capacity shift judges the persistence of
        the lower level in a bounded neighbourhood (`2 × min_days` judged days on its side of
        the cut) instead of the medians of the whole remaining stretches, so a ten-day plateau
        between two long steady stretches gives both steps; the clear-sky check counts the
        expected positions that hold a usable sample for `daylight_coverage` (finer sampling
        fills a position once), and a day without samples is tested for daylight at the grid
        point nearest its middle instead of integrating its grid, so a 28-year record keeps
        its zero-coverage days and two 1-second bursts 2,000 days apart are computed at once.
      - The clear-sky exceedance rule uses the Haurwitz model of check 27's clear-sky index
        metric; only GHI is judged, DNI/DHI/POA series are skipped with a reason.
      - The daily insolation ratio sums usable daylight samples over the grid of the
        expected interval (1 s to 60 min); a day without expected daylight positions (polar
        night) has no metric, an edge day that is night only has `daylight_coverage` 0.
      - Check 32 ignores days whose peak is 0 (an outage is no capacity shift), takes the
        nearest-rank 80 % upper quantile of `min_days` days on each side of a cut, and among
        the cuts whose change is within 10 % of the largest takes the one with the fewest
        judged days on the wrong side of the midpoint (for a drop: left a day at or below the
        midpoint, right one above; the opposite for a rise), then the windows closest to their
        levels (a step at day 10 is not at day 7 with a mixed window). A second step within
        `min_days` of the first is not reported.
      - Review of #176 round 2 (Hermes: Fable 1 blocking, GLM 0): on a noisy plateau (±0.1 %
        a day) the cut with the largest quantile change landed on the wrong day in 198 of 400
        series because noise moves the 80 % quantile of a window; the day of the step is now
        the cut with the fewest days on the wrong side of the midpoint among those within
        10 % of the largest change (`noisy_plateaus_find_the_exact_day_of_change_both_ways`,
        400 of 400 exact).
      - Review of #176 round 3 (Hermes: Fable 1 blocking, GLM 1 blocking): the capacity-shift
        persistence rule now asks that the old ceiling is no longer reached — the nearest-rank
        90 % upper quantile of the `2 × min_days` judged days on the lower side of the cut
        (clipped to the segment) at or below the midpoint, at most one of fourteen days above
        it — instead of counting days below the midpoint; scattered cloudy days leave the
        fortnight's ceiling up, a steady plant at 0.9 gave 0 series of 50 at p = 0.2 and 0.3
        (the old rule took 54 of 500 at 0.3), a changed plateau must last about
        `2 × min_days` days (fourteen days give both steps, ten none), and the wrong-side
        count is taken over the same `2 × min_days` neighbourhoods so a cloudy day at a
        window's edge no longer ties the true cut
        (`scattered_cloudy_days_in_a_steady_plant_give_no_step`,
        `a_step_amid_scattered_cloudy_days_is_found_with_its_day`). The clear-sky exceedance
        rule compares a sample with the mean of the Haurwitz model over its expected interval
        (the larger of the intervals starting and ending at the sample, four midpoint
        sub-steps each), so 15-minute and hourly interval means of the model itself —
        labelled at the start or at the end, as SCADA and NSRDB records are — give no finding
        (`clear_sky_means_over_the_interval_are_not_a_clearsky_exceedance`); and the daily
        clear-sky insolation sums the model over the grid positions that hold a sample, so a
        clear day with a 17 % noon gap reads 1.0 instead of 0.7
        (`a_clear_day_with_a_gap_is_not_judged_low_for_the_energy_it_is_missing`). Docs: 36
        ids (28 series, 8 group) in spec 064 and `docs/performance.md`; catalogue rows 31 and
        32 describe the rules of this round; "usable" in check 31 is quality good or
        estimated. Open should-fix: the season alone moves the clear-day peak by more than
        `min_change` in mid-winter at high latitudes (6 findings on a clear-sky year at
        52.5°N, none at 48.1°N); days on both sides of a long data gap (or a run of zero-peak
        days) are neighbours, so a June–December gap can read as a step; the clear-sky check
        still integrates the full day grid for a day with a single sample; the window of an
        earlier step runs to the end of its segment; the binary segmentation is quadratic on
        long thin records (8,000 days: 130 ms); the PVDAQ measurement is still open.
      - Review of #176 round 4 (Hermes: DeepSeek 1 blocking, GLM 0): a cloudy first week
        after a step pulled the 80 % quantile of the `min_days` window down, so the finding
        reported the cloudy level (after 0.25 and −72.2 % instead of 0.5 and −44.4 %) and the
        cloud-skewed cut displaced the true one; the flip side, a single cloudy day of the old
        plateau sitting above the new level, let a cut before the step win the localisation
        tie. The level of a side is now the nearest-rank 80 % upper quantile of the
        `2 × min_days` judged days on that side of the cut (clipped to the segment), the same
        fortnight as the persistence and the wrong-side count, so clear days set the ceiling
        on both sides; the localisation tolerance narrows from 10 % to 2 % of the largest
        change (a cloudy day above the new level lowers the change of an off cut, noise moves
        the quantile of a fortnight by less than a percent), and a cut below `min_change` is
        no candidate before the cut is chosen, so a cut a hair under the threshold cannot take
        the finding from one that reaches it. 500 seeded series at 20 % and 30 % cloudy days:
        the clear-day levels 0.9 → 0.6 (−33.33 %) in every series (0.4 % and 4.2 % of the
        series reported a wrong level before),
        the exact day in 358 and 306 of 500, never more than eight days off
        (`a_step_amid_scattered_cloudy_days_keeps_the_clear_day_levels`,
        `a_cloudy_week_at_the_cut_keeps_the_clear_day_levels_in_both_directions`,
        `a_step_just_above_the_threshold_is_found_with_small_noise`); the bindings now run
        both checks and refuse a bad parameter of each
        (`test_spec_064_clearsky_and_capacity_shift_runs`). Open should-fix: a heavy cloudy
        stretch right after a cut can leave the right segment with the level of its clouds
        and read a spurious rise (1 of 500 series at 30 % cloudy days); the day of a rise
        whose new plateau starts with a cloudy week lands at the end of that week.
      - Review of #176 round 5 (Hermes: DeepSeek 1 blocking, GLM 0): a cloudy week at the end of
        a record was reported as a lasting capacity shift — the lower side of the cut was
        clipped to as few as `min_days` days there and the 90 % quantile of seven days is their
        maximum (`[0.9; 30] ++ [0.45; 7]` gave one finding of −50 %). The lower side must now
        hold the full `2 × min_days` judged days inside the segment: a cloudy week at the
        record's edge, an eight-day low stretch at its start and a changed plateau of eight,
        ten or twelve days at its end give no finding; fourteen days give one at the first day
        and thirteen one a day early (the one day above the midpoint the quantile tolerates)
        (`a_cloudy_week_at_the_edge_of_the_record_and_a_short_plateau_there_are_no_step`).
        `tabayyun detect` now names the two new checks' reasons as `docs/detection-benchmark.md`
        does, and the clear-sky module doc describes the measured insolation as the code sums it.
      - Open: the rest of S15-1 (the performance ratio against the reference and its gap
        sensitivity) needs a `power` member and a daily PR; seed scenarios in
        `deploy/examples/seed.py`; no PVDAQ measurement from the build environment.
- [x] **Spec 067, soiling and pyranometer drift vs a reference** (S15-1, second part):
      `docs/specs/067-pv-reference-ratio.md`. Group kind `reference` (`plant` and `reference`
      roles, in W/m², migration 0033) and check 35 `energy.pv.reference_ratio` on the members
      aligned on the coarser expected interval: a bin is a pair with both finite, the
      reference at least `min_irradiance` (100 W/m²) and the plant value above 0; per solar
      day (UTC days without a location) the daily ratio is the sum of the plant over the sum
      of the reference of the day's pairs, judged with at least `min_pairs` (6) pairs. A day
      at least `recovery_gain` (1 %) above the previous judged day opens a cycle (a cleaning)
      and the clean level of a cycle is its largest daily ratio so far.
      - `soiling`: a day at or below `clean_level × (1 − soiling_loss)` (3 %); a run of at
        least `min_days` (7) flagged judged days is one finding with `clean_ratio`,
        `worst_ratio`, `worst_day`, `loss_pct`, `limit_pct`, `days`, `from`, `to`.
      - `pyranometer_drift`: over all judged days, with at least `drift_min_days` (28), no
        cleaning and no soiling episode, the Theil–Sen slope of the daily ratio gives the
        change over the window; at least `drift_change` (2 %) is one finding with
        `slope_per_day`, `change_pct`, `first_ratio`, `last_ratio`, `limit_pct`, `days`.
      - Metric per judged day: `ratio` (plant series). A GHI plant against a POA reference is
        skipped ("plant measures ghi, reference poa"); units, parameters and the group's
        roles are refused as in the other energy checks. 37 ids (28 series, 9 group) in the
        registry, the bindings and the catalogue.
      - Review of #179 (CodeRabbit, 4 Minor): a pair needs its reference above 0 even when
        `min_irradiance` is 0 (a zero reference made an infinite ratio); a day whose sums
        overflow to a non-finite ratio is dropped (it could reach the drift rule's sort);
        `drift_change` is documented as an absolute change in ratio points and the spec
        table names `min_irradiance` as the reference's threshold as the code applies it.
      - Open: no repair (triage decides); no public reference pair measured.
- [x] **Spec 068, performance ratio against the reference and its gap bias** (S15-1, third
      part): `docs/specs/068-pv-performance-ratio.md`. A `reference` group takes an optional
      `power` member (at most one, in a unit of power, with `ac_capacity`; the 0033 role
      check already allows `power`, so no migration) and check 36
      `energy.pv.performance_ratio` compares the reference and the power aligned on the
      coarser expected interval.
      - Per solar day: `PR_d = 1000 × E / (ac_capacity × H_p)` over the pairs (reference
        usable at `min_irradiance` 100 W/m² and above 0, power finite), judged with at least
        `min_pairs` (6) pairs. Gap bias `gap_d = 1 − H_p / H_a` (the share of the day's
        reference insolation whose bin has no paired power); a day with `gap_d` above
        `max_gap` (0.1) is not judged. `low_pr`: a run of at least `min_days` (7) judged
        days at or below `pr_min` (0.7) is one finding with `days`, `mean_pr`, `worst_pr`,
        `worst_day`, `limit`, `gap_pct`, `from`, `to`; the finding goes to the power series.
      - Metrics per judged day on the power series: `pr` and `gap_pct`. A group without a
        power member is skipped ("no power series in the group"). 38 ids (28 series, 10
        group) in the registry, the bindings and the catalogue.
      - Open: measuring a public plant against a satellite reference (S15-1).
- [x] **Spec 070, the declining performance ratio over the window** (rest of S15-2,
      follow-up of spec 068): `docs/specs/070-pv-performance-trend.md`. Check 37
      `energy.pv.performance_trend` runs on a `reference` group with a `power` member (the
      judged days of check 36, shared in `performance_ratio::judged_days`): with at least
      `min_days` (14) judged days the Theil–Sen slope of the daily PR against the day offset
      since the first judged day gives the fitted drop (`−slope × span`); `drop ≥ max_drop`
      (0.05) is one `declining_pr` finding on the power series with `days`, `slope_per_day`,
      `drop`, `first_pr`, `last_pr`, `limit`, `from`, `to`. No metric (the daily PR is check
      36's `pr`); no schema change, no new group kind. Catalogue 39 ids (28 series, 11 group)
      when it merged; 40 with spec 071. Tests: `checks::performance_trend::tests`,
      `performance_trend_survives_extreme_timestamps`, bindings `test_spec_070_performance_trend_runs`,
      api counts and across list. Open: the rest of S15-2 (event-log correlation, min/max/std
      built in spec 071).
- [x] **Spec 071, the statistics rule of the wind pack** (S15-2, fourth part):
      `docs/specs/071-wind-statistics-channels.md`, ADR-0028. A new group kind `statistics`
      names a signal's `mean` and at least one of `min`, `max` and `std` (at most one each,
      optional; migration 0035) and check 38 `tby.statistics_channels` (plausibility,
      medium) compares each channel with the mean on the aligned grid: `min_above_mean`
      (min > mean + tolerance × |mean|), `max_below_mean` (max < mean − tolerance × |mean|)
      and `negative_std` (std < −tolerance × |mean|), episodes of `min_duration` (default
      one bin), one finding on the channel's series per episode with `rule`, `channel`,
      `samples`, `worst_value`, `worst_mean`, `tolerance`, `worst_ts`, `from`, `to`, and
      `implausible_samples` per UTC day. Members must share the mean's unit or the group is
      skipped with the member and its unit. The statistics rule that checks 30, 33 and 34
      named as not built (ADR-0023); 40 ids (28 series, 12 group) in the registry, the
      bindings and the catalogue (spec 070's check 37 next to check 38). Tests: 7 core cases in `checks::statistics_channels`,
      `registry::tests::statistics_groups_run_only_the_statistics_channels_check`,
      `tests/extreme_timestamps.rs`, bindings `test_spec_071_statistics_channels_runs`,
      API `test_groups_api` (a statistics group and its bad roles), `test_migrations`
      (0035), `test_suites_api` (bad params), `test_plugins_runs`/`test_rescoring`.
      Open: a repair (the statistics are unusable, not which channel is right); a channel
      finer than the mean is averaged into the grid's bin.
- [x] **Spec 072, the turbine's event log against its stoppages** (rest of S15-2):
      `docs/specs/072-event-log-correlation.md`, ADR-0029. A `turbine` group takes the
      optional member `event_log` (migration 0036; a sparse series of integer event codes at
      their own timestamps, no unit, never aligned) and check 39 `energy.wind.event_log`
      matches every stoppage episode (power at or below `zero_power` × rated with wind inside
      `[cut_in, cut_out]` and its wind-speed bin's centre above zero, at least
      `min_duration`) against it: an event with a code in `codes` (any code when empty)
      within `[start − match_before, end + match_after]` explains the episode (no finding,
      `logged_minutes`); an unexplained episode is `unlogged_stop` (`unlogged_icing` when the
      group's temperature member's mean in the window is at or below `temp_max`) with
      `nearby_codes` in the evidence and `unlogged_minutes` per day. Catalogue 41 ids (28
      series, 13 group). Tests: `checks::event_log::tests` (9), `cross.rs` role rules,
      `registry.rs` counts, bindings catalogue and event-log run, api groups and migration
      0036 (`test_0036_takes_the_turbine_event_log_role`), counts in the api tests. Open: the
      event log does not read a `status` series and does not match check 34's derate or
      check 30's off-curve points.
- [ ] Seed scenarios in `deploy/examples/seed.py` for `energy.pv.clearsky` and
      `energy.pv.capacity_shift`.
- [x] **Spec 065, wind-speed limits and the turbine icing signature** (S15-2, first part):
      `docs/specs/065-wind-speed-limits-and-icing.md`. Check 33 `energy.wind.speed_limits`
      (samples below −0.5 m/s or above 60 m/s on a wind-speed series, as episodes of 30
      minutes) and check 34 `energy.wind.icing` (on a `turbine` group with an optional
      `temperature` member in °C: `icing_stop` when a turbine gives no power in freezing air
      with wind in `[cut_in, cut_out]`, `icing_derate` when its power sits at least 25 %
      below its wind-speed bin's centre while cold; episodes of 2 h).
      - Migration 0032 lets a `turbine` group's member role be `temperature` (at most one,
        optional); a group without one still runs check 30, and check 34 is skipped with
        "no temperature series in the group".
      - Open: the rest of S15-2.
- [x] **Spec 066, physics-aware imputation** (S15-3): `impute.clear_sky` and
      `impute.power_curve`. Done 21 Dec 2026.
      - Clear-sky is the horizontal Haurwitz curve; the plant's tilt and size come from the
        ratio to it at the same solar time on the neighbouring days. The day's level comes
        from the day itself when at least 20 % of it is there; a whole missing day gets the
        neighbours' level.
      - The power curve is the turbine's own (median power per wind-speed bin); a speed
        whose own bin has no centre gets no estimate, also between two bins that have one,
        and the curve is not extended.
      - The wind speed is never a parameter: the API takes the `wind_speed` member of the
        one `turbine` group in which the series is the `power` member, filtered on the org
        and workspace of the series the caller read, and reads it from the raw layer as a
        dataset run does. Its id is stored with the correction (`wind_speed_series_id`); a
        client that sends the key gets 422.
      - The worker looks the group up again and fails the correction when the wind speed is
        gone or another one than recorded, so the recorded series is the one that was read.
      - Approval looks the group up once more (review of #178): a correction computed from a
        wind speed the group no longer has answers 409 `wind_speed_changed` and is not
        applied. The preview of a stored correction takes the operation, not the correction,
        so it shows the group's current wind speed; approval is what refuses a mismatch. A
        group change racing the approval in the same instant is not excluded.
      - The wind speed's coverage is checked against the row limit before it is read.
      - `repair_with` takes a `Context` with the reference by role; `repair` is the same
        with an empty one.
      - Clear-sky refuses a sampling interval above half a day.
      - A repair flow's steps are checked against a series with a location when the flow is
        saved, so that a clear-sky step can be saved; a member without one fails that step
        when the flow runs.
      - Not verified: PVDAQ or Kelmarsh data (the roadmap's "within 10 % of the withheld
        PVDAQ actual" is shown on synthetic series only), either method through a running
        repair flow, the form against a running API, a wind-speed read above the row limit.
- [ ] **Validate spec 066 on real data**: `impute.clear_sky` on a withheld PVDAQ day and
      `impute.power_curve` on a withheld Kelmarsh day; the repository holds neither.
- [ ] **Follow-ups of spec 066**: an approval and an edit of the turbine group can race (the
      approval's check of the wind speed is not under a lock the group edit takes);
      interpolate the power curve across an empty bin; an
      irradiance reference for the PV estimate; near the poles a night of a few minutes can
      count as unrepaired instead of zero.
- [x] **Spec 069, IEC 61400-12-1 filter presets for the turbine power curve** (S15-2, rest
      first part): `docs/specs/069-iec-wind-filters.md`. Check 30 gains `iec_filter` (off by
      default): a turbine group with the optional members `temperature` (°C), `air_pressure`
      (Pa, hPa, mbar, kPa), `wind_direction` (°, deg) and `status` (a code, no unit) is
      filtered before the bins — wind speed normalised to `ref_air_density` (1.225 kg/m³) by
      air density ρ = p / (287.058 × (t + 273.15)), a wake sector around `sector_centre` of
      half-width `sector_width` (wrap-around at north) and status codes outside `status_ok`
      ([0]) excluded (direction aligned circularly, status codes compared per bin), and a
      day's `filtered_share` metric. Evidence names the filter and
      the normalised wind speeds; a missing member skips the group naming it, a wrong unit
      names the member and its unit. Roles `air_pressure`, `wind_direction` and `status` in
      the core, the bindings, the API and the database (migration 0034, after the reference
      groups of 0033, which refuses to downgrade while one of the roles exists): at most one
      each. No new check id (catalogue stays 38).
      Tests: new cases in `power_curve_outlier.rs` (filter identity at 15 °C and 1013.25 hPa,
      wake sector wrapping north, status codes exact, kPa/mbar/Pa, skips, bad params),
      `cross.rs` role validation, `test_bindings.py` defaults and roles message,
      `test_groups_api.py` (patch with `air_pressure`, at most one of each role),
      `test_migrations.py` (0034 up and down to 0033, which keeps `plant` and `reference`). Local api
      suite on PostgreSQL 16: the group, migration and catalogue tests green; core 522
      tests and the 29 bindings tests green.
      - Open: event-log correlation, implausible min/max/std and the statistics rule of
        check 30 (rest of S15-2); the filter does not change check 34's bins.
- [x] **Event-log correlation** (rest of S15-2): spec 072 — the role `event_log` on a
      `turbine` group and check 39 `energy.wind.event_log` (see its entry above).
- [x] **Implausible min/max/std** (rest of S15-2): spec 071 — the `statistics` group kind
      and check 38 `tby.statistics_channels` (see its entry above).

## Sprint 16 — oil and gas pack 1 (started 21 Dec 2026)

- [x] **Spec 074, linear runs of `tby.interpolation_artifacts` as episodes** (S16-3):
      `docs/specs/074-interpolation-artifacts-episodes.md`. The check keeps its run detection
      and `max_share` gate and reports per ADR-0011: linear runs whose windows start within
      `merge_gap` (`"auto"` = max(1 h, 10 × expected interval)) of an episode's end are one
      finding (`samples`, `run_samples`, `runs`, `duration_ns`, `from`, `to`, `linear_share`,
      `atol`, `window`, `merge_gap_ns`); more episodes than `max_findings` (5) collapse into
      one low summary finding (`summary_of`, `largest_episodes` up to `max_listed` 10,
      `runs`, `samples`). `max_run_findings` is dropped (a stored config that carries it
      still loads; the API catalogue's parameter list follows the core defaults). Parameters
      are validated when the check is built (`InvalidParams` naming the check): `window` ≥ 3,
      `max_share` in (0, 1], `atol` above 0, `merge_gap` `"auto"` or a duration,
      `max_findings`/`max_listed` ≥ 1. 43 straight stretches over ten days (the 3W P-TPT
      count) give at most 5 findings. No new check id, no schema change. Tests:
      `checks::interpolation_artifacts::tests` (9), `registry::tests::interpolation_artifacts_refuses_bad_params`.
      The affected fraction of an episode (and of the summary) is the linear share — its
      `samples / n`, never the window span with its non-linear gaps — so scores do not change
      (ADR-0011).
      Open: compression-aware tolerances from PI `CompDev`/`ExcDev` (S16-2); the 3W instance
      itself was not run here (no corpus in the sandbox).
- [x] **Spec 073, a well's state companion and shut-in masking** (S16-1):
      `docs/specs/073-well-state-shut-in-masking.md`, ADR-0030. Group kind `well` (migration
      0037) with exactly one `state` member and at least one `signal`: a usable state sample
      at or below the group's `state_max` (default 0) masks the signals from its timestamp to
      the next usable state sample, at most `hold` (default 5m); quality bad or uncertain
      does not speak, estimated counts. The registry builds the masks before the single-series
      checks run (`CheckContext.shut_in`); `tby.flatline`, `tby.non_negative` and
      `tby.physical_range` skip masked samples, a masked sample breaks a run, and each
      reports `shut_in_fraction`. No new check id (catalogue stays 41). Bad `state_max`/`hold`
      are `InvalidParams` naming the group before any check runs; a series in two well groups
      gets the union of the windows. A run without the state series has no mask. Tests: core 8
      `shut_in_tests` cases and the masked tests of the three checks, the well and params
      rules in `cross.rs`, the registry run, a bindings `run_checks_multi` case, the API's
      well group and 0037 migration tests. Local api DB tests on PostgreSQL 16: groups API
      green, 0037 up and down green (the suites tests fail on the container's Berlin
      timezone rendering, unrelated). Open: the rest of S16-1 (a 3W instance measured on real
      data), the console, masking other checks.
- [ ] Owner: staging's database does not answer the api (seen 21 Dec 2026 22:18 UTC:
      `/healthz` says `db: degraded`, `/api/version` says `workers: null`; the deploy of
      21:04 UTC was still fine). A redeploy (merge of #184, `1c36c50`) did not help: the new
      api container does not start without the database, the old one keeps serving, the
      deploy job fails and no release is cut. It needs a look at the server (the database
      app in CapRover, its disk, its connection limit). Blocks every release and the staging
      check of every merge. Default: stories go on; pull requests are merged when their own
      checks are green, and the release and staging confirmation is left out and said so.
      Seen again 22 Dec 22:19 UTC: the api now answers 502 (no api container at all), the
      web is on `86da1ac`, and the six releases since `1c36c50` all failed at the deploy.
      Seen 24 Dec 22:19 UTC: no HTTP answer at all, the connection to the host is reset
      during the TLS handshake, for the web as well. Nothing has been released since
      v0.7.14 (21 Dec); `main` holds the merges since, with migrations 0038 to 0040.
      Seen again 30 Dec 22:18 UTC, unchanged (the merge of #213, `5fc0d81`, waits too).
      Seen again 31 Dec 22:18 UTC, unchanged: no HTTP answer, the deploy of #214 (`b4e51ee`)
      failed too, the last release is still v0.7.14.
      Seen again 29 Dec 22:18 UTC, unchanged (release 0.8.0 of `2f3e6dd` waits on it: re-run that
      release run once staging answers). Seen again 28 Dec 22:18 UTC, unchanged. Seen again 27 Dec 22:18 UTC, unchanged. Seen 25 Dec 22:19 UTC: unchanged from here, and the deploy job of `c8dec4e` says
      `Unable to reach CapRover: connect ECONNREFUSED` on port 443 of the server, so
      nothing listens there at all (CapRover's own proxy is down, or the machine's Docker).
      `main` now holds migrations 0038 to 0041.
      Seen again 1 Jan 2027 22:18 UTC, unchanged: no HTTP answer; #215 (`41d221a`) waits
      with the others.
- [ ] Owner: S18-4, the public benchmark corpus: publishing a repository under CC-BY and
      redistributing PVDAQ, Kelmarsh/Penmanshiel, OPSD, Elia and 3W data are licence and
      account decisions (each source has its own terms). Blocks S18-4 and with it the end
      of sprint 18. Default: not published; the synthetic scenarios with expected findings
      stay in this repository (specs 050 and 052).
- [ ] Owner: S19-1, per-organisation OIDC/SAML: needs an Entra (or other) test tenant and
      admin access to staging's Keycloak. Blocks S19-1 and S19-4. Default: skipped; S19-2
      is taken next.
- [ ] Owner: S21-2, the Capacitor mobile wrapper with push: needs an Apple Developer
      account (paid) with an APNs key, a Firebase project for FCM, and signing keys for
      both stores. Blocks S21-2 (its acceptance is a push received on an Android and an iOS
      build). Default: skipped; S21-3 is taken next.
- [ ] Owner: S22-2, licensing: custody of the licence signing key (where the private key
      lives and who may issue), and which features and limits a commercial edition gates.
      Blocks nothing in the code: spec 095 ships the mechanism with licensing off, a
      vocabulary of gateable features, and a command that makes a key pair. Default: no
      public key is configured in any build or install of this repository, so nothing is
      gated.
- [x] **Spec 095, offline licensing and entitlements** (S22-2). Done 2 Jan 2027.
  - Verification is in the api package with `cryptography`, not in the Rust core as the
    architecture doc said (ADR-0042): the gates are all in the api, worker and Flight, and
    the core and the CLI stay ungated.
  - Public keys are configured, not embedded; without one licensing is off and no count is
    queried. That is the default everywhere, staging included.
  - The seat limit is enforced inside `tabayyun_accept_invitations` (migration 0047), the
    one place a membership is made, told through a transaction-local setting. An invitation
    over the limit stays open and is accepted at a later sign-in; the first owner
    (`TABAYYUN_ADMIN_EMAIL`) is exempt so an install can always get its administrator.
  - States without entitlements refuse growth as `licence_limit` with `allowed: 0`; reads,
    the admin pages and every `DELETE` of a gated feature keep working in every state.
  - Embed keys, service accounts and tokens stay listed (`GET`) without their feature, and
    `GET /api/licence` names the features that are off: what cannot be listed cannot be
    found to revoke (review of #216).
  - `api_tokens` not licensed refuses requests that come with a token too, not only the
    management routes; Flight asks for `flight` only.
  - The api has no timer: a state change is recorded (`licence.changed` in every org) at
    start and on the first `GET /api/licence` after it; usage counts are of the whole
    install, through a `SECURITY DEFINER` function that returns three numbers.
  - Narrowed, with the reason in the spec: re-scoring a corrected layer is not filtered by
    check packs; no "not part of this licence" panel for repair flows and plugins (no web
    page for either); a file-drop file refused at the series limit is re-read only when it
    changes.
  - Follow-ups: machine binding, revocation and clock-rollback detection are out of scope;
    the compose mount and the chart are not tried on a real host or cluster; two api
    replicas recording one change at once is tested sequentially only.
- [x] **Spec 094, SOC 2 readiness pack: policies, audit-log retention, access reviews**
      (S22-1): done 1 Jan. `docs/compliance/`, `TABAYYUN_AUDIT_RETENTION_DAYS`, the access
      review under `/api/admin/access-review`, ADR-0041.
  - The app role still has no `DELETE` on `audit_events`. One `SECURITY DEFINER` function
    removes events, with the 90-day floor inside it, so neither a wrong setting nor a
    compromised worker can empty the log (ADR-0041).
  - The function writes `audit.purged` itself, not the job as the spec first said: a direct
    call cannot then remove events without the trace. `retention_days` in the event is
    derived from the cutoff. Spec edited.
  - Row-level security is enabled but not forced, so the owner's function runs past it. It
    filters by org itself and refuses an org other than the session's `app.org_id`.
  - The cutoff is computed on the database's clock: a worker clock running ahead would
    otherwise trip the floor every night at a retention of exactly 90 days.
  - The export reads in its own `REPEATABLE READ` transaction on a second connection; the
    request's transaction has already begun and cannot change its isolation level.
    The route gives the request's connection back first and writes the event in a third
    transaction, so exports cannot use up the pool by each holding one and waiting.
  - The tenant check in the purge function guards against mistakes only: the app login sets
    `app.org_id` itself, so a login that is taken over can purge any org's events older
    than 90 days. ADR-0041 and the threat model say so; the floor and the trace hold.
  - One SHA-256 for both formats: it is the hash of the CSV bytes, and `generated_at` is
    left out of the CSV so the same state gives the same hash.
  - `workspace_access` has a third way, `org_role`: org owners and admins are admin in
    every workspace, and leaving that out would hide the widest access.
  - A token's 8-character prefix is left out of the export with the token: the row carries
    the token's id.
  - `GET /api/admin/access-review` writes an audit event although it is a GET. Accepted:
    the read itself is the thing to record (noted in the ASVS self-assessment, V3.5.3).
  - The compliance documents are tested for existing paths, fixed sections and forbidden
    claim wording (`api/tests/test_compliance_docs.py`); that each sentence is true was
    checked by reading, not by a test. The criteria's topics are paraphrased, not quoted.
  - Follow-ups: archive events before the purge; an export of the audit log (ASVS G4);
    a reminder when the quarterly review is due; container-log retention.
- [x] **Spec 093, Explorer: SQL over the cache, read-only with timeouts** (S21-3):
      done 31 Dec. `POST /api/explorer/query`, the `/explorer` page, ADR-0040.
  - The route is `/api/explorer/query` with the workspace from the header or the token, not
    in the path as the spec first said: no data route carries it in the path, and a path id
    would have needed a second authorisation path. Spec edited.
  - DataFusion is the PyPI package in a child process, not part of the Rust core: the core's
    Arrow pin (59) and DataFusion's Arrow rarely agree, and a blocking native call can only
    be stopped by killing its process (ADR-0040).
  - `SQLOptions` alone is not enough: `EXPLAIN ANALYZE` (which executes), `DESCRIBE` and
    `SHOW` pass it. The child also requires the plan's root to be a query node (allow-list,
    so what a later DataFusion adds is refused).
  - Not-read-only and SQL error are told apart by DataFusion's message text, because its
    Python errors carry no code. Both are refusals; only the `code` can be wrong.
  - `RLIMIT_AS` is set relative to what the child has mapped at start: DataFusion's
    allocator reserves about 2 GiB of address space at import, so a plain 512 MiB limit
    kills every child. `RLIMIT_CPU` is timeout × threads + 5 s, since it counts all threads.
    The memory pool has no spill to disk. A container limit stays the hard bound.
  - stdin, stdout and stderr of the child are files in its private folder, not pipes, so
    the api pumps nothing while it waits. The api never imports the child module (that
    would load DataFusion into the api); the shared codes are duplicated and a test holds
    them equal.
  - The route polls `request.is_disconnected()` and cancels the query: the app's middleware
    is plain ASGI and cancels no handler by itself. The request holds one pool connection
    while its query runs.
  - Added codes: `explorer_result_too_large` (over 16 MiB decoded, or a million cells) and
    `explorer_failed` (500).
    A body of the wrong shape gets FastAPI's usual 422 list, not `explorer_invalid`.
  - The six settings are passed to the worker too in the Helm helper (as the chart limits
    are), though only the api reads them, so the two roles cannot be given different values.
  - `test_api_tokens.py` got `VIEWER_QUERIES`: a read that is a POST. The GET-only rule of
    `VIEWER_ROUTES` is kept.
  - Not verified: the Docker image build with `datafusion` (about 135 MB installed; CI's
    `images` check builds it), the page in a real browser, a dropped socket against real
    uvicorn, an S3-backed cache, `RLIMIT_CPU` firing, macOS and Windows.
  - Review: tables are read in slices of 250 000 rows by coverage and counted after each,
    so a window denser than its coverage stops early. Every cache read of the Explorer
    carries a row limit the core enforces (`Cache::read_limited`, `Cache.read(max_rows=)`,
    `RunCache.read_series/read_layer(max_rows=)` raising `CacheRowLimitError`, which is not
    a `CacheError`): twice the rows still allowed plus 1 000, counted as stored, so a dense
    slice is refused in the reader and its rows never reach Python. Reads without a limit
    are unchanged. Still held when it stops: the rows up to the limit and the bodies of up
    to eight objects in flight; a month object is fetched whole. Rows written more than
    about twice over are refused though they would fit.
  - Review: a place of the runner is held until an abandoned cache read's thread returns;
    the child sets its `oom_score_adj` to 1000, which makes it the kernel's preferred, not
    guaranteed, victim at a container memory limit.
  - Follow-ups: saved queries; SQL checks; a kernel sandbox (Landlock/seccomp) around the
    child; threat model and ASVS self-assessment get a section on user SQL; streaming of
    large results.
- [x] **Spec 092, ClickHouse, Cognite Data Fusion and AWS SiteWise connectors** (S21-1):
      ADR-0039, migration 0045. Done 30 Dec 2026.
  - No vendor SDK: the three connectors speak HTTP with `httpx` through the network policy
    (pinned address, no redirects), which an SDK's own transport would bypass. SigV4 is a
    small module of its own, checked against AWS's published test vectors.
  - The fixtures are written from the vendors' API references, not captured: no connector
    has run against a live ClickHouse, CDF project or AWS account. What was taken on trust
    is listed in `api/tests/fixtures/connectors/README.md`.
  - ClickHouse SQL is built once from validated, backtick-quoted identifiers; point ids,
    windows and search text travel only as `param_*` query parameters. The answer's columns
    are read by position, because an alias would shadow a table column of the same name.
  - A ClickHouse user with a read-only profile cannot be sent settings (exception 164):
    the client then drops `readonly=1` and `max_execution_time` for that source. The
    statements are fixed `SELECT`s either way.
  - Plain `http://` to ClickHouse only where every resolved address lies inside
    `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS` and is not globally routable (`NetPolicy.listed`); Cognite and SiteWise are
    https only. The CDF token endpoint goes through the same policy on its own client.
  - A short `Retry-After` (30 s at most, twice per request) is waited out in the connector;
    anything longer goes to the fetch engine as a retryable error.
  - A null value is NaN with quality `bad`, as the PI connector does; duplicate timestamps
    keep the first row; rows out of time order are a non-retryable error.
  - SiteWise: dates go as epoch seconds and no `qualities` filter is sent (the API takes
    exactly one value there). The window is asked one second wider at each end and trimmed:
    the reference gives the bounds in whole seconds and does not say how a value's
    nanosecond offset compares. A string property is a point failure.
  - Cognite: the status options go in every item of every request; without them CDF drops
    bad and uncertain datapoints.
  - The polling job takes its source types from the connector registry instead of a list.
  - Follow-ups: verify each connector against a live system; write-back; wide ClickHouse
    tables and aggregates; STS/assumed roles for SiteWise; bind the PI and OPC UA connectors
    to the contract suite and move PI onto `connectors/http.py`.
- [x] **Spec 091, multi-node workers, queue partitions, Arrow Flight option** (S20-3, the
      sprint's last story: `[minor]`, 0.8.0): ADR-0038, migration 0044. Done 29 Dec 2026.
  - Procrastinate stores no worker name, so a requeued job is logged with the dead
    worker's id; every job line carries `worker_id` and `node`, which leads to the node.
  - A lock orders the jobs on one object; it cannot stop a requeued job from running beside
    a first execution that is still alive (it is the same job). The stalled time is the
    guard: keep `TABAYYUN_WORKER_STALLED_AFTER_S` well above a node's longest pause.
  - A run left `running` restarts from the beginning (a run stores its results in the one
    transaction that completes it). `apply_repair` and `run_repair_flow` fail with "worker
    lost" instead: a recompute would write a layer twice or redo approved steps.
  - Every job of the run queue is partitioned, not only runs: left on `runs`, repairs and
    publications would never run where all workers name partitions.
  - `runs` in `TABAYYUN_WORKER_QUEUES` always covers all sixteen partitions, so a change of
    the partition count strands no job at a generic worker.
  - Flight is a process of its own with one event loop in a thread for the database code;
    the token is checked once per call, so a token revoked mid-stream ends with that stream.
  - The cache has no row-limited read: Flight slices by coverage and a dense burst can
    exceed `TABAYYUN_FLIGHT_SLICE_ROWS` (logged as `flight.slice_larger`).
  - The requeue is one conditional statement on the execution that was read (job, `doing`,
    worker, attempts), following Procrastinate 3.12's retry: `retry_job` on a snapshot
    could put a healthy execution back when two passes overlap. Re-read on an upgrade.
  - The reaper of stale runs (migration 0044) leaves a run whose job is `todo`, or `doing`
    under a worker that is gone or quiet for three heartbeats: an age from the run's start
    cannot wait for the recovery of a worker that died late in the run.
  - A run is claimed by one conditional update, and publications of a correction are read
    and created under the correction's lock in every execution: a frozen first execution
    that goes on late changes nothing.
  - Helm: the four multi-node settings reach the workers through the Secret like every
    other setting; the node name defaults to the pod name. The chart does not deploy Flight.
  - Not verified: a worker process really killed (tested with a backdated heartbeat); the
    `flight` container and h2c behind a proxy; S3 or a shared volume across hosts; a
    client that disconnects mid-stream; the new Mermaid diagrams' rendering; the Helm
    chart's templates (no helm here; CI renders them).
  - Follow-ups: a Flight deployment in the Helm chart, and `deploy/caprover.md`;
    `rescore_corrected` stores one more identical score row when run twice; fetch rows a
    dataset run creates inline stay `running` if the worker dies; a view of nodes and
    queues; pinning a workspace to a partition.
- [x] **Spec 090, operating-mode segmentation** (S20-2): ADR-0037, no migration. Done
      28 Dec 2026.
  - The modes live in the series' `metadata.operating_modes`, not in a table: they travel
    with every path that already builds the core's metadata.
  - No check was changed: the registry hands the twelve mode-aware checks a copy of the
    frame with every non-running sample as NaN, and the baseline's running profile.
  - A mode's profile is the profile of that masked frame, so a stored `by_mode.running`
    equals what a check computes itself when the baseline has none.
  - A profile records the definition it was computed with (`Profile.modes`); a baseline of
    another definition is not used for the running profile, the checks profile the masked
    frame themselves until the refresh.
  - A PATCH that changes the definition clears `baseline_checked_at`, so the next tick
    refreshes the baseline; spec 028 had no such trigger.
  - Repairs ignore the modes (`corrections.series_meta` strips them).
  - The route takes `from`/`to` like the chart route; the 8 KiB metadata limit holds about
    120 maintenance windows, fewer than the 200 the core accepts.
  - Not verified: the web in a browser; plugin findings' `evidence.mode` through the api;
    the baseline job's retry when the definition changes while it computes.
  - The baseline's `by_mode` is profiled on the whole window with the excluded samples as
    NaN, not on the kept rows: a removed row would open a gap that splits a stop.
  - Follow-ups: a metadata PATCH replaces the whole object, so two editors of different
    keys can overwrite each other (per-key merge or a revision check; older than this
    spec); modes from a status series (run-state tag); default modes on an asset
    type; checks on the idle samples themselves; mode shading in the chart; mode-aware
    `energy.*` and cross-series checks.
- [x] **Spec 089, fleet baselines: thresholds by asset type with inheritance** (S20-1):
      migration 0043, ADR-0036. Done 27 Dec 2026.
      - Asset types belong to a workspace and a series is of at most one; per parameter the
        order is matching rule, suite, asset type, core. A suite that sets only `severity`
        still takes the type's thresholds.
      - A run stores the types' values in its checks (`templates`); which type a series is
        of is read when the run resolves, like unit and kind. Clients cannot send
        `templates`.
      - A `null` in a rule no longer overrides the suite's value (changes spec 047; in the
        CHANGELOG under Changed). No stored test relied on the old meaning.
      - An asset type's thresholds are validated one by one. The core does not refuse
        contradicting pairs (a `min` above a `max`) from a suite either, so a type and a
        suite can contradict each other and the run then reports accordingly.
      - Taking a type from series is its own audit event, `asset_type.unassigned`; a
        request that changes nothing writes none.
      - A share of a series does not show its asset type (workspace configuration, like
        the source). The thresholds endpoint answers for any series of the workspace, not
        only those of the suite's dataset.
      - Not verified: two changes of one asset type at the same moment (locks reasoned,
        no test); plugin checks with asset type thresholds in a sandboxed run; the web in
        a browser (vitest only); the new Mermaid diagrams.
      - Follow-up: set a series' asset type from connector metadata (asset model of the
        historian) instead of by hand.
- [x] **Spec 088, embeds with a signed JWT and a locked scope** (S19-3): migration 0042,
      ADR-0035. Done 26 Dec 2026.
      - Keys belong to a workspace, not to the org as the architecture sketch had it, and
        the chart is drawn on the server as SVG without script: no zoom, no hover (ADR-0035).
      - No secret is stored: a key's secret is derived from `TABAYYUN_SESSION_SECRET` and the
        key's id. Rotating the session secret therefore ends every embed key's secret.
      - A wrong signature under a live key id is answered with that key's `frame-ancestors`,
        so an integrator sees the fixed page in the frame. Whoever knows a key id (it is in
        every token) can thereby learn that the key is live and which origins it lists;
        accepted in the threat model.
      - Unknown claims and header members (`nbf`, `iss`, `jti`, …) are refused, not ignored:
        a customer's JWT library must add none. HS256 is checked with `hmac`, no JWT library.
      - Two view limits: `embed.view` per address before the token is read, `embed.key` per
        key only after signature and claims are good, so a key id alone cannot use up the
        key's budget.
      - `corrected` is the latest approved layer; "open findings" are those with status
        `open`, not `acked`. The chart has 800 buckets.
      - An unreadable store answers 503 with the fixed page, not 404.
      - Not verified: the Caddyfile under a running Caddy (the image build validates its
        syntax only) and the frame behind staging's proxy; the two new Mermaid diagrams
        were not rendered here.
      - Follow-up: try an embed on staging through Caddy and CapRover once staging is back.
- [x] **Spec 087, API tokens and service accounts** (S19-2): migration 0041, ADR-0034.
      Done 25 Dec 2026.
      - A token is refused by default: `token_gate` is a dependency of the whole app and
        lets a token through only where the route's dependency tree holds a `require()`
        open to tokens. There is no list of exceptions, so `/healthz` and `/api/version`
        answer 403 to a request that carries a bearer header.
      - `manage` as a whole is closed to tokens, and ten viewer/editor routes close
        themselves (`require(action, tokens=False)`): publishing a series, approving and
        rejecting a correction, registering, searching, probing a source, saved finding
        filters. A token therefore cannot run "repair and publish" end to end.
      - Open at editor level: starting a fetch or ingest of an existing source and running
        a suite; they use a connection an admin set up and write into the token's workspace.
      - An address over the failure limit gets 429 for a usable token too, until its minute
        ends: otherwise the limit would not stop the guess that is right. Jobs behind one
        address share that bucket.
      - The app login cannot write `users`, so a trigger of `service_accounts` makes,
        renames and retires the service user; a second trigger keeps a service user out of
        sessions, identities and teams and holds its roles to member and viewer/editor.
      - Deleting an account keeps its user row (disabled, no membership) so `created_by`
        and the audit log keep the name; the migration's downgrade deletes service users.
      - A job queued by a token's request runs later as the service account, without the
        token's cap: it was authorised when queued.
      - The passkey gate is on every change of an account or token, not on the two lists.
      - Follow-ups: try a token behind staging's proxy (`Authorization` passed through,
        `X-Real-IP` keys the limit) once staging answers; decide whether publishing and
        approving should open to a token with a scope of its own; re-judge ASVS V6 and V7
        for the new credential (only the rows naming the gap were changed).
- [x] **Spec 086, threshold suggestions with a value and accepting one** (S18-3):
      migration 0040. Done 24 Dec 2026.
      - Four checks have a value: `tby.spikes` (`t` against `peak_z`), `tby.flatline`
        (`min_duration` against the run's duration), `tby.completeness` (`min_gap`, gap
        findings only) and `tby.value_type` (`max_nan`). A check is in the table when
        raising its one parameter past a finding's statistic stops that finding whatever
        the other parameters are, and the finding's evidence holds that statistic.
      - The value is the strongest marked false positive plus 5 %, at most 2 to 5 times the
        current value depending on the check; a capped value that would silence none of the
        marked findings is no value.
      - Accept writes a first rule for the one series (`where name = external id`) into the
        suite of the newest false positive's run, with the earlier matching rule's params
        kept; it locks the suggestion, then the suite, and answers `stale` when the suite's
        value for the series is no longer the recorded one. Deleting a suite now locks its
        suggestions first, for the same order.
      - The accept request carries the suite, the parameter, the current and the suggested value the editor saw
        (review of #200); when the stored row differs it answers `stale` and writes nothing,
        so a refresh between seeing and confirming cannot change what is accepted.
      - The cap is a factor of the stored value; only `min_gap` takes the looser threshold
        of a finding's evidence as its base, because `gap_factor` can raise the effective
        gap above it.
      - Lock order everywhere: suggestions by ascending id, then the suite (the job, an
        accept and a suite deletion).
      - An accepted pair of series and check is treated like a dismissed one: a new
        suggestion needs as many newer signals.
      - Flatline loosens `min_duration`, not `min_run`; a stored `"auto"` is shown as stored
        and the arithmetic uses the threshold of the newest false positive's evidence.
      - The core's `validate_configs` checks types only, so the bounds of a suggested value
        are enforced in `suggest`.
      - Downgrading 0040 turns `accepted` into `dismissed`.
      - Not verified: the pages in a browser, an accept racing a suite deletion or the job
        (argued from the lock order, not run), the job's cost with many open suggestions.
- [ ] **More checks for spec 086's value table**: `tby.latency` (`sla` against `p95_ns`,
      needs ingest-time test data), `tby.non_negative` (a negating rule), `tby.level_drift`
      and `tby.scale_shift` (each needs the compared ratio in its evidence);
      `tby.rate_of_change` only with a decision, since a fixed `max_rate` replaces a limit
      learned from the baseline. A notification of new suggestions is not built.
- [x] **Spec 085, write-back to PI and OPC UA as publish targets** (S18-2): ADR-0033,
      migration 0039. Done 23 Dec 2026.
      - A target writes through its source's connection (its credentials, pacing and network
        policy); the tag is always named by the admin (suffix or map), never chosen.
      - Three guards against writing a tag a series is read from: at save, in the worker
        right before the write (with the series as they are then), and the historian
        account's own rights (documentation). The comparison is by name: one point under
        two server names, a PI point behind an AF attribute a series reads, or one OPC UA
        variable in two namespaces is not seen; there only the account's rights hold.
      - AF attributes are not accepted as write tags (which point they write cannot be told
        from the path).
      - OPC UA writes only through HistoryUpdate; the present value of a node is never
        written. asyncua's own server does not implement that service, so the tests put a
        handler for it in front of the server: the client side and the wire are real, the
        server side is ours.
      - PI quality (review of #199): `Substituted` is not sent, because the archive sets
        that bit itself; estimated and uncertain both go out as questionable and are not
        told apart in PI. Not checked against a server.
      - The guards compare with the series of every source of the same connector type in the
        workspace (review of #199), not only the publishing one: two sources can be one
        historian. Across sources PI compares the tag name without the server, OPC UA the
        identifier in any namespace, so a like-named tag on a truly other historian is
        refused too and the admin picks another suffix. A source of another workspace or
        org on the same historian is not seen.
      - A publication locks all those source rows (shared, by id) and a per-workspace
        advisory lock that creating such a source takes exclusively; the wait this causes
        for source edits, new series and fetches' health updates is not bounded by one
        publication.
      - A publication holds the source row `FOR SHARE` from its first read to the end of the
        write, and its credentials row during the write. An edit or a disable of the source
        waits for it, and so does every path that inserts a new series on a source
        (`FOR NO KEY UPDATE`, only when a series is new): a series cannot appear on a tag
        while it is written. The cost: a fetch's health and poll-time update of that source
        also waits for a running publication.
      - PI: `streams/{webId}/recorded` with `updateOption=Replace` and
        `bufferOption=DoNotBuffer`, 10 000 values a request. These shapes are from the PI Web
        API reference as remembered, not from a server; the fake's write route was written
        to them.
      - An approval publishes only to historian targets of the series' own source; a
        disabled source is `source_unreachable`.
      - Another open pull request (#196) also adds a migration 0039: whichever merges second
        renumbers.
      - Not verified: any real PI Web API or OPC UA historian, the form in a browser, the
        diagrams as GitHub renders them.
- [ ] **Try spec 085 against a real historian** before anyone relies on it: a PI Web API
      (the write request's shape, the 207 answer's items, which quality flags the archive
      keeps, what compression on the corrected tag does) and an OPC UA server with HistoryUpdate (status codes for "unsupported",
      the access-level bits).
- [ ] **Follow-ups of spec 085**: timestamps a correction removed stay in the corrected tag
      from an earlier publication; the per-series `tags` map has no editor in the web; how
      long a real publication holds the source row, and what that delay does to fetches of
      the same source, is not measured.
- [ ] **Pillow advisory GHSA-rr9w-vmjp-9cg9** (CVE-2026-137940, 22 Dec 2026): accepted in
      `ci.yml` and `audit.yml` with `--ignore-vuln` because no fixed Pillow exists yet and the
      api does not use `PIL.ImageMath` (Pillow comes with ReportLab). Remove the flag and
      bump Pillow when the fix is released; review by 2027-01-31.
- [x] **Spec 075, historian compression in the metadata and compression-aware checks**
      (S16-2): ADR-0031. Done 22 Dec 2026.
      - The compression is metadata of the series (`SeriesMeta.compression`), not a check
        parameter; engineering units only (PI's percent attributes need the span, which is
        not stored).
      - A PI series is treated as compressed from its next run on, without anyone opting
        in; `"compression": {}` in its metadata switches that off. `Compressing` 0 leaves
        only the interface's dead band.
      - There is no level below `low`: what the compression explains is one `low` finding
        per check and run, not silence.
      - A flat run longer than CompMax is still `stuck`; the frozen rule (a window that is
        one value) is unchanged also on a compressed series.
      - The run's record does not hold series metadata (the spec assumed it did): the
        settings are in `evidence.compression` of every finding they shaped.
      - `metadata.compression` is not validated on write; bad values are dropped at run time
        with `series.compression_ignored`.
      - The unchanged-output test compares with a recorded file
        (`core/tabayyun-core/tests/data/checks_without_compression.json`): an intended
        change to one of the three checks (spec 074 is one) has to record it again.
      - Not verified: real PI data, the web's display of the low findings, the merge with
        spec 074 (#189); `tby.resolution_loss` gives nothing in the acceptance scenario and
        rests on its unit tests.

## Sprint 17 — oil and gas pack 2 (started 22 Dec 2026)

- [x] **Spec 078, `redundant_disagreement` SIS discrepancy override and growing-deviation
      signature** (S17-1): `docs/specs/078-redundant-disagreement-sis-growth.md`. The check
      takes `sis_discrepancy`, the discrepancy limit the loop's SIS is configured with: it
      becomes the tolerance (`tolerance_source` `sis`) unless an explicit `tolerance` is set.
      A member whose deviation stays within the tolerance but grows steadily over the trailing
      `growth_window` (default 24 h; Theil–Sen slope of the signed deviation, Kendall's τ ≥
      0.6, at least half a window and 6 bins, at most 200 thinned bins) by at least
      `growth_min` (default a quarter of the effective tolerance) gives a medium finding
      (`growth_severity`; `evidence.rule = growing_deviation`) with the growth, slope, τ and
      current deviation, before it crosses the limit; a pair's growing difference is one
      finding on the first member with `suspect` null. No new check id (catalogue stays 41),
      no API, migration or binding change. Tests: 8 new cases in
      `checks::redundant_disagreement::tests` (SIS override, growing channel flagged before
      the crossing, healthy / constant bias / daily phase difference silent, pair without
      suspect, `growth_min` and short fit, bad params), plus the existing suite; `cargo test
      --workspace`, `clippy -D warnings`, `fmt --check` green. `registry.rs` `AUTO_PARAMS`
      lists `sis_discrepancy` and `growth_min`; catalogue section 23 describes the rule.
      Open: console display of a growing-deviation finding; the run on real 3W data.

- [x] **Spec 076, quality-code sub-findings for OPC UA status codes** (S16-4):
      `docs/specs/076-quality-code-subfindings.md`. The `opc_ua` connector writes the raw
      OPC UA `StatusCode` of each row as an optional `quality_code` (uint32) column beside
      `(ts, value, quality)`; the fetch engine keeps it, the Parquet cache stores it as a
      nullable column (old objects and sources without codes read as none), and
      `SeriesFrame.quality_code` carries it into the checks (found by column name, no
      binding signature change). `tby.quality_flags` adds one sub-finding per run of samples
      whose code is `Good_LocalOverride` (`manual_override`), `Good_Clamped`
      (`clamped_at_limit`) or an `Uncertain_*` code other than `SubstituteValue`
      (`uncertain`, label the OPC UA name), severity medium, independent of the share
      limits, with `sub`, `label`, `status_code`, `run_samples`, `runs` and `share` in
      evidence; frames without codes give exactly the findings they gave before. Tests: core
      `opc_status_flags`, `quality_code_round_trip` (frame and cache), the legacy object
      without the column, four `quality_flags` sub-finding cases; api
      `test_a_day_with_quality` (raw codes) and
      `test_overridden_node_yields_quality_flags_sub_findings` (connector → core), the db
      `test_opc_ua_source` run. Open: sub-code tables for other sources, codes through
      corrected layers.

- [x] **Spec 077, choke-vs-flow consistency and the P/T preset** (S16-5):
      `docs/specs/077-choke-flow-consistency.md`. A `well` group takes the optional roles
      `choke` (opening, %) and `flow` (the flow it controls), at most one of each (migration
      0038 replaces the role check; the core and the API check the kind and at most one of each,
      while the database checks only the role values). Check 40
      `tby.choke_flow` aligns the pair (shut-in windows of the group's `state` left out) and
      flags runs of `choke_open_no_flow` (opening above `open_at` 0.5 %, |flow| at or below
      `zero_flow` 0) and `flow_while_closed` (opening at or below `closed_at` 0, |flow| above
      `zero_flow`), at least `min_duration` (1 h) long, one finding per run on the choke's
      series with the worst bin's values and `choke_open_no_flow_samples` /
      `flow_while_closed_samples` per day; a throttled opening, a missing value and a
      shut-in bin end a run; a group without both members is not judged. `tby.correlation_break`
      gains `preset`: `none` (as before) or `pressure_temperature` (the pair is expected to
      move together; an inverted pair is reported as `moved against` from its first judged
      segment, `rho_ref` is the positive magnitude, `preset` in the evidence). The catalogue
      has 42 ids (28 series, 14 group). Tests: core 12 `choke_flow` cases, the `correlation_break`
      preset test, `cross.rs` well role rules, the registry multi-run routing and absent
      optional members; api `test_groups_api` (choke/flow, a group of state, choke and flow,
      two chokes refused), `test_migrations` 0038 up and down, the catalogue counts in
      `test_suites_api` and `test_plugins_runs`. Open: a 3W instance measured on real data;
      the console; further correlation presets.

## Later sprints

- [ ] **Scores that barely move** (26 Sep, owner: backlog for S10-6): on staging, `flow-a` had
      166 high-severity findings and an overall score of 98.1, and most dimension tiles read
      100.0. Scores are time-weighted per dimension (a 15-minute finding over 42 days costs
      almost nothing), each finding counts in one dimension, and the runs list shows only the
      first series of a dataset run. To decide with the overview: severity weight, a penalty
      per episode, showing the worst dimension, and a dataset run's worst member in the list.

Stories S9-1 onwards in `docs/roadmap/sprints.md` become specs 018+ when their sprint
starts; the plan is the backlog until then.

- [x] **018 Compare view** — `docs/specs/018-compare-view.md` (S9-7, 15 Nov; closes sprint 9,
      released as v0.3.0). Every criterion is met; the group-page and dataset entry points
      wait for those pages, which the web app does not have yet (spec edited).
      - "Usable" is good or estimated, as `align` and the checks count it; the spec's first
        text said good or uncertain.
      - The residual endpoint returns the band as arrays beside the residual (it moves with
        the input); each point carries the band of its own grid bin, so downsampling cannot
        hide an excursion behind a wider band (review finding).
      - The series of a compare chart are read and downsampled concurrently: 8 × 1M points
        answer in about 430 ms instead of 1.2 s.
      - The window helpers of the series chart moved to `routers/windows.py`, shared by both.
      - Normalisation refuses per series, not per mode; `layout=lanes` stays one lane per
        series in a normalised mode; arrows step the cursor here (they pan on the series page).
      - Measured in Chromium: a window change repaints in 0.8 to 1.5 s for 8 × 1M points; the
        cold first load takes 1.3 to 1.7 s.
      - Follow-ups: a data extent in the chart response (for "All" and presets), member names
        on a pair's residual lane, links from group and dataset pages once they exist.
- [x] **021 Connector framework** — `docs/specs/021-connector-framework.md` (S9-1, 6 Oct).
      Every criterion is met; staging needs `TABAYYUN_MASTER_KEY` only to store credentials
      (the synthetic connector takes none).
      - Dataset runs fetch their gaps inline, through the same engine as `fetch_window`, within
        `TABAYYUN_RUN_FETCH_BUDGET_S`, instead of enqueuing fetch jobs and waiting.
      - Polling and pruning cross orgs, so they run through SECURITY DEFINER functions like
        the reaper; a fetch in flight for over an hour counts as a lost worker's.
      - Coverage stops at `now - settle_s` (300 s by default), so late historian data is
        read again by the next poll.
      - The downgrade of 0008 adds the old source-type check `NOT VALID`, keeping synthetic
        sources instead of deleting data.
      - A connector's own exception is reported as `internal connector error` and logged by
        type only, so a library message cannot leak a credential.
- [x] **022 PI Web API connector** — `docs/specs/022-pi-web-api-connector.md` (S9-2, 10 Oct).
      Every criterion is met. It is tested against a fake PI Web API whose fixtures are built
      from AVEVA's reference shapes; a real PI server is still to be tried (owner input for S9).
      - Recorded values are read one stream at a time, not with `streamsets`: the reference does
        not say whether `maxCount` counts per stream there, and paging depends on it.
      - Paging restarts at the last timestamp and skips, by count, the values already read
        there. A full page with one timestamp only is an error, since it cannot advance.
      - Search, metadata and check share the unretried `check_source` job. Results go into the
        new `source_fetches.params` and `result` columns (migration 0009).
      - A point a connector cannot read is a `PointFailure`. The fetch ends `partial`, not
        retryable, and the other points keep their data.
      - The metadata import fills only empty fields unless `overwrite`. It never clears a field,
        and it skips limits the PATCH rules (spec 004) would refuse.
      - WebIds are checked against PI's URL-safe alphabet before they go into a path. Link URLs
        that PI returns are never followed.
- [x] **023 OPC UA connector** — `docs/specs/023-opc-ua-connector.md` (S9-3, 10 Oct). Every
      criterion is met, tested against an in-process asyncua server; a real server is still to
      be tried. ADR-0018 accepts asyncua's LGPL-3.0 as an unmodified, installed library.
      - The client certificate is generated in the api when credentials are first set, and kept
        on later updates. Admins read it from `GET …/client-certificate` to trust it on the
        server. Only the certificate is shown, never the key.
      - The server certificate is pinned by SHA-256. The first check fails on purpose and names
        the thumbprint, so a person confirms it before any data flows.
      - Before reading history, the connector checks each node's `NodeClass` and the HistoryRead
        bit of its `AccessLevel`. asyncua's test server answers Good with no data for unknown
        nodes; real servers answer `BadNodeIdUnknown`. Both become point failures.
      - History reads batch every node of a call into one HistoryRead and follow continuation
        points. asyncua's test server cuts at `NumValuesPerNode` without one, so the tests page
        through its own page size.
      - The network policy gained `tcp_target`, plus a test-only redirect, so OPC UA (plain TCP)
        gets the same address checks as HTTP.
- [x] **024 Sources pages and series catalogue** — `docs/specs/024-sources-and-series-pages.md`
      (S9-4, 10 Oct). Every criterion is met.
      - `/sources`, `/sources/new`, `/sources/:id` and `/series` are in the web app, with
        navigation.
      - Actions, settings and credentials follow the workspace role.
      - Jobs are polled until they end.
      - The OPC UA page pins the server certificate after a confirmation, and offers the client
        certificate for download.
      - The API gained `unit` and `score_max` on `GET /api/series`, `GET /api/series/units`, and
        `last_fetch` on `GET /api/sources`.
      - Catalogue rows link nowhere until the series page of S9-5.
- [x] **025 Series page with chart** — `docs/specs/025-series-detail-chart.md` (S9-5, 10 Oct).
      Every criterion is met.
      - `/series/:id` charts M4 points with uPlot.
      - Findings are shaded windows, and the quality rug sits under the plot.
      - The operating band comes from metadata or the trailing 28-day profile; physical limits
        are dashed lines.
      - Ranges come from presets, inputs, drag, Back and the keyboard, and live in the URL.
      - The API gained `GET /api/series/{id}/chart` and `GET /api/series/{id}/profile`; the core
        gained `m4_window`, `gap_breaks` and `quality_runs`.
      - Opening a 1M-point series measured 390 ms in Chromium, including 274 ms of API time.
      - The band and profile are computed per request until S10-2 stores baselines.
- [x] **026 File-drop source** — `docs/specs/026-csv-dir-source.md` (S9-6, 12 Oct). Every
      criterion is met.
      - A `csv_dir` source does not read windows (`Connector.reads_windows = False`): polling
        queues an `ingest` scan, manual fetches are 409 `not_fetchable` and dataset runs do not
        fetch for it. A fetch would have marked windows covered before late files arrived.
      - Files are known by path, then size and time, then SHA-256; one `source_files` row per
        path keeps the last content read, so a file changed back to an earlier version is read
        again. Files are never moved or deleted, so the folder mounts read-only.
      - The wide layout drops empty cells (no sample), while the long layout keeps them as NaN
        as uploads do.
      - Series are created before the cache writes, and the file's row with its coverage after
        them; a failed cache write stops the scan and leaves the file to be read again.
- [x] **027 Check suites** — `docs/specs/027-check-suites.md` (S10-1, 15 Nov; first story of
      sprint 10). Every criterion is met.
      - A suite's run is a dataset run with `trigger = "suite"` and a copy of the suite's
        checks, so the executor, the report and the cache are the ones of spec 008, and a later
        change to the suite does not change a queued run.
      - Schedules are five-field cron in UTC (`croniter`), at least five minutes apart; time
        zones and "on new data" wait for S10-5.
      - The scheduler claims due suites across orgs through a SECURITY DEFINER function, as
        source polling does; the claim sets a ten-minute lease in `next_run_at`, so a lost
        worker's suite fires again without an extra column.
      - A busy suite is skipped, and after downtime one run is started: `next_run_at` is always
        the first firing after now.
      - Thresholds name `baseline` where the core learns the value at run time; the number
        itself appears with the stored baselines of S10-2.
      - The list is newest first (the keyset of the other lists), sorted by name in the web
        page (spec edited).
      - There is no web page to create datasets yet: the form offers those the API has.
      - Migration 0013 validates the runs' foreign key and builds the history index outside a
        transaction and can be run again after an interruption (review finding).
      - Not exercised here: the worker's periodic tick against a live queue on staging; the
        tick function, the claim and the task registration are covered by tests.
- [x] **028 Baseline profiles** — `docs/specs/028-baseline-profiles.md` (S10-2, 16 Nov). Every
      criterion is met.
      - The window ends at the last instant the cache holds, not at the time of the job, so an
        uploaded history gets a baseline; it is halved until it fits
        `TABAYYUN_BASELINE_MAX_ROWS`.
      - Samples are left out in the API with Arrow filters, as the profile of spec 025 already
        did for bad quality; the core only learned to load a stored profile with missing
        fields and to take a profile per series.
      - A profile equal to the current one stores no version, so versions mark real changes.
      - The scheduler stamps `series.baseline_checked_at` through a SECURITY DEFINER function
        and queues jobs under one lock: baselines never take more than one worker slot.
      - The learned thresholds on the series page restate in the API what two checks do with
        the profile (`tby.rate_of_change`, `tby.spikes`), with the checks' default parameters;
        a suite's own override is not applied there.
      - Group tolerances are still learned inside the run, and upload runs still use the
        window's own profile (out of scope).
      - Not exercised here: the hourly task and the job on a live worker queue on staging; the
        claim, the queued jobs and the computation are covered by tests.
- [x] **029 Findings inbox** — `docs/specs/029-findings-inbox.md` (S10-3, 17 – 18 Nov). Every
      criterion is met.
      - The lifecycle stays ADR-0013's; a mute can carry an end, and a periodic task opens
        expired mutes through a SECURITY DEFINER function (no user acted, so no audit event).
      - Assignment and false-positive feedback do not change the status; the feedback is
        stored for later use (threshold tuning is out of scope).
      - A bulk change applies to each finding on its own terms and reports the rest; a change
        that is wrong in itself refuses the whole request.
      - Saved filters are personal and not audited; viewers may save them.
      - The CSV export prefixes cells a spreadsheet would run as formulas, and stops at
        50 000 rows with a header saying so.
      - `findings` may be a hypertable: the new foreign key and check are added validated, in
        the migration's transaction.
      - Not exercised here: the mute-expiry task on a live worker queue, and the page with
        10 000 findings in a real browser (the test shows only a screenful is drawn).
- [x] **030 Live events** — `docs/specs/030-live-events.md` (S10-4, 19 Nov). Every criterion
      is met.
      - Events travel through Postgres `LISTEN`/`NOTIFY`, published in the transaction that
        completes the run: no broker to run, no table, and nothing is told that was rolled
        back. Each api process listens on one extra connection, opened with its first stream.
      - `finding.created` is one event per run with a count, not one per finding.
      - No replay: a client that was away, or whose buffer overflowed, gets `resync` and
        reloads what it shows.
      - The stream names its workspace in the query (`EventSource` sends no headers), checks
        the role in a short transaction and then holds no database connection. It ends after
        15 minutes, which is how a revoked session or role stops receiving.
      - The web app reloads queries by their first key segment and gathers reloads to one a
        second; the run page keeps its polling as the fallback.
      - Seen in a browser against a local api: the inbox grew from 30 to 41 findings after an
        upload, with one list request and no reload. Not exercised here: the stream through
        staging's proxy before the merge, and a worker in another process than the api (the
        tests publish and listen on separate connections).
- [x] **031 Alerts** — `docs/specs/031-alerts.md` (S10-5, 20 Nov). Every criterion is met.
      - Rules are evaluated after the run committed, in their own transaction: alerting can
        never fail a run.
      - The throttle lives in the notifications: at most one waiting notification per rule,
        which later matches join; the delivery job is queued for its due time. It counts from
        the send before, not from its due time.
      - A run is evaluated once (`runs.alerts_evaluated_at`, claimed by the evaluation). A
        notification left `sending` is requeued by a periodic task through a function that
        crosses orgs, like the reaper.
      - Only new findings (`first_run_id` = the run) and scores that cross the threshold
        tell; a first score below the threshold counts as a crossing.
      - Webhooks go through the connectors' address policy, follow no redirects and are signed
        with a secret sealed by the master key; a rule whose secret cannot be opened fails
        instead of sending unsigned.
      - Changing rules needs workspace admin; other roles see the host of a webhook only.
      - Not exercised here: delivery by a worker in its own process, and a real SMTP server
        or webhook receiver (tests use an in-process SMTP server and a mock transport).
      - Noticed, not changed: importing `tabayyun.services.execution` before `tabayyun.jobs`
        fails on an import cycle (jobs → tasks → runtime → dataset_runs); `alerts.evaluate`
        imports the task name inside the function for that reason.
- [x] **032 Overview** — `docs/specs/032-overview.md` (S10-6, 21 Nov). Every criterion is met.
      - The overview reads `score_days` (the last score per series and UTC day, written in
        the run's transaction and backfilled by migration 0018), never `scores`: a row per
        run would not answer within a second for 10 000 series.
      - Each series' newest day is one primary-key probe per series (a lateral join); sorting
        the whole window took 0.7 s of the second, the probe 0.13 s. Measured locally with
        10 000 series, 300 000 score days and 50 000 findings: about 0.5 s for the request.
      - The worst series are ranked by their lowest value among overall and the dimensions,
        and that metric is named: the display half of "Scores that barely move". The scoring
        method itself (severity weight, a penalty per episode) stays open there.
      - A day's trend point is the mean over the series scored that day, with their number:
        suites run at different times, so a day can hold a part of the workspace.
      - Unresolved means open and acknowledged, as on the series pages; muted findings are
        not counted.
      - Not exercised here: the page against staging's data, and the backfill on a large
        `scores` table (one `INSERT … SELECT DISTINCT ON`).
- [x] **033 Compare scatter** — `docs/specs/033-compare-scatter.md` (S10-7, 22 Nov; closes
      sprint 10, released as v0.4.0). Every criterion is met.
      - The points are the bins of the grid the cross-series checks use (`align`), so a
        finding's evidence and the picture agree; the Pearson `r` is over all bins.
      - Above `max_points` the server returns two points per chunk of consecutive bins: the
        middle one (density over time) and the one farthest from the chunk's centre (what
        leaves the cloud). A stride would lose an excursion shorter than its step.
      - Finding windows are marked by the page from the findings it already loads; the API
        returns no marks.
      - Time is coloured from blue to orange, not on one hue: a break in the middle of the
        window did not stand out on a single blue ramp.
      - Not exercised here: a real `tby.correlation_break` finding opened in the browser,
        and the scatter on staging's data.
- [x] **034 Repair module** — `docs/specs/034-repair-module.md` (S11-1, 23 Nov). Every
      criterion is met; nothing calls the module yet.
      - The lineage is computed in one place as the difference between the raw and the
        repaired frame, so an operation cannot report something else than it did; `revert`
        gives the raw samples back, which the property test checks for random frames.
      - Imputers add missing timestamps only between existing samples and only inside the
        window, need usable samples to build on, and count what they could not estimate
        (`unrepaired`) instead of guessing.
      - `align.resample` rebuilds whole bins only, so no sample moves out of the window; a
        bin of good samples stays good, as `align` shows it to the checks.
      - The Python binding is left to S11-2.
- [x] **Procrastinate 3.12** (24 Nov, no spec; replaces Dependabot #125 and #129). Migration
      0019 runs the three "pre" migrations of 3.12.0 from copies under `migrations/sql/`.
      - The index is built first and outside a transaction: it does not depend on the two
        scripts, so an interrupted upgrade leaves at most an invalid index, which the next
        run drops and rebuilds. The scripts and the revision stamp commit together.
      - The two "post" migrations are not run. The api migrates when it starts, and the
        worker of the previous release may still defer jobs through
        `procrastinate_defer_jobs_v1` and `procrastinate_defer_periodic_job_v2` until it is
        replaced.
      - A database test installs Procrastinate's own `schema.sql` into a scratch schema and
        compares functions, columns, indexes, types, triggers and constraints with the
        migrated one: equal, except for the four objects the post steps drop. It replaces
        the text comparison with the 3.9.0 snapshot, which no longer holds.
      - The rest of that group (fastapi 0.165, pydantic 2.14.4, python-multipart 0.0.34, ruff
        0.17.6) was taken on its own on 23 Nov.
- [x] **035 Corrections API** — `docs/specs/035-corrections-api.md` (S11-2, 24 Nov). Every
      criterion is met. Nothing reads the corrected layer through the API yet (S11-3) and
      there is no page (S11-4).
      - A version holds only the repaired rows of its window; the corrected layer is raw
        with the approved windows laid over in version order, composed on read.
      - Versions are allocated when proposed; a rejected or failed one is never part of the
        layer. Approving is refused as `stale` when an overlapping correction was approved
        after this one was computed, so approved corrections agree in version order.
      - `corrected_ranges` holds ranges with counts, not values: before is the base layer,
        after is the version's rows in the cache.
      - Operations refuse unknown parameters now, and a proposal is tried against the
        series' metadata before it is stored.
      - Refusals carry their code as the `detail` string, as `window_too_large` does.
      - Migration 0020; the Procrastinate post steps take a later number.
- [x] **036 Layer reads and re-scoring** — `docs/specs/036-layer-reads-and-rescoring.md`
      (S11-3, 27 Nov). Every criterion is met; the web's layer switch and the score pair on
      the series page are S11-4.
      - New fields appear only for a layer other than raw, so default answers and ETags are
        unchanged byte for byte.
      - `corrected@v{n}` only where one series is read; versions count per series.
      - The corrected score carries the raw layer scored the same way (`scores.baseline`):
        checks across series are left out of both, so the pair is like for like even for a
        series in a group.
      - Every "newest score of a series" names the raw layer now (series stats, alerts'
        previous score), because a corrected score is newer and has the same run.
      - Extents, default windows and the row estimate of a corrected read are the raw
        layer's coverage; a correction that adds samples beyond it is read but not counted.
- [x] **037 Corrections in the browser** — `docs/specs/037-corrections-web.md` (S11-4,
      28 Nov). Every criterion is met; the flow was driven in Chromium against a local api.
      - The score pair's left number is the raw layer scored like the corrected one
        (`corrected_score.raw`), not the last run's score, so the pair compares.
      - The preview reads a quarter of the window on each side for context, and falls back to
        the computation's own read where that would pass the row limit.
      - Viewers get no preview in a correction's detail: the route computes, so it is the
        editor's.
      - Approve and reject sit in the opened correction, beside its preview and the note.
      - After an approval the page reads the series again until the corrected score has
        the approved version, because re-scoring is a job.
      - The list reads the first 200 corrections of a series; paging comes with a
        workspace-wide page (after R1).
- [x] **038 Publish targets** — `docs/specs/038-publish-targets.md` (S11-5, 29 Nov). Every
      criterion is met; the flow was driven in Chromium against a local api and the
      published file read back with pyarrow.
      - A publication is a record per target and attempt, not a status of the correction
        (ADR-0019): several targets, failures per target and publishing again by hand.
      - What is published is the whole series at its highest approved version; a
        publication replaces the target's earlier copy.
      - "SQL table" is `published_samples` in Tabayyun's own database; targets outside
        (S3, an external database, PI/OPC tags) need writers and credentials (S18-2).
      - Parquet files are written with pyarrow under a local root, not through the cache:
        the core's object store has no writer for single files.
      - Rows go in by `INSERT … SELECT FROM unnest`, since `COPY` is refused under RLS;
        the table keeps one row per instant.
      - After review: a published file is `{series id}.parquet` (a rename keeps it, no two
        series share one); a folder belongs to one target of a workspace (`folder_taken`,
        unique index); a cancelled publication waits for its writer thread, so the lock
        covers the rename; a workspace folder that is a link elsewhere is refused.
      - A publication records the version it read, not which corrections were in it;
        neither versions nor times infer that. `correction_id` names what caused an
        attempt, not what the copy contains.
      - Not done: a reaper for a publication left `queued` by a lost worker.
- [ ] Owner, optional: give `tabayyun-worker` on staging a persistent directory at
      `/data/published` and set `TABAYYUN_PUBLISH_ROOT=/data/published`
      (`deploy/caprover.md`, "Publish targets"). Blocks Parquet targets on staging only;
      until then they end as `failed` (`write_failed`), table targets and downloads work.
- [x] **039 Audit and feedback** — `docs/specs/039-audit-and-feedback.md` (S11-6, 30 Nov;
      closes sprint 11, v0.5.0). Every criterion is met.
      - A suggestion is a row per series and check ("looks too sensitive here") with the
        counts behind it; it names no parameter and no value, and accepting one into a
        suite is S18-3. Thresholds live in a suite's `checks`, so there is no config row
        a suggestion could point at yet.
      - Signals are false-positive marks and rejected corrections that answer a finding;
        approved corrections count against them. Three in 90 days, both settable.
      - A dismissed suggestion returns only after as many newer signals; an open one that
        no longer qualifies is deleted by the job, since nobody decided about it.
      - The job writes no audit event (no user acted, as with expired mutes); a dismissal
        does.
      - The job visits the orgs with a signal or an open suggestion, found by a
        `SECURITY DEFINER` function, and works inside each org's row-level security.
- [x] **040 Shares** — `docs/specs/040-shares.md`, ADR-0020 (S12-1, 1 Dec). Every criterion
      is met, API only; nothing in the web uses it yet (S12-2).
      - A share opens its own read-only routes (`/api/share/{token}`, `/api/shared/{id}`)
        and no workspace route; `authorize()` does not read shares (ADR-0020). The
        architecture sketch had the link reader as a principal on the workspace routes.
      - Grants are `viewer` and go to users and teams of the org; somebody outside gets a
        link. `editor` waits for a share route that writes.
      - Link tokens are stored as HMAC-SHA256 under the session secret, passwords with
        scrypt from the standard library, sent in a header with each request.
      - An ended share loses both hashes; every refusal of a link is the same 404.
      - A share shows less than the workspace route: no source id and metadata of a series,
        no assignee, triage note and run ids of a finding.
      - Links can be switched off per workspace (`workspaces.public_links`), not per org.
      - The token is cut out of the api's own logs; a proxy's access log still has it.
      - Not built: a workspace with findings or overview shares cannot be deleted (foreign
        key, as with suites); no mail to a grantee.
- [x] **041 Shares in the browser** — `docs/specs/041-shares-web.md` (S12-2, 4 Dec). Every
      criterion is met; screenshots in `docs/assets/screenshots/`.
      - One API route was added: `GET /api/shares/subjects`, the people and teams a grant
        can go to, for workspace admins without a passkey (the admin member list needs one).
      - The link page is outside the signed-in layout; its requests send no workspace
        header and a 401 never leads to the login page. The password is kept in memory.
      - A member without any workspace role now reaches `/shared`, which a grant is for.
      - A findings share carries status, severity and check; the dialog names the list's
        other filters as not part of it.
      - Whether links are switched off is learnt from the refused creation, not up front.
      - The reader reuses the chart, the profile and the overview's parts without links.
      - Not built: changing a share's label, expiry or password in the browser; mail to a
        grantee. Not seen in a browser: the grantee's views (dev sign-in has one user).
- [x] **042 Metering checks 25 and 26** — `docs/specs/042-metering-checks.md`, ADR-0021
      (S12-3, 5 Dec). Every criterion is met.
      - A meter is a series group of kind `metering` (interval, register, reactive);
        multiplier and rollover are the group's params, not series metadata.
      - Check 26 has two ids: the single-series rules, and `…reactive_without_active` on
        groups (catalogue row 26b). The catalogue API lists 27 ids.
      - The reconciliation finding goes to the interval series; a register that goes
        backwards gets its own finding on the register series.
      - UBP, AEMO and Elexon/MHHS thresholds are parameter values with tests named for them;
        selectable presets stay with S14-1.
      - Check 26 runs on energy units only and not on counters; other series show it as
        skipped ("not a metering series").
      - Open: the compare page shows a residual lane for a metering group of two; the zero
        rule cannot see a meter dead for several days (the high/low rule does).
- [x] **043 PV irradiance limits and time shift** — `docs/specs/043-pv-irradiance-and-time-shift.md`,
      ADR-0022 (S12-4, 6 Dec). Every criterion is met; measured on PVDAQ system 4.
      - Location and irradiance component are keys of a series' `metadata`, validated on
        write and passed to the core; no columns until assets exist.
      - Check 27 has two ids (limits on one series; `…irradiance_consistency` on groups of
        kind `irradiance`, row 27b). The catalogue API lists 30 ids.
      - Solar position is in the core without a dependency, tested against a pvlib table.
      - Defaults differ from the catalogue after the measurement: `shift_min` 30 min, limit
        episodes from 30 min, rare tier off; plane-of-array series are skipped.
      - The downgrade of migration 0025 was changed so that 0026 and 0025 go down together.
      - Open: a large shift is found in pieces and most of its summer days are not judged;
        check 27 on true GHI and 27b are not yet measured on public data.
- [x] **044 PV clipping and the wind power curve** — `docs/specs/044-pv-clipping-and-wind-power-curve.md`,
      ADR-0023 (S12-5, 7 Dec). Every criterion is met; measured on PVDAQ system 4 and
      Kelmarsh turbine 1.
      - `ac_capacity` is a key of a series' metadata and the gate of check 29; a turbine is
        a series group of kind `turbine` (power, wind speed) with `rated_power` in its params.
      - "Flagged" is a sample's quality (`uncertain`, `estimated`): there are no status series.
      - Check 30's statistics rule (minimum above mean, negative standard deviation) is not
        built: it needs a signal's statistics channels, which come with assets.
      - Defaults differ from the catalogue after the measurements: `slope_max` 0.0001 and
        `min_flat` 1h (with the DC rating as capacity, the catalogue's values found clipping
        on a plant that has none), `k` 3.
      - Open: episodes above the power curve at low wind are the largest group of findings
        on Kelmarsh; the browser was not checked for turbine groups.
- [x] Dependencies, 7 Dec: `serde_json` 1.0.157 for two RustSec advisories that turned
      `rust core` red in every pull request (#147, v0.5.5); Dependabot #144 (npm minor),
      #145 (python minor), #146 (cryptography 51) merged after bringing `main` into each.
- [x] **045 Mobile layouts and the installable app** — `docs/specs/045-mobile-and-pwa.md`,
      ADR-0024 (S12-6, 8 Dec; the sprint's last story, v0.6.0). Every criterion is met;
      checked in Chromium with `web/scripts/pwa-check.mjs`.
      - The service worker caches the shell only and never an API answer; offline the app
        opens and says so. Written by hand, no Workbox.
      - "Done" is installability as Chromium reports it: Lighthouse has no PWA audit any more
        (the roadmap's wording is changed with the reason).
      - Phone or desktop navigation is decided in script, one navigation in the document.
      - A session-check loop that only showed offline was fixed with it.
      - Open: a real install and the update notice were tested with fakes only; Safari and
        iOS were not seen; the Caddy block for `/sw.js` is verified by the image build and
        on staging.
- [x] Sprint 12 closed, 8 Dec: `[minor]` → v0.6.0; sprint row, forecast and roadmap log updated.
- [ ] Dependabot's rebase command cannot be posted from the nightly run (the comment is
      defused by the session's GitHub filter, seen 30 Nov). A Dependabot PR that is green
      and has no conflict is merged as it is; one with a conflict is redone on an own
      branch, as for bumps that need code.
- [ ] **Corrections, loose ends** (found with 035): a correction whose worker dies while
      computing stays `proposed` (it can be rejected and proposed again; a reaper like the
      runs' fits with the publish job, S11-5); the cache returns one row per timestamp, so
      `dedupe` has nothing to do on cached data until a read can return every stored row.
- [ ] **Procrastinate 3.12, post steps**: a later revision that runs
      `03.12.00_50_post_add_lock_mode.sql` and `03.12.00_51_post_drop_id_lock_index.sql`
      (drop outside a transaction), and moves both from "waiting" to a copy in
      `PROCRASTINATE_MIGRATIONS` and out of `KEPT_FOR_3_11_WORKERS` in the tests. It holds
      for every installation, not only for ours: whoever applies that revision must have run a release
      with 0019 and replaced the workers first, or a 3.11 worker defers into functions that
      are gone while the api migrates. So the release that carries it says in `deploy/README.md`
      and in its changelog entry that an installation upgrades through a release with 0019
      first, and it is not cut before a release with 0019 has
      reached our production (`promote.yml`, the owner's step). Nothing waits on it; until
      then the old objects are only unused.
- [ ] Owner, optional: set `TABAYYUN_MASTER_KEY` (`openssl rand -base64 32`, same value) on
      `tabayyun-api` and `tabayyun-worker` on staging; then a `synthetic` source with
      `poll_interval_s` gives staging a live, polling source for demos.

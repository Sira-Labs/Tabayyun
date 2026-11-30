# Spec 038 — Publish targets: Parquet export and SQL table

Sprint 11, story S11-5. Depends on:
- spec 035 (corrections, the corrected layer), spec 036 (reads name a layer);
- spec 006 (the cache), spec 007 (workspace roles), spec 008 (audit);
- ADR-0010 (corrections as versioned layers), ADR-0019 (publications, in this PR).

Packages: `api/src/tabayyun/` (settings, models, migration 0022, services, routers, jobs),
`web/src/` (series page, workspace admin), `deploy/`, `docs/`.

## Goal

A corrected series leaves Tabayyun as a copy that other tools can read: a Parquet file in
a folder, or rows in a SQL table. A workspace names its publish targets once; every
approval then publishes the series' corrected layer to them, and an editor can publish a
series by hand. Anybody who can read a series can also download a window of it, raw or
corrected, as a Parquet or CSV file. The source system is never written.

## User story

As a metering analyst, I approve the correction of feeder F-12. A minute later the file
`billing/5e7a1c2b-0000-4000-8000-000000000001.parquet` (the series' id) holds the whole
corrected series, and the series'
page says "Published to Billing export, version 3, 14:02". The billing job reads that file
instead of the historian.

## Interface

### Settings

- `TABAYYUN_PUBLISH_ROOT` (default `./data/published`): the folder Parquet targets write
  under. A local path; it must be on a volume that the worker (and, with inline jobs, the
  api) can write and that the consumers can read.
- `TABAYYUN_PUBLISH_MAX_ROWS` (default 5 000 000): the most rows of one series a
  publication writes.
- `TABAYYUN_EXPORT_MAX_ROWS` (default 2 000 000): the most rows one download returns.

### Tables (migration 0022; all tenant tables with RLS as in 0020)

- `publish_targets`: `id`, `name` (unique per workspace, 1 to 100 characters), `type`
  (`parquet` | `sql_table`), `config` JSONB, `enabled` bool, `created_by`, `created_at`,
  `updated_at`.
  - `parquet` config: `{"folder": "billing"}`: one to four segments of `[A-Za-z0-9._-]`
    separated by `/`, no segment `.` or `..`; a folder belongs to one target of its
    workspace (a unique index). Files are
    `{root}/{workspace_id}/{folder}/{series_id}.parquet`: the whole series id and nothing
    of its name, so a renamed series keeps its file and two series never share one. The
    series' name is in the file's metadata.
  - `sql_table` config: `{}`. Rows go to `published_samples` in Tabayyun's database.
- `publications`: `id`, `target_id` (cascade), `series_id` (cascade), `correction_id`
  (set null; the approval that caused it, null for one by hand), `version` (the corrected
  version that was written, null before it is known), `status` (`queued` | `published` |
  `failed`), `rows`, `location` (the file path relative to the root, or
  `published_samples`), `error` (a code), `requested_by`, `created_at`, `finished_at`.
  Index on (`series_id`, `created_at` desc).
- `published_samples`: `target_id` (cascade), `series_id` (cascade), `ts_ns` bigint,
  `ts` timestamptz (the same instant, to the microsecond), `value` double precision null,
  `quality` smallint (0 good, 1 uncertain, 2 bad, 3 estimated), `version` int; primary key
  (`target_id`, `series_id`, `ts_ns`).

### The Parquet file (publication and download)

Columns `ts` timestamp[ns, UTC], `value` float64 (null where there is none), `quality`
uint8; zstd. File metadata: `tabayyun.series_id`, `tabayyun.external_id`,
`tabayyun.name`, `tabayyun.unit`, `tabayyun.layer` (`raw` or `corrected@v3`),
`tabayyun.written_at`. A publication writes to a temporary name in the same folder and
renames it, so a reader never sees half a file.

### API

- `GET /api/publish-targets` (viewer) → `{"items": [...]}`; `POST /api/publish-targets`
  (workspace admin) `{name, type, config, enabled?}` → 201; `PATCH
  /api/publish-targets/{id}` (`name`, `config`, `enabled`); `DELETE
  /api/publish-targets/{id}` → 204 (its publications and published samples go with it;
  files stay). 422 with a code as `detail`: `invalid_folder`, `unknown_type`,
  `name_taken`, `folder_taken` (another target of the workspace has the folder). Each
  change is audited (`publish_target.create|update|delete`).
- `POST /api/series/{series_id}/publish` (editor) `{target_id}` → 202 with the
  publication (`queued`; with inline jobs it is already `published` or `failed`). 422
  `not_corrected` when the series has no approved correction, `target_disabled` for a
  disabled target. Audited (`series.publish`).
- `GET /api/series/{series_id}/publications?limit=` (viewer) → newest first, each with
  the target's name and type.
- `GET /api/series/{series_id}/export?layer=&from=&to=&format=` (viewer): `layer` as in
  spec 036 (default `raw`), `from`/`to` in ns (default: the series' extent), `format`
  `parquet` (default) or `csv` (`ts` as ISO 8601 UTC with nanoseconds, `value`,
  `quality` in words). `Content-Disposition: attachment` with the slug (the series' name
  in lower case with everything outside `[a-z0-9]` as `-`, at most 60 characters; `series`
  when nothing is left), layer and format in the name. 422 `window_too_large` above `TABAYYUN_EXPORT_MAX_ROWS`, 404 `no_data` for
  an empty window, 503 `cache_unavailable`.

### Job

`tabayyun.publish_correction(correction_id, org_id)` on the runs queue, deferred by the
approval in its transaction (run inline after the commit with `TABAYYUN_INLINE_JOBS`).
For every enabled target of the correction's workspace it creates a publication and
writes the series. `tabayyun.publish_series(publication_id, org_id)` does one queued
publication (the route above).

### Web

- Series page, section "Corrections": "Download" (a small menu: Parquet or CSV, of the
  layer and range the chart shows), for everybody. Under the list, "Published": the
  series' last publications (target, version, rows, when, state, the error in words).
  Editors get "Publish now" with a select of the enabled targets, when the series has a
  corrected layer and the workspace has a target. A queued publication is polled every
  two seconds.
- Workspace admin: a page "Publish targets": list, add (name, type, folder), enable or
  disable, delete with a confirmation.

## Behaviour

1. **What is published** is always the whole series at `corrected@latest` when the job
   runs: the raw rows of the series' extent with every approved correction laid over
   them. A publication replaces the target's earlier copy of that series (the file, or
   the series' rows of that target in one transaction). A publication records the
   version it read, not which corrections were in it; neither versions nor times say that
   (ADR-0019). `correction_id` names the approval that caused an attempt and is no
   proof that the correction's values are in the copy: the attempt may be queued or
   failed, and a later correction of an overlapping window may cover its rows.
2. **The source is never written.** Targets are a folder under the publish root or
   Tabayyun's own table; there is no target type that names a source.
3. **A correction's status does not change** by publishing: what was published where is
   the `publications` record (ADR-0019).
4. **Failures are recorded, not raised**: `too_large` (more rows than the limit),
   `no_data`, `cache_unavailable`, `write_failed` (the folder cannot be written; the
   detail goes to the log), `not_corrected`. One target failing does not stop the others.
   The job never fails the approval.
5. **Two publications of one series to one target** run one after the other (a lock on
   the target and series), and each writes the layer as it is when it runs, so the last
   one to finish has the newest.
6. **Tenancy.** Files are under the workspace's own folder; rows carry `org_id` and
   `workspace_id` under RLS. A target of another workspace is 404. A workspace folder
   that is a link to somewhere else is refused (`write_failed`); the root itself may be
   a link.
7. **A folder belongs to one target.** Creating or changing a Parquet target to a folder
   that another target of the same workspace has is 422 `folder_taken`; another workspace
   may use the same folder name, since it lies under its own folder.
8. **Reading `published_samples` from outside** needs a database role of its own with
   `SELECT` and a policy; `deploy/README.md` says how. Tabayyun does not create it.

## Acceptance criteria

- [x] Approving a correction with an enabled Parquet target leaves a Parquet file with
      the corrected series; raw is untouched and the file is replaced on the next approval.
- [x] A `sql_table` target holds the series' corrected rows, replaced on the next
      publication.
- [x] Targets: create, list, change, disable, delete, with roles, validation and audit.
- [x] Publish by hand, the publications list, and every failure as a recorded state.
- [x] Download of a window as Parquet and CSV for raw and corrected layers, with limits.
- [x] The series page shows the download, the publications and "Publish now"; the admin
      page manages targets.
- [x] The architecture and domain documents say what a publication is (ADR-0019).

## Test cases

- **API, database** (`api/tests/db/test_publish.py`): `targets_crud_roles_validation`
  (with `folder_taken` on create and patch), `a_folder_belongs_to_one_target_in_the_database`,
  `approval_publishes_to_parquet` (file content, metadata, replaced on the next
  approval), `a_renamed_series_keeps_its_file`, `approval_publishes_to_sql_table`, `publish_by_hand_and_queue` (queued mode:
  the job row, then the service), `failures_are_recorded` (too large, unwritable folder,
  not corrected, disabled target), `one_target_failing_does_not_stop_the_others`,
  `tenancy` (other workspace 404, files under the workspace folder);
  `api/tests/db/test_export.py`: `export_parquet_and_csv`, `export_layers`,
  `export_limits_and_empty`.
- **Unit** (`api/tests/test_publish_paths.py`): folder validation, slug, file name, path
  stays under the root (links inside the workspace's folder, a redirected workspace folder,
  a linked root), a cancelled publication waits for its writer.
- **Guards**: `test_rls.py` (tables, routes), `test_migrations.py` (tables, each DML privilege, the folder index, 0022 up
  and down), `test_jobs.py` (task names).
- **Web** (Vitest): `series.publish` (download menu, publications, publish now, polling,
  viewer, the layer on screen, a corrected score beyond the list), `admin.publishTargets`
  (list, add with a 422, `folder_taken` at the folder, disable, delete).

## Implementation notes

- **Where it lives.** `services/publish_files.py` (folder, slug, path, the Parquet and CSV
  forms; no database), `services/publishing.py` (targets, publications, the write),
  `routers/publishing.py`, migration 0022, tasks `publish_correction` and `publish_series`.
  Web: `publishing.ts`, `pages/series/Publish.tsx`, `pages/admin/PublishTargets.tsx`.
- **More than the interface above says** (each needed by something the spec asks for):
  - `GET /api/publish-targets/{id}` (viewer): the tenancy guard reads a row back by id.
  - 422 codes `invalid_name` (empty or over 100 characters after trimming) and
    `invalid_config` (a table target with any setting).
  - A recorded failure `target_disabled`: a queued publication whose target was disabled
    before the job ran.
  - The download answers with `X-Tabayyun-Layer` and names the layer that was read:
    `corrected@latest` is `corrected-v3` in the file name and `corrected@v3` in the metadata,
    and for a series without an approved correction it is `raw`, because those are its rows.
- **`location`** is the path under the publish root, so it starts with the workspace id:
  `{workspace_id}/{folder}/{series_id}.parquet`.
- **The lock** is a Postgres advisory transaction lock on (target, series), taken before the
  layer is read and held until the file is renamed or the rows are committed. The file is
  written in a thread; a publication that is cancelled meanwhile waits for that thread
  before it gives way, so the lock is never released while the rename can still happen. For
  a table target the rows and the publication's `published` state commit together.
- **A second lock by the resolved file** (Parquet targets), taken before the version is
  read: a link inside the workspace's folder can make two targets' folders one place. A
  publication that has begun runs to its end: a caller cancelled meanwhile (waiting for a
  lock, in the write, while the outcome is stored) is cancelled only after that, so no
  cancellation keeps the outcome from being committed. The outcome is stored only when that
  commit succeeds: if the database refuses it, or the process dies after the file was
  replaced and before the commit, the file stays replaced and the publication stays
  `queued`; if the connection is lost or the process dies during the commit, which of the
  two it is shows only when the publication is read again ("Publish now" makes a new one;
  a reaper is not built).
- **Changed after review** (same PR): the file was `{slug}-{first 8 of the id}.parquet`, so a
  rename moved a series to a new file and left the old one, and two series could meet in one
  name; it is the whole id now. Two targets could name one folder and replace each other's
  files; `folder_taken` and a unique index prevent it. "Is this correction published" was
  read from the version; nothing infers it now, neither versions nor times, and
  `correction_id` only names what caused an attempt (behaviour 1, ADR-0019).
- **Rows go in with `INSERT … SELECT FROM unnest(arrays)`**, 20 000 at a time: `COPY` is
  refused on a table with row-level security.
- **`published_samples` keeps one row per instant** (its key). Of samples that share a
  timestamp the layer's last one stands; the Parquet file keeps them all.
- **Limits** are checked twice, as for corrections: on the coverage estimate before the read
  and on the rows that were read.
- **Publish targets in the web app** are a tab of `/admin` for the current workspace, shown to
  org admins and workspace admins; someone who is admin of another workspace only sees the
  list. The tab sits behind the admin area's passkey gate; the API routes need only the
  workspace's admin role.
- **After an approval the page looks for the publications** for a minute (they are made by
  the job), then polls only while one is queued.
- **Not done:** a reaper for a publication left `queued` by a lost worker (it stays `queued`;
  "Publish now" makes a new one), and live events for publications.

## Out of scope

- Targets outside Tabayyun: an S3 bucket, an external SQL database, PI and OPC write-back
  to a separate tag (S18-2). They need a writer in the core's object store, or drivers and
  the connectors' credentials and network rules.
- A default layer per target, tag-name mapping, a schedule, and publishing on other
  events than an approval: with RepairFlows (R2).
- Retention of old corrected versions: nothing reads them for publishing, so it stays
  with the cache's own upkeep.
- A reaper for a correction stuck in `proposed` (`TASKS.md`, corrections' loose ends).

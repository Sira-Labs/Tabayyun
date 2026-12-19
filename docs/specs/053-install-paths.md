# Spec 053 — Install paths: Helm chart draft, air-gap bundle, backup and restore

Sprint 13, story S13-5. Depends on: spec 051 (signed images, pinned database image, compose
bundle), ADR-0016 (staging and production servers), `deploy/compose.yaml`, `deploy/README.md`.

Packages: `deploy/helm/`, `deploy/airgap/`, `deploy/backup/`, `docs/runbooks/`,
`api/tests/`, `docs/specs/`, `docs/roadmap/sprints.md`, `TASKS.md`, `CHANGELOG.md`.

## Goal

A pilot site has three paths beside CapRover: a Helm chart draft to render Tabayyun into a
Kubernetes cluster, an air-gap bundle that carries the images and the compose file onto a host
without a network, and a backup and restore pair of scripts with a runbook whose restore was
rehearsed. The chart is a draft: it renders, it is linted, and it is not tried on a cluster.

## User story

As a plant operator (persona 3) I install Tabayyun on the hosts I am allowed to use — a
Kubernetes cluster, a host without an internet path — and I can take a backup and restore it
onto a fresh database, so that a site's data survives a lost server without the vendor.

## Interface

### Helm chart: `deploy/helm/tabayyun/`

`Chart.yaml` (`apiVersion: v2`, name `tabayyun`, version 0.1.0, appVersion 0.6.13 — the last
published release, informational only; 0.1.0 was never pushed to GHCR), `values.yaml`,
`README.md`, `templates/`:

| Template | What it renders |
|---|---|
| `deployment-api.yaml` | the api Deployment: image `api.repository:api.tag` or `@api.digest`, env from the ConfigMap and the Secret, `GET /healthz` probes (a `startupProbe` covers the migration before liveness starts), `migrate` runs in the entrypoint as in compose; only the api gets `TABAYYUN_MIGRATION_DATABASE_URL` and `TABAYYUN_MIGRATION_DATABASE_PASSWORD` (Secret key `POSTGRES_PASSWORD`). The database URLs carry no password: `TABAYYUN_DATABASE_PASSWORD` (key `TABAYYUN_APP_DB_PASSWORD`) and `TABAYYUN_MIGRATION_DATABASE_PASSWORD` carry the raw Secret values and the app percent-encodes them into the URLs at runtime (Kubernetes does not encode `$(VAR)`, so a password with `@` would break a rendered URL) |
| `deployment-worker.yaml` | the worker Deployment: same image, `TABAYYUN_ROLE=worker`, `TABAYYUN_WORKER_QUEUES` without `plugins`, `TABAYYUN_DATABASE_URL`/`TABAYYUN_DATABASE_PASSWORD` only; every other `Settings` field the worker may read arrives as a named `secretKeyRef` entry (optional) from the Secret — including `TABAYYUN_PUBLIC_URL`, `TABAYYUN_TIMESCALE` and `TABAYYUN_MASTER_KEY_PREVIOUS` — never `envFrom` (the Secret also holds the owner URL and the database passwords); a test pins the list against the `Settings` fields |
| `deployment-plugin-worker.yaml` | only with `pluginWorker.enabled`: the `plugins` queue, memory/CPU limits from values (`pluginWorker.memory`/`.cpus`; Kubernetes has no per-pod pid limit, the cluster's kubelet `podPidsLimit` applies), the plugin volume read-only; same named Secret imports as the worker |
| `deployment-web.yaml`, `service-web.yaml`, `service-api.yaml` | the web Deployment and Service (ports 80 and 443; `TABAYYUN_API_UPSTREAM` = `<fullname>-api:8000`), `TABAYYUN_DOMAIN` from values (Caddy's automatic TLS on 443), `TABAYYUN_TRUSTED_PROXIES` only when set (unset, Caddy trusts the private ranges), and the cluster-internal api Service (port 8000) |
| `statefulset-postgres.yaml`, `service-postgres.yaml` | only with `postgres.enabled`: the database of compose (same pinned image, resolved by the test below), one replica, a `volumeClaimTemplates` of `postgres.storage`, password from the Secret key `POSTGRES_PASSWORD` |
| `configmap.yaml` | the non-secret environment only: `TABAYYUN_ENV=prod`, `TABAYYUN_TRUSTED_PROXIES`. Every other deployment setting (`TABAYYUN_TIMESCALE`, `TABAYYUN_PUBLIC_URL`, ...) comes from the Secret alone — the api through `envFrom`, the workers through the named imports — so one source per key, and api and worker cannot disagree. `TABAYYUN_FILE_SOURCES_ROOT`, `TABAYYUN_PUBLISH_ROOT`, `TABAYYUN_DOMAIN` and `TABAYYUN_PLUGIN_DIR` are container `env` entries of the deployment that needs them |
| `ingress.yaml` | only with `ingress.enabled`: host, class, TLS secret name; path `/` to the web Service |
| `_helpers.tpl`, `NOTES.txt` | names, labels, and the next steps printed by `helm install` |

Values (the surface a test asserts):

| Key | Default | Meaning |
|---|---|---|
| `existingSecret` | `""` | **required**: a Secret in the release namespace holding the environment of `deploy/.env.example` (the settings of the compose bundle) with at least `POSTGRES_PASSWORD` and `TABAYYUN_APP_DB_PASSWORD`; `helm template` without it fails with a message naming the key |
| `api.repository`, `api.tag`, `api.digest` | `ghcr.io/sira-labs/tabayyun-api`, `""`, `""` | one of `tag` or `digest` is **required** (`helm template` fails naming it): there is no `appVersion` default, because the chart passes the database passwords as `TABAYYUN_DATABASE_PASSWORD` / `TABAYYUN_MIGRATION_DATABASE_PASSWORD` and published images up to v0.6.13 do not read them; a digest wins over a tag, as in the compose bundle |
| `web.repository`, `web.tag`, `web.digest` | `ghcr.io/sira-labs/tabayyun-web`, `""`, `""` | the same for the web image: tag or digest of the same release as the api |
| `api.replicas`, `worker.replicas`, `web.replicas` | 1, 1, 1 | |
| `worker.queues` | `runs,maintenance,mail,fetch` | `TABAYYUN_WORKER_QUEUES` of the worker |
| `pluginWorker.enabled`, `.memory`, `.cpus`, `.pluginsClaim` | `false`, `6Gi`, `2`, `""` | the plugin worker; `memory`/`cpus` become its container limits unless `pluginWorker.resources.limits` is set; `pluginsClaim` names a PersistentVolumeClaim mounted read-only at `/plugins` |
| `postgres.enabled`, `.image`, `.storage`, `.storageClassName` | `true`, the image of `deploy/compose.yaml`, `20Gi`, `""` | the bundled database; with `enabled: false` the Secret must carry `TABAYYUN_MIGRATION_DATABASE_URL` and `TABAYYUN_DATABASE_URL` and the chart reads them as optional secret keys |
| `cache.existingClaim`, `cache.sizeLimit` | `""`, `10Gi` | `/data/cache`: an existing claim when named (ReadWriteMany; the worker writes the series layers the api reads), otherwise an `emptyDir` of `sizeLimit`: private per pod, so the api never sees the worker's layers (not even with one api replica) and series pages stay empty. Shared storage or `TABAYYUN_CACHE_URL=s3://…` in the Secret is needed for them |
| `publish.enabled`, `.existingClaim` | `false`, `""` | mounts an existing claim at `/data/published` |
| `ingress.enabled`, `.className`, `.host`, `.tlsSecret` | `false`, `""`, `tabayyun.example.com`, `""` | |
| `resources` | `{}` per component | passthrough |

The chart creates no Secret and no credentials of its own, holds no password in
`values.yaml`, and has no ServiceAccount, HPA or NetworkPolicy (draft; see Out of scope).

### Air-gap bundle: `deploy/airgap/`

`bundle.sh --tag <version|sha-short> --out <dir>` (run on a connected host):

1. Resolves three images: `ghcr.io/sira-labs/tabayyun-api:<tag>`,
   `ghcr.io/sira-labs/tabayyun-web:<tag>` (or `TABAYYUN_API_IMAGE` / `TABAYYUN_WEB_IMAGE` when
   set, as in the compose bundle — a mirror is only where the host pulls from; the image is
   tagged under the canonical name) and the database image read from `deploy/compose.yaml`
   with its pinned digest, carried by its tag (`timescale/timescaledb:2.30.1-pg17`) because
   docker cannot tag a digest reference; the bundle's `compose.yaml` is the repository's with
   that image line rewritten to the tag, and the digest stays in `manifest.txt`.
2. `docker pull` each, records its repository digest, stops on the first failure (exit 1; a
   previous bundle in `<out>` is left as it was).
3. `docker save` of all three, piped through `zstd` into `<out>/tabayyun-images.tar.zst`.
4. Copies `deploy/compose.yaml`, `deploy/.env.example` and `install.sh` into `<out>`, writes
   `manifest.txt` (one line per image: `<ref> <registry digest> <image id>`; the id is the
   config digest that `docker save`/`load` preserve) and `SHA256SUMS` (every file in `<out>` but
   itself), and verifies `SHA256SUMS` before exiting 0. The bundle is built in a staging
   folder beside the files and moved into `<out>` only at the end, so rebuilding into a
   folder that already holds a bundle works (`zstd` refuses to overwrite an archive) and a
   failure leaves the previous bundle and its checksums intact.

`install.sh [--dir <dir>] [--check] [--load-only] [--no-start]` (run on the target host;
`--dir` defaults to the script's folder):

1. `--check` or the start: verifies `SHA256SUMS` lists every file of the bundle
   (`manifest.txt`, `tabayyun-images.tar.zst`, `compose.yaml`, `.env.example`, `install.sh`)
   and verifies with `sha256sum -c --strict`; exit 1 on any mismatch or unlisted file, naming
   the file (or that `SHA256SUMS` is not well formed).
   Before loading, when `.env` exists, `TABAYYUN_TAG` must equal the tag in `manifest.txt`
   (`latest` is not in the bundle); the value follows compose's dotenv syntax (surrounding
   quotes and a trailing ` # comment` are not part of the tag); a different value exits 1
   naming both. A value Compose interpolates (`${RELEASE_TAG}`) is not compared as text, and
   neither are `TABAYYUN_API_IMAGE` / `TABAYYUN_WEB_IMAGE` that interpolate. Before loading,
   `docker compose -f compose.yaml config --images` must resolve exactly the three references
   of `manifest.txt` as a set (Compose prints one line per service, so a bundled image used by
   api, worker and plugin-worker repeats; `sort -u`): an exported shell variable wins over
   `.env` in Compose, so the resolved references are what would start; any other reference
   exits 1 naming both sets (review of #164).
2. Loads `<dir>/tabayyun-images.tar.zst` with `zstd -d | docker load` and checks each
   manifest image id: `docker image inspect --format '{{.Id}}' <ref>` must equal the id of
   `manifest.txt`; when `docker load` lost a digest-only reference the script tags it again
   from the id first. A missing image or another id exits 1 naming the image.
3. `--check` stops after 1 and `--load-only` after 2 (both exit 0).
4. Copies/uses the bundle folder as the install folder: `docker compose -f compose.yaml up -d`
   (unless `--no-start`), then waits until the api is healthy (`docker compose exec -T api
   tabayyun-api healthcheck`) for `WAIT_S` seconds (default 300); exit 1 on timeout.
5. `bundle.sh` and `install.sh` call `docker` through `DOCKER` (default `docker`) so a test
   can substitute a shim.

### Backup and restore: `deploy/backup/`

`backup.sh --out <dir> [--no-cache] [--direct <url>] [--cache-dir <dir>]`:

- Compose mode (default): runs `docker compose exec -T postgres pg_dump -U tabayyun -Fc -d
  tabayyun` into `<out>/tabayyun-<UTC stamp>.dump` and, unless `--no-cache`, archives
  `/data/cache` with `docker compose exec -T api tar -C /data/cache -czf - .` into
  `<out>/cache-<UTC stamp>.tar.gz`. `--file <compose file>` sets the compose file (default:
  `compose.yaml` or `deploy/compose.yaml` of the current folder — note: `COMPOSE_FILE` is not
  read).
- Direct mode (`--direct postgresql://user@host:port/db`): the same with `pg_dump` on `PATH`
  and `--cache-dir` (default `./data/cache`) instead of a container; no docker.
- Each run has its own `<UTC stamp>`: the stamp is reserved atomically with a `.reserve-<stamp>`
  directory (two runs in the same second cannot share one; the second takes a `-<n>` suffix)
  and writes `<out>/SHA256SUMS-<UTC stamp>` for its own files, so earlier backups in the
  folder stay verifiable. Writes via `.tmp` + rename and prints names, sizes and sha256;
  exit 1 when a dump or archive fails, leaving no partial file under a final name (a failed
  dump leaves nothing; a failed cache archive leaves the finished dump without a checksum
  file). Sets `umask 077`: the folder, the dump and the cache archive are owner-only.

`restore.sh --dump <file> [--cache <file>] [--direct <url>] [--cache-dir <dir>] [--force]
[--no-start] [--file <compose file>]`:

- Refuses a target that already has tables in schema `public` (more than 0 rows in
  `information_schema.tables`), unless `--force`: exit 2 with `target database is not empty`.
  With `--force`, `pg_restore --clean` drops and recreates the objects the dump contains;
  objects created after the backup stay (restore into an empty database for an exact copy).
  That is for a plain PostgreSQL dump only: a dump that carries TimescaleDB is restored into
  an empty database also with `--force` (exit 2 naming the empty database), because
  `--clean` drops and recreates the `timescaledb` extension in one session, which TimescaleDB
  refuses (upstream timescale/timescaledb#2556); `--clean` is never passed for such a dump.
- Verifies the dump with `pg_restore --list` before touching the target: exit 1 if unreadable.
- To start the compose stack's postgres it waits for `pg_isready -h 127.0.0.1 -U tabayyun`:
  on a fresh data directory the entrypoint's temporary server listens on the socket only.
- Creates the `tabayyun_app` role when missing (`NOLOGIN NOSUPERUSER NOBYPASSRLS`, as
  migration 0004 does) before restoring: the dump grants to it and a fresh cluster has none;
  exit 1 with a message when the connection may not create roles (needs `CREATEROLE` or a
  superuser). Never `--no-acl`.
- TimescaleDB: runs `CREATE EXTENSION IF NOT EXISTS timescaledb` and
  `timescaledb_pre_restore()` before the restore and `timescaledb_post_restore()` after it
  (also after a failed restore), one connection, no `-j`, when the dump carries TimescaleDB
  and the server offers the extension
  (`pg_available_extensions`; a failed detection query exits 1 instead of silently skipping
  the calls). A dump carries TimescaleDB when its `pg_restore --list` TOC has the extension's
  own entry (`EXTENSION - timescaledb`) — not a header naming a source database
  `tabayyun_timescaledb` or another object holding the word — and it is read with a
  here-string, not a pipe: `grep -q` exits at the first match, a `printf` upstream would get
  SIGPIPE on a large TOC and `pipefail` would read that as no match (review of #164). A plain
  dump restored onto a server that merely has TimescaleDB installed skips
  those calls; a TimescaleDB dump onto a server without the extension exits 1 naming it.
- Restores with `pg_restore -U tabayyun -d tabayyun --exit-on-error` (compose) or
  `pg_restore --exit-on-error -d <db>` (direct), with `--clean --if-exists` only for
  `--force` on a dump without TimescaleDB; a failed restore exits 1 after the post-restore
  call.
- With `--cache`: extracts the archive into `/data/cache` (compose:
  `docker compose run --rm --no-deps -T --entrypoint tar api -C /data/cache -xzf -`; direct:
  `--cache-dir`).
- Prints the schema revision (`select version_num from alembic_version`) afterwards, starts
  the stack unless `--no-start` (compose) and in compose mode waits for the api healthcheck
  for `WAIT_S` seconds (default 300).

### Runbooks: `docs/runbooks/`

- `backup-and-restore.md`: what is in a backup (Postgres dump: all tenant data, the schema and
  `alembic_version`; cache archive: copies, rebuildable), what is not (`.env` with secrets, the
  published files, plugins, the Keycloak realm), how to take one, how to restore onto a fresh
  host (steps in order, compose and direct), how to verify (row counts, schema revision,
  `/api/version`), retention and what the rehearsal covered and did not.
- `air-gapped-install.md`: build the bundle on a connected host, move it, verify and install,
  update, what is missing without a network (SMTP, OIDC issuer that is not reachable).
- `deploy/README.md` links all three: the chart, the air-gap bundle and the runbooks.

## Behaviour

1. `helm lint deploy/helm/tabayyun` passes; `helm template` without `existingSecret` exits
   non-zero naming `existingSecret`; without `api.tag`/`api.digest` (or `web.tag`/`web.digest`)
   it exits non-zero naming the missing key, because there is no `appVersion` default (the
   chart passes database password settings that no published release reads yet); with both,
   every template renders.
2. The chart's database image equals the pinned image of `deploy/compose.yaml` (a test reads
   both, so a bump in compose without the chart fails the suite); the chart creates no
   Secret; no rendered template holds a password, an access key or a token.
3. The plugin worker Deployment appears only with `pluginWorker.enabled`, the database
   StatefulSet only with `postgres.enabled`, the Ingress only with `ingress.enabled`.
4. `bundle.sh` fails before writing images when `docker pull` fails (exit 1, no
   `tabayyun-images.tar.zst`); with all images pulled it writes the four files, the manifest
   has three lines, and `SHA256SUMS` verifies.
5. `install.sh --check` fails on a modified file (exit 1, the file named) and passes on an
   intact bundle; the load path rejects an image whose image id differs from the manifest.
6. `backup.sh` in compose mode calls `pg_dump` with `-Fc`, leaves one `.dump` and one
   `.tar.gz` plus `SHA256SUMS-<stamp>`; a failing `pg_dump` exits 1 and leaves no `.dump`.
7. `restore.sh` on a non-empty target without `--force` exits 2 and never calls `pg_restore`;
   on an empty target it restores and prints the schema revision; `--force` restores over an
   existing schema of a plain PostgreSQL dump, and is refused (exit 2, naming the empty
   database) for a dump that carries TimescaleDB, which is never passed `--clean`.
8. Rehearsal on PostgreSQL 16: a migrated database with rows in several tables (and an
   inserted workspace) is dumped with `backup.sh --direct`, restored into a fresh database
   with `restore.sh --direct`, and table count, row counts of every table, `alembic_version`
   and the inserted row are equal; a cache folder archived and restored has equal files.
   The rehearsal and its numbers are in the runbook; it is not a rehearsal on a fresh server.
9. `make lint` and `make test` pass; the scripts pass `bash -n`.

## Acceptance criteria

- [x] `deploy/helm/tabayyun` lints and renders; without `existingSecret` it fails naming the
      key; without an image tag or digest it fails naming `api.tag`/`web.tag` (`Chart.yaml`'s
      `appVersion` is informational, bumped to 0.6.13); the database image matches
      `deploy/compose.yaml`; no Secret template exists.
- [x] The plugin worker, database and Ingress render only under their toggles; `postgres.enabled=false`
      reads both database URLs from the Secret as optional keys.
- [x] `bundle.sh` writes `tabayyun-images.tar.zst`, `compose.yaml`, `.env.example`,
      `install.sh`, `manifest.txt` and `SHA256SUMS`; a failed pull exits 1 and leaves no archive.
- [x] `install.sh --check` names a modified file; a differing digest is refused; `--load-only`
      and `--no-start` stop where they say; a healthcheck that never passes exits 1 after `WAIT_S`.
- [x] `backup.sh` writes the dump, the cache archive and `SHA256SUMS-<stamp>`; a failed dump
      leaves no dump and exits 1.
- [x] `restore.sh` refuses a non-empty target without `--force` (exit 2, no `pg_restore`),
      refuses an unreadable dump, creates a missing `tabayyun_app` role, calls TimescaleDB's
      pre/post-restore functions when the dump carries TimescaleDB and its extension is
      available (and skips them for a plain dump on a TimescaleDB server), refuses `--force`
      on a non-empty target when the dump carries TimescaleDB, never passes `--clean` for
      such a dump, and prints the schema revision after restoring.
- [x] The rehearsal of Behaviour 8 ran on PostgreSQL 16 and its result is recorded in
      `docs/runbooks/backup-and-restore.md`.
- [x] `docs/runbooks/backup-and-restore.md` and `docs/runbooks/air-gapped-install.md` exist and
      `deploy/README.md` links them, the chart and the bundle; `TASKS.md`, `sprints.md` and
      `CHANGELOG.md` name spec 053.
- [x] `make lint` and `make test` pass.

## Test cases

Unit (`api/tests/test_deploy_scripts.py`): a `docker` shim in a temporary `PATH` records its
arguments and answers `pull`, `image inspect`, `save`, `load`, `compose …` (including
`compose config --images`).
- `test_bundle_writes_files_and_checksums`, `test_bundle_fails_on_pull_failure`,
  `test_bundle_tags_mirror_references_under_the_canonical_name`.
- `test_install_check_names_a_changed_file`, `test_install_check_rejects_a_short_checksum_file`,
  `test_install_refuses_an_image_with_another_id`, `test_install_tags_a_reference_lost_by_load`,
  `test_install_load_only_does_not_start`, `test_install_waits_and_times_out`,
  `test_install_refuses_another_image_reference_in_the_env_file`,
  `test_install_accepts_the_bundle_image_reference_in_the_env_file`,
  `test_install_refuses_images_compose_resolves_beyond_the_bundle`,
  `test_install_accepts_repeated_references_of_the_same_bundle_image`,
  `test_install_accepts_an_interpolated_tag_that_compose_resolves_to_the_bundle`.
- `test_backup_writes_dump_cache_and_sums`, `test_backup_failed_dump_leaves_no_file`,
  `test_backup_stops_at_once_when_the_output_folder_is_unwritable` (skipped as root).
- `test_restore_refuses_non_empty_target`, `test_restore_forces_over_non_empty`,
  `test_restore_refuses_broken_dump`, `test_restore_prints_schema_revision`,
  `test_restore_runs_timescaledb_pre_and_post_restore`,
  `test_restore_calls_post_restore_after_a_failed_restore`,
  `test_restore_force_refuses_a_timescaledb_dump_over_a_non_empty_target`,
  `test_restore_force_never_cleans_a_timescaledb_dump`,
  `test_restore_only_counts_the_extension_entry_not_the_word`,
  `test_restore_finds_timescaledb_in_a_large_toc`,
  `test_restore_refuses_a_dump_that_fails_its_checksum_file`,
  `test_restore_accepts_a_dump_that_matches_its_checksum_file`,
  `test_restore_refuses_a_missing_cache_archive_before_restoring`; the empty-target restore runs
  `pg_restore` without `--clean`, only `--force` on a plain PostgreSQL dump adds it.

Unit (`api/tests/test_helm_chart.py`): reads `values.yaml`, `templates/` and
`deploy/compose.yaml`; runs `helm lint` and `helm template` when `helm` is on `PATH`
(`pytest.mark.skipif`). Without helm on `PATH` eight Helm-gated tests are skipped while three
file checks still run (`test_chart_files_exist`, `test_database_image_matches_compose`,
`test_chart_has_no_secret_template_or_credentials`); CI does not install helm, so the render
checks run only on a machine that has it.
- Helm-gated: `test_chart_lints`, `test_chart_requires_existing_secret`,
  `test_chart_requires_an_image_tag_or_digest`, `test_chart_renders_the_default_stack`,
  `test_worker_imports_every_setting_it_may_read` (the
  worker's named Secret imports cover every `Settings` field the worker may read),
  `test_chart_renders_the_plugin_worker_when_enabled`,
  `test_chart_without_the_bundled_database_reads_the_urls_from_the_secret`,
  `test_chart_renders_the_ingress_only_when_enabled`, `test_chart_digest_wins_over_tag`.

Rehearsal (manual, recorded in `docs/runbooks/backup-and-restore.md`): PostgreSQL 16, direct
mode, as Behaviour 8 describes.

## Out of scope

- A production-ready chart: ServiceAccount, RBAC, NetworkPolicy, PodDisruptionBudget, HPA,
  backups as a CronJob or an operator — the chart is a draft for a pilot, and hardening it is
  a follow-up story.
- A restore on a fresh server: no server is available to the run; the rehearsal ran on a fresh
  database of a local PostgreSQL 16 (runbook says so). Owner work.
- Backup rotation, encryption at rest, off-site storage: the runbook names the files to copy
  and that they are plain; choosing a destination and a key is the operator's.
- Restoring `.env`, the published files, plugin folders or the Keycloak realm: the runbook
  lists them as not in a backup.
- Updates across the air gap (images only, no data migration steps beyond the api's own
  migrations).

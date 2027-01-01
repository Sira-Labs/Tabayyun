# Backup and restore

How to back up a Tabayyun install and restore it onto a fresh host (spec 053). Two scripts do
the work, one for each direction, and they have two modes: **compose** (the default: a running
compose bundle, `deploy/compose.yaml` or the `compose.yaml` of an install folder) and
**direct** (a PostgreSQL server you name with a URL, `pg_dump`/`pg_restore`/`psql` on `PATH`,
no docker).

## What is in a backup

| Piece | File | Holds | Restorable from the cache (the dump in `backup.sh`) |
|---|---|---|---|
| Database | `tabayyun-<UTC stamp>.dump` | everything of every workspace: orgs, workspaces, users, sessions, sources, series, runs, findings, corrections, reports and shares, the schema and `alembic_version` (`pg_dump -Fc`) | no |
| Parquet cache | `cache-<UTC stamp>.tar.gz` | `/data/cache`: uploaded source copies and computed series (spec 006) | yes, the cache is rebuilt by new runs |
| Checksums | `SHA256SUMS-<UTC stamp>` | sha256 of the files of that backup | — |

**Not** in a backup, and why: `.env` (the secrets: copy it yourself, never into the same
place), published Parquet files (`TABAYYUN_PUBLISH_ROOT`, written by publish targets, spec
038), plugin folders (`TABAYYUN_PLUGINS_DIR`), and the Keycloak realm (rendered from
`deploy/keycloak/render.py`; keep the command and its inputs). A Kubernetes install also has
the database in its StatefulSet's volume; the script's compose mode does not reach it
(`deploy/helm/tabayyun/README.md`).

The dump is plain (not encrypted) and holds every tenant row and the session and invite
tokens' hashes; store it like the database itself. Rotating `TABAYYUN_SESSION_SECRET` after a
restore ends all sessions and share links, as it does anywhere.

## Taking a backup

Compose install (in the folder with `compose.yaml`, or from a checkout of the repository):

```bash
deploy/backup/backup.sh --out /var/backups/tabayyun
# a checkout: deploy/backup/backup.sh --out /var/backups/tabayyun --file deploy/compose.yaml
```

- `docker compose exec -T postgres pg_dump -U tabayyun -Fc -d tabayyun` into the dump, and
  `docker compose exec -T api tar -C /data/cache -czf - .` into the cache archive (the `api`
  container must be running; `--no-cache` skips it).
- A failed `pg_dump` exits 1 and leaves no file under its final name (the `.tmp` file is
  removed by the exit trap). A failed cache archive exits 1 after the dump is already in
  place under its final name, without a checksum file.
- Each run gets its own `<UTC stamp>` (a second backup in the same second takes a `-<n>`
  suffix) and its own `SHA256SUMS-<UTC stamp>` in `--out`; earlier backups in the same folder
  stay intact and verifiable (`sha256sum -c SHA256SUMS-<stamp>`).
- The script prints the file names, their sizes and sha256.
- The script sets `umask 077`: the folder it creates, the dump and the cache archive are
  readable by their owner only (the dump is plain and holds every tenant row).

Direct mode against any PostgreSQL reachable with a URL (the rehearsal used this):

```bash
deploy/backup/backup.sh --out /var/backups/tabayyun \
  --direct postgresql://tabayyun@db.example.org:5432/tabayyun --cache-dir /data/cache
```

`postgresql+psycopg://` URLs of the settings are accepted and turned into `postgresql://`.
`--cache-dir` names the cache folder to archive (default `./data/cache`).

## Restoring onto a fresh host

1. **Prepare the host** as in `deploy/README.md` ("Run on any Docker host"): the compose
   file, an `.env` with **the same secrets as the backup's `.env`** (at least
   `POSTGRES_PASSWORD` and `TABAYYUN_APP_DB_PASSWORD`; with a different app password the
   migration step sets it again on the next start), and `TABAYYUN_TAG` of a release at least
   as new as the dump's `alembic_version`. That procedure downloads `compose.yaml` and
   `.env` only: also put `deploy/backup/restore.sh` (and `backup.sh` for later backups) on
   the host — copy the `deploy/backup/` folder from a checkout of the same release tag or from
   the old host. Do not start the stack yet: the first start migrates and would move the
   schema before the dump is in.
2. **Restore the database and the cache** into that folder:

   ```bash
   deploy/backup/restore.sh --dump /var/backups/tabayyun/tabayyun-<stamp>.dump \
     --cache /var/backups/tabayyun/cache-<stamp>.tar.gz
   ```

   In compose mode the script
   - starts `postgres` (`docker compose up -d postgres`) and waits until `pg_isready -h
     127.0.0.1` answers (TCP; on a fresh data directory the entrypoint's temporary server
     answers on the socket only, before the real one listens),
   - refuses a target that already has tables in `public` (**exit 2**, `target database is not
     empty`) unless `--force`: with `--force`, `pg_restore --clean` drops and recreates the
     objects the dump contains; objects created after the backup stay, so restore into an
     empty database for an exact copy. Without `--force` (an empty target) the restore runs
     without `--clean`: there is nothing to drop, and on a TimescaleDB database it keeps the
     extension and the pre-restore state TimescaleDB's restore sequence sets up,
   - checks that `--cache` names an existing file (**exit 1**, `cache archive not found`)
     before touching the database,
   - when `SHA256SUMS-<stamp>` sits beside a `tabayyun-<stamp>.dump` (as `backup.sh` writes
     it), verifies the dump against it (`sha256sum -c --ignore-missing`) and exits 1 with
     `checksum mismatch` before anything is restored — a truncated dump would pass
     `pg_restore --list`,
   - checks the dump with `pg_restore --list` before touching the target (**exit 1**, `dump is
     not readable`),
   - creates the `tabayyun_app` role when it is missing (`NOLOGIN NOSUPERUSER NOBYPASSRLS`, as
     migration 0004 does): the dump grants to it and a fresh cluster has no such role yet.
     Needs a connection with `CREATEROLE` or a superuser (the compose database user is a
     superuser); never `--no-acl`,
   - when the dump carries TimescaleDB (its `pg_restore --list` TOC has the `EXTENSION -
     timescaledb` entry; a source database named `tabayyun_timescaledb` in the header is not
     one) and the server offers the
     extension (the compose database image does; a failed detection query exits 1 instead of
     skipping these calls), runs `CREATE EXTENSION IF NOT EXISTS timescaledb` and
     `SELECT timescaledb_pre_restore()` before `pg_restore`, and
     `SELECT timescaledb_post_restore()` afterwards (also after a failed restore, so the
     database does not stay in the pre-restore state). A plain PostgreSQL dump onto a server
     that merely has the extension installed skips these calls; a TimescaleDB dump onto a
     server without the extension exits 1 naming it. One connection, no `pg_restore -j`, as
     TimescaleDB's restore documentation requires,
   - runs `pg_restore -U tabayyun -d tabayyun --exit-on-error` (plus `--clean --if-exists`
     only with `--force` and only for a plain PostgreSQL dump),
   - extracts the cache archive into `/data/cache` (`docker compose run --rm --no-deps -T
     --entrypoint tar api -C /data/cache -xzf -`),
   - prints `schema revision: <version_num>` (the dump's `alembic_version`),
   - starts the stack (`docker compose up -d`) and waits for the api's healthcheck
     (`tabayyun-api healthcheck`) for `WAIT_S` seconds (default 300; exit 1 on timeout).
     `--no-start` stops after the revision.
3. **Check** the result: `curl -fsS http://<host>/api/version` (through the web edge) shows
   the version, the commit, and a `schema_revision` at least the revision printed above: the
   api runs `upgrade head` on start, so an image newer than the dump migrates to its own head
   (a `0028` dump with an image at `0029` comes up at `0029`). A revision older than the
   dump's means a wrong image or a wrong dump, and the api's schema guard exits and logs
   `schema revision` when the schema is ahead of its migrations.
   Sign in and compare a few counts (series, findings, the newest run) with the source
   install. `GET /healthz` should answer `{"status": "ok", "db": "ok", ...}`.
4. **Point the clients** at the new host (DNS, `TABAYYUN_PUBLIC_URL` in `.env`), and keep the
   old install read-only until that is done.
5. **With `TABAYYUN_AUDIT_RETENTION_DAYS` set to a period (90 to 3650; not `0`, which purges
   nothing and logs no `audit.purge_done`, so this step does not apply), take no backup of
   the restored database before the next purge**: the restore brought back audit events that had been purged,
   and a dump taken now would keep them for its own life on top. Wait for
   `audit.purge_done` in the worker's log (the daily run at 03:47 UTC) without
   `audit.purge_failed`, then back up. If you must back up earlier, mark that dump and
   delete it once the purge has run. This holds for a restore over a running install too.

Restoring **over a running install** (not a fresh host) is the same command with `--force`;
take a backup first. `pg_restore --clean` drops and recreates the objects that are in the
dump (objects created after the backup stay), so **stop the application before the restore**:
`docker compose stop web api worker plugin-worker` (the plugin worker too when it runs).
Otherwise requests can reach objects the restore has just dropped. Then run the restore,
check the printed schema revision, and start the stack again
with `docker compose up -d` (or let `restore.sh` do it, without `--no-start`). For an exact
copy, restore into an empty database instead.

**A TimescaleDB dump (the compose database) cannot be restored with `--force`.** `pg_restore`
`--clean` first drops every object of the dump, the `timescaledb` extension included, and the
dump's `CREATE EXTENSION IF NOT EXISTS timescaledb` then fails in the same session
(TimescaleDB: "has already been loaded with another version … Start a new session"; with
`--exit-on-error` the target would be left empty with nothing restored). `restore.sh` answers
`--force` on a non-empty target with a TimescaleDB dump with **exit 2** and touches nothing.
To restore over such an install, empty the database first, then restore without `--force`
(the script creates the extension and calls `timescaledb_pre_restore()` itself):

```sh
docker compose stop web api worker plugin-worker
docker compose exec -T postgres psql -U tabayyun -d postgres \
  -c "DROP DATABASE tabayyun WITH (FORCE)" -c "CREATE DATABASE tabayyun"
deploy/backup/restore.sh --dump data/backups/tabayyun-<stamp>.dump
```

`DROP DATABASE … WITH (FORCE)` needs PostgreSQL 13 or later (the pinned image is 17). The
dump's `alembic_version` is what defines the schema afterwards.

## Retention

Nothing is rotated by the scripts. Keep the last backup of the day and the last of the month
somewhere off the host; the dump is the one that matters, the cache archive is optional. A
`pg_dump` taken while the stack runs is consistent (one snapshot).

The dump holds the audit log as it was. With `TABAYYUN_AUDIT_RETENTION_DAYS` set (spec 094)
the worker removes audit events older than that period from the database, not from your
backups: an event stays readable in every dump taken before its purge. A dump holds events
up to the full period old on the day it was taken, so an event can outlive its period by as
long as you keep the dump: count retention, a day between two purges and the life of a dump
when you state how long audit events are kept (or keep dumps longer on purpose, as the archive the product does not
make). After a restore of an older dump the purged events are back; the worker's next daily
run removes them again only if the period is still set (with `0` nothing is purged), they
are older than the period as it is set now (a period lengthened since keeps them until
then) and that run succeeds (`audit.purge_done` in the worker's log). Until then take no new
dump (step 5 of the restore above).

## The rehearsal (18 Dec 2026)

Performed while writing spec 053, on the local PostgreSQL 16.2 (pgserver), **direct mode**,
against the migrations of this commit:

- a fresh database migrated to head (`0029`), with rows it made itself (a default workspace, a
  bootstrap user) plus an inserted org "Stadtwerke Nord", a workspace "Netz Ost" and a
  membership: 49 tables in `public`, 9 rows;
- `backup.sh --out … --direct … --cache-dir …`: dump 237 829 bytes, cache archive 247 bytes
  (a folder with two small files), its `SHA256SUMS-<stamp>` verified;
- `restore.sh --dump … --direct …` on that same non-empty database answered **exit 2**
  (`target database is not empty (49 tables in public)`) and did not touch it;
- `restore.sh --dump … --cache … --direct` into a fresh database: exit 0, `schema revision:
  0029`, all 49 tables and 9 rows equal (no mismatching table), `alembic_version` `0029`, the
  org/workspace row `Stadtwerke Nord / Netz Ost` there, the cache folder's files equal in
  name and bytes.

**Not rehearsed:** a fresh server (none is available to the run; the rehearsal ran on one
local server and two fresh databases), docker compose mode (no docker daemon on the run's
host; the script's commands are tested with a shim in `api/tests/test_deploy_scripts.py`), a
restore into a TimescaleDB database (the rehearsal server is plain PostgreSQL 16: the
`timescaledb_pre_restore()`/`post_restore()` calls and hypertables were not exercised, only
their order in the shim tests), a real `.env`, the Keycloak realm, published files, plugins,
and an upgrade of the schema after the restore. Those are owner work on a real host.

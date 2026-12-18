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
| Checksums | `SHA256SUMS` | sha256 of the files of that backup | — |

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
- A failure of either command exits 1 and leaves no file under its final name (a `.tmp` file
  is removed by the exit trap).
- The script prints the file names, their sizes and sha256, and writes `SHA256SUMS` into
  `--out`. Use a fresh folder per backup or copy `SHA256SUMS` away: the next backup into the
  same folder replaces it.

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
   as new as the dump's `alembic_version`. Do not start the stack yet: the first start
   migrates and would move the schema before the dump is in.
2. **Restore the database and the cache** into that folder:

   ```bash
   deploy/backup/restore.sh --dump /var/backups/tabayyun/tabayyun-<stamp>.dump \
     --cache /var/backups/tabayyun/cache-<stamp>.tar.gz
   ```

   In compose mode the script
   - starts `postgres` (`docker compose up -d postgres`) and waits until `pg_isready`,
   - refuses a target that already has tables in `public` (**exit 2**, `target database is not
     empty`) unless `--force`: restoring replaces the schema and every row,
   - checks the dump with `pg_restore --list` before touching the target (**exit 1**, `dump is
     not readable`),
   - runs `pg_restore -U tabayyun -d tabayyun --clean --if-exists --exit-on-error`,
   - extracts the cache archive into `/data/cache` (`docker compose run --rm --no-deps -T
     --entrypoint tar api -C /data/cache -xzf -`),
   - prints `schema revision: <version_num>` (the dump's `alembic_version`),
   - starts the stack (`docker compose up -d`) and waits for the api's healthcheck
     (`tabayyun-api healthcheck`) for `WAIT_S` seconds (default 300; exit 1 on timeout).
     `--no-start` stops after the revision.
3. **Check** the result: `curl -fsS http://<host>/api/version` (through the web edge) shows
   the version, the commit, and `schema_revision` equal to the revision printed above; the
   api refuses to serve when the schema revision differs from its migrations, so a wrong
   image or a wrong dump shows up as a container that exits and logs `schema revision`.
   Sign in and compare a few counts (series, findings, the newest run) with the source
   install. `GET /healthz` should answer `{"status": "ok", "db": "ok", ...}`.
4. **Point the clients** at the new host (DNS, `TABAYYUN_PUBLIC_URL` in `.env`), and keep the
   old install read-only until that is done.

Restoring **over a running install** (not a fresh host) is the same command with `--force`;
take a backup first. The api keeps serving old rows during the restore; stop `web`, `api`
and `worker` first (`docker compose stop web api worker`) if that matters, then
`docker compose up -d` afterwards.

## Retention

Nothing is rotated by the scripts. Keep the last backup of the day and the last of the month
somewhere off the host; the dump is the one that matters, the cache archive is optional. A
`pg_dump` taken while the stack runs is consistent (one snapshot).

## The rehearsal (18 Dec 2026)

Performed while writing spec 053, on the local PostgreSQL 16.2 (pgserver), **direct mode**,
against the migrations of this commit:

- a fresh database migrated to head (`0029`), with rows it made itself (a default workspace, a
  bootstrap user) plus an inserted org "Stadtwerke Nord", a workspace "Netz Ost" and a
  membership: 49 tables in `public`, 9 rows;
- `backup.sh --out … --direct … --cache-dir …`: dump 237 832 bytes, cache archive 251 bytes
  (a folder with two small files), `SHA256SUMS` verified;
- `restore.sh --dump … --direct …` on that same non-empty database answered **exit 2**
  (`target database is not empty (49 tables in public)`) and did not touch it;
- `restore.sh --dump … --cache … --direct` into a fresh database: exit 0, `schema revision:
  0029`, all 49 tables and 9 rows equal (no mismatching table), `alembic_version` `0029`, the
  org/workspace row `Stadtwerke Nord / Netz Ost` there, the cache folder's files equal in
  name and bytes.

**Not rehearsed:** a fresh server (none is available to the run; the rehearsal ran on one
local server and two fresh databases), docker compose mode (no docker daemon on the run's
host; the script's commands are tested with a shim in `api/tests/test_deploy_scripts.py`), a
real `.env`, the Keycloak realm, published files, plugins, and an upgrade of the schema after
the restore. Those are owner work on a real host.

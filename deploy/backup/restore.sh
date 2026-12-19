#!/usr/bin/env bash
# Restore a Tabayyun backup (spec 053) onto an empty database, or over a non-empty one with
# --force. Compose mode (default) uses the stack's postgres and api containers; --direct uses
# pg_restore and psql on PATH. After restoring it prints the schema revision and, unless
# --no-start, starts the stack and waits for the api's healthcheck.
set -euo pipefail

DOCKER=${DOCKER:-docker}
WAIT_S=${WAIT_S:-300}
POLL_S=${POLL_S:-2}

usage() {
  echo "usage: restore.sh --dump <file> [--cache <file>] [--direct <postgresql://...>] [--cache-dir <dir>] [--force] [--no-start] [--file <compose file>]" >&2
  exit 2
}

dump=""
cache=""
direct=""
cache_dir="./data/cache"
force=0
start=1
file=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dump) [ $# -ge 2 ] || usage; dump=$2; shift 2 ;;
    --cache) [ $# -ge 2 ] || usage; cache=$2; shift 2 ;;
    --direct) [ $# -ge 2 ] || usage; direct=$2; shift 2 ;;
    --cache-dir) [ $# -ge 2 ] || usage; cache_dir=$2; shift 2 ;;
    --force) force=1; shift ;;
    --no-start) start=0; shift ;;
    --file) [ $# -ge 2 ] || usage; file=$2; shift 2 ;;
    -h|--help) usage ;;
    *) echo "unknown argument: $1" >&2; usage ;;
  esac
done
[ -n "$dump" ] || usage
if [ ! -f "$dump" ]; then
  echo "dump not found: $dump" >&2
  exit 1
fi
if [ -n "$cache" ] && [ ! -f "$cache" ]; then
  echo "cache archive not found: $cache" >&2
  exit 1
fi
# backup.sh writes a SHA256SUMS-<stamp> next to the dump: when it sits beside the dump, the
# dump must match it before anything is restored (a truncated dump passes pg_restore --list).
dump_dir=$(dirname "$dump")
dump_name=$(basename "$dump")
sums=""
case "$dump_name" in
  tabayyun-*.dump) sums="$dump_dir/SHA256SUMS-${dump_name#tabayyun-}"; sums="${sums%.dump}" ;;
esac
if [ -n "$sums" ] && [ -f "$sums" ]; then
  if ! (cd "$dump_dir" && sha256sum -c --ignore-missing "$(basename "$sums")" >/dev/null 2>&1); then
    echo "checksum mismatch: $dump does not match $(basename "$sums")" >&2
    exit 1
  fi
fi

pg_url=""
compose=("$DOCKER" compose)
if [ -n "$direct" ]; then
  pg_url=${direct/postgresql+psycopg:\/\//postgresql://}
else
  if [ -z "$file" ]; then
    for candidate in compose.yaml deploy/compose.yaml; do
      if [ -f "$candidate" ]; then file=$candidate; break; fi
    done
  fi
  [ -n "$file" ] && compose+=(-f "$file")
  if ! "${compose[@]}" up -d postgres; then
    echo "could not start postgres" >&2
    exit 1
  fi
  deadline=$(($(date +%s) + WAIT_S))
  # TCP first: on a fresh data directory the entrypoint's temporary server answers on the
  # socket only, before the real one listens.
  while ! "${compose[@]}" exec -T postgres pg_isready -h 127.0.0.1 -U tabayyun >/dev/null 2>&1; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "postgres did not become ready within ${WAIT_S}s" >&2
      exit 1
    fi
    sleep "$POLL_S"
  done
fi

# psql on the target: --direct uses psql on PATH, compose mode the postgres container.
run_psql() {
  if [ -n "$direct" ]; then
    psql "$pg_url" -v ON_ERROR_STOP=1 -tAc "$1"
  else
    "${compose[@]}" exec -T postgres psql -U tabayyun -v ON_ERROR_STOP=1 -d tabayyun -tAc "$1"
  fi
}

tables_sql="select count(*) from information_schema.tables where table_schema = 'public'"
if ! tables=$(run_psql "$tables_sql" | tr -d '[:space:]'); then
  echo "cannot query the target database" >&2
  exit 1
fi
if [ "${tables:-0}" != "0" ] && [ "$force" = 0 ]; then
  echo "target database is not empty ($tables tables in public); restore with --force to replace the objects of the dump (plain PostgreSQL only: a TimescaleDB dump must go into an empty database; objects that are not in the dump stay either way, restore into an empty database for an exact copy)" >&2
  exit 2
fi

if [ -n "$direct" ]; then
  if ! toc=$(pg_restore --list "$dump" 2>/dev/null); then
    echo "dump is not readable: $dump" >&2
    exit 1
  fi
else
  if ! toc=$("${compose[@]}" exec -T postgres pg_restore --list < "$dump" 2>/dev/null); then
    echo "dump is not readable: $dump" >&2
    exit 1
  fi
fi

# A fresh cluster has no `tabayyun_app` role until migration 0004 creates it, but the dump
# grants to it: make the role before restoring (idempotent; never --no-acl). Creating a role
# needs CREATEROLE or a superuser (the compose database user is a superuser).
ensure_role_sql="DO \$\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'tabayyun_app') THEN CREATE ROLE tabayyun_app NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END \$\$;"
if ! run_psql "$ensure_role_sql" >/dev/null; then
  echo "cannot create the tabayyun_app role: creating a role needs CREATEROLE or superuser" >&2
  exit 1
fi

# TimescaleDB (the compose database): stop its background workers before the restore and
# return the database to normal operation afterwards, as its documentation prescribes. Plain
# PostgreSQL has no extension: nothing to call. Having the extension installed on the target
# is not enough; the dump itself must carry it (a plain dump restored onto a server that has
# TimescaleDB installed must not call CREATE EXTENSION). One connection, no pg_restore -j.
timescale=0
avail=""
if ! avail=$(run_psql "select count(*) from pg_available_extensions where name = 'timescaledb'" | tr -d '[:space:]'); then
  echo "cannot query whether TimescaleDB is available" >&2
  exit 1
fi
dump_uses_timescale=0
# The extension's own TOC entry: the TOC header names the source database (`; dbname: ...`),
# which may hold the word (a plain dump of `tabayyun_timescaledb`), and a table or function
# name is no extension either. A here-string, not a pipe: `grep -q` exits at the first match,
# `printf` would get SIGPIPE on a large TOC, and with `pipefail` that reads as "no match"
# (review of #164).
if grep -qiE '^[0-9]+;[[:space:]]+[0-9]+[[:space:]]+[0-9]+[[:space:]]+EXTENSION[[:space:]]+-[[:space:]]+timescaledb([[:space:]]|$)' <<< "$toc"; then
  dump_uses_timescale=1
fi
if [ "$dump_uses_timescale" = 1 ] && [ "$avail" != "1" ]; then
  echo "the dump uses TimescaleDB, but the target offers no timescaledb extension" >&2
  exit 1
fi
# `--clean` would drop every object of the dump first, including `DROP EXTENSION timescaledb`,
# and the dump's `CREATE EXTENSION IF NOT EXISTS timescaledb` then fails in the same session
# ("has already been loaded with another version ... Start a new session"; with
# `--exit-on-error` the target is emptied and nothing restored, and post_restore fails too).
# Upstream's answer is that `--clean` is not supported: a TimescaleDB dump goes into an empty
# database, also with --force.
if [ "$force" = 1 ] && [ "$dump_uses_timescale" = 1 ] && [ "${tables:-0}" != "0" ]; then
  echo "the dump uses TimescaleDB and the target is not empty: restore into an empty database instead (stop the stack, drop and recreate the database, then run the restore without --force)" >&2
  exit 2
fi
if [ "$dump_uses_timescale" = 1 ] && [ "$avail" = 1 ]; then
  timescale=1
  if ! run_psql "CREATE EXTENSION IF NOT EXISTS timescaledb" >/dev/null \
    || ! run_psql "SELECT timescaledb_pre_restore()" >/dev/null; then
    echo "TimescaleDB pre-restore failed" >&2
    exit 1
  fi
fi

# `--clean --if-exists` only with --force and never for a TimescaleDB dump: an empty target
# has nothing to drop, and on a TimescaleDB database the extension entry would be dropped and
# recreated inside the same restore session (see above).
clean_args=()
if [ "$force" = 1 ] && [ "$dump_uses_timescale" = 0 ]; then clean_args=(--clean --if-exists); fi
restored=0
if [ -n "$direct" ]; then
  if pg_restore ${clean_args[@]+"${clean_args[@]}"} --exit-on-error -d "$pg_url" "$dump"; then restored=1; fi
else
  if "${compose[@]}" exec -T postgres pg_restore -U tabayyun -d tabayyun ${clean_args[@]+"${clean_args[@]}"} --exit-on-error < "$dump"; then
    restored=1
  fi
fi
if [ "$timescale" = 1 ]; then
  if ! run_psql "SELECT timescaledb_post_restore()" >/dev/null; then
    echo "TimescaleDB post-restore failed: the database may stay in the pre-restore state" >&2
    exit 1
  fi
fi
if [ "$restored" != 1 ]; then
  echo "pg_restore failed" >&2
  exit 1
fi

if [ -n "$cache" ]; then
  if [ -n "$direct" ]; then
    mkdir -p "$cache_dir"
    if ! tar -C "$cache_dir" -xzf "$cache"; then
      echo "cache restore failed" >&2
      exit 1
    fi
  else
    if ! "${compose[@]}" run --rm --no-deps -T --entrypoint tar api -C /data/cache -xzf - < "$cache"; then
      echo "cache restore failed" >&2
      exit 1
    fi
  fi
fi

rev=""
if [ -n "$direct" ]; then
  rev=$(psql "$pg_url" -tAc "select version_num from alembic_version" 2>/dev/null | tr -d '[:space:]' || true)
else
  rev=$("${compose[@]}" exec -T postgres psql -U tabayyun -d tabayyun -tAc "select version_num from alembic_version" 2>/dev/null | tr -d '[:space:]' || true)
fi
echo "schema revision: ${rev:-none}"

if [ "$start" = 1 ] && [ -z "$direct" ]; then
  "${compose[@]}" up -d
  deadline=$(($(date +%s) + WAIT_S))
  while :; do
    if "${compose[@]}" exec -T api tabayyun-api healthcheck >/dev/null 2>&1; then
      echo "tabayyun is up"
      exit 0
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "api did not become healthy within ${WAIT_S}s" >&2
      exit 1
    fi
    sleep "$POLL_S"
  done
fi

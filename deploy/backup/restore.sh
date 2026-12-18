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
  while ! "${compose[@]}" exec -T postgres pg_isready -U tabayyun >/dev/null 2>&1; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "postgres did not become ready within ${WAIT_S}s" >&2
      exit 1
    fi
    sleep "$POLL_S"
  done
fi

tables_sql="select count(*) from information_schema.tables where table_schema = 'public'"
if [ -n "$direct" ]; then
  if ! tables=$(psql "$pg_url" -tAc "$tables_sql" | tr -d '[:space:]'); then
    echo "cannot query the target database" >&2
    exit 1
  fi
else
  if ! tables=$("${compose[@]}" exec -T postgres psql -U tabayyun -d tabayyun -tAc "$tables_sql" | tr -d '[:space:]'); then
    echo "cannot query the target database" >&2
    exit 1
  fi
fi
if [ "${tables:-0}" != "0" ] && [ "$force" = 0 ]; then
  echo "target database is not empty ($tables tables in public); restore with --force to replace it" >&2
  exit 2
fi

if [ -n "$direct" ]; then
  if ! pg_restore --list "$dump" >/dev/null 2>&1; then
    echo "dump is not readable: $dump" >&2
    exit 1
  fi
  if ! pg_restore --clean --if-exists --exit-on-error -d "$pg_url" "$dump"; then
    echo "pg_restore failed" >&2
    exit 1
  fi
else
  if ! "${compose[@]}" exec -T postgres pg_restore --list < "$dump" >/dev/null 2>&1; then
    echo "dump is not readable: $dump" >&2
    exit 1
  fi
  if ! "${compose[@]}" exec -T postgres pg_restore -U tabayyun -d tabayyun --clean --if-exists --exit-on-error < "$dump"; then
    echo "pg_restore failed" >&2
    exit 1
  fi
fi

if [ -n "$cache" ]; then
  if [ ! -f "$cache" ]; then
    echo "cache archive not found: $cache" >&2
    exit 1
  fi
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

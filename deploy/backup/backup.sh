#!/usr/bin/env bash
# Back up Tabayyun (spec 053): the Postgres dump (custom format, all tenant data, the schema
# and alembic_version) and the Parquet cache archive (copies, rebuildable), with SHA256SUMS.
# Compose mode (default) works on a running compose stack; --direct uses pg_dump on PATH.
set -euo pipefail
# The dump is plain and holds every tenant row: only the owner may read it (also the cache).
umask 077

DOCKER=${DOCKER:-docker}

usage() {
  echo "usage: backup.sh --out <dir> [--no-cache] [--direct <postgresql://...>] [--cache-dir <dir>] [--file <compose file>]" >&2
  exit 2
}

out=""
no_cache=0
direct=""
cache_dir="./data/cache"
file=""
while [ $# -gt 0 ]; do
  case "$1" in
    --out) [ $# -ge 2 ] || usage; out=$2; shift 2 ;;
    --no-cache) no_cache=1; shift ;;
    --direct) [ $# -ge 2 ] || usage; direct=$2; shift 2 ;;
    --cache-dir) [ $# -ge 2 ] || usage; cache_dir=$2; shift 2 ;;
    --file) [ $# -ge 2 ] || usage; file=$2; shift 2 ;;
    -h|--help) usage ;;
    *) echo "unknown argument: $1" >&2; usage ;;
  esac
done
[ -n "$out" ] || usage
mkdir -p "$out"

# One backup per name: a second run in the same second gets a suffix instead of overwriting.
# The stamp is reserved atomically with a directory, so two concurrent runs cannot pick the
# same one and write into the same temporary files. Only a reservation that exists is a
# taken stamp; any other mkdir failure (an unwritable --out, a full disk) would fail for every
# suffix, so it ends the run instead of spinning.
base=$(date -u +%Y%m%dT%H%M%SZ)
n=0
while :; do
  if [ "$n" = 0 ]; then stamp=$base; else stamp="$base-$n"; fi
  reserve="$out/.reserve-$stamp"
  if ! mkdir "$reserve" 2>/dev/null; then
    if [ ! -e "$reserve" ]; then
      echo "cannot write to $out (could not create $reserve)" >&2
      exit 1
    fi
    if [ "$n" -ge 100 ]; then
      echo "no free backup name in $out after 100 tries" >&2
      exit 1
    fi
    n=$((n + 1))
    continue
  fi
  if [ -e "$out/tabayyun-$stamp.dump" ] || [ -e "$out/cache-$stamp.tar.gz" ] || [ -e "$out/SHA256SUMS-$stamp" ]; then
    rmdir "$reserve"
    n=$((n + 1))
    continue
  fi
  break
done
dump="$out/tabayyun-$stamp.dump"
cache_file="$out/cache-$stamp.tar.gz"
# Each backup has its own checksum file so an earlier backup in the same folder stays verifiable.
sums="$out/SHA256SUMS-$stamp"
tmp="$dump.tmp"
ctmp="$cache_file.tmp"
stmp="$sums.tmp"
trap 'rm -f "$tmp" "$ctmp" "$stmp"; rmdir "$reserve" 2>/dev/null || true' EXIT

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
fi

if [ -n "$direct" ]; then
  if ! pg_dump -Fc -f "$tmp" "$pg_url"; then
    echo "pg_dump failed" >&2
    exit 1
  fi
else
  if ! "${compose[@]}" exec -T postgres pg_dump -U tabayyun -Fc -d tabayyun > "$tmp"; then
    echo "pg_dump failed" >&2
    exit 1
  fi
fi
mv "$tmp" "$dump"
written=("$dump")

if [ "$no_cache" = 0 ]; then
  if [ -n "$direct" ]; then
    if [ ! -d "$cache_dir" ]; then
      echo "cache directory not found: $cache_dir (use --no-cache to skip it)" >&2
      exit 1
    fi
    if ! tar -C "$cache_dir" -czf "$ctmp" .; then
      echo "cache archive failed (use --no-cache to skip it)" >&2
      exit 1
    fi
  else
    if ! "${compose[@]}" exec -T api tar -C /data/cache -czf - . > "$ctmp"; then
      echo "cache archive failed (use --no-cache to skip it)" >&2
      exit 1
    fi
  fi
  mv "$ctmp" "$cache_file"
  written+=("$cache_file")
fi

(
  cd "$out"
  sha256sum "$(basename "$dump")" > "$(basename "$stmp")"
  for f in "${written[@]:1}"; do sha256sum "$(basename "$f")" >> "$(basename "$stmp")"; done
  mv "$(basename "$stmp")" "$(basename "$sums")"
)

for f in "${written[@]}"; do
  name=$(basename "$f")
  sum=$(sha256sum "$f" | cut -d' ' -f1)
  size=$(stat -c %s "$f")
  printf '%s  %s bytes  sha256 %s\n' "$name" "$size" "$sum"
done
echo "$(basename "$sums") written in $out"

#!/usr/bin/env bash
# Build the air-gap bundle of Tabayyun (spec 053): the three images, the compose file, the env
# example, install.sh, the image manifest and their checksums. Run on a host with a network
# and docker; deploy/airgap/install.sh runs on the target host without one.
set -euo pipefail

DOCKER=${DOCKER:-docker}
ZSTD=${ZSTD:-zstd}

usage() {
  echo "usage: bundle.sh --tag <version|sha-short> --out <dir>" >&2
  exit 2
}

tag=""
out=""
while [ $# -gt 0 ]; do
  case "$1" in
    --tag) [ $# -ge 2 ] || usage; tag=$2; shift 2 ;;
    --out) [ $# -ge 2 ] || usage; out=$2; shift 2 ;;
    -h|--help) usage ;;
    *) echo "unknown argument: $1" >&2; usage ;;
  esac
done
[ -n "$tag" ] && [ -n "$out" ] || usage

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$here/../.." && pwd)

api=${TABAYYUN_API_IMAGE:-ghcr.io/sira-labs/tabayyun-api:$tag}
web=${TABAYYUN_WEB_IMAGE:-ghcr.io/sira-labs/tabayyun-web:$tag}
# The database image is pinned in the compose bundle; read it there so one file holds the
# digest (a test keeps the chart's copy equal to it).
db=$(sed -n 's/^[[:space:]]*image:[[:space:]]*\(timescale\/timescaledb:[^[:space:]]*\)[[:space:]]*$/\1/p' \
  "$root/deploy/compose.yaml" | head -n 1)
if [ -z "$db" ]; then
  echo "no timescale/timescaledb image in $root/deploy/compose.yaml" >&2
  exit 1
fi

mkdir -p "$out"
rm -f "$out/tabayyun-images.tar.zst" "$out/manifest.txt" "$out/SHA256SUMS"

for image in "$api" "$web" "$db"; do
  if ! "$DOCKER" pull "$image" >/dev/null; then
    echo "pull failed: $image" >&2
    exit 1
  fi
done

# One line per image: the reference, the registry digest it was pulled by and its image id.
# The id (the config digest) survives docker save and load; install.sh compares it.
manifest="$out/manifest.txt"
: > "$manifest"
for image in "$api" "$web" "$db"; do
  id=$("$DOCKER" image inspect --format '{{.Id}}' "$image")
  digest=$("$DOCKER" image inspect --format '{{if .RepoDigests}}{{index .RepoDigests 0}}{{end}}' "$image")
  digest=${digest#*@}
  if [ -z "$id" ]; then
    echo "no image id for $image" >&2
    exit 1
  fi
  if [ -z "$digest" ]; then
    echo "no repository digest for $image (was it pulled from a registry?)" >&2
    exit 1
  fi
  printf '%s %s %s\n' "$image" "$digest" "$id" >> "$manifest"
done

"$DOCKER" save "$api" "$web" "$db" | "$ZSTD" -T0 -3 -q -o "$out/tabayyun-images.tar.zst"

cp "$root/deploy/compose.yaml" "$out/compose.yaml"
cp "$root/deploy/.env.example" "$out/.env.example"
cp "$here/install.sh" "$out/install.sh"
chmod +x "$out/install.sh"

( cd "$out" && sha256sum compose.yaml .env.example install.sh manifest.txt tabayyun-images.tar.zst \
    > SHA256SUMS && sha256sum -c SHA256SUMS >/dev/null )

echo "bundle in $out"
sed 's/^/  /' "$manifest"
ls -l "$out/tabayyun-images.tar.zst" | awk '{print "  archive " $9 " (" $5 " bytes)"}'
echo "next: copy the folder to the target host and run install.sh --dir <dir>"

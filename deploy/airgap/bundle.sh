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
# The references the bundle installs with: the compose file selects these (TABAYYUN_TAG), so a
# mirror is only where the connected host pulls from and the images get the canonical names.
api_ref=ghcr.io/sira-labs/tabayyun-api:$tag
web_ref=ghcr.io/sira-labs/tabayyun-web:$tag
# The database image is pinned in the compose bundle; read it there so one file holds the
# digest (a test keeps the chart's copy equal to it). docker cannot tag a digest reference,
# so the bundle carries the tag of that image (db_ref) and rewrites the compose copy to it;
# the pinned digest stays in manifest.txt and the image id is checked on the target.
db=$(sed -n 's/^[[:space:]]*image:[[:space:]]*\(timescale\/timescaledb:[^[:space:]]*\)[[:space:]]*$/\1/p' \
  "$root/deploy/compose.yaml" | head -n 1)
if [ -z "$db" ]; then
  echo "no timescale/timescaledb image in $root/deploy/compose.yaml" >&2
  exit 1
fi
db_ref=${db%@*}

mkdir -p "$out"
# The previous archive, manifest and sums stay until the new bundle is complete: build it in
# a staging folder next to them and move the files in only at the end. That also lets zstd
# create a fresh archive (it refuses to overwrite one) and leaves an existing bundle valid
# when a pull or the archive step fails.
stage=$(mktemp -d "$out/.bundle-stage.XXXXXX")
cleanup() {
  rm -f "$stage"/* 2>/dev/null || true
  rmdir "$stage" 2>/dev/null || true
}
trap cleanup EXIT

# Pull where the operator says; tag the canonical reference so the compose file on the target
# finds the image under the name it selects.
pull_and_name() {
  src=$1
  dst=$2
  if ! "$DOCKER" pull "$src" >/dev/null; then
    echo "pull failed: $src" >&2
    exit 1
  fi
  if [ "$src" != "$dst" ]; then
    if ! "$DOCKER" tag "$src" "$dst"; then
      echo "could not tag $src as $dst" >&2
      exit 1
    fi
  fi
}
pull_and_name "$api" "$api_ref"
pull_and_name "$web" "$web_ref"
pull_and_name "$db" "$db_ref"

# One line per image: the installed reference, the registry digest it was pulled by and its
# image id. The id (the config digest) survives docker save and load; install.sh compares it.
manifest="$stage/manifest.txt"
: > "$manifest"
for image in "$api_ref" "$web_ref" "$db_ref"; do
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

"$DOCKER" save "$api_ref" "$web_ref" "$db_ref" | "$ZSTD" -T0 -3 -q -o "$stage/tabayyun-images.tar.zst"

sed "s|^\([[:space:]]*image:[[:space:]]*\)${db}[[:space:]]*\$|\1$db_ref|" \
  "$root/deploy/compose.yaml" > "$stage/compose.yaml"
if ! grep -q "image: $db_ref\$" "$stage/compose.yaml"; then
  echo "could not rewrite the database image in compose.yaml" >&2
  exit 1
fi
cp "$root/deploy/.env.example" "$stage/.env.example"
cp "$here/install.sh" "$stage/install.sh"
chmod +x "$stage/install.sh"

( cd "$stage" && sha256sum compose.yaml .env.example install.sh manifest.txt tabayyun-images.tar.zst \
    > SHA256SUMS && sha256sum -c SHA256SUMS >/dev/null )

# Publish: replace the bundle files, the checksum file last.
for name in manifest.txt tabayyun-images.tar.zst compose.yaml .env.example install.sh SHA256SUMS; do
  mv "$stage/$name" "$out/$name"
done
rmdir "$stage"
trap - EXIT

echo "bundle in $out"
sed 's/^/  /' "$out/manifest.txt"
echo "  archive tabayyun-images.tar.zst ($(stat -c %s "$out/tabayyun-images.tar.zst") bytes)"
echo "next: copy the folder to the target host and run install.sh --dir <dir>"

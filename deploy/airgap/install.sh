#!/usr/bin/env bash
# Install Tabayyun from an air-gap bundle (spec 053). Run on the target host, in the bundle
# folder or with --dir. Verifies the checksums, loads the images, checks their image ids
# against manifest.txt, then starts the compose stack and waits for the api's healthcheck.
set -euo pipefail

DOCKER=${DOCKER:-docker}
ZSTD=${ZSTD:-zstd}
WAIT_S=${WAIT_S:-300}
POLL_S=${POLL_S:-2}

usage() {
  echo "usage: install.sh [--dir <dir>] [--check] [--load-only] [--no-start]" >&2
  exit 2
}

dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
mode=install
start=1
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) [ $# -ge 2 ] || usage; dir=$2; shift 2 ;;
    --check) mode=check; shift ;;
    --load-only) mode=load; shift ;;
    --no-start) start=0; shift ;;
    -h|--help) usage ;;
    *) echo "unknown argument: $1" >&2; usage ;;
  esac
done
cd "$dir"

for file in SHA256SUMS manifest.txt tabayyun-images.tar.zst compose.yaml .env.example; do
  if [ ! -f "$file" ]; then
    echo "missing $file in $dir" >&2
    exit 1
  fi
done

# Every file of the bundle must be listed: a truncated SHA256SUMS must not pass.
for file in manifest.txt tabayyun-images.tar.zst compose.yaml .env.example install.sh; do
  if ! grep -Eq "  (\./)?$file\$" SHA256SUMS; then
    echo "SHA256SUMS does not list $file" >&2
    exit 1
  fi
done
if ! checked=$(sha256sum -c --strict SHA256SUMS 2>/dev/null); then
  failed=$(printf '%s\n' "$checked" | grep -v ': OK$' | sed 's/: FAILED.*$//' | tr '\n' ' ' || true)
  echo "checksum mismatch: ${failed:-SHA256SUMS is not well formed}" >&2
  exit 1
fi
echo "checksums ok"
if [ "$mode" = check ]; then
  exit 0
fi

# Compose selects its images from TABAYYUN_TAG in .env: a copied old .env or the template's
# `latest` would ask for an image the bundle does not carry. Fail before loading. Compose's
# dotenv syntax allows surrounding quotes and a trailing ` # comment` on the value.
env_value() {
  local line value
  line=$(grep -E "^[[:space:]]*$1=" .env | tail -n 1 || true)
  [ -n "$line" ] || return 0
  value=${line#*=}
  value=${value%$'\r'}
  # Leading blanks belong to the syntax, not to the value.
  while [[ "$value" == [[:space:]]* ]]; do value=${value#?}; done
  case "$value" in
    \"*) value=${value#\"}; value=${value%%\"*} ;;
    \'*) value=${value#\'}; value=${value%%\'*} ;;
    *) value=$(printf '%s' "$value" | sed -E 's/[[:space:]]+#.*$//; s/[[:space:]]+$//') ;;
  esac
  printf '%s' "$value"
}
if [ -f .env ]; then
  env_tag=$(env_value TABAYYUN_TAG)
  manifest_tag=$(head -n 1 manifest.txt | awk '{print $1}' | sed 's/^.*://')
  # A value Compose interpolates (`${RELEASE_TAG}`) is not compared as text: the resolved
  # check below compares what Compose actually selects (review of #164).
  case "$env_tag" in
    ""|*'$'*|"$manifest_tag") ;;
    *)
      echo ".env selects TABAYYUN_TAG=$env_tag, but the bundle carries $manifest_tag; set TABAYYUN_TAG=$manifest_tag in .env" >&2
      exit 1
      ;;
  esac
  # compose.yaml prefers TABAYYUN_API_IMAGE / TABAYYUN_WEB_IMAGE over the tag (promote-style
  # installs set them): a value that is not the bundle's reference asks compose for an image
  # the bundle does not carry, and `up -d` would try to pull it with no network.
  manifest_api=$(sed -n 1p manifest.txt | awk '{print $1}')
  manifest_web=$(sed -n 2p manifest.txt | awk '{print $1}')
  for pair in "TABAYYUN_API_IMAGE:$manifest_api" "TABAYYUN_WEB_IMAGE:$manifest_web"; do
    var=${pair%%:*}
    want=${pair#*:}
    got=$(env_value "$var")
    case "$got" in
      ""|*'$'*) ;;
      "$want") ;;
      *)
        echo ".env sets $var=$got, but the bundle carries $want; remove it or set it to $want" >&2
        exit 1
        ;;
    esac
  done
fi

# Compose gives exported shell variables precedence over .env and interpolates ${...} inside
# it, so the text checks above cannot say which images Compose selects. Ask Compose for the
# image references it resolves and require exactly the bundle's (review of #164). Compose
# prints one reference per service, so a bundled image appears as often as services use it:
# the references are compared as a set.
if ! resolved=$("$DOCKER" compose -f compose.yaml config --images 2>/dev/null); then
  echo "could not resolve the compose images; check compose.yaml and TABAYYUN_TAG" >&2
  exit 1
fi
want_refs=$(awk '{print $1}' manifest.txt | sort -u)
got_refs=$(printf '%s\n' "$resolved" | sed '/^[[:space:]]*$/d' | sort -u)
if [ "$got_refs" != "$want_refs" ]; then
  echo "compose resolves images other than the bundle's: $(printf '%s' "$got_refs" | tr '\n' ' ')" >&2
  echo "the bundle carries: $(printf '%s' "$want_refs" | tr '\n' ' ')" >&2
  exit 1
fi

if ! "$ZSTD" -dc tabayyun-images.tar.zst | "$DOCKER" load >/dev/null; then
  echo "docker load failed" >&2
  exit 1
fi

# Every image of the manifest must be there with the image id recorded when the bundle was
# built. docker load can lose a digest-only reference; tag it from the id in that case.
while read -r ref digest id; do
  [ -n "$ref" ] || continue
  got=$("$DOCKER" image inspect --format '{{.Id}}' "$ref" 2>/dev/null || true)
  if [ -z "$got" ]; then
    "$DOCKER" tag "$id" "$ref" >/dev/null 2>&1 || true
    got=$("$DOCKER" image inspect --format '{{.Id}}' "$ref" 2>/dev/null || true)
  fi
  if [ -z "$got" ]; then
    echo "image missing after load: $ref (want $id, digest $digest)" >&2
    exit 1
  fi
  if [ "$got" != "$id" ]; then
    echo "image $ref has id $got, manifest says $id" >&2
    exit 1
  fi
done < manifest.txt
echo "images loaded"

if [ "$mode" = load ]; then
  exit 0
fi
if [ "$start" = 0 ]; then
  echo "not starting: run docker compose -f compose.yaml up -d in $dir"
  exit 0
fi

"$DOCKER" compose -f compose.yaml up -d

deadline=$(($(date +%s) + WAIT_S))
while :; do
  if "$DOCKER" compose -f compose.yaml exec -T api tabayyun-api healthcheck >/dev/null 2>&1; then
    echo "tabayyun is up"
    exit 0
  fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo "api did not become healthy within ${WAIT_S}s" >&2
    exit 1
  fi
  sleep "$POLL_S"
done

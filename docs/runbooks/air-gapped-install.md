# Air-gapped install

Install Tabayyun on a Docker host that has no route to the internet (spec 053). A connected
host builds a bundle — the three images, the compose file, an env template, `install.sh`, the
image manifest and checksums — and the target host only needs `docker`, `zstd` and
`sha256sum`.

The images are the ones `release.yml` publishes (signed, with SBOM and provenance): the api,
the web, and the pinned TimescaleDB image of `deploy/compose.yaml`. Only `main` and `v*` tags
of the repository publish, so pin a **released version** or a `sha-<short>` tag of `main`
(not `latest`): the bundle is only as new as the tag it was built from.

## 1. On the connected host

From a checkout of the repository (it needs `deploy/compose.yaml` to read the database image):

```bash
deploy/airgap/bundle.sh --tag 0.6.9 --out /tmp/tabayyun-airgap-0.6.9
# or a main build: --tag sha-0123abc
```

The script `docker pull`s the api, the web image and the database image, `docker save`s all
three through `zstd` into `tabayyun-images.tar.zst`, copies `deploy/compose.yaml`,
`deploy/.env.example` and `install.sh` next to it, writes `manifest.txt` (one line per image:
reference, registry digest, image id) and `SHA256SUMS`, and verifies the checksums. A failed
pull exits 1 before any archive exists. `TABAYYUN_API_IMAGE` and `TABAYYUN_WEB_IMAGE` override
the two repository images when a mirror holds them.

Copy the whole folder to the target host (USB drive, a one-way data diode, whatever the site
allows) and carry the checksum of `SHA256SUMS` over a second channel if you can.

## 2. On the target host

```bash
cd tabayyun-airgap-0.6.9
sha256sum -c SHA256SUMS          # first, on the target itself: every file "OK"
cp .env.example .env             # then edit: secrets, domain, OIDC, SMTP, TABAYYUN_TAG
```

- `TABAYYUN_TAG` must name the tag the bundle was built for (`manifest.txt` shows it: the
  references end in `:0.6.9` or `:sha-0123abc`); `latest` is not in the bundle.
- `POSTGRES_PASSWORD`, `TABAYYUN_SESSION_SECRET` and `TABAYYUN_APP_DB_PASSWORD` are required
  and refused as `change-me` in prod; see `deploy/README.md` and `deploy/.env.example`.
- Leave `TABAYYUN_PUBLIC_URL` / `TABAYYUN_DOMAIN` empty only if people will use the host by
  IP; TLS with Caddy needs a name that resolves to it (an internal DNS name is enough; no
  outbound network is needed).

Then check the bundle without loading anything, load the images, and install:

```bash
./install.sh --check        # checksums and the file list only
./install.sh --load-only    # load the images and check their image ids
./install.sh                # load, check the ids, docker compose up -d, wait for the api
```

- `install.sh --check` exits 1 naming the file whose checksum differs; `--load-only` stops
  after the images; `--no-start` loads them and leaves `docker compose up -d` to you.
- The image check compares the image id (the config digest) with the one in `manifest.txt`,
  because `docker load` can lose a digest-only reference; in that case the script tags the
  image again from its id. A missing image or another id exits 1 naming the image.
- The last step waits for the api's healthcheck (`tabayyun-api healthcheck`) for `WAIT_S`
  seconds (default 300) and exits 1 on timeout. `docker compose logs api worker` then;
  usually `.env` is missing a setting: the api exits with `refusing to start in prod: missing
  or placeholder settings [...]`.

The stack is the compose bundle of `deploy/README.md` ("Run on any Docker host"), so
Backups, workers, plugins, publish targets and SQL consumers work as written there.

## 3. Updating without a network

Repeat on the connected host with the new tag, copy the new folder over, and on the target:

```bash
cd tabayyun-airgap-<new tag>
cp ../tabayyun-airgap-<old tag>/.env .env      # same secrets
./install.sh                                   # loads the new images, up -d, waits for /healthz
```

The api migrates the schema on start (`deploy/README.md`, "Schema migrations"). **Take a
backup first** (`docs/runbooks/backup-and-restore.md`), and pin the old tag in `.env` until
the new one answers `/api/version` with the expected `schema_revision`. There is no downgrade
path beyond restoring that backup.

## What an air-gapped site does without

- **Email** (invitations, alerts, report emails): set `TABAYYUN_SMTP_HOST` to a relay the
  site can reach; without one those emails are recorded as `skipped`.
- **OIDC sign-in** needs a Keycloak (or other issuer) the api can reach: run it on the same
  host or the site's network and set `TABAYYUN_OIDC_ISSUER` to its URL. The realm template is
  `deploy/keycloak/tabayyun-realm.json` (render with `deploy/keycloak/render.py`).
- **Docker base images and the release**: nothing pulls; the images in the bundle are the
  version you run.
- **Time**: the pinning of actions and the release trust nothing here; the target only needs a
  correct clock for Caddy's certificates (an internal CA or plain HTTP otherwise).

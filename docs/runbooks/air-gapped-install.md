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
three through `zstd` into `tabayyun-images.tar.zst`, copies `deploy/compose.yaml` and
`deploy/.env.example`, adds `install.sh`, writes `manifest.txt` (one line per image:
reference, registry digest, image id) and `SHA256SUMS`, and verifies the checksums. A failed
pull exits 1 before any archive exists.

The bundle installs under the canonical names `ghcr.io/sira-labs/tabayyun-api:<tag>` and
`...-web:<tag>`: `TABAYYUN_API_IMAGE` / `TABAYYUN_WEB_IMAGE` only say where the connected host
pulls from, and the image is tagged under the canonical name (`bundle.sh` does that). The
database image is carried by its tag (`timescale/timescaledb:2.30.1-pg17`), because docker
cannot tag a digest reference; the pinned digest of `deploy/compose.yaml` is in
`manifest.txt`, the bundle's `compose.yaml` differs from the repository's only in that one
line, and `install.sh` compares the image id (the config digest), which `docker save` and
`load` keep.

Copy the whole folder to the target host (USB drive, a one-way data diode, whatever the site
allows) and carry the checksum of `SHA256SUMS` over a second channel if you can.

## 2. On the target host

```bash
cd tabayyun-airgap-0.6.9
sha256sum -c SHA256SUMS          # first, on the target itself: every file "OK"
cp .env.example .env             # then edit: secrets, OIDC, SMTP, TABAYYUN_TAG
```

- `TABAYYUN_TAG` must name the tag the bundle was built for (`manifest.txt` shows it: the
  references end in `:0.6.9` or `:sha-0123abc`); `latest` is not in the bundle. `install.sh`
  checks it before loading and exits 1 when `.env` names another tag.
- Build the bundle on a host of the target's architecture: image ids and layers are per
  platform, and `install.sh` compares the image id with `manifest.txt`.
- Set `COMPOSE_PROJECT_NAME=tabayyun` in `.env` and keep it for the life of the install:
  without it compose derives the project name from the folder, so an update started from
  another folder would be a second stack with its own volumes.
- `POSTGRES_PASSWORD`, `TABAYYUN_SESSION_SECRET` and `TABAYYUN_APP_DB_PASSWORD` are required
  and refused as `change-me` in prod; see `deploy/README.md` and `deploy/.env.example`.
- **TLS without a network:** leave `TABAYYUN_DOMAIN` empty. The bundled Caddy then serves
  plain HTTP on port 80, and the site's own proxy (nginx, the corporate gateway) terminates
  TLS with the site's internal CA; set `TABAYYUN_PUBLIC_URL` to that proxy's HTTPS origin.
  Do not expose the web port over plain HTTP to browsers. A non-empty `TABAYYUN_DOMAIN`
  makes Caddy request an ACME certificate from the internet, which cannot work without a
  path to it; there is no internal-CA setting in the bundled Caddyfile.

- **A licence, if the build asks for one** (spec 095; the images this project publishes do
  not): set `TABAYYUN_LICENCE_PUBLIC_KEYS` in `.env` to the line you were given with the
  licence, put the licence file in a folder `licence/` beside `.env` as `licence.txt`, and
  set `TABAYYUN_LICENCE_FILE=/licence/licence.txt`. Let the containers' user read it
  (`chmod 644 licence/licence.txt`). Nothing is activated and nothing is fetched: the file
  is checked against the public key on the host. Without the file the stack still starts,
  in the state `missing`: sign in and read **Admin → Licence**. States and what each
  allows: `deploy/README.md`, "Licence".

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

Repeat on the connected host with the new tag, copy the new folder to the target host:

```bash
cd tabayyun-airgap-<new tag>
cp ../tabayyun-airgap-<old tag>/.env .env      # same secrets, same COMPOSE_PROJECT_NAME
# edit .env: TABAYYUN_TAG=<new tag> (the tag in this bundle's manifest.txt)
```

- **Take a backup first** (`docs/runbooks/backup-and-restore.md`).
- `TABAYYUN_TAG` selects the images compose starts: set it to the new bundle's tag **before**
  `install.sh`; copying the old `.env` unchanged would start the old images again. Keep the
  old folder and its `.env` until the new version answers `/api/version` as expected.
- `COMPOSE_PROJECT_NAME` keeps compose on the same project, volumes and containers although
  the folder name changed (when it is missing from an old `.env`, add the project name that
  install already uses: `docker compose ls` in the old folder shows it).
- Bind-mounted folders are not named volumes: `TABAYYUN_DROP_DIR`, `TABAYYUN_PLUGINS_DIR`,
  `TABAYYUN_LICENCE_DIR` (the folder with the licence file, `./licence` by default) and
  a relative `TABAYYUN_PUBLISH_DIR` point into the bundle folder. Give them stable absolute
  paths in `.env` (or copy the folders into the new bundle folder) before starting the new
  stack, or the new folder starts with empty folders.
- With `TABAYYUN_API_IMAGE` / `TABAYYUN_WEB_IMAGE` set, update them too, or remove them: the
  bundle's images are tagged under the canonical names that `TABAYYUN_TAG` selects.
  `install.sh` refuses (exit 1) a value that differs from the reference in `manifest.txt`
  before it loads anything, as it does for a stale `TABAYYUN_TAG`.

Then, in the new folder:

```bash
./install.sh                                   # loads the new images, up -d, waits for /healthz
```

The api migrates the schema on start (`deploy/README.md`, "Schema migrations"). If the new
version does not come up, put the old `TABAYYUN_TAG` back in `.env` and run `docker compose up
-d` in the old folder: its images are still loaded. There is no downgrade path of the schema
beyond restoring the backup taken before the update.

## What an air-gapped site does without

- **Email** (invitations, alerts, report emails): set `TABAYYUN_SMTP_HOST` to a relay the
  site can reach; without one those emails are recorded as `skipped`.
- **OIDC sign-in** needs a Keycloak (or other issuer) the api can reach: run it on the same
  host or the site's network and set `TABAYYUN_OIDC_ISSUER` to its URL. The realm template is
  `deploy/keycloak/tabayyun-realm.json` (render with `deploy/keycloak/render.py`).
- **Docker base images and the release**: nothing pulls; the images in the bundle are the
  version you run.
- **Time**: the pinning of actions and the release trust nothing here; the target only needs a
  correct clock for Caddy's certificates (an internal CA otherwise), and, with a licence,
  for its period: the licence's state is read from the host's clock.
- **Licence renewal**: a new licence arrives as a file, by the same way the bundle did.
  Copy it over `licence.txt` in the licence folder (`./licence` beside `.env`, or the folder
  `TABAYYUN_LICENCE_DIR` names); it holds within a minute, without a restart. A banner
  tells every signed-in user from 30 days before the end, and the worker logs
  `licence.expiring` once a day from then on.

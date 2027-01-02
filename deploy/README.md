# Deployment

Two images are built by `.github/workflows/release.yml` on every push to `main` and on
`v*` tags and published to the GitHub Container Registry with provenance and SBOM. Only
`main` and `v*` tags on commits that are on `main` publish and deploy: a manual run on any
other branch does nothing, and a tag outside `main` fails the run. Tag releases from `main`. Each image
is pushed by digest, scanned with Trivy, signed with cosign, and tagged only when no fixable
CRITICAL finding is left and its signature, SBOM and provenance check out, so a failed scan or
a missing attestation leaves an untagged digest that nothing deploys (see "Verifying an image"):

| Image | Contents |
|---|---|
| `ghcr.io/sira-labs/tabayyun-api` | Python API with the Rust core wheel built in-image (no compiler at runtime) |
| `ghcr.io/sira-labs/tabayyun-web` | Static SPA served by Caddy with security headers; proxies `/api` to the API |

Tags: `latest` (main), `main`, `sha-<short>`, and `<version>` for tags. The compose bundle
requires `TABAYYUN_TAG`; the CD job sets it to the `sha-<short>` tag of the images it just
built, so a deployment never depends on a moving tag. The TimescaleDB image is pinned by
digest; bump it deliberately, together with a database upgrade note.

## Verifying an image

From the release that carries spec 051 on, every image is signed by its digest with
[cosign](https://docs.sigstore.dev/cosign/system_config/installation/), keyless: the
signature is bound to the workflow that built the image, by a short-lived certificate from
Sigstore's CA for GitHub's OIDC token, and recorded in the public Rekor log. No key of ours
exists that could leak. Images of earlier versions are not signed, and for them the command
below fails with "no signatures found".

```bash
IMAGE=ghcr.io/sira-labs/tabayyun-api:sha-<short>     # or a version; the same for tabayyun-web
cosign verify "$IMAGE" \
  --certificate-identity-regexp '^https://github\.com/Sira-Labs/Tabayyun/\.github/workflows/release\.yml@refs/(heads/main|tags/v[^/]+)$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

It succeeds only when the digest the tag points at was signed by this repository's
`release.yml`, run for `main` or for a `v*` tag. Both parts matter: the issuer says the
certificate was given to a GitHub Actions run, the identity says which workflow of which
repository at which ref. A fork, another workflow of this repository or a run on a branch
does not match. The output is the verified claims as JSON; exit code 0 is the answer. Use
cosign 3 (the release signs with the version the pinned `sigstore/cosign-installer`
installs, 3.1.5 at the time of writing). A version tag (`0.6.9`) is the staging-tested
digest with one more name, so its signature is the one made when `main` built it.

A tag can move between two commands (branch, version and `latest` tags move with every
release), so resolve the tag to its digest once, verify `repository@sha256:…` and deploy
that same reference: `docker buildx imagetools inspect "$IMAGE"` prints the digest, and `TABAYYUN_API_IMAGE=ghcr.io/sira-labs/tabayyun-api@sha256:…` (and
`TABAYYUN_WEB_IMAGE`) in `.env` make the compose bundle use exactly that image.

Each image also carries two attestations that BuildKit wrote at build time, stored in the
image's index next to the image itself. The release checks that both are present before it
sets a tag. To read them:

```bash
# The SBOM (SPDX 2.3): every package in the image, with its version and licence.
docker buildx imagetools inspect "$IMAGE" --format '{{ json .SBOM.SPDX }}' > sbom.spdx.json
jq -r '.packages[] | "\(.name) \(.versionInfo)"' sbom.spdx.json | sort | less

# The provenance (SLSA): which run built it, from which Dockerfile, with which base images.
docker buildx imagetools inspect "$IMAGE" --format '{{ json .Provenance.SLSA }}' > provenance.json
jq -r '.runDetails.builder.id' provenance.json                  # the GitHub Actions run
jq '.buildDefinition.externalParameters.configSource' provenance.json
jq -r '.buildDefinition.resolvedDependencies[].uri' provenance.json
```

The attestations are covered by the signature in this sense: they are part of the index
whose digest is signed, so an index with other attestations has another digest and no
signature. They are not separately signed statements (`cosign verify-attestation` finds
none); what proves who built the image is the signature above.

## Run on CapRover

See [caprover.md](caprover.md): three apps from the published images, TLS by CapRover, a
staging server that every push to `main` deploys, and a production server that runs the
staging-tested digest after the owner's approval (ADR-0016).

## Run on any Docker host

```bash
mkdir -p ~/tabayyun && cd ~/tabayyun
curl -fsSL https://raw.githubusercontent.com/Sira-Labs/Tabayyun/main/deploy/compose.yaml -o compose.yaml
curl -fsSL https://raw.githubusercontent.com/Sira-Labs/Tabayyun/main/deploy/.env.example -o .env
# edit .env: POSTGRES_PASSWORD and TABAYYUN_SESSION_SECRET (both mandatory, generate with
# `openssl rand -base64 36`), TABAYYUN_APP_DB_PASSWORD (`openssl rand -hex 24`),
# TABAYYUN_DOMAIN for automatic TLS, and the sign-in settings (TABAYYUN_PUBLIC_URL,
# TABAYYUN_OIDC_ISSUER, TABAYYUN_OIDC_CLIENT_SECRET, TABAYYUN_ADMIN_EMAIL; the realm setup
# is in caprover.md, "Sign-in"), and TABAYYUN_SMTP_HOST/TABAYYUN_SMTP_FROM for invitation emails
docker compose up -d
```

Caddy obtains a TLS certificate automatically when `TABAYYUN_DOMAIN` is set and ports 80/443
are reachable. Without a domain it serves plain HTTP on port 80 for use behind your own
load balancer.

## Continuous deployment from GitHub Actions

Every push to `main` deploys to staging (`release.yml`, job `deploy-staging`); production is
promoted from staging with `promote.yml` (Actions → promote → Run workflow on `main`, with the
commit staging runs), behind the `production` environment's required reviewer. The CapRover
setup of both environments is in `caprover.md`, section 5. For a plain Docker host as the
production target, `promote.yml` ships the compose file over SSH and runs
`docker compose pull && up -d` with the promoted images pinned by digest
(`TABAYYUN_API_IMAGE`, `TABAYYUN_WEB_IMAGE`; manual installs use `TABAYYUN_TAG`); configure the GitHub
**environment** `production` with:

| Kind | Name | Value |
|---|---|---|
| variable | `DEPLOY_HOST` | hostname or IP of the Docker host |
| variable | `DEPLOY_USER` | SSH user with permission to run docker |
| secret | `DEPLOY_SSH_KEY` | private key for that user (use a dedicated deploy key) |

Repository → Settings → Environments → New environment → `production`, with the owner as
required reviewer and `main` as the only deployment branch.

The host needs Docker Engine with the compose plugin and outbound access to `ghcr.io`; the
images are public, so it pulls without logging in.

## Air-gapped installs

`deploy/airgap/bundle.sh` builds a bundle on a connected host (the three images, `compose.yaml`,
`.env.example`, `install.sh`, `manifest.txt`, `SHA256SUMS`) and `install.sh` verifies, loads
and starts it on the target host. Steps, updating and what a site does without a network:
[`docs/runbooks/air-gapped-install.md`](../docs/runbooks/air-gapped-install.md). By hand:

```bash
docker pull ghcr.io/sira-labs/tabayyun-api:<version> ghcr.io/sira-labs/tabayyun-web:<version> \
  timescale/timescaledb:2.30.1-pg17@sha256:c79fa5891443d1cdf6de5258d4c2bdb8cde29052c45df2062b13d351e0202005
docker save ghcr.io/sira-labs/tabayyun-api:<version> ghcr.io/sira-labs/tabayyun-web:<version> \
  timescale/timescaledb:2.30.1-pg17@sha256:c79fa5891443d1cdf6de5258d4c2bdb8cde29052c45df2062b13d351e0202005 \
  | zstd > tabayyun-images.tar.zst
# on the target host
zstd -d < tabayyun-images.tar.zst | docker load
```

A licence, where the build asks for one, needs no network either: the file goes into the
licence folder on the target host ("Licence" below; the runbook has the step).

### Data from a site without a network path

A file-drop source (spec 026) reads CSV and Parquet exports that someone copies onto the
Tabayyun host, for example from a USB drive or through a one-way data diode:

1. Choose a host folder and set `TABAYYUN_DROP_DIR` in `.env` (default `deploy/drop`). The
   worker (and the api, for inline jobs) mounts it read-only at `/data/files`; Tabayyun never
   moves or deletes the files. Let only the containers' user (uid 10001) read it:
   `setfacl -R -m u:10001:rX -m d:u:10001:rX <folder>`.
2. Create a source of type **File drop** whose folder is a subfolder of it, for example
   `plant-a`, with the layout of the exports: **long** (`ts`, `series`, `value` columns) or
   **wide** (`ts` and one column per series). Set a poll interval to scan it regularly.
3. Copy files into `plant-a/`. A file is read once it has not changed for the settle time
   (60 s by default); copy to a temporary name such as `jan.csv.part` and rename it when done.
   A changed file is read again and its values replace the earlier ones.
4. The source page lists every file read, with its rows and series, or why it failed.

## Kubernetes: Helm chart (draft)

[`deploy/helm/tabayyun/`](helm/tabayyun/README.md) renders the api, the worker, the optional
plugin worker, the web app and (unless `postgres.enabled=false`) the pinned database image as a
StatefulSet, from an existing Secret that holds the environment. It is linted and rendered in
the tests and has not been installed on a cluster: a draft, not a supported path yet.

## Backup and restore

`deploy/backup/backup.sh` dumps PostgreSQL (`pg_dump -Fc`) and archives `/data/cache`;
`deploy/backup/restore.sh` restores onto an empty database (or over one with `--force`). Both
have a compose mode (default) and a `--direct <url>` mode. What is in a backup, how to restore
onto a fresh host, how to verify and the rehearsal record:
[`docs/runbooks/backup-and-restore.md`](../docs/runbooks/backup-and-restore.md).

## Local development

`deploy/compose.dev.yaml` starts only Postgres+TimescaleDB, Keycloak and RustFS (S3 on
`localhost:9000`); run the API and web on the host (`make db-upgrade` once, then
`make api-dev`, `make web-dev`). The Parquet cache defaults to `./data/cache`; to use RustFS,
run `make dev-bucket` once and set the S3 lines in `api/.env` (see `api/.env.example`).

Example data for any install (never production):

- `python3 deploy/examples/seed.py --url URL` loads synthetic series with planted faults and
  fails when one goes unfound.
- `python3 deploy/examples/public.py --url URL` loads well-known public series: NAB, ETT, Open
  Power System Data, UCI household power and the Jena weather station (spec 019). The series
  are downloaded from their publishers and checked against pinned checksums.
- `python3 deploy/examples/public.py --out DIR` only writes the series as CSV files for the
  upload form.

Both scripts take `TABAYYUN_SESSION` for an install with sign-in (see their docstrings).

## Parquet cache

Successful upload runs are written to the Parquet cache (spec 006), configured by
`TABAYYUN_CACHE_URL`: a directory (the compose bundle mounts the `cache` volume at
`/data/cache` for api and worker) or `s3://bucket[/prefix]` with `TABAYYUN_S3_ENDPOINT`,
`TABAYYUN_S3_ACCESS_KEY_ID`, `TABAYYUN_S3_SECRET_ACCESS_KEY` and, for an internal plain-http
endpoint, `TABAYYUN_S3_ALLOW_HTTP=true`. The cache holds only copies of source data and can
be rebuilt; CapRover setup with RustFS is in `caprover.md` section 3a.

With workers on more than one host, the cache must be one that every node sees: S3, or a
path on a volume all of them mount ("Workers on several nodes" below).

## Publish targets and downloads

A workspace's admins name publish targets (Admin → Publish targets, spec 038). Every approved
correction then writes the series' corrected layer to the enabled ones, and an editor can
publish a series by hand. The tag a series is read from is never written; a target can write
into the historian only into tags of their own ("Writing back to a historian" below).

| Setting | Default | What it is |
|---|---|---|
| `TABAYYUN_PUBLISH_ROOT` | `./data/published` | The folder Parquet targets write under: `{root}/{workspace id}/{target folder}/{series id}.parquet` (the name is the series' id, so it stays when the series is renamed; a folder belongs to one target). A local path that the worker (and the api, with `TABAYYUN_INLINE_JOBS`) can write and the consumers can read. |
| `TABAYYUN_PUBLISH_MAX_ROWS` | `5000000` | The most rows of one series a publication writes; a longer series fails with `too_large`. |
| `TABAYYUN_EXPORT_MAX_ROWS` | `2000000` | The most rows one download (`GET /api/series/{id}/export`) returns. |

- **Compose bundle:** `compose.yaml` sets `TABAYYUN_PUBLISH_ROOT=/data/published` for the api
  and the worker and mounts the `published` volume there. To hand the files to other tools,
  set `TABAYYUN_PUBLISH_DIR` in `.env` to a host folder instead and let the containers' user
  write it: `mkdir -p <folder> && chown 10001 <folder>`.
- **Elsewhere (CapRover, your own orchestration):** set `TABAYYUN_PUBLISH_ROOT` on the worker
  to a folder on a persistent volume that it may write (`caprover.md`, "Publish targets").
  Without it the default folder is used; when that cannot be written, a Parquet publication
  ends as `failed` with `write_failed` and the reason is in the worker's log
  (`publish.write_failed`). Nothing else is affected, and table targets need no setting.
- A file is written under a temporary name (`.{name}.{random}.tmp`) in its folder and renamed,
  so a reader sees the old file or the new one. Deleting a target leaves its files.
- Files hold `ts` (timestamp, ns, UTC), `value` (float64, null where there is none) and
  `quality` (uint8: 0 good, 1 uncertain, 2 bad, 3 estimated), with the series and the layer
  in the file metadata (`tabayyun.series_id`, `tabayyun.layer`, …).

### Reading `published_samples` from outside

A **table** target writes to `published_samples` in Tabayyun's own database: one row per
sample with `target_id`, `series_id`, `ts_ns`, `ts` (the same instant as `timestamptz`, to the
microsecond), `value`, `quality` and the corrected `version`. A publication replaces the rows
of its target and series in one transaction, so a reader never sees half a series.

The table has row-level security like every tenant table, so a consumer needs a login of its
own with `SELECT` and a policy; Tabayyun creates neither. As the table owner (the migration
login), once:

```sql
CREATE ROLE billing_reader LOGIN PASSWORD '...';   -- generate one; keep it out of files
GRANT USAGE ON SCHEMA public TO billing_reader;
GRANT SELECT ON published_samples TO billing_reader;
-- Rows of one target only (its `id` in GET /api/publish-targets). Use
-- `USING (org_id = '<org id>')` instead for every target of an org.
CREATE POLICY billing_reader ON published_samples FOR SELECT TO billing_reader
  USING (target_id = '<target id>');
```

Do not make the consumer a member of `tabayyun_app`, and never give it `BYPASSRLS`. The
grant and the policy belong to the table: after a downgrade below revision 0022 and a new
upgrade they have to be created again. Join `series` only through a view of your own; the
role above sees no other table.

### Writing back to a historian (PI, OPC UA)

A target of the type `pi_web_api` or `opc_ua` (spec 085, ADR-0033) writes a series' corrected
layer into the historian, through the connection of a source of that type: the same address,
credentials, network policy (`TABAYYUN_ALLOWED_NETWORKS`) and pacing as its reads. No setting
is added. The target names the source and how the tag of a series is found: a suffix
(`FI-101` → `FI-101.CORR`; for OPC UA appended to the identifier of a string node id,
`ns=2;s=FI101` → `ns=2;s=FI101.CORR`) or, through the API, `config.tags` (series id → tag).

- **The tags must exist.** Tabayyun creates no PI point and no OPC UA node; the historian's
  administrator makes them. A missing one fails the publication with `tag_not_found`.
- **Give the source's account write access to the corrected tags only, and none to the tags
  that are read.** Tabayyun refuses a tag that is the external id of a series of the source,
  when the target is saved (`maps_to_source`) and again before every write
  (`would_write_source`). It also refuses a tag named like a point that another source of the
  same type in the workspace reads (for PI the tag name whatever the server, for OPC UA the
  identifier whatever the namespace), because two sources can be one historian; if that
  refuses a tag on a historian that really is another one, choose another suffix. But it
  compares names, within one workspace. It cannot see that two names are one point: an AF
  attribute that references a source point, a server known under two names, a variable that
  two OPC UA namespaces hold; and it does not see a source of another workspace or org that
  reads the same historian. The account's rights are the guard that holds there. In PI
  that is the data access of the corrected points (PI point security); on an OPC UA server
  the user's history-write right on the corrected nodes.
- **PI:** values go to the point's recorded values and replace what is at their timestamp
  (`updateOption=Replace`, not buffered). Only PI points are written, as `\\SERVER\TAG` or a
  bare tag name on the source's data server; an AF attribute is not accepted. Turn compression
  and exception reporting off on a corrected point, or the archive keeps fewer values than
  were written. Quality: uncertain and estimated are both written as questionable (PI lets
  a client set no "substituted" flag: the archive sets it itself, and may set it on a value
  that replaced another, so a reader of the corrected point cannot tell an estimate from an
  uncertain value there, and may see "substituted" on values Tabayyun wrote as good); bad is
  written as not good. This was not checked against a PI server.
- **OPC UA:** values go through the HistoryUpdate service (insert, or replace at the
  timestamp); the node's present value is never written. The node's access level must offer
  history write, to the server and to the user. Many servers do not implement HistoryUpdate
  for data: a publication then fails with `history_update_unsupported` (or `not_writable`
  where the server denies the request), and the target cannot be used with that server.
- **Limits:** a publication writes the whole series (at most `TABAYYUN_PUBLISH_MAX_ROWS`), in
  requests of at most 10 000 values. Rows without a value are not written. A timestamp that a
  later correction removed stays in the tag from an earlier publication. A publication that
  stops half-way is `failed` with the rows written so far; publishing again replaces them. A
  disabled source is not written through. An approval publishes a series only to the
  historian targets of its own source. While publications into a historian run, changes of
  the workspace's sources of that type, new series on them, new sources of the type and the
  health update at the end of their fetches wait; with publications following one another
  closely that wait has no fixed bound.
- **Failures** are on the publication (`no_tag`, `would_write_source`, `tag_not_found`,
  `not_writable`, `history_update_unsupported`, `rejected`, `source_unreachable`); the
  historian's own error line is in the worker's log (`publish.write_refused`,
  `publish.write_interrupted`, `publish.source_unreachable`, `publish.source_unusable`),
  never a value or a credential.

## Threshold suggestions

Once a day (03:23 UTC) the worker's `suggest_thresholds` job counts what people decided about
findings (spec 039): findings marked as a false positive, and rejected or approved corrections
that answer a finding. Where a check on a series is contradicted often enough, the series
page says so; an editor dismisses the notice. No threshold is changed.

| Setting | Default | What it is |
|---|---|---|
| `TABAYYUN_SUGGESTION_WINDOW_DAYS` | `90` | How many days back the decisions count. |
| `TABAYYUN_SUGGESTION_MIN_SIGNALS` | `3` | How many false positives and rejected corrections of one check on one series make a suggestion (they must also outnumber its approved corrections). |

Set both on the worker: it runs the job.

## Shares

A workspace admin can let somebody see one series, one findings list, the overview or a
quality report with its issues (spec 049, [`docs/reports.md`](../docs/reports.md)) without
making them a member (spec 040): a user or a team of the organisation, or anybody who has a
link. A link works without login, shows only what was fixed when it was made, always expires,
and can have a password. Every creation, change, revocation and link view is in the audit
log.

| Setting | Default | What it is |
|---|---|---|
| `TABAYYUN_SHARE_LINK_TTL` | `30d` | Expiry of a link made without one. |
| `TABAYYUN_SHARE_LINK_MAX_TTL` | `365d` | The longest expiry a link may have; at least the default. |

Set both on the api. What to know when you run it:

- The database holds a keyed hash of each link's token, under `TABAYYUN_SESSION_SECRET`.
  **Rotating that secret ends every link**, as it ends every session; the links have to be
  made again. Without the secret (dev mode) links cannot be made.
- The token is part of the link's URL (`/share/{token}`, and `/api/share/{token}` behind
  it). The api keeps it out of its own log lines, its access line (`http.request`) included,
  and writes no uvicorn access log ("Logs" below); a proxy
  in front of Tabayyun that writes an access log would record it, so switch that log off for
  these two paths or treat it as a secret.
- Links are limited per client address (120 requests a minute), per link (600) and per link
  and address for wrong passwords (10). As for sign-in, the limits need the client's real
  address: `X-Real-IP` from the edge.
- An org can switch links off for a workspace (admin, workspaces: `public_links`). Every
  link of the workspace then answers "not found" until it is switched on again; grants to
  users and teams are not affected.
- The worker's `expire_shares` job (every 15 minutes) ends expired shares and those whose
  series is gone, and removes their hashes. An expired link is refused at once, before the
  job has run.

## API tokens

A program uses the API without a browser through a token of a **service account** (spec
087, ADR-0034). A workspace admin makes the account under Admin, "API tokens", gives it the
role `viewer` or `editor` in that workspace and issues tokens for it; making, changing and
revoking need a passkey sign-in from the last 12 hours, as the rest of the admin area. The
token is shown once. It is sent on every request as

```sh
curl -H "Authorization: Bearer $TABAYYUN_TOKEN" https://tabayyun.example.com/api/series
# A request that changes something also carries the header every client sends:
curl -H "Authorization: Bearer $TABAYYUN_TOKEN" -H "X-Tabayyun-Request: 1" \
     -F file=@meter.csv -F series_id=meter https://tabayyun.example.com/api/runs
```

| Setting | Default | What it is |
|---|---|---|
| `TABAYYUN_API_TOKEN_DEFAULT_DAYS` | `90` | Days a token lives when it is issued without an expiry. |
| `TABAYYUN_API_TOKEN_MAX_DAYS` | `366` | The longest life a token may be given; at least the default. |

Set both on the api. What to know when you run it:

- **What a token can do.** It acts as its service account, in the account's workspace only,
  with the lower of the account's role and the role the token was issued for. A viewer
  token reads; an editor token also uploads, runs suites, proposes corrections, changes
  findings, suites, datasets and groups, and starts a fetch or an ingest of a source an
  admin set up. Give a job the viewer role unless it writes.
- **What a token never does**, whatever its role (403 `token_not_allowed`): anything under
  `/api/admin` and `/api/auth`; managing sources and their credentials, shares, publish
  targets, alert rules, reports, repair flows, service accounts and tokens; publishing a
  series to a target and approving or rejecting a correction (an approval publishes);
  registering series of a source, searching it, importing its metadata or checking its
  connection; saved filters; the list of workspaces, the check catalogue, the stateless
  check run and the live event stream; `/healthz` and `/api/version` (probe them without
  the header). A request with `Authorization: Bearer` is a token request and nothing else:
  a session cookie sent beside it is not looked at.
- **One answer for a token that cannot be used.** Unknown, malformed, expired, revoked, or
  of a disabled or deleted account: 401 `invalid_token`. The api's log says which
  (`auth.rejected` with `reason=token_expired` and so on, and the token's id when it was
  found); the client is not told. A token's requests carry `token_id` beside `user_id` on
  their log lines, and what a token did is in the audit log under its service account, with
  the token's id in the details. The token itself is in no line and no event.
- **Ending one.** Revoke a token, or disable its account (every token of it stops, and
  works again when the account is enabled), or delete the account (its tokens are gone for
  good; what it created stays under its name). Each takes effect on the token's next
  request. Lowering the account's role lowers every token of it at once.
- The database holds a keyed hash of each token, under `TABAYYUN_SESSION_SECRET`, and the
  first eight characters of its secret part (`tby_abcdefgh…` in the list) to tell tokens
  apart. **Rotating that secret ends every token**, as it ends every session and link.
  Without the secret (dev mode) no token is issued.
- Failed token authentications are limited per client address: 30 a minute, after which
  the address gets 429 for whatever it presents until the minute is over. As for sign-in,
  the limit needs the client's real address: `X-Real-IP` from the edge. Jobs behind one
  address share it, so a job with a stale token can lock its neighbours out for a minute.
- A workspace holds at most 50 service accounts and an account at most 20 tokens that are
  not revoked.
- `TABAYYUN_AUTH_MODE=dev` does not change any of this: a request with a token is its
  service account's there too, not the bootstrap user's.
- A reverse proxy that adds its own `Authorization: Bearer` header to requests it forwards
  would turn every request into a token request (401). Strip or rename such a header before
  the api.

## Embedding a chart

A page of your own can show one series chart of a workspace in an iframe, without signing
its viewer in to Tabayyun (spec 088, ADR-0035). Your server signs a short-lived token; the
token names the series and everything about the chart; Tabayyun answers a page with the
chart as SVG, without script.

1. In the admin area, under **Embeds**, a workspace admin adds an **embed key** and names
   the **origins** whose pages may frame its charts, for example
   `https://portal.example.com`. An origin is `https://host[:port]` in lower case, without a
   path, a trailing slash or a wildcard; `http://localhost[:port]` and
   `http://127.0.0.1[:port]` are accepted for a developer's machine. The key's **secret** is
   shown once: keep it on your server, where secrets are kept. It never belongs in a page.
2. For each page view, your server signs a JSON Web Token with **HS256** and the secret,
   and puts it in the frame's address:

   ```html
   <iframe src="https://tabayyun.example.com/api/embed/frame?token=SIGNED_TOKEN"
           width="800" height="360" style="border:0" title="Feeder load"></iframe>
   ```

Signing needs no library. In Python, with the standard library alone (the secret comes from
the environment of your server, never from the code):

```python
import base64, hashlib, hmac, json, os, time


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def embed_token(key_id: str, secret: str, series_id: str, *, seconds: int = 300, **params) -> str:
    """A token for one series chart; `params` are the chart's parameters."""
    now = int(time.time())
    header = {"alg": "HS256", "kid": key_id, "typ": "JWT"}
    claims = {
        "iat": now,
        "exp": now + seconds,
        "aud": "tabayyun-embed",
        "resource": {"type": "series", "id": series_id},
        "params": params,
    }
    signing_input = ".".join(
        b64url(json.dumps(part, separators=(",", ":")).encode()) for part in (header, claims)
    )
    signature = hmac.new(secret.encode(), signing_input.encode("ascii"), hashlib.sha256).digest()
    return f"{signing_input}.{b64url(signature)}"


token = embed_token(
    os.environ["TABAYYUN_EMBED_KEY_ID"],
    os.environ["TABAYYUN_EMBED_SECRET"],
    "0b0e3bb1-2f4c-4f0e-9d0b-0a3b0c1d2e3f",  # the series' id, from its page's address
    days=7,
    layer="corrected",
)
```

The secret is used as it is shown: its 43 characters, as ASCII bytes, are the HMAC key (a
JWT library takes it as a plain string, not as base64 to decode).

| Part | Value |
|---|---|
| Header `alg` | `HS256`. Anything else, `none` included, is refused |
| Header `kid` | The key's id, as the Embeds tab shows it |
| `iat`, `exp` | Integers, seconds since 1970. `exp` is in the future, `iat` at most a minute ahead, and the two at most `TABAYYUN_EMBED_MAX_SECONDS` apart. A few minutes are enough: the page gets a new token each time it is loaded |
| `aud` | `tabayyun-embed` |
| `resource` | `{"type": "series", "id": "<the series' id>"}`; a series of the key's workspace |
| `params.days` | 1 to 90, default 7: the chart ends now and spans that many days |
| `params.from`, `params.to` | Instead of `days`: RFC 3339 instants (`2026-12-01T00:00:00Z`), at most 366 days apart |
| `params.layer` | `raw` (default) or `corrected`: the latest approved corrected layer, the raw rows where there is none |
| `params.findings` | `true` marks the windows of open findings; default `false` |
| `params.title` | `false` leaves out the series' name; default `true` |
| `params.theme` | `light` (default) or `dark` |

No other claim, header member or parameter is accepted: a token with `nbf`, `iss` or a
parameter Tabayyun does not know is refused, not read past.

| Setting | Default | What it is |
|---|---|---|
| `TABAYYUN_EMBED_MAX_SECONDS` | `3600` | The longest life (`exp` − `iat`) of an embed token, 60 to 3600 seconds. |

What to know when you run it:

- **Nothing in the frame's address but the token changes what is shown.** A token that was
  changed, has expired, lives too long, or was signed with a revoked key shows one fixed
  page, "This chart is not available.", with status 404, whatever was wrong. The reason is
  in the api's log as `embed.refused`, with the key's id, never the token.
- **Only the key's origins can frame it.** The answer carries `Content-Security-Policy:
  frame-ancestors` with exactly those origins; a browser on any other page refuses to show
  the frame. Changing a key's origins and revoking a key take effect on the next request.
- **The edge must leave three headers alone on `/api/embed/*`.** The bundled Caddyfile sets
  `Content-Security-Policy`, `X-Frame-Options` and `Cross-Origin-Resource-Policy` on every
  other path and passes the api's own through on this one. If you run another proxy in
  front (CapRover's nginx, an ingress controller, a CDN) and it adds `X-Frame-Options` or a
  `Content-Security-Policy` of its own, exempt `/api/embed/` there too, or every frame is
  blocked. CapRover's nginx and the chart's ingress add neither by default.
- **The token is in a URL.** Tabayyun logs the path without its query, answers `no-store`
  and `no-referrer`, and stores no token. A proxy of your own that logs full request lines
  will log tokens: keep their life short and such logs protected.
- **No secret is stored.** A key's secret is derived from `TABAYYUN_SESSION_SECRET` and the
  key's id. Rotating the session secret ends every embed key (as it ends sessions, share
  links and API tokens): make new keys afterwards and hand out their secrets. An install
  without a session secret cannot make a key. To replace one key's secret, revoke the key
  and add another.
- **Limits.** 120 frames a minute per client address and 600 per key; 30 refused tokens a
  minute per address, after which that address gets 429 until the minute ends. A workspace
  has at most 20 keys that are not revoked, a key at most 10 origins.
- **The viewer is nobody.** A frame signs no one in and sets no cookie. Whoever can see your
  page can see the chart, and can copy the frame's address and open it until the token
  expires: sign tokens only for viewers who may see the series.

## Worker

Runs execute in a separate process. The compose bundle starts one `worker` service from the
api image with `TABAYYUN_ROLE=worker`; it waits until the api has migrated the schema (it
exits with code 3 and restarts until then) and processes the queues `runs`, `maintenance`,
`mail` and `fetch`. Scale it with `docker compose up -d --scale worker=2`; each worker runs
`TABAYYUN_WORKER_CONCURRENCY` jobs at once. `GET /healthz` on the api reports
`queue: {pending, running}`.

`TABAYYUN_WORKER_QUEUES` (comma-separated) names the queues a worker serves. Unset, a worker
serves every queue, and the `plugins` queue only when it has a plugin directory
(`TABAYYUN_PLUGIN_DIR`). The bundle sets it on both workers.

### Workers on several nodes

Workers on any number of hosts share the queues of one database (spec 091). A second host
runs only a worker (the image with `TABAYYUN_ROLE=worker`), against the Postgres of the
first host and the same cache. Nothing else joins them: the queue is in Postgres.

**The second host.** The bundle's `worker` service cannot be used there as it is: it sets
`TABAYYUN_DATABASE_URL` to the bundle's own `postgres` in its `environment`, which wins
over `.env`, and it waits for a local `api`. Copy `compose.yaml` and the first host's
`.env` to the second host and put this file beside them as `compose.worker.yaml`:

```yaml
# Second host: a worker only. Start it with
#   docker compose -f compose.yaml -f compose.worker.yaml up -d --no-deps worker
services:
  worker:
    # No api on this host to wait for. The worker itself refuses to start until the schema
    # is at head (exit code 3) and is restarted until the first host's api has migrated.
    depends_on: !reset {}
    environment:
      # The Postgres of the first host, as the app login.
      TABAYYUN_DATABASE_URL: postgresql+psycopg://tabayyun_app:${TABAYYUN_APP_DB_PASSWORD}@${TABAYYUN_DB_HOST:?the first host's address}:${TABAYYUN_DB_PORT:-5432}/tabayyun
      TABAYYUN_NODE_NAME: ${TABAYYUN_NODE_NAME:?a name for this node}
      # The cache every node sees: S3 (with the TABAYYUN_S3_* settings of .env) ...
      TABAYYUN_CACHE_URL: ${TABAYYUN_CACHE_URL:?s3://bucket/prefix, or /data/cache on a shared mount}
    volumes: !override
      # ... or a folder that every node mounts (NFS and the like), at the same place.
      - ${TABAYYUN_SHARED_CACHE_DIR:-cache}:/data/cache
      - ${TABAYYUN_DROP_DIR:-./drop}:/data/files:ro
      - ${TABAYYUN_PUBLISH_DIR:-published}:/data/published
```

In the second host's `.env` add `TABAYYUN_DB_HOST`, `TABAYYUN_NODE_NAME` and
`TABAYYUN_CACHE_URL` (and, for a shared folder, `TABAYYUN_SHARED_CACHE_DIR` with the host
path of the mount; the first host's api and worker must then use that same mount for
`/data/cache`, through an override of their `cache` volume). `--no-deps worker` starts the
worker alone: no web, api or postgres on this host. `!reset` and `!override` need Docker
Compose 2.24.4 or newer. The same holds for the publish folder and the drop folder when
Parquet targets or file sources are used: a job runs on whichever node takes it.

**What the first host must expose.** Its Postgres port, to the second host only. The
bundle does not publish Postgres and should not: add the port on the first host in an
override of your own, bound to the address of the private network between the hosts, and
let the host firewall admit the second host alone:

```yaml
# First host, compose.override.yaml
services:
  postgres:
    ports:
      - "10.0.0.5:5432:5432"   # the first host's address on the private network, never 0.0.0.0
```

The connection is not encrypted by the bundle's Postgres: use a private network or a
tunnel (WireGuard, a VPN) between the hosts, not the internet. The second host needs no
other port of the first, and the first needs none of the second.

- **No job runs twice.** Postgres hands a job to one worker. Jobs that work on one object
  also carry that object's lock (`run:<id>`, `correction:<id>`, `publication:<id>`,
  `flow_run:<id>`, `rescore:<series id>`, and as before `source:<id>` for fetches), so two
  jobs on one object run one after the other.
- **`TABAYYUN_NODE_NAME`** names the node: at most 63 characters of letters, digits, `.`,
  `_` and `-`; unset, the host name (in a container: the container's id, so set it). It is
  the worker's name in Procrastinate and the field `node` of every line the worker logs.
- **A dead node's jobs are taken up by the others.** Every worker sends a heartbeat every
  ten seconds. Once a minute the task `tabayyun.requeue_stalled_jobs` (on the
  `maintenance` queue, so at least one worker must serve it) puts back every running job
  whose worker sent none for `TABAYYUN_WORKER_STALLED_AFTER_S` seconds (default 120, 30 to
  3600) and deletes that worker's row. A job is therefore back in the queue at most that
  long plus one minute after its node died. The log line is `jobs.requeued` with `task`,
  `queue`, `job_id` and `worker_id`. Procrastinate keeps no name of a worker, only an id:
  search the logs for `worker_id` to find the `node` that had it (every line a job writes
  carries both).
- **A job that is put back runs a second time**, and each task is written for that: a run
  that had finished is left alone and one that was under way starts again; a fetch goes on
  from what is in the cache; a correction or a repair-flow run that was under way ends as
  failed with "worker lost" and is proposed or fired again; an email whose worker died
  between the send and the record of it is sent twice. The whole table is in
  `docs/specs/091-multi-node-workers-and-flight.md`.
- **Do not set the limit below the longest pause of a healthy worker.** A worker whose
  heartbeat stops while it is alive (the database unreachable from that node for longer
  than the limit) loses its jobs to another node while it may still be working on them.
  The results are stored once, by whichever finishes first, but the work is done twice.

**Every node must see the same Parquet cache.** `TABAYYUN_CACHE_URL` is either
`s3://bucket[/prefix]` or a path on a volume that all nodes mount (NFS, CephFS, a cluster
file system). A worker cannot tell a shared folder from a private one: with a private
folder per node, a fetch on one node writes samples that the run on another node does not
find, and runs fail with "no cached data in window" or check half the data. Each worker
logs `worker.start` with `node` and `cache_scheme` (`s3` or `file`); with `file`, check
that the path is the shared mount on every node. The api and, when you run it, the Flight
service read the same cache. The same holds for `TABAYYUN_PUBLISH_ROOT` when Parquet
publish targets are used, and for `TABAYYUN_FILE_SOURCES_ROOT`.

### Queue partitions

By default every run job is on the queue `runs`, and one workspace with a long backlog
holds back all others. `TABAYYUN_RUN_PARTITIONS=N` (1 to 16; set it **alike on the api and
every worker**) splits the run queue: the jobs of a workspace (its runs, and the
re-scorings, corrections, publications and repair flows that belong to them) go to
`runs.<k>` with `k = crc32(workspace id) mod N`, always the same one for a workspace. Runs
with a plugin check still go to `plugins`.

`TABAYYUN_WORKER_QUEUES` then gives nodes to partitions:

```sh
# node A and node B: two partitions each, and the other queues on node A
TABAYYUN_WORKER_QUEUES=runs.0,runs.1,maintenance,mail,fetch   # node A
TABAYYUN_WORKER_QUEUES=runs.2,runs.3                          # node B
```

- `runs` means the unpartitioned queue **and every partition** (`runs.0` to `runs.15`),
  whatever N is. A worker that serves `runs` (the bundle's default) leaves no job behind
  when you change N. A worker that names partitions serves those and not `runs`.
- A partition nobody serves keeps its jobs queued. Before you raise N from 1, make sure
  every partition `runs.0` to `runs.<N-1>` is named on some node, or keep one worker on
  `runs`; jobs already on `runs` need a worker that serves `runs` until they are done.
- Which workspace is on which partition is not shown in the web. It is
  `crc32(uuid bytes) mod N`; in Python: `zlib.crc32(uuid.UUID(workspace_id).bytes) % N`.
- The recovery task also watches the queues: a queue whose oldest waiting job has waited
  longer than `TABAYYUN_QUEUE_UNSERVED_AFTER_S` (default 900) is logged as
  `queue.unserved` with `queue` and `oldest_s`. Procrastinate does not record which queues
  a worker serves, so this goes by age alone: a queue that is served but overloaded for
  that long is named too.

## Arrow Flight

For clients that read much data (a year of a series into pandas, Polars, DuckDB or Spark)
there is an optional Arrow Flight service (spec 091, ADR-0038). It is a process of its own
from the api image (`TABAYYUN_ROLE=flight`, `python -m tabayyun.flight`) and is off unless
you start it:

```sh
docker compose --profile flight up -d      # or COMPOSE_PROFILES=flight in .env
```

It listens on `TABAYYUN_FLIGHT_HOST` (default `0.0.0.0`) and `TABAYYUN_FLIGHT_PORT`
(default 8815), which the bundle publishes on the host port `TABAYYUN_FLIGHT_PUBLISH`.
gRPC does not pass the bundle's Caddy. The service needs the database, the cache and
`TABAYYUN_SESSION_SECRET` (the key the tokens are hashed with), which it takes from the
same `.env` as the api; it refuses to start on a schema that is not at head (exit code 3,
it restarts until the api has migrated).

**TLS.** Tokens travel in a header, so production refuses plaintext. Two ways:

- *TLS in the service.* Put the certificate chain and its key (PEM) in a host folder, name
  the folder in `TABAYYUN_FLIGHT_CERT_DIR` (mounted at `/certs`, read-only) and set
  `TABAYYUN_FLIGHT_TLS_CERT=/certs/tls.crt` and `TABAYYUN_FLIGHT_TLS_KEY=/certs/tls.key`.
  The files must be readable by uid 10001. The service reads them at start: restart it
  after a renewal. Clients connect to `grpc+tls://host:8815`.
- *h2c behind a proxy.* A proxy that terminates TLS forwards HTTP/2 cleartext to the
  service; set `TABAYYUN_FLIGHT_ALLOW_PLAINTEXT=true` and do not publish the port beyond
  the proxy. With Caddy on another host name:

  ```caddyfile
  flight.tabayyun.example.com {
      reverse_proxy h2c://flight:8815
  }
  ```

  With nginx: `grpc_pass grpc://flight:8815;` in a `server` with `http2 on`. Clients
  connect to `grpc+tls://flight.tabayyun.example.com:443`.

**Authentication** is an API token ("API tokens" above) of a service account of the
workspace, as `authorization: Bearer <token>` on every call. Any token that may read may
use Flight; it reaches the series of its own workspace only. The token is checked on every
call (a `do_get` is one call: a token revoked while a stream runs still gets the rest of
that stream, and no other).
Sessions and share links do not work here. Unlike the REST API, the service does not limit
failed attempts per address; limit the port to the networks your clients are on.

```python
import json
import pyarrow.flight as fl

client = fl.connect("grpc+tls://tabayyun.example.com:8815")
options = fl.FlightCallOptions(headers=[(b"authorization", b"Bearer " + token.encode())])
ticket = fl.Ticket(json.dumps({
    "series_id": "5b0c…",              # the series' id
    "from": 1767225600000000000,       # optional, ns since the epoch, inclusive
    "to": 1798761600000000000,         # optional, exclusive
    "layer": "raw",                    # or "corrected": the current corrected layer
}).encode())
table = client.do_get(ticket, options).read_all()    # ts, value, quality
```

The stream has the columns `ts` (`timestamp[ns, UTC]`), `value` (`float64`) and `quality`
(`uint8`: 0 good, 1 uncertain, 2 bad, 3 estimated), in time order, in record batches of at
most 65 536 rows. Without `from` or `to` that end is the end of what the cache holds of the
series. `get_flight_info` with a path descriptor of one element, the series id, returns the
schema and the ticket of the whole extent. Nothing else is offered (`list_flights`,
`do_put`, `do_exchange` and `do_action` answer `Unimplemented`).

| Status | When |
|---|---|
| `Unauthenticated` | no token, or one that is revoked, expired, unknown, or of a disabled account or one without a role |
| `NotFound` | a series that does not exist or is of another workspace |
| `InvalidArgument` | a ticket that is not this JSON, or `from >= to` |
| `Unavailable` | more than `TABAYYUN_FLIGHT_MAX_STREAMS` (default 8) streams at a time, or the cache or the database cannot be read: try again |

**Memory.** The service reads a window in slices of time of `TABAYYUN_FLIGHT_SLICE_ROWS`
rows (default 1 000 000) by the series' coverage records and holds one slice per stream, so
its memory is about streams × slice × 17 bytes plus the reader's overhead. Coverage spreads
the rows of a write evenly over its time range; a slice over a dense burst can hold more
rows than the setting, which the service logs as `flight.slice_larger`.

**Logs.** As the api and the worker (`service: flight`, with `node`). Each stream writes
`flight.get` with `token_id`, `series_id`, `layer`, `window`, `rows`, `duration_ms` and
`outcome`; a refused token writes `flight.rejected` with the reason and the token's id,
never the token.

## Explorer (SQL over the cache)

The web app's Explorer page and `POST /api/explorer/query` run one SQL `SELECT` over up to
eight series of a workspace in a time window (spec 093, ADR-0040). Every member of the
workspace may use it, and an API token with `read` (the request is a `POST`, so it carries
the `X-Tabayyun-Request: 1` header like every write). The engine is DataFusion; the query sees
one table per chosen series with the columns `ts`, `value` and `quality`, from the raw layer
or with the approved corrections laid over (`corrected`), and nothing else.

```bash
curl -sS https://tabayyun.example.com/api/explorer/query \
  -H "Authorization: Bearer $TABAYYUN_TOKEN" -H "X-Tabayyun-Request: 1" \
  -H "Content-Type: application/json" -d '{
    "sql": "SELECT quality, count(*) AS n, avg(value) AS mean FROM a GROUP BY quality",
    "tables": [{"name": "a", "series_id": "5ed6a8ee-587c-4eee-a709-c467894ee177", "layer": "raw"}],
    "start": "2026-12-01T00:00:00Z", "end": "2026-12-08T00:00:00Z"}'
```

**What a query cannot do.** Each query runs in a process of its own, started by the api
without a shell and with an environment that holds none of the api's variables (no database
URL, no secret, no proxy). The process gets the rows of the chosen series as files in a
private temporary folder and has no connection to PostgreSQL or to the cache's store. A
statement that is not a single query is refused before it runs (`CREATE`, `INSERT`,
`UPDATE`, `DELETE`, `DROP`, `COPY`, `SET`, `EXPLAIN`, several statements in one request); a
file path or a URL in place of a table name is an unknown table. A query that runs longer
than the timeout is killed with its process group and answers 408; the folder is removed in
every case. The SQL is not logged: the line `explorer.query` carries its SHA-256, the
workspace, the user (and token), the rows read and returned, the time and the outcome.

| Variable | Default | Meaning |
|---|---|---|
| `TABAYYUN_EXPLORER_ENABLED` | `true` | `false`: the route answers 404 (the page then shows that error). |
| `TABAYYUN_EXPLORER_TIMEOUT_S` | `10` | Wall-clock seconds of one query from the start of its process, 1 to 300; then it is killed (408 `explorer_timeout`). |
| `TABAYYUN_EXPLORER_MAX_INPUT_ROWS` | `2000000` | Rows the tables of one query may hold together, 1 000 to 50 000 000. Checked by the series' coverage before anything is read, and on the rows read after every slice of 250 000 rows by coverage (422 `explorer_too_many_rows`). Coverage only estimates, so each read of the cache also carries a row limit of its own (twice the rows still allowed plus 1 000): a stretch far denser than its coverage says is refused inside the cache reader, before its rows are loaded. The reader counts rows as stored, so a window whose samples were uploaded more than about twice over is refused although its rows would fit. |
| `TABAYYUN_EXPLORER_MAX_RESULT_ROWS` | `10000` | Rows returned, 1 to 100 000; more are cut and the answer says `truncated`. A result over 16 MiB (measured with every dictionary and view decoded) or over a million cells (rows × columns) is refused whatever its rows (422 `explorer_result_too_large`). |
| `TABAYYUN_EXPLORER_MEMORY_MB` | `512` | DataFusion's memory pool of one query in MiB, 64 to 16 384 (422 `explorer_out_of_memory`). The process's address-space limit is set from it. |
| `TABAYYUN_EXPLORER_MAX_CONCURRENT` | `2` | Queries one api process runs at a time, 1 to 16; one more answers 429 `explorer_busy`. A query whose client went away while its tables were read counts until that read has returned. |

**Memory and processors.** A running query is a second process in the api's container. It
holds its tables (about 25 bytes a row) and up to the memory pool; the api holds the same
tables while the query runs. Plan `TABAYYUN_EXPLORER_MAX_CONCURRENT` ×
(`TABAYYUN_EXPLORER_MEMORY_MB` + twice the tables) beside the api's own memory, or lower the
two settings on a small host. The pool bounds what DataFusion's operators reserve (joins,
aggregations, sorts), which is most of a query's memory and not all of it; the address-space
limit behind it is coarse, because DataFusion's allocator reserves about 2 GiB of address
space when it loads. A container memory limit remains the hard bound, and it is the
kernel that enforces it by killing a process of the container. The query's process raises
its own `oom_score_adj` to 1000 when it starts, so the kernel prefers it: the query then
answers `explorer_out_of_memory` and the api goes on. That is a preference, not a guarantee:
the kernel may kill the api instead, which fails its requests until the container restarts.
Give the container room for the plan above. The api itself needs up to about 150 MiB per
query to turn a result of the largest size (16 MiB, a million cells) into JSON. A query
computes on at most four threads. The limits are set with `setrlimit` and work on Linux;
the api's request holds one database connection of the pool while its query runs.

## Logs

The api and the worker write their log to standard output, one event per line, and nowhere
else (spec 055). With `TABAYYUN_ENV=prod` a line is one JSON object:

```json
{"timestamp": "2026-12-18T10:30:05.123Z", "level": "info", "event": "http.request", "logger": "tabayyun.request_log", "service": "api", "commit": "7d6c0fb", "request_id": "1f3a9c2e-7b1d-4c8e-9f00-aa11bb22cc33", "user_id": "5ed6a8ee-587c-4eee-a709-c467894ee177", "method": "POST", "path": "/api/runs", "status": 202, "duration_ms": 41.7}
```

| Key | Default | Meaning |
|---|---|---|
| `TABAYYUN_LOG_FORMAT` | `json` in `prod`, `console` otherwise | `json` for a log collector, `console` for a person reading a terminal; the fields are the same |
| `TABAYYUN_LOG_LEVEL` | `info` | `debug`, `info`, `warning` or `error`: the least severe level written. Health checks (`/healthz`) are logged at `debug` |

Every line has `timestamp` (UTC, milliseconds), `level`, `event`, `logger` and `service`
(`api` or `worker`), and `commit` when the image was built with one. The lines of uvicorn,
of the job library (Procrastinate), of the migrations and of Python's `warnings` have the same
keys; a traceback is the one field `exception`, never lines of its own. Line breaks and
control characters in a value are escaped, so a value cannot forge a line.

**Following one request.** The api gives every request an id, returns it as `X-Request-ID`
on every answer and names it in the body of a 500. It takes the id a client or a proxy in
front sends in `X-Request-ID` when that is 8 to 64 characters of `[A-Za-z0-9._-]`, and makes
its own otherwise, so an edge that sets the header and logs it joins its access log to the
api's lines. The web app shows the id with a server error ("… (request 1f3a…)"). Search the
log for `request_id`: the request's own lines, its access line (`http.request`: method,
path, status, duration, `user_id` when signed in) and the lines of every job the request
queued, which also carry `job_id` and `task`. A periodic job has a `job_id` and no
`request_id`. The id travels to the worker in the job's `queueing_lock` column
(`req:<request id>:<random>`), which Tabayyun uses for nothing else.

**Fields worth indexing:** `timestamp`, `level`, `event`, `service`, `request_id`, `job_id`,
`user_id`, `token_id` (the API token a request came with, spec 087), `status`, `path`,
`task`. `event` is a fixed name (`auth.rejected`,
`db.rls_violation`, `run.crashed`, `rate.limited`); a library's line has its message there.

**What is not in a line:** a share link's token (the path is written as
`/api/share/[token]/…`), query strings, request and response bodies, cookies, the
`Authorization` header and with it an API token (its id is logged, never the token), a
link's password, connector credentials, and a mail's recipients beyond their count. uvicorn's own access log is switched off (`--no-access-log` in the
image), and the api drops its lines should a start forget the flag. Lines do hold user ids
and client addresses: treat the log as personal data. A reverse proxy in front of the api
still logs the paths it sees, a share link's token included ("Shares" above).

**Shipping and keeping them is the operator's.** Tabayyun has no log shipper, no log file
and no retention setting: point the container runtime's log driver at whatever collects
logs. With Docker that is the `logging` key of a service (or `log-driver` in
`/etc/docker/daemon.json` for the whole host), for instance in a `compose.override.yaml`:

```yaml
services:
  api:
    logging: &tabayyun-logs
      driver: json-file        # or journald, syslog, fluentd, gelf, loki, awslogs
      options: {max-size: "50m", max-file: "5"}
  worker:
    logging: *tabayyun-logs
```

With a driver other than `json-file`, `local` or `journald`, `docker logs` and
`docker compose logs` no longer show the lines (or only a recent local copy, depending on
the Docker version): read them in the collector. Docker's default (`json-file` without
`max-size`) keeps everything on the host's disk until the container is removed, so set a limit or a shipping driver before a pilot. How long to
keep logs is your decision, with your data-protection officer: long enough to investigate
an incident, no longer than the purpose allows. Who signed in, who signed out, whose session
was ended, which sign-ins failed and which requests of a signed-in user were refused are
also in the audit log (**Admin** → Audit log, area "Sign-ins and refusals"), which lives in
Postgres, is append-only for the application (an event leaves it only through the retention
purge of the next section, which is off by default) and is covered by the database backup; the
identity provider records its side too once the realm's events are on (`deploy/caprover.md`,
section 4a). Exporting the audit log to another system is not built yet; how long its events
are kept is the next section.

## Audit log: retention and access reviews

**Retention** (spec 094, ADR-0041). The audit log (**Admin** → Audit log) keeps every event
unless a retention period is set:

| Setting | Default | What it is |
|---|---|---|
| `TABAYYUN_AUDIT_RETENTION_DAYS` | `0` | Days an audit event is kept. `0` keeps every event and nothing is ever removed. Otherwise 90 to 3650; any other value stops the process at start. |

Set it on the worker: once a day (03:47 UTC) its `purge_audit_events` job removes, org by
org, the events older than the period, and writes one event `audit.purged` per org that lost
any (how many, older than when, under which period). The worker's log has
`audit.purge_done` (orgs, removed, failed) and `audit.purge_failed` for an org whose purge
did not commit; the next day's run makes up for it.

- The app login still has no `DELETE` on `audit_events`. The job calls the database function
  `tabayyun_purge_audit_events` (migration 0046), which refuses to remove an event younger
  than 90 days whatever the setting says, and only purges the org of the calling transaction.
- A purged event is gone: nothing archives it first. If your policy asks for a longer record
  than the period, keep database backups (`docs/runbooks/backup-and-restore.md`) for that
  long, or export the log before you shorten the period. A restore of an older backup brings
  old events back, and the next run removes them again.
- Choose the period from your own obligations; `docs/compliance/data-retention-and-disposal-policy.md`
  has the place to write it down.

**Access review** (spec 094). An org owner or admin (with a fresh passkey sign-in, like every
admin route; never an API token) reads who holds which access:

- `GET /api/admin/access-review?format=csv` (or `json`): members, workspace access (direct,
  through a team, through the org role), teams, service accounts, API tokens, embed keys,
  open invitations and live shares, read in one database snapshot. No token, key, password
  or hash is in it. The CSV's SHA-256 is in the header `X-Tabayyun-Content-SHA256` and in
  the JSON's `sha256`: the same state gives the same hash in both formats.
- `POST /api/admin/access-review/attestations` with that `sha256` and a `note` records that
  the review was done; `GET` on the same path lists the last 50 sign-offs. A sign-off needs
  an export of the same org from the last 30 days.
- Each export and each sign-off is an audit event (`access_review.exported`,
  `access_review.attested`). In the web app: **Admin** → Access review. The procedure is
  `docs/compliance/access-review-procedure.md`; the rest of the SOC 2 readiness pack is in
  `docs/compliance/` (it is preparation material, not a report and not legal advice).

## Licence

Offline licensing (spec 095, ADR-0042). **It is off unless a public key is configured**, and
that is the default of every image this project publishes: nothing is checked, limited or
gated. The other settings of this section are then not used but still validated at start: a
grace period out of range, or both `TABAYYUN_LICENCE_FILE` and `TABAYYUN_LICENCE`, stop the
process. Whoever distributes a build with
licensing gives you the line for `TABAYYUN_LICENCE_PUBLIC_KEYS` and a licence file.

| Setting | Default | What it is |
|---|---|---|
| `TABAYYUN_LICENCE_PUBLIC_KEYS` | empty | Comma-separated `key_id:base64` pairs, each a raw 32-byte Ed25519 public key. Empty: licensing is off. Not a secret. A malformed list stops the process at start. |
| `TABAYYUN_LICENCE_FILE` | unset | Path of the licence file inside the container. In the compose bundle: `/licence/licence.txt`, with the file in the host folder `TABAYYUN_LICENCE_DIR` (default `./licence`, beside `.env`; mounted read-only). |
| `TABAYYUN_LICENCE` | unset | The licence's one line of text itself, where no folder can be mounted (CapRover, the Helm chart's Secret). At most one of the two; both set stops the process at start. |
| `TABAYYUN_LICENCE_GRACE_DAYS` | `14` | Days after the licence's end during which what it allows still holds, 0 to 90. |

The same four values on the api, on every worker and on the Flight service: each reads the
licence itself, and each enforces its part.

**Installing and renewing.** Put the file in the licence folder and start (or restart) the
stack. A licence file is read at start and again when its modification time or size
changes, looked at once a minute: replace the file (copy the new one over it, or rename it
into place) and the new licence holds within a minute, without a restart. With
`TABAYYUN_LICENCE` a renewal is a new value and a restart. A licence is one line,
`TBY1.<payload>.<signature>`, at most 16 KiB; it names the customer, the period and what it
allows. It works without any network access: nothing is activated and nothing is fetched.

**What a licence names.** How many series and how many seats the whole install may have (a
seat is a person who is a member of an organisation and not disabled; service accounts are
no seats), which check packs run beyond the generic `tby` checks (`energy`, …), and which
optional features are on: `explorer`, `embeds`, `flight`, `plugins`, `api_tokens`,
`reports`, `repair_flows`. Everything else is never gated.

**States.** An org owner or admin reads the state, the customer, the period, the
entitlements and the usage under **Admin → Licence** (`GET /api/admin/licence`); every
signed-in user sees a banner from 30 days before the end (`GET /api/licence`).

| State | When | What holds |
|---|---|---|
| `valid` | the signature is good, the period runs, more than 30 days are left | what the file names |
| `expiring` | 30 days or fewer are left | what the file names; everyone sees the notice (it can be dismissed for the session) |
| `grace` | past the end, within the grace days | what the file names; the notice stays |
| `expired` | past the grace days | nothing |
| `not_yet_valid` | before the licence's `not_before` | nothing |
| `invalid` | not a licence, an unknown key id, a signature that does not match, a bad field | nothing; the admin page says why |
| `missing` | a key is configured and no licence is given, or the file is not there | nothing |

With nothing, the install **keeps running on what exists**: sign-in, every read, runs of
existing suites, alerts and the admin area work, and nothing is deleted or hidden. What is
refused is growth and the optional features:

- a new series (an upload that names a new series, registering points of a source) answers
  403 `licence_limit`; a file-drop scan records a file whose new series do not fit as
  failed, with the reason, and reads the other files. Once there is room, drop that
  file again under a new name or with changed content: the same bytes over the same path
  are not read again.
- an invitation is not accepted while no seat is free: the invited person signs in, sees
  "No access yet" with the reason, and joins at a later sign-in. Inviting is never refused;
  **Admin → Licence** says when open invitations cannot all be accepted. The first owner
  (`TABAYYUN_ADMIN_EMAIL`) is never held to the limit.
- a check of a pack the licence does not name is skipped; the run succeeds and lists it
  under its skipped checks with the reason `licence`, and the suite editor marks it.
- the routes of a feature the licence does not name answer 403 `licence_required`; its
  page shows "Not part of this licence". Deleting always works: a token can be revoked, a
  key, a report or a flow removed, in every state. Without `api_tokens`, requests that come
  with an API token are refused too; without `embeds`, frames show their refusal page;
  without `flight`, `DoGet` is refused; without `reports` or `repair_flows`, the schedules
  do not fire (they do again once the licence names the feature).

**Logs and audit.** A change of state or of licence is the audit event `licence.changed` in
every organisation and the api's log line `licence.state`. Each process logs `licence.read`
when what it read changes (with the reason for a file it refused), the worker logs
`licence.expiring` once a day in the last 30 days and in the grace days, and
`licence.skipped` once a day for a schedule it did not fire. A refused request is the line
`licence.refused`. Two refusals are the line `licence.limit` instead: an invitation left
open at sign-in because no seat is free (the api's log), and a file-drop file whose new
series do not fit (the log of the process that runs the scan, normally the worker). No
line, event or answer holds the licence's text.

**What it is not.** A licence binds an operator who means to keep to it. It is not bound to
a machine, it is not checked online, and the state comes from the host's clock: keep the
clock synchronised, as for everything else here. See `docs/architecture/threat-model.md`,
"Licence".

### Issuing a licence (the vendor)

On a machine that holds the signing key, which is never an install:

```bash
# once: a key pair. The private key goes to FILE (mode 0600, never overwritten); the line
# printed is what installs get as TABAYYUN_LICENCE_PUBLIC_KEYS.
python -m tabayyun.licence keygen --key-id acme-2027 --out-private /secure/acme-2027.pem

# per customer: prints the licence (one line) to standard output
python -m tabayyun.licence issue --private /secure/acme-2027.pem --key-id acme-2027 \
  --id L-2027-0042 --customer "Example Plant GmbH" --expires 2028-12-31 \
  --max-series 5000 --max-seats 40 --pack energy --feature explorer --feature reports \
  > licence.txt

python -m tabayyun.licence show licence.txt      # the payload as written; nothing is checked
python -m tabayyun.licence verify licence.txt    # against TABAYYUN_LICENCE_PUBLIC_KEYS (or --public-keys)
```

`--max-series` and `--max-seats` left out mean no limit; `--pack '*'` and `--feature '*'`
allow all. `--expires` takes a date (its last second, UTC) or an RFC 3339 time in UTC. The
private key is read from the file named on the command line only: never from an environment
variable, and it is never printed or logged. Keep it off every install and out of every
repository. To change keys, make a new pair under a new key id and give installs both lines,
comma-separated, until no licence of the old key is in use.

## Plugin checks

An operator can add checks written in Python without a release (spec 046, ADR-0025; the
author guide is [`docs/plugins.md`](../docs/plugins.md)). A plugin is a folder with a
`plugin.yaml` and its Python files; `deploy/examples/plugins/example` is one to copy.

1. Put the plugin's folder into the host folder `TABAYYUN_PLUGINS_DIR` (default
   `deploy/plugins`, created empty by Docker when it is missing). The api and the plugin worker
   mount it read-only at `/plugins`. Files there must be readable by uid 10001.
2. Enable the plugin worker: set `COMPOSE_PROFILES=plugins` in the bundle's `.env`, then
   `docker compose up -d` in the bundle's folder (an install from "Run on any Docker host"
   has `compose.yaml` there; from a checkout of the repository it is
   `docker compose -f deploy/compose.yaml up -d`). Put the profile into `.env` rather than
   passing `--profile plugins` by hand: a promotion from GitHub Actions and every later
   `docker compose pull` and `up -d` run without that flag, and would then leave the plugin
   worker on its old image while the api and the worker move on. It is the `plugin-worker`
   service: the api image
   with `TABAYYUN_WORKER_QUEUES=plugins` and limits on memory, CPUs and processes
   (`TABAYYUN_PLUGIN_WORKER_MEMORY`, default 6g; `TABAYYUN_PLUGIN_WORKER_CPUS`, default 2).
3. Restart the api and the plugin worker after adding, changing or removing a plugin: both
   read the manifests when they start. `GET /api/plugins` lists what the api loaded, the
   folders that failed with the reason, and the sandbox layers of the api's host; the worker
   logs its own as `plugins.sandbox` when it starts.
4. Add the check (`plugin.<plugin>.<check>`) to a suite in the suite editor.

A run with an enabled plugin check is queued on `plugins`. **Without a worker that serves
that queue the run stays `queued`**: nothing fails it, and the reaper only ends runs that
were `running` for too long. If runs of a suite with a plugin check do not start, check that
the profile is enabled.

| Variable | Default | Meaning |
|---|---|---|
| `TABAYYUN_PLUGIN_DIR` | unset | The plugin directory inside the container; the bundle sets `/plugins` on the api and the plugin worker. Unset: no plugins. |
| `TABAYYUN_PLUGIN_SANDBOX` | `required` | `required`: plugin checks run only with every sandbox layer (resource limits, Landlock, seccomp), else they are skipped with the reason. `relaxed`: run with the layers the host has; refused at start with `TABAYYUN_ENV=prod`. |
| `TABAYYUN_PLUGIN_TIMEOUT_S` | 30 | Wall clock of one check on one series. |
| `TABAYYUN_PLUGIN_MEMORY_MB` | 2048 | Address-space limit of one plugin child process. |
| `TABAYYUN_PLUGIN_CPU_S` | 300 | CPU seconds of one plugin child process (one per plugin and run). |

The sandbox needs a Linux kernel with Landlock (5.13 or later; before 6.2 Landlock cannot
forbid truncating a file and the seccomp layer does it; 6.7 adds its TCP rules, 6.12
its signal scoping) and seccomp, and a container runtime whose own seccomp profile lets a
process restrict itself (Docker's default does). It needs no privileges, capabilities or
user namespaces. On a host without Landlock the checks are skipped as
`sandbox unavailable: landlock`. It keeps a faulty or curious plugin away from the worker's
environment, files and network; it is not a boundary for hostile code, so install only
plugins you have read. Elsewhere (CapRover, your own orchestration): run a second worker
from the api image with `TABAYYUN_ROLE=worker`, `TABAYYUN_WORKER_QUEUES=plugins`, the plugin
folder mounted read-only and `TABAYYUN_PLUGIN_DIR` pointing at it, give the api the same
folder and variable, and set the container's memory, CPU and process limits there.

## Live events

The web app holds one `text/event-stream` request to `GET /api/events` per open tab (spec
030). The api sends a comment every `TABAYYUN_EVENTS_HEARTBEAT_S` seconds (default 15), so a
proxy with an idle timeout of a minute keeps the stream, and ends each stream after
`TABAYYUN_EVENTS_MAX_AGE_S` (default 900); the browser connects again. One api process
serves at most `TABAYYUN_EVENTS_MAX_STREAMS` streams (default 200). From its first stream
until it shuts down, also after the last tab was closed, an api process holds one database
connection more than its pool (`application_name` `tabayyun-events`): count one per api
process in the database's connection budget. The bundled Caddy passes the stream on as it comes;
behind nginx the response's `X-Accel-Buffering: no` turns buffering off for it. A proxy that
buffers or blocks the stream costs only the live updates: the pages load as before.

## Alerts

Alert rules (spec 031) are evaluated after every run and delivered by the worker (queue
`mail`, served by the bundled worker without further settings). A notification a worker
left unfinished is queued again within fifteen minutes by a periodic task. Email needs
`TABAYYUN_SMTP_HOST` and `TABAYYUN_SMTP_FROM`, the same account that sends invitations;
without it email notifications are recorded as `skipped`. A webhook's signing secret is stored
sealed with `TABAYYUN_MASTER_KEY`; without the key webhooks work unsigned and a secret cannot
be saved. Webhooks leave from the worker and obey the connectors' address policy: private and
loopback addresses are refused unless that policy allows them, and redirects are not followed.
Links in notifications start with `TABAYYUN_PUBLIC_URL`. `python -m tabayyun.secrets rotate` (key
rotation) re-encrypts the rules' secrets together with the sources' credentials.

## Reports

Quality reports (spec 048; guide: [`docs/reports.md`](../docs/reports.md)) need no setting of
their own. What to know when you run them:

- A report's schedule and its email are the **worker's** work (`run_due_reports` every
  minute and `generate_report` on the `maintenance` queue, `send_report_email` on `mail`).
- The email uses `TABAYYUN_SMTP_HOST` and `TABAYYUN_SMTP_FROM`, as invitations and alerts
  do. Without them an issue is still made and its email is marked "skipped". Each email
  carries a PDF and a CSV (the CSV only up to 5 MB): check the relay's size limit.
- `TABAYYUN_PUBLIC_URL` puts a link to the issue's page into the email.
- The PDF is drawn in Python (ReportLab, a dependency of the api image); no browser and no
  system package is needed.

## Schema migrations

The api image runs `python -m tabayyun.db.migrate upgrade head` (the packaged Alembic
migrations) on every start, before uvicorn, so a deployment
upgrades the schema in place; the migration is idempotent and a failed one stops the new
container while the previous release keeps serving. The API refuses to serve (exit code 3)
when the database is at a different revision than the migrations it ships with, and
`GET /api/version` reports `schema_revision`. `TABAYYUN_TIMESCALE` (`auto` by default)
controls whether findings, metrics and scores become hypertables: `on` requires the
extension, `off` never uses it (Apache-2-only mode, ADR-0003). Take a `pg_dump` before
upgrading a production database.

Migration 0019 (Procrastinate 3.12) builds an index on the job queue concurrently before its
other steps; if the api stops during that build, its next start drops the unfinished index
and builds it again.

Migration 0018 fills `score_days` from `scores` in one statement inside the migration's
transaction; on an installation with millions of scores the api's start takes that long once.

## Database logins and row-level security

Every tenant table has a row-level security policy keyed by the org of the transaction
(spec 007, ADR-0007), so the api and the worker must not log in as a role that bypasses it:

| Setting | Login | Used by |
|---|---|---|
| `TABAYYUN_MIGRATION_DATABASE_URL` | the table owner (in the bundles, the database superuser `tabayyun`) | the api's migration step only |
| `TABAYYUN_DATABASE_URL` | `tabayyun_app` (the role itself, or any login that is a member of it): no superuser, no `BYPASSRLS`, not owner | every request and job of the api and the worker |

The migration step creates or updates the app login with the password in
`TABAYYUN_DATABASE_URL`, so switching needs only the two URLs. Without
`TABAYYUN_MIGRATION_DATABASE_URL` migrations use `TABAYYUN_DATABASE_URL` (a single dev login).
At startup the api and the worker check their login: a superuser, a `BYPASSRLS` role or the
table owner logs `db.rls_bypassed` (an error in prod; spec 015 turns it into a refusal to
start). A write refused by a policy is a bug and logs `db.rls_violation`.

Pitfalls: a pooler in transaction mode is fine (the org is set per transaction with
`set_config(..., true)`), but never set `app.org_id` at session level. TimescaleDB chunks get
RLS through the `tabayyun_chunk_rls` event trigger; creating it needs a superuser owner.

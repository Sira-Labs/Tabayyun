# Deploying on CapRover

CapRover already provides the reverse proxy, TLS and container scheduling, so the compose
bundle is not used there (its Caddy would fight CapRover's nginx for ports 80/443). Instead,
three CapRover apps run the published images; CapRover's nginx terminates TLS and the web
app's Caddy proxies `/api` to the API app over the internal network.

```
Internet ──▶ CapRover nginx (TLS) ──▶ tabayyun-web (Caddy :80) ──/api──▶ tabayyun-api (:8000)
                                                                              │
                                                                     tabayyun-db (TimescaleDB)
```

## Staging and production (ADR-0016)

Two independent CapRover servers at Hetzner, shared with Arqam and Suffa (Sīra family,
Arqam ADR-0020):

| Server | Apps | Domain | Data |
|---|---|---|---|
| **Staging and tools** (the current server) | `tabayyun-db-stg`, `tabayyun-api-stg`, `tabayyun-worker-stg`, `tabayyun-web-stg`; GlitchTip and uptime checks for both servers | `tabayyun-stg.siralabs.org` | test data only |
| **Production** (new server in Germany) | `tabayyun-db`, `tabayyun-api`, `tabayyun-worker`, `tabayyun-web`, its own `rustfs`, and Keycloak once it serves real users | `tabayyun.siralabs.org` | real people's data, and only there |

Sections 1–4 below set up one server's apps with the production names. On staging every app
name gets the `-stg` suffix, and so does every internal address that names an app:

| Setting | Production | Staging |
|---|---|---|
| `TABAYYUN_MIGRATION_DATABASE_URL`, `TABAYYUN_DATABASE_URL` host | `srv-captain--tabayyun-db` | `srv-captain--tabayyun-db-stg` |
| `TABAYYUN_API_UPSTREAM` (web app) | `srv-captain--tabayyun-api:8000` | `srv-captain--tabayyun-api-stg:8000` |
| `TABAYYUN_CACHE_URL` bucket | `s3://tabayyun-cache` | `s3://tabayyun-stg-cache` |
| Persistent directory label of the db | `tabayyun-pgdata` | `tabayyun-stg-pgdata` |

A staging app that keeps an unsuffixed address talks to the old apps on the same server.
`srv-captain--rustfs` resolves only inside one CapRover, so each server runs its own RustFS
and that endpoint name stays the same.

CapRover cannot rename an app: its name is also its internal address. The current install
can therefore either stay as staging under its unsuffixed names (route A in "Move from one
server to two", section 5; the names `release.yml` deploys to by default) or be replaced
by new `-stg` apps (route B). Either way, only the server tells staging and production
apart; the table above describes route B.

Rules:

- Personal data of real people lives only on production. People who used the current
  install sign up again on production; nothing is copied across.
- Staging and production have separate secrets: database passwords, session secret, S3 keys,
  OAuth clients and CapRover app tokens.
- `main` deploys to staging automatically; production runs the image digest staging runs,
  after the owner approves it (section 5).
- Production Postgres is backed up continuously (section 7); restore drills go into a
  throwaway database on the production server, never into staging.

## 1. Database app: `tabayyun-db`

- Apps → One-Click Apps/Databases is **not** used (it lacks TimescaleDB). Create a plain app
  named `tabayyun-db` with **Has Persistent Data** ticked.
- Deployment tab → *Deploy via ImageName*: `timescale/timescaledb:2.30.1-pg17`
- App Configs:
  - Environment variables: `POSTGRES_USER=tabayyun`, `POSTGRES_PASSWORD=<generated>`,
    `POSTGRES_DB=tabayyun`. Generate the password with `openssl rand -hex 24`: hex is safe
    inside the database URL, while base64 may contain `/` or `+`.
  - Persistent directory: path in app `/var/lib/postgresql/data`, label `tabayyun-pgdata`
  - Do not map a host port; the API reaches it as `srv-captain--tabayyun-db:5432`.
- Check before the first real data: App Configs must show the persistent directory above,
  and on the server the service must mount it (an environment variable such as `PGDATA` does
  not keep anything):
  ```
  docker service inspect srv-captain--tabayyun-db --format '{{json .Spec.TaskTemplate.ContainerSpec.Mounts}}'
  ```
  It must name the label's volume: `tabayyun-pgdata`, or `captain--tabayyun-pgdata` on
  installations that started before CapRover 1.15 (`docker volume ls` shows which). `null`
  means the data lives in the container, and a restart (any Save & Update, or a server
  reboot) starts an empty database. CapRover cannot add persistent data to an existing app:
  delete and recreate it with the box ticked. The old container's data may survive in an
  anonymous volume (`docker volume ls`, 64 hex characters): copy it into the named volume
  with the database stopped before recreating the app, and run no `docker volume prune`
  until then.
- `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB` only apply when the data directory
  is created. Changing them later changes nothing in the database (the owner keeps its
  password), so leave them as they were; to change a password, `ALTER ROLE` in `psql`.

## 2. API app: `tabayyun-api`

- Create app `tabayyun-api` (persistent data ticked for the Parquet cache).
- App Configs:
  - Environment variables:

    | Name | Value |
    |---|---|
    | `TABAYYUN_ENV` | `prod` |
    | `TABAYYUN_MIGRATION_DATABASE_URL` | `postgresql+psycopg://tabayyun:<password>@srv-captain--tabayyun-db:5432/tabayyun` (the owner; migrations only) |
    | `TABAYYUN_DATABASE_URL` | `postgresql+psycopg://tabayyun_app:<app password>@srv-captain--tabayyun-db:5432/tabayyun` (the app login, see "Database logins" below) |
    | `TABAYYUN_SESSION_SECRET` | a generated value, e.g. the output of `openssl rand -base64 48` |
    | `TABAYYUN_CACHE_URL` | `/data/cache` (the image default; the older name `TABAYYUN_CACHE_DIR` still works) |
    | `TABAYYUN_TIMESCALE` | optional; `auto` (default) uses TimescaleDB when the extension exists, `off` never does |
    | `TABAYYUN_PUBLIC_URL` | the web app's address, e.g. `https://tabayyun.siralabs.org` (sign-in, section 4a) |
    | `TABAYYUN_OIDC_ISSUER` | the realm, e.g. `https://miftachun.apps.data-and-ai-dude.ch/realms/tabayyun` |
    | `TABAYYUN_OIDC_CLIENT_SECRET` | secret of the realm's `tabayyun-api` client (section 4a) |
    | `TABAYYUN_ADMIN_EMAIL` | the owner's email; becomes owner at its first verified sign-in |
    | `TABAYYUN_SIGN_IN_METHODS` | optional; default `google,github,passkey` |
    | `TABAYYUN_SMTP_HOST` | optional; `smtp-relay.gmail.com` sends invitation emails (spec 014); unset, invitations still work and the admin tells the person |
    | `TABAYYUN_SMTP_FROM` | with a host: the sender, e.g. `Tabayyun <tabayyun@data-and-ai-dude.com>` (a domain the relay may send for) |
    | `TABAYYUN_SMTP_PORT`, `TABAYYUN_SMTP_STARTTLS` | optional; defaults `587` and `true` |
    | `TABAYYUN_SMTP_USERNAME`, `TABAYYUN_SMTP_PASSWORD` | optional; the Google Workspace relay admits the server by IP and needs neither |
    | `TABAYYUN_INVITATION_TTL` | optional; how long an invitation stays open, default `14d` |
    | `TABAYYUN_SHARE_LINK_TTL`, `TABAYYUN_SHARE_LINK_MAX_TTL` | optional; the expiry of a share link made without one and the longest a link may have (spec 040), defaults `30d` and `365d`. Link tokens are hashed with `TABAYYUN_SESSION_SECRET`: rotating it ends every link |
    | `TABAYYUN_API_TOKEN_DEFAULT_DAYS`, `TABAYYUN_API_TOKEN_MAX_DAYS` | optional; the days an API token lives when it is issued without an expiry and the longest life one may be given (spec 087), defaults `90` and `366`. Tokens are hashed with `TABAYYUN_SESSION_SECRET`: rotating it ends every token |
    | `TABAYYUN_EMBED_MAX_SECONDS` | optional; the longest life of an embed token in seconds (spec 088), 60 to 3600, default `3600`. An embed key's secret is derived from `TABAYYUN_SESSION_SECRET`: rotating it ends every embed key. The web app's Caddy leaves the framing headers to the api under `/api/embed/*`; CapRover's nginx adds none of its own, so nothing is to be set there |
    | `TABAYYUN_AUDIT_RETENTION_DAYS` | optional; days an audit event is kept (spec 094), default `0`: every event is kept. Otherwise 90 to 3650; the worker's daily purge removes older events and writes `audit.purged`. The same value on the worker, which runs the purge. See "Audit log: retention and access reviews" in `deploy/README.md` |
    | `TABAYYUN_LICENCE_PUBLIC_KEYS`, `TABAYYUN_LICENCE`, `TABAYYUN_LICENCE_GRACE_DAYS` | optional; offline licensing (spec 095), off unless a public key is set, which is the default of the published images. With a key: comma-separated `key_id:base64` pairs in the first, the licence's one line of text in the second (CapRover mounts no file by itself; with a persistent directory of your own, `TABAYYUN_LICENCE_FILE` names the file's path instead, and only one of the two may be set), and the days a licence still holds after its end in the third (0 to 90, default `14`). The same values on the worker. A missing or invalid licence does not stop the start: sign in and read why under Admin → Licence. See "Licence" in `deploy/README.md` |
    | `TABAYYUN_MASTER_KEY` | encrypts connector credentials (spec 021): `openssl rand -base64 32`, kept in the password manager; the same value on the worker. Unset: sources work, but credentials cannot be stored |
    | `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS` | optional; comma-separated CIDRs of the plant networks connectors may reach, e.g. `10.20.0.0/16`. Private ranges are refused otherwise; loopback and cloud metadata always |
    | `TABAYYUN_CONNECTOR_ALLOW_PUBLIC` | optional, default `true`; `false` keeps connectors on the allowed networks only |
    | `TABAYYUN_RUN_FETCH_BUDGET_S` | optional, default `120`: how long a dataset run may spend fetching what the cache lacks; `0` turns it off |
    | `TABAYYUN_CHART_MAX_ROWS` | optional, default `10000000`: raw rows one chart or profile request may read; a larger window gets a "zoom in" answer |
    | `TABAYYUN_EXPLORER_TIMEOUT_S`, `TABAYYUN_EXPLORER_MAX_INPUT_ROWS`, `TABAYYUN_EXPLORER_MAX_RESULT_ROWS`, `TABAYYUN_EXPLORER_MEMORY_MB`, `TABAYYUN_EXPLORER_MAX_CONCURRENT`, `TABAYYUN_EXPLORER_ENABLED` | optional; the bounds of an Explorer query (spec 093): seconds before it is killed (default `10`), rows its tables may hold (`2000000`; the cache reader refuses a read that would load more than about twice what is still allowed, and rows uploaded more than twice over count against it), rows returned (`10000`), its memory pool in MiB (`512`), queries at a time per api process (`2`); `TABAYYUN_EXPLORER_ENABLED=false` switches the route off. Each running query is a process beside the api in the same container: leave it `TABAYYUN_EXPLORER_MAX_CONCURRENT` × (`TABAYYUN_EXPLORER_MEMORY_MB` + twice the tables: the api holds them too) of the container's memory. At the container's limit the kernel prefers to kill the query's process (it raises its own `oom_score_adj`), which is not a guarantee that it spares the api |
    | `TABAYYUN_CORRECTION_MAX_ROWS` | optional, default `5000000`: rows one correction may read; a larger window fails with "window too large" |
    | `TABAYYUN_LOG_FORMAT`, `TABAYYUN_LOG_LEVEL` | optional; with `TABAYYUN_ENV=prod` the log is JSON, one event per line, at `info` (spec 055; "Logs" below). `console` and `debug` are for reading it by hand |

    With `TABAYYUN_ENV=prod` the api refuses to start without the four sign-in settings
    (spec 013); staging runs `prod` too, so set up the realm (section 4a) first.

  - The image runs the schema migration (`python -m tabayyun.db.migrate upgrade head`) on every start before
    serving, so a redeploy upgrades the database in place; the app log shows the revision
    and `GET /api/version` reports it as `schema_revision`.
  - Persistent directory: `/data/cache`, label `tabayyun-cache`
  - Container HTTP port: `8000`
- HTTP Settings: no public domain needed (the web app proxies to it), and keep it so: the
  web app's Caddy sets `X-Real-IP`, on which sign-in rate limits are counted (spec 015). A
  direct route is safe only through a proxy that overwrites `X-Real-IP` with the client's
  address.
- Deployment tab → **Enable App Token**, copy it (used by CI below). For the first deploy,
  *Deploy via ImageName*: `ghcr.io/sira-labs/tabayyun-api:latest`.

## 3. Worker app: `tabayyun-worker`

Runs are executed by a worker process, not by the API. Create app `tabayyun-worker` with the
api image and one extra variable. The worker writes every successful upload to the Parquet
cache (spec 006): on a local directory by default, or on S3-compatible storage (section 3a),
which the live system uses.

| Name | Value |
|---|---|
| `TABAYYUN_ROLE` | `worker` |
| the api variables | identical to the api app (`TABAYYUN_ENV`, `TABAYYUN_DATABASE_URL` with the app login, `TABAYYUN_SESSION_SECRET`, `TABAYYUN_PUBLIC_URL` and the `TABAYYUN_SMTP_*` rows, since the worker sends the invitation emails, and the connector rows `TABAYYUN_MASTER_KEY`, `TABAYYUN_CONNECTOR_*` and `TABAYYUN_RUN_FETCH_BUDGET_S`, since the worker fetches, and `TABAYYUN_AUDIT_RETENTION_DAYS`, since the worker runs the purge, and the `TABAYYUN_LICENCE*` rows where licensing is on, since the worker enforces the licence in runs, scans and schedules); the worker never needs `TABAYYUN_MIGRATION_DATABASE_URL` |
| `TABAYYUN_CACHE_URL` and `TABAYYUN_S3_*` | see section 3a; without them the cache is `/data/cache` inside the container (tick persistent data with that path to keep it) |
| `TABAYYUN_WORKER_CONCURRENCY` | optional, default `2` |

- No HTTP settings: the worker serves nothing. Leave the container port at its default and
  do not enable HTTPS or connect a domain.
- Deployment tab → **Enable App Token**, copy it into the GitHub secret
  `CAPROVER_APP_TOKEN_WORKER`. The release workflow deploys the worker only when that secret
  exists, so nothing breaks before the app is created. First deploy via ImageName:
  `ghcr.io/sira-labs/tabayyun-api:latest`.
- The worker exits with code 3 until the api has migrated the schema to the same revision;
  CapRover restarts it. Its log shows `worker.start` with the revision once it runs.

## 3a. Cache store: RustFS

The Parquet cache lives on S3-compatible storage so later work (charts, several workers) can
share it. The live system runs RustFS (Apache-2.0); MinIO community builds ended in 2025.

1. One-time app `rustfs`: *Deploy via ImageName* `rustfs/rustfs:1.0.0` (pin the exact tag;
   upgrade deliberately), persistent directory `/data`, environment `RUSTFS_ACCESS_KEY` and
   `RUSTFS_SECRET_KEY` (strong root credentials), container HTTP port `9000`. No public
   domain for the S3 API; open the console (port 9001) only temporarily or over an SSH tunnel.
2. In the console: create bucket `tabayyun-cache` and an access key limited to it:

   ```json
   {"Version": "2012-10-17", "Statement": [
     {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      "Resource": ["arn:aws:s3:::tabayyun-cache/*"]},
     {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
      "Resource": ["arn:aws:s3:::tabayyun-cache"]}]}
   ```
3. On `tabayyun-worker` **and** `tabayyun-api` (the api reads the cache for series charts,
   spec 025), with identical values and no quotes around them:

   | Name | Value |
   |---|---|
   | `TABAYYUN_CACHE_URL` | `s3://tabayyun-cache` |
   | `TABAYYUN_S3_ENDPOINT` | `http://srv-captain--rustfs:9000` (internal network, S3 port 9000) |
   | `TABAYYUN_S3_ALLOW_HTTP` | `true` |
   | `TABAYYUN_S3_ACCESS_KEY_ID` / `TABAYYUN_S3_SECRET_ACCESS_KEY` | the limited key from step 2 |

   On staging, create bucket `tabayyun-stg-cache` and a separate key whose policy names
   `tabayyun-stg-cache` in both resources (the same JSON with the bucket name replaced), and
   use it on the `-stg` apps. Staging and production never share a key or a bucket.
4. Check: upload a CSV on `/runs/new`; the run's `stats.cache` shows `"written": true` and the
   bucket gains `raw/<source id>/<bucket>/<yyyy>/<mm>/part-*.parquet`. A store problem never
   fails a run: `stats.cache` then carries `"written": false` and the error, and the worker
   logs `cache.write_failed`.

## Database logins (spec 007)

Row-level security keeps each org's rows apart, and only works when the api and the worker
log in as `tabayyun_app` rather than the database superuser (`deploy/README.md`, "Database
logins and row-level security"). The api's migration step creates the `tabayyun_app` login
with the password from `TABAYYUN_DATABASE_URL`; nothing needs doing in the database itself.

Switching an existing install (once, **after** the release with migration 0004 is live:
`GET /api/version` shows `"schema_revision": "0004"`). Switching earlier locks the running
release out, because only 0004 creates the `tabayyun_app` login. Both apps must carry the
same app password, and `tabayyun-db` is not touched:

1. Generate the app password: `openssl rand -hex 24` (hex, because it sits in a URL).
2. `tabayyun-api` → App Configs: add `TABAYYUN_MIGRATION_DATABASE_URL` with the current
   `TABAYYUN_DATABASE_URL` value (the owner), then change `TABAYYUN_DATABASE_URL` to
   `postgresql+psycopg://tabayyun_app:<app password>@srv-captain--tabayyun-db:5432/tabayyun`.
   Save & Update: the api migrates as the owner, creates the login, then serves as it.
3. `tabayyun-worker` → App Configs: the same new `TABAYYUN_DATABASE_URL`. Save & Update.
4. Check: neither app logs `db.rls_bypassed` any more, and
   `SELECT usename FROM pg_stat_activity WHERE datname = 'tabayyun'` in the db app's
   terminal shows `tabayyun_app` for both.

Since spec 015 (v0.2.0), `prod` refuses to serve on a login that bypasses RLS: both apps log
`db.rls_bypassed` and exit with code 4, so make the switch before deploying v0.2.0.

## 4. Web app: `tabayyun-web`

- Create app `tabayyun-web` (no persistent data).
- App Configs → Environment variables: `TABAYYUN_API_UPSTREAM=srv-captain--tabayyun-api:8000`
  (Caddy inside the image proxies `/api` and `/healthz` there; `TABAYYUN_DOMAIN` stays
  unset so Caddy serves plain HTTP on :80 behind CapRover).
  - Optional `TABAYYUN_TRUSTED_PROXIES`: the addresses Caddy takes `X-Forwarded-For` from,
    default `private_ranges` (CapRover's nginx is on the overlay network). To narrow it, set
    the subnet `docker network inspect captain-overlay-network` shows, e.g. `10.0.1.0/24`.
- Container HTTP port: `80`.
- HTTP Settings: connect your domain (e.g. `tabayyun.example.com`), Enable HTTPS, Force HTTPS.
- Deployment tab → **Enable App Token**, copy it. First deploy via ImageName:
  `ghcr.io/sira-labs/tabayyun-web:latest`.

Open the domain: the page should show the API version and let you upload a CSV.

## 4a. Sign-in: Keycloak realm, Google and GitHub (spec 013)

Tabayyun signs people in through a Keycloak realm with Google, GitHub and passkeys, no
passwords. One realm per install: staging uses realm `tabayyun` on the current Keycloak
(`miftachun.apps.data-and-ai-dude.ch`); production gets its own Keycloak (ADR-0016). Below,
`<kc>` is the Keycloak host and `<public>` the install's address.

```mermaid
sequenceDiagram
    participant B as Browser
    participant W as tabayyun-web (/api)
    participant K as Keycloak realm
    participant G as Google or GitHub
    B->>W: GET /api/auth/login?method=google
    W-->>B: 302 to K (state, nonce, PKCE)
    B->>K: authorize
    K-->>B: 302 to G (kc_idp_hint)
    B->>G: sign in
    G-->>B: 302 to K broker endpoint
    B->>K: broker callback
    K-->>B: 302 to /api/auth/callback?code
    B->>W: callback
    W->>K: code + verifier + client secret
    K-->>W: ID token
    W-->>B: 302 to the app, session cookie
```

1. **Import the realm.** From a checkout of this repository:

   ```bash
   python3 deploy/keycloak/render.py https://<public> > tabayyun-realm.json
   ```

   Keycloak admin console → realm drop-down → **Create realm** → *Resource file*: the rendered
   file → Create. It sets the client's redirect URI, logout URIs and back-channel logout URL
   to `<public>`. A second install (production) renders with its own address.
2. **Client secret.** Realm `tabayyun` → Clients → `tabayyun-api` → Credentials → Regenerate,
   and copy it into the api app's `TABAYYUN_OIDC_CLIENT_SECRET`.
3. **Google.** Google Cloud console → APIs & Services:
   - OAuth consent screen: External, app name "Tabayyun", scopes `openid`, `email`, `profile`.
   - Credentials → Create credentials → OAuth client ID → *Web application*; authorised
     redirect URI `https://<kc>/realms/tabayyun/broker/google/endpoint`.
   - Keycloak → Identity providers → `google`: paste the client ID and secret → Save.
4. **GitHub.** GitHub → Settings (of the `Sira-Labs` organisation, or your account) →
   Developer settings → OAuth Apps → New OAuth App:
   - Homepage URL `https://<public>`; authorization callback URL
     `https://<kc>/realms/tabayyun/broker/github/endpoint`.
   - Generate a client secret; Keycloak → Identity providers → `github`: paste the client ID
     and secret → Save.
   - GitHub accounts whose primary email is not verified cannot sign in (spec 013 links only
     verified email).
5. **API settings.** Set the sign-in rows of section 2 on the api app, then Save & Update.
   `TABAYYUN_ADMIN_EMAIL` is the one person who becomes owner of the default org at their
   first sign-in; everyone else sees "No access yet" until an admin invites them (step 8).
6. **Check.** Open `<public>`: the sign-in page shows the three buttons. Sign in with Google
   as the admin email; the header shows your name, Settings → Account lists the device.
   `curl -s -o /dev/null -w '%{http_code}' https://<public>/api/series` answers `401`.
7. **Passkeys.** Signed in, Settings → Account → **Manage passkeys** opens Keycloak's account
   console → *Signing in* → Passkey → Set up. After that, "Sign in with a passkey" works on
   that device. A first sign-in always goes through Google or GitHub. Passkeys belong to the
   Keycloak host: a new Keycloak host (production) needs new passkeys.

8. **Invitations (spec 014).** Set the `TABAYYUN_SMTP_*` rows of section 2 on the api and
   the worker. Signed in with a passkey, open **Admin** → Members → Invite someone: an email,
   a role, and optionally a workspace and its role. The invitee signs in with Google, GitHub
   or a passkey under that address and is a member at once; someone already signed in
   presses "Check again" on "No access yet". Admin actions need a passkey sign-in from the
   last 12 hours; with Google or GitHub the panel asks for one. **Admin** → Audit log shows
   each step. An invitation whose email failed shows `email failed` with the server's reply;
   the API log has `mail.failed`.
9. **Keycloak's events (spec 055).** The realm file switches them on: user events (sign-ins
   and their failures, sign-outs, passkey registrations) and admin events (changes made in
   the admin console, without the changed representation, which can hold a secret), both
   kept for 90 days. A realm imported from an earlier file has them off: Realm settings →
   Events → *User events settings*: Save events on, Expiration 90 days; *Admin events
   settings*: Save events on, Include representation off, Expiration 90 days. Read them
   under Events in the realm's menu. Tabayyun records its own side in the audit log; the two
   join on the time and, for a sign-in, the user's email.

**Recovering an admin who lost every passkey** (operator step, spec 013): confirm the
person's identity out of band (a call on a known number, not the email that asked). Then in
Keycloak → Users → the user → Credentials, delete the passkey (WebAuthn passwordless)
credentials. They sign in with Google or GitHub and set up a new passkey. Note the reason and
date in the operations log.

## 4b. Logs (spec 055)

The api and the worker write JSON to standard output, one event per line, with a UTC time
stamp, the level, the event, `service` (`api` or `worker`) and the id of the request or job
the line belongs to. The fields, what never appears in a line and how to follow one request
are in `deploy/README.md`, "Logs"; the same holds here.

- **Reading them.** CapRover → Apps → `tabayyun-api` (or `-worker`) → Deployment → *App
  Logs*, or on the server `docker service logs srv-captain--tabayyun-api --since 1h`.
  To follow the request a user reports ("… (request 1f3a…)" under an error):

  ```bash
  for app in tabayyun-api tabayyun-worker; do
    docker service logs --raw --since 24h "srv-captain--$app" 2>&1 | grep -F '"request_id": "1f3a'
  done
  ```

  The api's lines of the request and the worker's lines of every job it queued come back,
  the worker's with `job_id` and `task`.
- **Shipping them.** Tabayyun ships nothing itself. CapRover runs the apps as Docker
  services with Docker's default log driver (`json-file`): to send the lines to a collector,
  set a log driver for the whole host in `/etc/docker/daemon.json` (`journald`, `syslog`,
  `fluentd`, `gelf`, `loki`) and restart Docker, or per app in App Configs → *Service Update
  Override*. The host-wide setting applies to containers made after it: a container that
  exists keeps the driver it was made with, and a driver named on the service (the override
  below) wins over the host's. Clearing the override in CapRover does not take the driver
  off a service that already has it, so after the host-wide change name the driver on each
  service once (here `journald`; use the one of `daemon.json`), which also replaces the
  containers, and check what they use:

  ```bash
  for app in tabayyun-api tabayyun-worker; do
    docker service update --log-driver journald --force "srv-captain--$app"
  done
  docker ps --filter name=srv-captain--tabayyun -q \
    | xargs docker inspect --format '{{.Name}} {{.HostConfig.LogConfig.Type}}'
  ```

  A driver's own options go with `--log-opt`. Neither command was run on a CapRover host
  for this page; they are from Docker's reference.

  `docker service logs` and CapRover's *App Logs* read the lines only with the `json-file`
  and `journald` drivers (and `local`): with any other driver, search for a request id in
  the collector instead of with the command above.

  The per-app override:

  ```yaml
  TaskTemplate:
    LogDriver:
      Name: json-file
      Options: {max-size: "50m", max-file: "5"}
  ```

  Without a limit, Docker keeps every line on the server's disk until the container is
  replaced. In the collector, index `timestamp`, `level`, `event`, `service`, `request_id`,
  `job_id`, `user_id`, `status`, `path` and `task`.
- **Keeping them.** How long is the operator's decision (the lines hold user ids and client
  addresses, so it is a data-protection one too); nothing in Tabayyun deletes or rotates
  them. Not yet decided for staging or production: see `docs/security/asvs-l2-self-assessment.md`, G4.
- **CapRover's nginx** in front of the web app keeps its own access log, in its own format
  and with the paths as requested, a share link's token included (`deploy/README.md`,
  "Shares"). It does not set `X-Request-ID`; the id starts at the api.
- **Who signed in** is in the audit log (**Admin** → Audit log → "Sign-ins and refusals"),
  and in Keycloak once the realm's events are on (section 4a, step 9).

## 5. Continuous deployment: staging, then promotion to production

Two workflows (ADR-0016):

- **`release.yml`**: every push to `main` (and every `v*` tag on a commit on `main`) builds,
  scans and publishes the images, then its `deploy-staging` job deploys them to the `-stg`
  apps and waits until staging serves the commit.
- **`promote.yml`**: Actions → promote → Run workflow on `main`, with the commit staging
  serves (`GET https://tabayyun-stg.siralabs.org/api/version` → `commit`). It checks that the
  commit is on `main` and live on staging (web, api and worker), pins the images to their
  digests, waits for the owner's approval on the `production` environment, deploys those
  digests (`tag@sha256:…`) to the production apps and waits until production serves the
  commit.

`sha-<short>` tags are immutable: a re-run of `release.yml` for the same commit leaves them
on the digest staging got, and runs for the same commit are serialised so two cannot create
the tag at once. Promotion resolves that tag to digests and deploys by digest, on CapRover
(`tag@sha256:…`) and on a compose host (`TABAYYUN_API_IMAGE`, `TABAYYUN_WEB_IMAGE`).

Both wait-until-live checks are `.github/scripts/wait-live.sh`, and both fail when their
environment has no `CAPROVER_WEB_URL`: CapRover accepts a deploy
before it pulls the image, so without the check a failed pull or a container that never
starts would leave the run green. It polls `<url>/version.json` (web image) and
`<url>/api/version` (api image) for the commit, and waits for a connected worker on that
commit (the worker names its database connections `tabayyun-worker/<commit>`). That shows a
worker on the commit is connected, not that the old one has stopped.

### GitHub settings (owner, once)

Settings → Environments:

| Environment | Deployment branches and tags | Protection | Variables | Secrets |
|---|---|---|---|---|
| `staging` | Selected: branch `main`, tag pattern `v*` | none | `CAPROVER_SERVER` (the current server's `https://captain.…`), `CAPROVER_WEB_URL=https://tabayyun-stg.siralabs.org`; for route B only: `CAPROVER_APP_API`, `_WEB`, `_WORKER` = `tabayyun-api-stg`, `tabayyun-web-stg`, `tabayyun-worker-stg` (unset, they default to `tabayyun-api`, `tabayyun-web`, `tabayyun-worker`) | `CAPROVER_APP_TOKEN_API`, `_WEB`, `_WORKER` of the staging apps |
| `production` | Selected: branch `main` | Required reviewer: the owner; prevent self-review off | `CAPROVER_SERVER` (the production server), `CAPROVER_WEB_URL=https://tabayyun.siralabs.org`; for a compose host instead: `DEPLOY_HOST`, `DEPLOY_USER` | `CAPROVER_APP_TOKEN_API`, `_WEB`, `_WORKER` of the production apps; `DEPLOY_SSH_KEY` for a compose host |

Then delete the repository-level `CAPROVER_*` variables and secrets (Settings → Secrets and
variables → Actions): repository values reach every job, environment values only the jobs
that bind the environment and pass its rules. The rules hold even if a branch edits a
workflow file: a job that names `production` from any branch other than `main` is refused
before it sees a secret.

Auto-merge and releases (ADR-0017):

- Settings → General → Pull Requests → **Allow auto-merge**.
- Activate both rulesets (CONTRIBUTING.md, "Repository settings"). `protect-main` now also
  requires the `CodeRabbit` status; update it if it was imported before.
- Settings → Secrets and variables, repository level:

  | Where | Kind | Name | Value |
  |---|---|---|---|
  | Actions **and** Dependabot | secret | `AUTOMATION_TOKEN` | a fine-grained personal access token of an organisation admin (you): resource owner Sira-Labs, only the `Tabayyun` repository, permissions Contents and Pull requests read and write, expiry at most a year (renew it) |

  The token is optional. Dependabot's pull requests read secrets from the Dependabot store,
  hence the token in both. Without it, Claude sessions still enable auto-merge on their pull
  requests with the GitHub tools; other pull requests wait for a manual merge. Releases need
  no secret: `cut-release.yml` uses `GITHUB_TOKEN`, as in Suffa. The release mail needs none
  either: the "Tabayyun release notifier" routine sends it from your Gmail (ADR-0017).

Release tags: import `.github/rulesets/protect-release-tags.json` (CONTRIBUTING.md,
"Repository settings") so that only organisation admins can create, move or delete `v*`
tags.

### Move from one server to two (owner)

1. Staging on the current server, by one of two routes. Point `tabayyun-stg.siralabs.org`
   at the current server either way.
   - **A. Keep the current apps as staging** (least work). Nothing is recreated: the
     database, variables, internal addresses, cache bucket and app tokens stay as they are.
     On `tabayyun-web`, connect `tabayyun-stg.siralabs.org` next to `tabayyun.siralabs.org`
     and enable HTTPS. Move the existing three app tokens to the `staging` environment; the
     `CAPROVER_APP_*` variables stay unset, as `release.yml` deploys to these names by
     default. Until step 4, `tabayyun.siralabs.org` is served by
     these staging apps, so every push to `main` reaches it, as before ADR-0016; nothing is
     promoted anywhere yet. The API has no login until spec 013, so anyone can upload there
     (as on route B's staging); step 5 therefore empties the database and the bucket.
   - **B. New `-stg` apps**, the same names as Arqam and Suffa use. Create them as in
     sections 1–4 with the suffix (persistent data on `tabayyun-db-stg`), with new secrets
     and the `tabayyun-stg.siralabs.org` domain on `tabayyun-web-stg`, and set
     `CAPROVER_APP_API=tabayyun-api-stg`, `CAPROVER_APP_WEB=tabayyun-web-stg` and
     `CAPROVER_APP_WORKER=tabayyun-worker-stg` on the `staging` environment.

   Set up the two environments above; the next push to `main` deploys staging.
2. Order the production server, install CapRover (strong dashboard password, 2FA, SSH by
   key only, firewall open for 80, 443 and 22), and create the production apps and RustFS
   with production secrets. Leave `tabayyun.siralabs.org` on the old server for now.
3. Set the `production` environment's `CAPROVER_WEB_URL` to the new web app's temporary
   CapRover address (`https://tabayyun-web.<new server's root domain>`) and run promote.yml
   for the commit staging runs; it verifies production there.
4. Point `tabayyun.siralabs.org` at the new server, connect it on `tabayyun-web` (Enable and
   Force HTTPS), set `CAPROVER_WEB_URL=https://tabayyun.siralabs.org` on `production`, and
   check `GET /api/version` on the public domain.
5. Clean up the current server.
   - Route A: remove `tabayyun.siralabs.org` from `tabayyun-web`; the apps stay as staging,
     but nothing uploaded before the switch may stay on them. Set the instance count of
     `tabayyun-api` and `tabayyun-worker` to 0, run `dropdb -U tabayyun tabayyun && createdb
     -U tabayyun tabayyun` in the `tabayyun-db` terminal, delete the objects in the
     `tabayyun-cache` bucket, and set both instance counts back to 1. The api migrates the
     empty database on start and sets the `tabayyun_app` password again.
   - Route B: delete the old `tabayyun-db`, `tabayyun-api`, `tabayyun-worker` and
     `tabayyun-web` apps together with their volumes (CapRover asks when deleting an app;
     afterwards `docker volume ls | grep tabayyun` should list only `-stg` volumes), and the
     old `tabayyun-cache` bucket and its objects from RustFS (RustFS itself stays: staging
     uses it). The data is test data, but it should not linger.

Images are public on GHCR, so neither server needs registry credentials; if the repository
ever becomes private, add the registry under CapRover → Cluster → Docker Registries first.

## 6. Alternative: let CapRover build from GitHub (Method 3)

Instead of pulling images from GHCR, each app can clone the repository and build its own
image on the server. Both Dockerfiles use the repository root as build context, so the
`captain-definition` files under `deploy/caprover/` point at them:

| App | Deployment tab → captain-definition Relative Path |
|---|---|
| `tabayyun-api` | `./deploy/caprover/api/captain-definition` |
| `tabayyun-web` | `./deploy/caprover/web/captain-definition` |

In each app's Deployment tab fill in *Repository* (`github.com/Sira-Labs/Tabayyun`),
*Branch* (`main`) and, because the repository is public, no username/password. Save, copy
the generated webhook URL, and add it on GitHub under Settings → Webhooks (content type
JSON, "just the push event"). Every push to `main` then rebuilds and redeploys both apps.
The database app keeps using *Deploy via ImageName*.

Trade-offs against the GHCR path in section 4:

- Requires CapRover ≥ 1.15.0: the Dockerfiles use BuildKit cache mounts and CapRover only
  builds with BuildKit from that release on. Check the version under Settings.
- The Rust wheel compiles on your Hetzner server (several minutes, roughly 2–4 GB RAM at
  peak) on every push, next to the running apps. The GHCR path does that on GitHub runners.
- It deploys whatever `main` currently is, not the immutable `sha-<short>` tag the release
  workflow published, so rolling back means pushing a revert.
- No app tokens are needed; the `deploy-staging` job stays skipped as long as
  `CAPROVER_SERVER` is unset on the `staging` environment.

Do not enable both paths for the same app, or each push deploys it twice.

## 7. Production backups (ADR-0016)

Required before real users arrive on production; not built yet (TASKS.md, "Production server").
Staging needs none of it: its data can be rebuilt.

- **Point-in-time recovery for Postgres:** continuous WAL archiving with WAL-G or pgBackRest
  (both support TimescaleDB), on top of physical base backups: a full every week and a
  delta every day, at least two fulls kept. WAL replays only onto a base backup, so the
  recovery point of minutes rests on them.
- **Nightly logical dump:** `pg_dump -Fc` of `tabayyun`. Restoring a TimescaleDB dump needs
  `SELECT timescaledb_pre_restore();` before and `SELECT timescaledb_post_restore();` after.
- **The Parquet cache bucket** holds the only copy of uploaded series once their runs
  finished: copy it with versioning (deleted objects kept) along with the database backups.
- **Where:** everything encrypted (WAL-G libsodium or pgBackRest `repo-cipher`; the dump and
  bucket copies with `age` or `rclone crypt`), to S3-compatible object storage in a
  different Hetzner location than the production server. The encryption keys also go into
  the owner's password manager.
- **Restore drill:** restore the latest base backup plus WAL, and the latest dump, into a
  throwaway database on the production server, compare row counts and `GET /api/version`
  against it, time it, drop it, and record the time in `TASKS.md`. Never restore production
  data into staging.

## Adding a PI Web API source

A `pi_web_api` source (spec 022) reads an AVEVA PI System through PI Web API: point search,
recorded values and metadata. It needs `TABAYYUN_MASTER_KEY` on the api and the worker, because
it takes credentials.

**On the PI side** (the PI administrator):

- PI Web API's `AuthenticationMethods` must include **Basic** or **Bearer**. Kerberos, the
  default, is not supported yet.
- Use a dedicated, read-only identity, for example a domain account `PLANT\svc-tabayyun` mapped
  to a PI identity that reads the points and the AF database.
- Keep `EnableCSRFDefense` on: Tabayyun sends `X-Requested-With` on every request.
- `MaxReturnedItemsPerCall` (default 150,000) must be at least the source's `max_count`
  (default 10,000).
- The rate limit (default 1,000 requests per second per client) is far above the source's
  `requests_per_second` (default 20).

**On the Tabayyun side:**

1. **Network.** PI Web API usually sits on a plant network, so add its CIDR to
   `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS` on the api and the worker, then Save & Update both.
   Without it, checks fail with `target not allowed`.
2. **TLS.** Only `https://` URLs are accepted, and certificates are always verified. A
   certificate from a private certificate authority needs that authority's PEM certificate in
   the source's `ca_pem`.
3. **Create the source** as a workspace admin. JSON escapes each backslash of a PI path, so
   `\\PISRV01` is written `\\\\PISRV01`:

   ```bash
   curl -X POST "$URL/api/sources" -H 'Content-Type: application/json' -H 'X-Tabayyun-Request: 1' \
     -d '{"type": "pi_web_api", "name": "PI plant", "config": {
           "base_url": "https://pi.plant.example/piwebapi",
           "data_server": "\\\\PISRV01",
           "asset_database": "\\\\AFSRV01\\Plant",
           "poll_interval_s": 300}}'
   ```

4. **Set credentials:** `PUT /api/sources/{id}/credentials` with
   `{"kind": "basic", "username": "PLANT\\svc-tabayyun", "password": "…"}` or
   `{"kind": "bearer", "token": "…"}`. They are write-only.
5. **Check:** `POST /api/sources/{id}/check`. The source's `health` turns `ok`.
6. **Find points:** `POST /api/sources/{id}/search` with `{"query": "FIC1"}`, then read the
   matches with `GET /api/sources/{id}/fetches/{job id}` under `result.items`.
   - A word is matched anywhere in the name; use `*` and `?` for your own pattern.
   - AF attributes match by their own name, and only those with a PI Point data reference are
     listed.
7. **Register** the chosen points with `POST /api/sources/{id}/series`, using each match's
   `external_id`, which is its PI path.
8. **Import metadata:** `POST /api/sources/{id}/metadata` with `{}`.
   - It fills each series' empty unit, limits and asset path from PI and AF.
   - It stores `ExcDev`, `CompDev`, `CompMax` and related settings under
     `metadata.pi_web_api`.
   - `{"overwrite": true}` also replaces values edited by hand.

Fetches, polls and dataset runs then read the series' recorded values.

## Adding an OPC UA source

An `opc_ua` source (spec 023) reads the history of an OPC UA server, for example a SCADA system
or historian. Like PI, it needs `TABAYYUN_MASTER_KEY` on the api and the worker: the source's
client certificate and key are stored encrypted with its credentials.

**On the OPC UA side** (the server's administrator):

- The server must offer an endpoint with `Basic256Sha256` (or `Aes128_Sha256_RsaOaep` /
  `Aes256_Sha256_RsaPss`) and `SignAndEncrypt` (or `Sign`). Unencrypted endpoints work only
  with `security_policy: "None"` and `allow_insecure: true`. Use them for a lab, never a plant.
- The variables to read need history: `AccessLevel` with HistoryRead, and the server
  historizing them.
- The server must trust Tabayyun's client certificate (step 3).

**On the Tabayyun side:**

1. **Network.** Add the server's network to `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS` on the api
   and the worker, and allow TCP from the worker to the server's port (4840 by default).
2. **Create the source** as a workspace admin:

   ```bash
   curl -X POST "$URL/api/sources" -H 'Content-Type: application/json' -H 'X-Tabayyun-Request: 1' \
     -d '{"type": "opc_ua", "name": "SCADA", "config": {
           "endpoint_url": "opc.tcp://scada.plant.example:4840",
           "poll_interval_s": 300}}'
   ```

3. **Credentials and client certificate.**
   - `PUT /api/sources/{id}/credentials` with `{"kind": "anonymous"}`, or
     `{"kind": "username", "username": "…", "password": "…"}`.
   - Tabayyun generates the source's client certificate on the first call, and keeps it on later
     calls.
   - `GET /api/sources/{id}/client-certificate` returns the certificate as PEM, with its SHA-1
     and SHA-256 thumbprints. Put it into the server's trusted certificates.
   - To use a certificate from your own certificate authority, send `client_certificate_pem`
     and `client_private_key_pem` with the credentials. The key is RSA of at least 2048 bits,
     unencrypted.
4. **Pin the server's certificate.**
   - Run `POST /api/sources/{id}/check`. The first check fails on purpose, with
     `server certificate not pinned: SHA-256 <thumbprint>, subject <name>`.
   - Compare that thumbprint with the one the server's administrator sees.
   - If they match, set `server_certificate_sha256` with `PATCH /api/sources/{id}` (the
     whole config, including `endpoint_url`). Check again: the source's health turns `ok`.
   - When the server's certificate is renewed, checks fail with `does not match the pinned`
     until the new thumbprint is set.
5. **Find variables:** `POST /api/sources/{id}/search` with `{"query": "FIC"}`. It browses from
   the Objects folder, or from `browse_root`, and the matches carry node ids such as
   `ns=2;s=FIC101.PV`.
6. **Register and import:** register the chosen node ids with `POST /api/sources/{id}/series`,
   then run `POST /api/sources/{id}/metadata`. It fills the unit from `EngineeringUnits`, the
   physical range from `InstrumentRange`, the operational range from `EURange`, and the asset
   path from the browse path.

OPC UA status codes become qualities: `Good_LocalOverride` and `Good_Clamped` count as
`uncertain`, `Uncertain_SubstituteValue` as `estimated`, and any Bad value as `bad`, with no
value.

## Adding a ClickHouse source

A `clickhouse` source (spec 092) reads a table of observations over ClickHouse's HTTP
interface: one row per point and instant, with a point column, a timestamp column, a value
column and optionally a quality column. It needs `TABAYYUN_MASTER_KEY` on the api and the
worker, because it takes credentials. Tabayyun uses no ClickHouse driver and only ever sends
`SELECT` statements (ADR-0039).

**On the ClickHouse side** (the database administrator):

- Create a user for Tabayyun that can read the one table and nothing else:

  ```sql
  CREATE USER svc_tabayyun IDENTIFIED BY '…';
  GRANT SELECT ON plant.observations TO svc_tabayyun;
  GRANT SELECT ON system.columns TO svc_tabayyun;
  ```

  The connection check reads the table's column types from `system.columns`. By default
  every user may read the system tables, and the second grant is only needed where the
  server sets `select_from_system_db_requires_grant`.
- Every query is sent with `readonly=1` and `max_execution_time` (the source's
  `query_timeout_s`, default 60). A user whose own settings profile is read-only
  (`readonly = 1`) cannot be given settings: ClickHouse refuses them with exception 164.
  Tabayyun then sends its queries without them; the profile already keeps the session
  read-only, and the profile's own `max_execution_time` applies.
- The HTTP interface must be reachable from the worker: port 8443 with TLS, or 8123 without.
- The table should be ordered by the point and the timestamp (`ORDER BY (point, ts)`): every
  query filters by both and reads in that order.

**The columns:**

| Column | Types | Notes |
|---|---|---|
| point | `String`, also `LowCardinality` | its values are the series' external ids |
| timestamp | `DateTime`, `DateTime64(p)`, with or without a time zone | read as an instant in nanoseconds; the time zone of a column changes how it is shown, not the instant |
| value | integers, floats, `Decimal`, `Bool`, also `Nullable` | a row without a value is a null with quality `bad` |
| quality (optional) | any | its value as text is looked up in `quality_map`; a value the map does not have is `uncertain`. Without a quality column every row is `good` |

Database, table and column names must be plain identifiers (letters, digits and `_`, not
starting with a digit); anything else is refused when the source is saved. Two rows of one
point at one instant count as one observation.

**On the Tabayyun side:**

1. **Network.** A ClickHouse on a private network needs its CIDR in
   `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS` on the api and the worker. An `http://` URL is
   accepted only for a private address inside those networks: a public address is refused
   for `http://` even when one of the allowed networks contains it. The check looks at the
   address only, not at the route to it: over `http://` the user and password travel
   unencrypted on every hop, also through a tunnel or a route that crosses a public
   network. Use `https://` unless every hop between Tabayyun and ClickHouse is trusted.
2. **Create the source** as a workspace admin (in the web app: Sources, New source, type
   ClickHouse):

   ```bash
   curl -X POST "$URL/api/sources" -H 'Content-Type: application/json' -H 'X-Tabayyun-Request: 1' \
     -d '{"type": "clickhouse", "name": "Lake", "config": {
           "url": "https://clickhouse.plant.example:8443",
           "database": "plant", "table": "observations",
           "point_column": "point", "ts_column": "ts", "value_column": "value",
           "quality_column": "quality",
           "quality_map": {"192": "good", "64": "uncertain", "0": "bad"},
           "poll_interval_s": 300}}'
   ```

3. **Set credentials:** `PUT /api/sources/{id}/credentials` with
   `{"username": "svc_tabayyun", "password": "…"}`. They are write-only.
4. **Check:** `POST /api/sources/{id}/check`. The job's result names the server version and
   the columns' types; a missing table or column, or a type that cannot be read, is named in
   the error.
5. **Find points** (`POST /api/sources/{id}/search`): the values of the point column that
   contain the text. **Register** the chosen ones; fetches, polls and dataset runs then read
   their rows.

Limits: one call reads at most `max_points` points (default 100) over `max_span_s` (default
7 days) in pages of 100,000 rows. There is no metadata import and no write-back.

## Adding a Cognite Data Fusion source

A `cognite` source (spec 092) reads numeric time series of a Cognite Data Fusion (CDF)
project through CDF's REST API, with an OAuth 2 client (client credentials). It needs
`TABAYYUN_MASTER_KEY` on the api and the worker. Tabayyun uses no Cognite SDK (ADR-0039).

**On the CDF side** (the project's administrator):

- Register an application (a client) in the identity provider of the project, for example an
  app registration in Microsoft Entra ID with a client secret.
- Put it into a CDF group whose capabilities are read-only: `timeSeriesAcl:READ` on the
  data sets or time series Tabayyun should see. Nothing else is needed.
- Note the cluster's URL (`https://api.cognitedata.com`, or `https://<cluster>.cognitedata.com`),
  the project's name and the identity provider's token URL
  (for Entra ID `https://login.microsoftonline.com/<tenant id>/oauth2/v2.0/token`).

**On the Tabayyun side:**

1. **Network.** Both the cluster and the token endpoint are called through the network
   policy; with `TABAYYUN_CONNECTOR_ALLOW_PUBLIC=false` neither is reachable.
2. **Create the source** (in the web app: type Cognite Data Fusion):

   ```bash
   curl -X POST "$URL/api/sources" -H 'Content-Type: application/json' -H 'X-Tabayyun-Request: 1' \
     -d '{"type": "cognite", "name": "CDF", "config": {
           "base_url": "https://api.cognitedata.com",
           "project": "plant-a",
           "token_url": "https://login.microsoftonline.com/<tenant id>/oauth2/v2.0/token",
           "poll_interval_s": 300}}'
   ```

   `scopes` defaults to `["<base_url>/.default"]`, which is what Entra ID expects.
3. **Set credentials:** `PUT /api/sources/{id}/credentials` with
   `{"client_id": "…", "client_secret": "…"}`. The secret is sent to the token endpoint
   only; CDF gets the token.
4. **Check**, then **find points:** the search matches the names and descriptions of time
   series. String time series and time series without an external id are not listed: a
   series' external id is the time series' `externalId`.
5. **Import metadata** (`POST /api/sources/{id}/metadata`): fills each series' empty unit and
   description and stores the asset's id and the time series' metadata under
   `metadata.cognite`.

Datapoints are read with their status codes: good, uncertain and bad datapoints become the
qualities of the same names, and a bad datapoint without a value is a null. Limits: at most
100 time series a request, and 100,000 datapoints a request over all of them. A `429` or a
`5xx` with a short `Retry-After` is waited out (up to 30 seconds, twice per request).
Anything longer ends the fetch `partial`. A fetch is made of calls (up to `max_points` time
series over up to `max_span_s`), and a call's datapoints are written when the call has
ended: the calls that had finished keep their data, the pages already read of the
interrupted call are not kept, and the retry reads that call's span again from its start
and goes on from there. There is no write-back.

## Adding an AWS IoT SiteWise source

A `sitewise` source (spec 092) reads the value history of asset properties from AWS IoT
SiteWise with an IAM access key. It needs `TABAYYUN_MASTER_KEY` on the api and the worker.
Tabayyun uses no AWS SDK: it signs its requests itself (Signature Version 4, ADR-0039).

**On the AWS side:**

- Create an IAM user (or a role's temporary credentials) for Tabayyun with this policy and
  nothing else:

  ```json
  {
    "Version": "2012-10-17",
    "Statement": [{
      "Effect": "Allow",
      "Action": ["iotsitewise:ListTimeSeries", "iotsitewise:GetAssetPropertyValueHistory"],
      "Resource": "*"
    }]
  }
  ```

  These are the two operations the connector calls. Narrow `Resource` to the assets and time
  series Tabayyun should read where your account's policy model allows it.
- Tabayyun does not assume roles. Temporary credentials work with their session token, and
  stop working when they expire: an IAM user's access key suits a source that polls.

**On the Tabayyun side:**

1. **Create the source** (in the web app: type AWS IoT SiteWise):

   ```bash
   curl -X POST "$URL/api/sources" -H 'Content-Type: application/json' -H 'X-Tabayyun-Request: 1' \
     -d '{"type": "sitewise", "name": "SiteWise", "config": {"region": "eu-central-1", "poll_interval_s": 300}}'
   ```

   The connector calls `api.iotsitewise.<region>.amazonaws.com` (the list of time series)
   and `data.iotsitewise.<region>.amazonaws.com` (the values). With VPC interface endpoints,
   set `api_endpoint_url` and `data_endpoint_url` to their `https://` URLs, and add the VPC's
   CIDR to `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS`.
2. **Set credentials:** `PUT /api/sources/{id}/credentials` with
   `{"access_key_id": "…", "secret_access_key": "…"}`, and `"session_token"` for temporary
   credentials. The secret key never leaves Tabayyun: it signs the requests.
3. **Check**, then **find points.** SiteWise can only list time series by the **beginning of
   their alias**: search for `/plant/pump1/`, not for `pump1`. An empty search lists
   everything, also properties without an alias.
4. **Register** the chosen points. A series' external id is the property's alias
   (`/plant/pump1/pressure`) or, for a property without one, `<assetId>/<propertyId>`.

Double and integer values are read as numbers and booleans as 0 and 1; a string property
cannot be checked and fails with "a string property". `GOOD`, `UNCERTAIN` and `BAD` become
the qualities of the same names. Limits: one request per property and page, 20,000 values a
page, `requests_per_second` 10 by default. SiteWise throttles per account: lower the rate if
fetches end `partial` with `ThrottlingException`. The worker's clock must be right, since AWS
refuses a signature that is more than a few minutes off. There is no metadata import and no
write-back.

## Adding a file-drop source

A `csv_dir` source (spec 026) reads CSV and Parquet files dropped into a folder on the server,
for sites that Tabayyun cannot reach over the network. It needs no credentials.

1. **Folder.** On the server, create the folder files will be dropped into, for example
   `/srv/tabayyun/drop`. Give read access to the container's user only (uid 10001), for new
   files too, rather than to every local account:
   `setfacl -R -m u:10001:rX -m d:u:10001:rX /srv/tabayyun/drop`.
2. **Worker.** `tabayyun-worker` → App Configs:
   - Persistent Directories: path in app `/data/files`, "Set specific host path"
     `/srv/tabayyun/drop`. Tabayyun only reads it.
   - Environment variable `TABAYYUN_FILE_SOURCES_ROOT=/data/files`. Save & Update.
   - Without the variable, checks and scans of such sources fail with "file sources are not
     enabled on this server".
3. **Source.** As a workspace admin, add a source of type **File drop**. Its folder is relative
   to `/data/files` (`plant-a` reads `/srv/tabayyun/drop/plant-a`); absolute paths and `..` are
   refused. Pick the layout: **long** (`ts`, `series`, `value`, optional quality column) or
   **wide** (`ts` and one column per series). Set `poll_interval_s` to scan regularly.
4. **Check folder** confirms the folder and counts its files; **Scan now** reads new files.
   The Files panel lists each file with its rows and series, or its error.

Files are read once they have not changed for `settle_s` (60 s). Hidden files and temporary
names (`*.part`, `*.tmp`, `~$*`) are skipped, so copy to a temporary name and rename. A changed
file is read again and its values win; a file that failed is read again only once it changes.

## Publish targets

Table targets (spec 038) write to `published_samples` in the database and need no setting;
`README.md`, "Reading `published_samples` from outside", has the read role for consumers.

Parquet targets write files, so the app that runs the jobs needs a folder that outlives its
container and that the consumers can read:

1. **Folder.** On the server, create it, for example `/srv/tabayyun/published`, and let the
   container's user write it: `chown 10001 /srv/tabayyun/published`.
2. **Worker.** `tabayyun-worker` → App Configs:
   - Persistent Directories: path in app `/data/published`, "Set specific host path"
     `/srv/tabayyun/published`.
   - Environment variable `TABAYYUN_PUBLISH_ROOT=/data/published`. Save & Update.
   - With `TABAYYUN_INLINE_JOBS=true` the api writes instead: give `tabayyun-api` the same two.
3. **Target.** As a workspace admin, Admin → Publish targets → add a target of type "Parquet
   files in a folder". Its folder is relative to the workspace's own folder under the root:
   `billing` writes `/srv/tabayyun/published/<workspace id>/billing/<series id>.parquet`. A
   folder belongs to one target of a workspace.

Without step 2 a Parquet publication ends as `failed` with `write_failed` (the worker logs
`publish.write_failed` with the path); approvals, table targets and downloads are unaffected.

## Connector credentials: rotating the master key

Connector credentials (spec 021) are encrypted under `TABAYYUN_MASTER_KEY`. To rotate it:

1. Generate the new key: `openssl rand -base64 32`.
2. On `tabayyun-api` and `tabayyun-worker`, set `TABAYYUN_MASTER_KEY_PREVIOUS` to the old
   value and `TABAYYUN_MASTER_KEY` to the new one, then Save & Update both apps. Both keys
   now decrypt.
3. In the api container's terminal, run `python -m tabayyun.secrets rotate`. It re-encrypts
   every source's credentials under the new key and prints how many.
4. Remove `TABAYYUN_MASTER_KEY_PREVIOUS` from both apps.

A lost master key cannot be recovered: set a new one and enter each source's credentials
again.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `deploy-staging` or `promote` fails with an HTML `404 Not Found` from nginx | `CAPROVER_SERVER` points at an app domain instead of the dashboard | Set it to `https://captain.<root-domain>` on that environment |
| API log: `db.schema_mismatch` and the container exits with code 3 | the database is at another migration revision than the image (an older image after a newer one migrated, or a migration that failed) | Redeploy the newest image; it migrates on start. Never run two api versions against one database |
| API log: `refusing to start in prod: ... ['TABAYYUN_DATABASE_URL']` | password is `tabayyun`, `changeme` or similar; prod rejects placeholders | Use a generated password in both the db app and the URL |
| API log: same message naming `TABAYYUN_SESSION_SECRET` | secret missing, shorter than 16 characters or a placeholder | Generate one and Save & Update |
| Web log: `dial tcp: lookup api ... no such host` | `TABAYYUN_API_UPSTREAM` missing or misspelled on the **web** app | Set it to `srv-captain--tabayyun-api:8000` (two dashes) and Save & Update |
| Web log: `lookup srv-captain--... no such host` | the API app has a different name | Match the upstream to `srv-captain--<api app name>:8000` |
| Run `stats.cache.error` ends in `failed to lookup address` or `Connection refused` | wrong `TABAYYUN_S3_ENDPOINT` (a placeholder, a missing `:9000`, or the app name) | Use `http://srv-captain--<store app>:9000`; `docker service ls` shows the name |
| Run `stats.cache.error` says `access denied` | a wrong key, or its policy does not cover the bucket | The policy needs object actions on `bucket/*` **and** `s3:ListBucket` on the bucket itself |
| Run `stats.cache.error` ends in `URL scheme is not allowed` | `http://` endpoint without `TABAYYUN_S3_ALLOW_HTTP=true` | Set it (internal endpoints only) |
| Run `stats.cache.error` says `not found (does the bucket exist?)` | the bucket in `TABAYYUN_CACHE_URL` does not exist | Create it in the store's console, or fix the name |
| Series chart and profile answer 503 `cache_unavailable`; API log `series.cache_read_failed` | the api cannot use the cache store; `error` names the cause as in the rows above | Give `tabayyun-api` the same `TABAYYUN_CACHE_URL` and `TABAYYUN_S3_*` values as the worker |
| API log `series.cache_read_failed` says `401` and `account is not signed up` | the api's access key does not exist in the store | Copy `TABAYYUN_S3_ACCESS_KEY_ID` and `TABAYYUN_S3_SECRET_ACCESS_KEY` from the worker |
| A file-drop scan or check fails: `file sources are not enabled on this server` | `TABAYYUN_FILE_SOURCES_ROOT` is not set on the worker | Set it to the folder mounted at `/data/files` and Save & Update the worker |
| A file-drop scan fails: `folder plant-a does not exist` | the source's folder is not under the mounted folder, or the persistent directory is missing | Check the worker's persistent directory and that `<host path>/plant-a` exists |
| A dropped file never shows up in Files | it is still within the settle time, is hidden or has a temporary name, or is larger than `max_file_mb` | The scan's result (History → Details) counts `settling` and lists `too_large` files |
| API refuses to start: `remove the quotes around the value` | a store setting was entered with quotes, e.g. `"http://…:9000"` | Enter it without quotes; CapRover keeps them literally |
| An AWS-SDK tool (pyarrow, boto3, `aws s3`) uploading to an old MinIO fails with `411 MissingContentLength` | pre-2025 MinIO rejects the streamed checksums that newer AWS SDKs send | Tabayyun is unaffected; for the tool set `AWS_REQUEST_CHECKSUM_CALCULATION=WHEN_REQUIRED` and `AWS_RESPONSE_CHECKSUM_VALIDATION=WHEN_REQUIRED`, or move to RustFS |
| API log: `refusing to start in prod` naming `TABAYYUN_PUBLIC_URL`, `TABAYYUN_OIDC_ISSUER`, `TABAYYUN_OIDC_CLIENT_SECRET` or `TABAYYUN_ADMIN_EMAIL` | a sign-in setting missing (spec 013), or `TABAYYUN_AUTH_MODE=dev` | Set it (section 4a); `dev` mode is never allowed in prod |
| Sign-in button answers `503` / log `auth.idp_unavailable` | the api cannot fetch `<issuer>/.well-known/openid-configuration` | Check `TABAYYUN_OIDC_ISSUER` (no trailing path beyond the realm) and that the api container reaches Keycloak |
| API or worker log: `db.rls_bypassed` and the container exits with code 4 | `TABAYYUN_DATABASE_URL` uses the owner (or a superuser) instead of the app login; prod refuses it (spec 015) | Switch to `tabayyun_app` as in section 3 |
| `413` with `{"detail": "request_too_large"}`; log `request.too_large` | a request body over the api's limit (spec 051): 51 MiB on the two CSV upload routes (the file itself may be 50 MiB), 2 MiB on every other route | Send a smaller file, or split the series over several uploads. A `413` that is an HTML page comes from a proxy in front of the web app, which has a smaller limit of its own: raise that one to at least 51 MiB |
| Many `429` answers with `{"detail": "rate_limited"}` or a "Too many sign-in attempts" page; log `rate.limited` | a client went over a limit (spec 015: 20 sign-ins per minute per IP, 60 admin changes per minute per user, 50 invitations per hour) | Wait for `Retry-After`. If every user is refused together, the limits see one address: a proxy in front of the web app must be on a private network and send `X-Forwarded-For`. `TABAYYUN_RATE_LIMITS=false` is for load tests only |
| API log: `rate.unavailable` | the api could not count a limited request (database trouble); it let the request through | Look at the database; limits resume by themselves |
| `PUT /api/sources/{id}/credentials` answers 503 `credentials_unavailable` | `TABAYYUN_MASTER_KEY` is not set on the api | Set it on the api **and** the worker (same value) |
| A fetch fails with `credentials unavailable: TABAYYUN_MASTER_KEY is not set` or `… do not decrypt` | the worker has no master key, or another one than the api | Give the worker the api's key; after a lost key, set the credentials again |
| A fetch or check fails with `target not allowed: <host>` | the host resolves to a private, loopback or link-local address outside `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS` | Add the plant network's CIDR to `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS` on the api and the worker; loopback and metadata addresses are never allowed |
| A fetch fails with `invalid stored settings: …` | the source's config no longer validates (after an upgrade) | Fix it with `PATCH /api/sources/{id}` |
| A PI check or fetch fails with `PI Web API refused the credentials` | wrong credentials, Basic and Bearer both disabled in PI Web API's `AuthenticationMethods`, or the identity cannot read the data | Fix the credentials or PI Web API's settings (section "Adding a PI Web API source"); the error is not retried |
| A PI check fails with `PI Web API's TLS certificate is not trusted; set ca_pem …` | PI Web API's certificate comes from a private certificate authority | Put that authority's PEM certificate into the source's `ca_pem` with `PATCH /api/sources/{id}` |
| A PI check fails with `data server not connected` | PI Web API cannot reach the PI Data Archive | A PI-side problem; retried by the next check or poll |
| A PI fetch ends `partial` with `N point(s) failed: … not found` | a registered point was deleted or renamed in PI, or the identity cannot see it; `result.point_errors` names the series | Register the new path, or fix the PI identity's access; the other points keep fetching |
| A PI fetch fails with `more than N values at one timestamp` | a point holds more values at one timestamp than `max_count` | Raise the source's `max_count` (up to PI Web API's `MaxReturnedItemsPerCall`) |
| An OPC UA check fails with `server certificate not pinned: SHA-256 …` | the expected first check, or a new source | Compare the thumbprint with the server's, then set `server_certificate_sha256` (section "Adding an OPC UA source") |
| An OPC UA check fails with `… does not match the pinned …` | the server's certificate changed (renewal), or another server answers at that address | Confirm with the server's administrator, then pin the new thumbprint |
| An OPC UA check fails with `OPC UA server refused the connection: BadCertificateUntrusted` (or another `BadCertificate…`, `BadSecurityChecksFailed`) | the server does not trust Tabayyun's client certificate | Trust the certificate from `GET /api/sources/{id}/client-certificate` on the server |
| An OPC UA check fails with `… BadUserAccessDenied` or `BadIdentityTokenRejected` | wrong username or password, or the server refuses anonymous logins | Fix the credentials |
| An OPC UA check fails with `server offers no Basic256Sha256 SignAndEncrypt endpoint` | the server's security configuration | Choose a `security_policy` and `security_mode` the server offers |
| An OPC UA fetch ends `partial` with `…: no history read access` or `…: BadNodeIdUnknown` | the variable is not historized, or its node id changed (for example, after the server's namespaces were reordered) | Enable history on the server, or search again and register the new node id |
| A ClickHouse check fails with `ClickHouse refused the credentials` | wrong user or password, or the user may not connect from the worker's address | Fix the credentials or the user's `HOST` restriction (section "Adding a ClickHouse source"); the error is not retried |
| A ClickHouse check fails with `ClickHouse denies this user the query … (ACCESS_DENIED)` | the user has no `SELECT` on the table, or none on `system.columns` | Grant them |
| A ClickHouse check fails with `column ts is String, expected DateTime or DateTime64` (or another column and type) | the column has a type the connector cannot read | Name a column of a readable type, or add a materialized column of one |
| A ClickHouse check fails with `plain http is allowed only for a private address inside the allowed networks` | an `http://` URL whose host is not inside `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS`, or has a public address (refused for `http://` also when a network in the list contains it) | Use `https://`, or for a private address add its network |
| A Cognite check fails with `the identity provider refused the client credentials (invalid_client)` | wrong client id or secret, or an expired secret | Set the credentials again; the error is not retried |
| A Cognite check fails with `Cognite Data Fusion refused the token` | the token is for another cluster or audience: wrong `base_url` or `scopes` | Fix the config |
| A Cognite check fails with `Cognite Data Fusion denies this client …` | the client's group lacks `timeSeriesAcl:READ`, or the project name is wrong | Fix the group or the project |
| A SiteWise check fails with `AWS IoT SiteWise refused the credentials (InvalidSignatureException)` | a wrong secret access key, or the worker's clock is off by minutes | Set the credentials again, or fix the clock |
| A SiteWise check fails with `… (UnrecognizedClientException)` or `(ExpiredTokenException)` | a wrong access key id, a missing session token, or temporary credentials that expired | Set current credentials |
| A SiteWise check fails with `… (AccessDeniedException)` | the IAM policy lacks `iotsitewise:ListTimeSeries` or `iotsitewise:GetAssetPropertyValueHistory` | Fix the policy (section "Adding an AWS IoT SiteWise source") |
| A SiteWise search finds nothing | the search matches the beginning of an alias only | Search for the start of the alias, for example `/plant/` |
| A source's health reads `failing`; fetches keep failing | three or more fetches in a row failed; `health.last_error` says why | Fix the cause, then `POST /api/sources/{id}/check` |
| Keycloak shows `Invalid parameter: redirect_uri` | the realm was rendered for another address than `TABAYYUN_PUBLIC_URL` | Clients → `tabayyun-api` → Settings: valid redirect URI `<public>/api/auth/callback`, or re-render and re-import |
| After Google or GitHub: "Sign-in failed (invalid_token)" | the provider's email is unverified, or the realm lacks the `identity provider` mapper | Verify the email at the provider; re-import the realm |
| Sign-in page says "runs without sign-in (dev mode)" | `TABAYYUN_AUTH_MODE=dev` on a non-prod install | Unset it (oidc is the default in prod) |
| Signing out of Keycloak elsewhere does not end the Tabayyun session | Keycloak cannot reach `<public>/api/auth/backchannel-logout` | Check the client's back-channel logout URL and that Keycloak reaches the public address |
| DB log: `superuser password is not specified` | image deployed before the env vars were saved | Save & Update the db app; it initialises on the next start |

Environment variable changes only take effect after **Save & Update** on that app's App Configs tab.

## Notes

- Keep the Hetzner firewall closed except 80/443 (CapRover) and your SSH port.
- Backups: CapRover persistent volumes live under `/captain/data/`; snapshot the server or
  `pg_dump` from a one-off container on the same network.
- Resource guidance for a pilot: 2 vCPU / 4 GB is enough for the API and web; give the
  database its own volume and watch disk for the Parquet cache.

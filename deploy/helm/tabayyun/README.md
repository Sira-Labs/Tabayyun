# Tabayyun Helm chart (draft)

A draft to render Tabayyun into a Kubernetes cluster (spec 053). It is linted and rendered in
the tests; it has not been installed on a cluster. CapRover (`deploy/caprover.md`) and the
compose bundle (`deploy/compose.yaml`) remain the supported paths.

What it renders, from the same images as the compose bundle:

- the **api** Deployment (migrates the schema on start, as the image always does) and the
  **worker** Deployment on the queues `runs,maintenance,mail,fetch`;
- the **plugin worker** Deployment only with `pluginWorker.enabled` (needs a claim with the
  plugin folders, `pluginWorker.pluginsClaim`); its container gets limits from
  `pluginWorker.memory` (default `6Gi`) and `pluginWorker.cpus` (default `2`) unless
  `pluginWorker.resources.limits` is set;
- the **web** Deployment and Service (Caddy; it proxies `/api` and `/healthz` to the api
  Service, `TABAYYUN_API_UPSTREAM`); the api Service is cluster-internal on port 8000;
- PostgreSQL/TimescaleDB as a StatefulSet with the pinned image of `deploy/compose.yaml`, or
  `postgres.enabled=false` to use a database outside the release;
- an Ingress only with `ingress.enabled`.

The chart creates **no Secret**. Create one in the release namespace, with the environment of
`deploy/.env.example` (see `deploy/README.md`), at least `POSTGRES_PASSWORD` and
`TABAYYUN_APP_DB_PASSWORD` (`TABAYYUN_MIGRATION_DATABASE_URL` and `TABAYYUN_DATABASE_URL` too
when `postgres.enabled=false`):

```bash
kubectl create namespace tabayyun
kubectl -n tabayyun create secret generic tabayyun-env \
  --from-env-file=.env
```

Then:

```bash
helm template tabayyun deploy/helm/tabayyun -n tabayyun --set existingSecret=tabayyun-env \
  --set api.tag=<release> --set web.tag=<release> \
  --set ingress.enabled=true --set ingress.host=tabayyun.example.com --set ingress.tlsSecret=tabayyun-tls
# or
helm install tabayyun deploy/helm/tabayyun -n tabayyun --set existingSecret=tabayyun-env \
  --set api.tag=<release> --set web.tag=<release> ...
```

`helm lint deploy/helm/tabayyun` passes. Without `existingSecret` the render fails and names
the key. `api.tag`/`web.tag` (or a `digest`) are required too: there is no `appVersion`
default, because the chart passes the database passwords as `TABAYYUN_DATABASE_PASSWORD` and
`TABAYYUN_MIGRATION_DATABASE_PASSWORD`, settings published images up to v0.6.13 do not read
(spec 053). Pin a release that includes them.

## What to know

- `/data/cache` is shared: the worker's ingest writes the series layers and the api reads them.
  With `cache.existingClaim` it mounts that claim (ReadWriteMany; the api and the worker are
  separate pods). The default `emptyDir` (`cache.sizeLimit`) is private per pod, so the api
  never sees the worker's layers and series pages stay empty (one api replica does not change
  that). `TABAYYUN_CACHE_URL=s3://…` in the Secret is the alternative. Published
  files need `publish.enabled=true` and an existing PersistentVolumeClaim
  (`publish.existingClaim`), as in `TABAYYUN_PUBLISH_DIR` in compose.
- The file-drop folder is an `emptyDir` unless `fileSources.existingClaim` names a claim; an
  emptyDir only lives with its pod, so give a claim for real file-drop sources.
- Licensing (spec 095) is off unless the Secret holds `TABAYYUN_LICENCE_PUBLIC_KEYS`. With
  it, put the licence's one line of text in the Secret as `TABAYYUN_LICENCE`: the chart
  mounts no licence file, and the api and the workers read the same four `TABAYYUN_LICENCE*`
  keys from the Secret. A renewal is a new Secret value and a restart of the pods.
- The api reads `POSTGRES_PASSWORD` and the app login's password from the Secret (as named,
  non-optional keys) and passes them to the app as `TABAYYUN_MIGRATION_DATABASE_PASSWORD` and
  `TABAYYUN_DATABASE_PASSWORD`; the app percent-encodes them into the URLs, so a Secret value
  with `@` or `/` works (Kubernetes would expand `$(VAR)` verbatim). The workers import only
  the Secret keys they read, as named optional `secretKeyRef` entries — never `envFrom`, since
  the Secret also holds the owner's URL and the database passwords. The owner's
  `TABAYYUN_MIGRATION_DATABASE_URL`/`_PASSWORD` are the api's alone, as in compose. A test
  renders the worker and fails when a `Settings` field that the worker may read is missing
  from that list (e.g. `TABAYYUN_PUBLIC_URL`, `TABAYYUN_TIMESCALE`,
  `TABAYYUN_MASTER_KEY_PREVIOUS`). Every deployment setting has one source: the Secret (as in
  `deploy/.env.example`); the ConfigMap holds only `TABAYYUN_ENV` and
  `TABAYYUN_TRUSTED_PROXIES`.
- Workers on several nodes and queue partitions (spec 091; `deploy/README.md`, "Workers on
  several nodes"): `worker.replicas` above 1 gives workers that share the queues, provided
  the cache is one all pods see (`cache.existingClaim` with ReadWriteMany, or
  `TABAYYUN_CACHE_URL=s3://…`). The settings come from the Secret like every other one, with
  the defaults of the application when a key is absent: `TABAYYUN_WORKER_STALLED_AFTER_S`
  (120), `TABAYYUN_RUN_PARTITIONS` (1), `TABAYYUN_QUEUE_UNSERVED_AFTER_S` (900) and
  `TABAYYUN_NODE_NAME`. Leave `TABAYYUN_NODE_NAME` out of the Secret: a key there would name
  every pod alike, and without it a worker is named by its host name, which in Kubernetes is
  the pod's name. `TABAYYUN_RUN_PARTITIONS` reaches the api (through `envFrom`) and the
  workers (by name) from the same key, so both always route by the same number. The chart
  has one worker Deployment with one `worker.queues`: giving partitions to separate groups
  of workers needs a second release of the worker or a chart change, and is not rendered.
- The Arrow Flight service (spec 091, `TABAYYUN_ROLE=flight`) is **not rendered** by this
  chart. Its settings (`TABAYYUN_FLIGHT_*`) are read by that role alone and are not imported
  into the workers. Run it from the compose bundle (profile `flight`) or add a Deployment
  and a Service for port 8815 of your own.
- The web Service publishes ports 80 and 443. With `ingress.enabled` leave `web.domain` empty
  (the Ingress ends TLS and routes to port 80), and leave `config.TABAYYUN_TRUSTED_PROXIES`
  empty if the ingress controller is in a private range (Caddy then trusts the private
  ranges); set it explicitly for any other proxy address. A set `web.domain` makes Caddy
  serve HTTPS on 443 with automatic TLS (the host must be reachable). `Chart.yaml`'s
  `appVersion` (0.6.13, the last published release) is informational only; the images are
  always named by `api.tag`/`web.tag` or a digest, because the chart needs a build with the
  password settings of this spec and no release has them yet.
- The database volume is a `volumeClaimTemplates` PVC; it survives `helm uninstall` (the
  default retention policy is Retain). Reinstalling under the same release name reuses the
  old data directory, so the `POSTGRES_PASSWORD` in the Secret must stay the one that
  initialised it, or the PVC must be deleted first.
- The plugin worker's container limits come from `pluginWorker.memory`/`.cpus`; Kubernetes
  has no per-pod pid limit, so set the kubelet's `podPidsLimit` on a cluster that runs
  plugins.
- Backups: `docs/runbooks/backup-and-restore.md`. In Kubernetes a `pg_dump` is a pod exec
  (`kubectl -n tabayyun exec -i deploy/tabayyun-api -- ...` is not it: the api image has no
  `pg_dump`; run `pg_dump` in the database pod or take a snapshot of its volume).

## Draft, not done

No ServiceAccount, RBAC, NetworkPolicy, PodDisruptionBudget, HPA or anti-affinity; no
CronJob for backups; no chart test (`helm test`); no values for node selector, tolerations or
affinity; the database StatefulSet has no backup hook. These are follow-up work, not part of
spec 053.

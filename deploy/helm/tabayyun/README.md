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
  --set ingress.enabled=true --set ingress.host=tabayyun.example.com --set ingress.tlsSecret=tabayyun-tls
# or
helm install tabayyun deploy/helm/tabayyun -n tabayyun --set existingSecret=tabayyun-env ...
```

`helm lint deploy/helm/tabayyun` passes. Without `existingSecret` the render fails and names
the key.

## What to know

- `/data/cache` is an `emptyDir` (`cache.sizeLimit`): the Parquet cache holds copies of source
  data and is rebuilt. Published files need `publish.enabled=true` and an existing
  PersistentVolumeClaim (`publish.existingClaim`), as in `TABAYYUN_PUBLISH_DIR` in compose.
- The file-drop folder is an `emptyDir` unless `fileSources.existingClaim` names a claim; an
  emptyDir only lives with its pod, so give a claim for real file-drop sources.
- The api and the workers read `POSTGRES_PASSWORD` and the app login's password from the
  Secret and build the two database URLs from them in the pod (`$(VAR)` expansion).
- The web Service listens on port 80; an Ingress or a port-forward is the way in. With
  `ingress.enabled` leave `web.domain` empty (the Ingress ends TLS); behind another edge set
  `config.TABAYYUN_TRUSTED_PROXIES` to its address or subnet.
- Backups: `docs/runbooks/backup-and-restore.md`. In Kubernetes a `pg_dump` is a pod exec
  (`kubectl -n tabayyun exec -i deploy/tabayyun-api -- ...` is not it: the api image has no
  `pg_dump`; run `pg_dump` in the database pod or take a snapshot of its volume).

## Draft, not done

No ServiceAccount, RBAC, NetworkPolicy, PodDisruptionBudget, HPA or anti-affinity; no
CronJob for backups; no chart test (`helm test`); no values for node selector, tolerations or
affinity; the database StatefulSet has no backup hook. These are follow-up work, not part of
spec 053.

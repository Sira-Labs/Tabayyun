# Backup and recovery policy

> Part of the Tabayyun SOC 2 readiness pack (`docs/compliance/README.md`). A template for
> an operator of a Tabayyun installation: it becomes a policy when your organisation fills in
> the marked fields and approves it. It is not a SOC 2 report and not legal advice, and no
> examination of Tabayyun or of an installation has taken place.

## Operator fill-ins

| Field | Value |
|---|---|
| Policy owner | `<<operator: role and name>>` |
| Approved by, on; next review | `<<operator: name, dates>>` |
| Recovery point objective (data you may lose) | `<<operator: e.g. 24 hours>>` |
| Recovery time objective (time to be back) | `<<operator: e.g. 8 hours>>` |
| Backup schedule | `<<operator: e.g. nightly dump at 01:00 UTC; WAL archiving if used>>` |
| Where backups go | `<<operator: provider, region different from the host>>` |
| Backup encryption and where the key is | `<<operator: tool; key location>>` |
| Backup retention | `<<operator: daily and monthly counts>>` |
| Restore drill cadence; last drill and its duration | `<<operator: e.g. twice a year; date, hours>>` |
| Who may restore | `<<operator: roles>>` |

## Purpose

After the loss of a host, a volume or a mistake, the installation comes back within the
time and with no more loss than your organisation has accepted, and somebody has tried it.

## Scope

The PostgreSQL database (all configuration, findings, corrections and the audit log), the
Parquet cache, the installation's secrets and configuration, the identity provider's
realm, published files and plugin folders.

## Rules

### What Tabayyun provides

1. **Two scripts**, one per direction, for a compose install or any PostgreSQL you name:
   `deploy/backup/backup.sh` writes a custom-format dump, an archive of the cache and a
   checksum file; `deploy/backup/restore.sh` checks the dump against the checksum file beside
   it, refuses a database that is not empty unless told to force it, and restores with the TimescaleDB steps in the right order
   (`docs/runbooks/backup-and-restore.md`, `api/tests/test_deploy_scripts.py`).
2. **A dump taken while the system runs is consistent** (one snapshot), and carries the
   schema revision, so the restored database says which release it belongs to.
3. **What a backup does not hold** is listed in the runbook: the `.env` file with the
   secrets, published files, plugin folders, the identity provider's realm.
4. **Loss of the cache is partly recoverable**: series of connector sources are fetched
   again; an uploaded series' samples exist only in the cache
   (`docs/architecture/03-system-architecture.md`, "Storage layout").
5. **The same images can be installed without network access** from a bundle
   (`docs/runbooks/air-gapped-install.md`, `deploy/airgap/bundle.sh`).
6. **Raw data is not changed by the application**, so a restore is needed for loss, not for
   a wrong correction (`docs/adr/0010-corrections-as-versioned-layers.md`).

The scripts do **not** schedule, rotate, encrypt or copy off the host. Those are yours.

### What the operator adds

1. **Schedule the backup** to meet the recovery point in the table. A nightly dump gives a
   recovery point of a day; minutes need continuous archiving of the database's
   write-ahead log, which you set up with your database tooling (the project's own plan
   for it is `deploy/caprover.md`, section 7, and is not built).
2. **Back up the cache** with the database, or accept in writing that uploaded series are
   lost with it.
3. **Copy backups off the host**, to another location, **encrypted** (the dump is plain
   and holds every tenant's rows and all token hashes), with access limited to the roles
   in the table.
4. **Keep the secrets separately**: `TABAYYUN_SESSION_SECRET`, `TABAYYUN_MASTER_KEY` and
   the database passwords in a secret manager that survives the host. Without the master
   key the stored connector credentials cannot be read after a restore.
5. **Keep the identity provider recoverable**: back up its own database, which holds the
   users and their passkeys. The realm rendered from `deploy/keycloak/render.py` with its
   inputs restores the realm's configuration only: without the database every user is
   created again and registers a passkey again.
6. **Rotate** backups on the retention in the table, in step with
   `docs/compliance/data-retention-and-disposal-policy.md`.
7. **Drill the restore** on the cadence above, onto a fresh host or database: follow the
   runbook, compare row counts and `GET /api/version`, sign in, open a series, and write
   down how long it took. A backup nobody has restored is a hope.
8. **Monitor the backup job**: alert when it fails or when the newest backup is older
   than the recovery point.
9. **Back up before every upgrade that carries a migration**
   (`docs/compliance/change-management-policy.md`).
10. **Availability beyond backups** (a second host, a managed database, a replica) is your
    architecture; Tabayyun's workers can run on several hosts against one database
    (`deploy/README.md`, "Worker"), the api and the database are single instances in the
    shipped bundles.

## Roles

| Role | Responsibility |
|---|---|
| Policy owner `<<operator>>` | The objectives; reviews drill results |
| Installation operator | Schedule, storage, encryption, rotation, drills, monitoring |
| Incident lead | Decides on a restore during an incident (`docs/compliance/incident-response-policy.md`) |

## Evidence

- Product: the scripts and the runbook at the version you run; the checksum file of each
  backup.
- Operator: the job's schedule and history, the storage location's configuration, drill
  records with date, duration and result, alerts of failed backups.

## Known gaps

- The project's own rehearsal of the restore ran on one local server in direct mode. Not
  rehearsed: a fresh server, compose mode, a database with TimescaleDB, a real secrets
  file, the identity provider, published files, plugins, an upgrade after the restore
  (`docs/runbooks/backup-and-restore.md`, "The rehearsal").
- The project has no production install with backups yet
  (`docs/adr/0016-staging-and-production-servers.md`; `deploy/caprover.md`, section 7).
- The Helm chart's database lives in a StatefulSet volume that the script's compose mode
  does not reach (`deploy/helm/tabayyun/README.md`).
- No encryption, schedule or rotation in the scripts.

## Review cadence

Yearly, after every drill, and after any restore that was needed for real.
`<<operator: review month>>`

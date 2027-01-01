# Vendor management policy

> Part of the Tabayyun SOC 2 readiness pack (`docs/compliance/README.md`). A template for
> an operator of a Tabayyun installation: it becomes a policy when your organisation fills in
> the marked fields and approves it. It is not a SOC 2 report and not legal advice, and no
> examination of Tabayyun or of an installation has taken place.

## Operator fill-ins

| Field | Value |
|---|---|
| Policy owner | `<<operator: role and name>>` |
| Approved by, on; next review | `<<operator: name, dates>>` |
| Vendor register | `<<operator: where it is kept>>` |
| Who approves a new vendor | `<<operator: role>>` |
| Review cadence for critical vendors | `<<operator: e.g. yearly>>` |
| Hosting provider | `<<operator: name, region, assurance report on file>>` |
| Identity provider | `<<operator: self-run Keycloak, or a service>>` |
| Object storage for the cache and backups | `<<operator: name, region>>` |
| Mail relay | `<<operator: name, or "none">>` |
| Log collector, monitoring | `<<operator: names>>` |
| Support contract for Tabayyun | `<<operator: with whom, or "none: community software under Apache-2.0">>` |

## Purpose

Third parties that can touch the installation's data or its availability are known,
chosen with care, bound by contract where they process data, and looked at again on a
schedule.

## Scope

Service providers of your installation (hosting, identity, storage, mail, monitoring),
the software you run (Tabayyun and what it is built from), and the outside systems
Tabayyun is configured to talk to.

## Rules

### What Tabayyun talks to

Tabayyun calls no service of its own maker: no telemetry, no update check, no third-party
script in the web app (`docs/architecture/threat-model.md`, the data-flow section). It
talks only to what you configure:

| Party | What for | Data that goes there | Optional | Where configured |
|---|---|---|---|---|
| An OpenID Connect identity provider (the bundles ship Keycloak; Google and GitHub can be brokered through it) | Sign-in | Email, name, the fact of a sign-in | No; which one is your choice | `TABAYYUN_OIDC_ISSUER`, `deploy/keycloak/tabayyun-realm.json`, `docs/adr/0006-identity-provider-keycloak-or-zitadel.md` |
| PostgreSQL (with or without TimescaleDB) | All state | Everything | No | `TABAYYUN_DATABASE_URL`, `docs/adr/0003-postgres-timescale-plus-parquet-cache.md` |
| An S3-compatible object store, or a local folder | The Parquet cache | Series samples | A folder works | `TABAYYUN_CACHE_URL`, `deploy/README.md` ("Parquet cache") |
| An SMTP relay | Invitations, alerts, reports | Recipient addresses, the mail's content | Yes | `TABAYYUN_SMTP_HOST` |
| Historians and data platforms you add as sources (PI Web API, OPC UA, ClickHouse, Cognite Data Fusion, AWS IoT SiteWise) | Reading series; writing corrected values back where you set a publish target | Queries, credentials you stored for them, published values | Yes | `docs/adr/0039-connectors-speak-http-without-vendor-sdks.md`, `docs/adr/0033-historian-write-back-to-separate-tags.md` |
| Webhook addresses in alert rules | Alerts | The alert's content | Yes | `api/src/tabayyun/alerts/delivery.py` |
| Sites that embed a chart | Showing one chart in a frame | One series' chart | Yes | `docs/adr/0035-embeds-are-server-rendered-frames-signed-with-a-workspace-key.md` |

Where connectors may connect is limited by an allow-list of networks
(`TABAYYUN_CONNECTOR_ALLOWED_NETWORKS`, `api/tests/test_net_policy.py`).

### What Tabayyun is built from

1. Tabayyun is open-source software under Apache-2.0 (`LICENSE`,
   `docs/adr/0012-licence-apache-2.md`). It comes without warranty; whether you have a
   support contract is in the table above.
2. Its dependencies are fixed in lock files (`core/Cargo.lock`, `api/uv.lock`,
   `web/pnpm-lock.yaml`), audited for known vulnerabilities on every change and weekly
   (`.github/workflows/audit.yml`), and the Rust ones gated by licence and source
   (`core/deny.toml`). Each image carries a software bill of materials you can read
   (`deploy/README.md`, "Verifying an image"). Third-party notices: `NOTICE`.
3. The project builds and publishes on GitHub (source, CI, the container registry), uses
   an automated code-review service on pull requests and Dependabot for updates
   (`docs/adr/0017-auto-merge-releases-and-reviews.md`, `.github/dependabot.yml`). These
   are the project's vendors, not yours; they matter to you through the integrity of the
   image, which the signature and provenance let you check.

### What the operator adds

1. **Keep a vendor register**: for each party in the tables above that applies to you,
   what it does, what data it sees, its criticality, the contract, the contact, the date
   of the last review.
2. **Before a vendor is used**: the role in the table approves; a data-processing
   agreement is in place where it processes personal data; its security assurance (an
   independent report, a certificate, answers to a questionnaire) is on file and read.
3. **Review critical vendors** on the cadence above: read the new assurance report and
   its exceptions, check that the complementary controls it expects of you exist.
4. **Treat Tabayyun as a vendor too.** Record the version you run; follow the project's
   releases and advisories; verify images; read `CHANGELOG.md` before upgrading; know the
   product gaps (`docs/compliance/README.md`) and cover them or accept them in your risk
   register.
5. **Sources are other parties' systems.** A credential Tabayyun stores for a historian
   should be a read-only account of that system made for Tabayyun, and a write-back
   account limited to the tags Tabayyun writes.
6. **Leaving a vendor**: data is returned or deleted, access and credentials are revoked,
   the register is updated.

## Roles

| Role | Responsibility |
|---|---|
| Policy owner `<<operator>>` | The register and the reviews |
| Vendor approver `<<operator>>` | Approves new vendors |
| Installation operator | Technical integration, credentials, image verification |
| Workspace admins in Tabayyun | Sources, publish targets and webhooks of their workspace |

## Evidence

- Product: the lock files and the image's SBOM at the version you run; audit events
  `source.*`, `publish_target.*` and alert-rule changes for who connected what.
- Operator: the register, contracts and data-processing agreements, assurance reports
  with your review notes, offboarding records.

## Known gaps

- The Python lock file has no licence gate; two of its licences (LGPL for the PostgreSQL
  driver, MPL for the certificate bundle) await a decision
  (`docs/security/asvs-l2-self-assessment.md`, G18).
- Connectors may reach public addresses by default so that cloud historians work; set
  `TABAYYUN_CONNECTOR_ALLOW_PUBLIC=false` where you need none.
- The project itself has had no outside security test
  (`docs/security/pentest-prep.md`), so you cannot put such a report for Tabayyun on
  file.
- Some dependencies of the Rust core are marked unmaintained and stay until their
  upstreams move (G21 of the self-assessment).

## Review cadence

Yearly, and when a vendor changes or has an incident. `<<operator: review month>>`

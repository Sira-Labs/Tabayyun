# Spec 092 — ClickHouse, Cognite Data Fusion and AWS SiteWise connectors

Sprint 21, story S21-1. Depends on: 021 (connector framework), 022 (PI Web API, the model
of an HTTP connector with point search and metadata), 024 (sources pages), 077 (secrets in
the keyring). Packages: `api`, `web`, `docs`.

## Goal

Three more systems can be sources: a ClickHouse table of observations, a Cognite Data
Fusion (CDF) project and AWS IoT SiteWise. Each is a connector of the framework of spec 021
and nothing else: the fetch engine, coverage, health and the pages stay as they are. The
framework gets a **contract test suite** that every connector must pass, and each new
connector passes it against recorded answers of its system.

## User story

As a data engineer whose measurements live in ClickHouse, CDF or SiteWise I want to add
that system as a source, pick the points and have Tabayyun check them on a schedule,
without exporting files.

## Interface

### Contract tests

`api/tests/connector_contract.py` holds the checks every connector has to pass, as
functions that take a *harness* (how to build the connector against its fake system, which
points exist, which one does not, how to make the system refuse the credentials, answer
with a server error, or throttle). One test module per connector binds its harness. The
contract:

1. `check` succeeds against a healthy system; refused credentials raise `AuthError`, not
   retryable; a system that cannot be reached raises a retryable `ConnectorError`.
2. `fetch` over a window yields `FetchedBatch` tables with exactly `BATCH_SCHEMA`; every
   `ts` lies in `[start_ns, end_ns)`; the rows of one series are in time order across
   batches and no timestamp repeats; every quality is one of `QUALITIES`; a value is a
   finite float or null.
3. A window without observations yields no rows and no failure.
4. A point the system does not know yields one `PointFailure` naming it, and the other
   points of the call are still read.
5. A server error and a throttling answer raise a retryable `ConnectorError`; a malformed
   answer raises a non-retryable one. No error message contains a credential.
6. More observations than one page of the system are read completely (pagination).
7. `limits()` is within the config's limits.
8. A host the network policy refuses is not called (`TargetRefusedError`).
9. Where the connector supports them: `search` returns at most `limit` points;
   `describe` returns one description per point, in order.
10. The config model refuses unknown keys, and the credentials never appear in `repr` of
    the connector or its config.

The synthetic connector is bound to the suite too (the points that apply). PI Web API and
OPC UA are not rebound in this spec (follow-up).

### Recorded fixtures

`api/tests/fixtures/connectors/<type>/` holds the systems' answers as files (JSON; for
ClickHouse the Arrow stream is built by the fake from a JSON description, since a binary
fixture cannot be read in review). A fake transport (`httpx.MockTransport`) replays them
and checks the requests it gets (path, method, parameters, the presence of authentication).
The fixtures follow the vendors' published API references; they are not captures from live
systems (see "Not verified").

### ClickHouse (`clickhouse`)

- Over ClickHouse's HTTP interface with `httpx`, no driver. Queries ask for
  `FORMAT ArrowStream`, which `pyarrow` reads.
- Config: `url` (https, or http only where the network policy allows it), `database`,
  `table`, `point_column`, `ts_column`, `value_column`, optional `quality_column`, optional
  `quality_map` (a mapping of the column's values to good/uncertain/bad/estimated; unmapped
  values are `uncertain`), `query_timeout_s` (default 60, 5 to 600). A "long" table: one
  row per point and instant. Identifiers must match `[A-Za-z_][A-Za-z0-9_]*` and are quoted
  with backticks; values travel as ClickHouse query parameters (`param_*`), never in the
  SQL text.
- Credentials: `username`, `password` (sent as `X-ClickHouse-User` / `X-ClickHouse-Key`).
- Every query runs with `readonly=1` and `max_execution_time`.
- `check`: `SELECT 1`, then that the table and its columns exist with usable types (the
  timestamp a `DateTime`/`DateTime64`, the value numeric); the answer names the server
  version. `search`: distinct values of the point column matching the query. `fetch`: rows
  of the points in the window, ordered by point and time, in pages of at most 100 000 rows
  (keyset on point and time). A point without any row in the table at all is a
  `PointFailure` (asked once per call with one `IN` query); a point with rows but none in
  the window is just empty. `describe` and `write`: not supported.
- Timestamps: `DateTime64(p)` to ns exactly; a `DateTime` without time zone is the
  server's zone, which the query converts with `toUnixTimestamp64Nano`.

### Cognite Data Fusion (`cognite`)

- REST API v1 with `httpx`, no SDK. Config: `base_url` (e.g.
  `https://api.cognitedata.com`), `project`, `token_url`, `scopes` (default
  `["<base_url>/.default"]`). Credentials: `client_id`, `client_secret` (OAuth 2 client
  credentials). The token is fetched on first use and again shortly before it expires or
  after a 401; a second 401 is an `AuthError`.
- A point's `external_id` is the time series' `externalId`.
- `check`: token, then `GET /api/v1/projects/{project}/timeseries?limit=1`.
  `search`: `POST …/timeseries/search`. `describe`: `POST …/timeseries/byids`
  (`unit`, `description`, the asset's id and the `metadata` object as `extra`).
  `fetch`: `POST …/timeseries/data/list` with `includeStatus: true`,
  `ignoreUnknownIds: true`, limit 100 000 per item, following `nextCursor` per item.
  Milliseconds become ns. Status `Good`/`Uncertain`/`Bad` maps to the quality; a bad
  datapoint without a value is a null with quality `bad`. A string time series and an
  unknown id are `PointFailure`s. 429 and 5xx are retryable and honour `Retry-After`
  within the engine's pacing. `write`: not supported.

### AWS IoT SiteWise (`sitewise`)

- The SiteWise data and control plane APIs with `httpx`, signed with Signature Version 4
  by a small module of our own (`connectors/aws_sigv4.py`), tested against AWS's published
  signing examples. No `boto3`.
- Config: `region` (pattern `[a-z]{2}(-[a-z]+)+-\d`), optional `endpoint_url` overrides
  for the two planes (VPC endpoints). Credentials: `access_key_id`, `secret_access_key`,
  optional `session_token`.
- A point's `external_id` is a property alias (`/plant/pump1/pressure`) or
  `<assetId>/<propertyId>` (two UUIDs).
- `check`: `ListTimeSeries` with `maxResults=1`. `search`: `ListTimeSeries` with
  `aliasPrefix` (a prefix search: said so in the form). `fetch`:
  `GetAssetPropertyValueHistory` per point, ascending, `maxResults` 20 000, following
  `nextToken`. `timeInSeconds` + `offsetInNanos` to ns; `doubleValue`, `integerValue` and
  `booleanValue` (0/1) are values, a `stringValue` property is a `PointFailure`; quality
  `GOOD`/`UNCERTAIN`/`BAD` maps. `ResourceNotFoundException` is a `PointFailure`;
  `ThrottlingException` and 5xx are retryable; `AccessDeniedException` and an invalid
  signature are `AuthError`s. `describe`, `write`: not supported.

### API and web

- The three types are source types wherever `pi_web_api` is one (creation, the config and
  credentials validation, the capabilities a source reports). A migration only if a
  database constraint lists the source types.
- The source form of the web (spec 024) gets the three types with their fields, in the
  form's existing way; secrets are write-only as for PI.
- `docs/connectors.md` (or the place the PI and OPC UA connectors are documented) gets a
  section per system: what to create there (a read-only user, a client with read scopes,
  an IAM policy with the three read actions), the config, the limits.

## Behaviour

1. Each connector passes every applicable point of the contract.
2. No connector sends a request to a host the network policy refuses, including the token
   endpoint of CDF.
3. Credentials are stored in the keyring only, never logged, never in an error.
4. A ClickHouse identifier that is not a plain name is refused at config validation, and
   no value of a point or a window is ever part of the SQL text.
5. Existing sources and connectors behave as before.

## Acceptance criteria

- [ ] `connector_contract.py` exists and the synthetic connector passes it.
- [ ] `clickhouse` passes the contract against its fixtures; identifiers are validated and
      values are parameters.
- [ ] `cognite` passes the contract against its fixtures, including token renewal.
- [ ] `sitewise` passes the contract against its fixtures; the SigV4 module reproduces
      AWS's published examples.
- [ ] The three types can be created, checked and fetched through the API (database test
      with the fake transports).
- [ ] The web's source form offers the three types.
- [ ] Documentation per system, ADR-0039 (HTTP with `httpx`, no vendor SDKs; a signer of
      our own), architecture document.
- [ ] `make lint` and `make test` pass.

## Test cases

- Contract suite per connector (above), plus per connector: ClickHouse type mapping
  (`DateTime`, `DateTime64(3|6|9)`, `Nullable(Float64)`, integer values), quality map,
  keyset pagination across a page boundary inside one point; CDF cursor per item, status
  codes, a 401 after expiry, `Retry-After`; SiteWise alias vs id pair, `nextToken`,
  boolean and integer values, session token in the signature.
- SigV4: canonical request, string to sign and signature of AWS's examples; a query string
  with characters that need encoding.

## Out of scope

- Write-back (spec 085) to the three systems.
- ClickHouse "wide" tables (one column per point), the native protocol and TLS client
  certificates; CDF synthetic time series, aggregates and sequences; SiteWise aggregates,
  asset model import and IAM role assumption (STS).
- Binding PI Web API and OPC UA to the contract suite.

## Not verified by this spec

The fixtures are written from the vendors' API references. No connector was run against a
live ClickHouse, CDF project or AWS account here (the same limit as spec 085 for
historians).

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

*Edited during implementation:* three things the list left open are now fixed by the suite.
A null is a NaN in the `value` column, as spec 021 defines the batch (an Arrow null passes
too); an infinite value never passes. A row without a value has the quality `bad`, as in
spec 022. And a harness names its capabilities (`network`, `credentials`, `search`,
`describe`, `pages`): a point of the contract that needs one the connector lacks is not run
for it. `clickhouse` and `sitewise` have no `describe` (below), so point 9's second half
runs for `cognite` and `synthetic` only; each module asserts which points it leaves out.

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

  *Edited during implementation:* with one exception. A user whose own settings profile is
  read-only cannot be sent settings at all: ClickHouse refuses the request with exception
  164 (`READONLY`). Such a user is what many administrators will create for us, so the
  connector, on that answer, sends its queries without the two settings from then on. The
  answer is only given to a session that is read-only already, so no query runs writable;
  the time limit is then the profile's, and the HTTP timeout (`query_timeout_s` plus ten
  seconds) still bounds the wait. Queries also carry `wait_end_of_query=1`: without it a
  query that fails while it streams is answered 200 with a stream cut off in the middle.
- `check`: `SELECT 1`, then that the table and its columns exist with usable types (the
  timestamp a `DateTime`/`DateTime64`, the value numeric); the answer names the server
  version. `search`: distinct values of the point column matching the query. `fetch`: rows
  of the points in the window, ordered by point and time, in pages of at most 100 000 rows
  (keyset on point and time). A point without any row in the table at all is a
  `PointFailure` (asked once per call with one `IN` query); a point with rows but none in
  the window is just empty. `describe` and `write`: not supported.
- Timestamps: `DateTime64(p)` to ns exactly; a `DateTime` without time zone is the
  server's zone, which the query converts with `toUnixTimestamp64Nano`.

*Edited during implementation:*

- "`http` only where the network policy allows it" is now exact: an `http://` URL is used
  only when every address the host resolves to lies inside
  `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS` and is not globally routable
  (`NetPolicy.http_client(listed_only=True)`): a public address is allowed by the policy,
  and may even be inside a listed network, and would get the password unencrypted. A URL of
  any connector whose port is not a number from 1 to 65535 is refused when the config is
  validated.
- The point column must be a `String` (also `LowCardinality`, `Nullable`); `check` refuses
  another type. The statements compare it with `String` parameters and order by it, and the
  external id of a series is text.
- The answer's columns are read by position and the statements have no aliases: in
  ClickHouse an alias replaces a column of the same name in `WHERE` and `ORDER BY`, and a
  table of observations may well call its columns `ts` and `value`.
- A quality that is null is `uncertain` like any unmapped value; two rows of one point at
  one instant are one observation (the first the server answers).
- The database constraint `ck_sources_type` lists the source types, so there is a migration
  (0045). Its downgrade puts the old check back `NOT VALID`, as 0008 does for `synthetic`.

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

  *Edited during implementation:* the limit is 100 000 divided by the number of items of the
  request, and a request has at most 100 items (`limits()` lowers `max_points` to 100).
  CDF's `limit` counts per item, but its ceiling of 100 000 raw datapoints is, as its
  reference reads, for all queries of one request; a limit of 100 000 with several items
  would be refused. `includeStatus: true`, `ignoreBadDataPoints: false` and
  `treatUncertainAsBad: false` are fields of every query item, on every page (CDF's
  reference has them in the items; a top-level value is only the default of an item that
  omits it), and only `ignoreUnknownIds` is top-level. The last two default to true, and
  with the defaults bad and uncertain datapoints are not returned at all, whatever
  `includeStatus` says. A status is
  mapped by the two severity bits of its code, else by the beginning of its symbol
  (`GoodClamped` is good); anything else is `uncertain`. `search` leaves out string time
  series and time series without an `externalId` (they could not be fetched), and an empty
  query lists with `GET …/timeseries`.
  Milliseconds become ns. Status `Good`/`Uncertain`/`Bad` maps to the quality; a bad
  datapoint without a value is a null with quality `bad`. A string time series and an
  unknown id are `PointFailure`s. 429 and 5xx are retryable and honour `Retry-After`
  within the engine's pacing. `write`: not supported.

  *Edited during implementation:* "honour `Retry-After`" is now exact, and the same for the
  three connectors (`connectors/http.py`): a 429 or 5xx with a `Retry-After` of at most 30
  seconds is waited out and the request sent again, at most twice per request; with a longer
  one, none, or a third in a row, the connector raises its retryable error and the engine's
  retry of the fetch does the waiting. The engine writes a call's batches when the call has
  ended, so the retry reads the interrupted call's span again from its start; the calls that
  had finished keep their data and coverage. The token endpoint's 429 and 5xx are retryable too;
  any other refusal of it is an `AuthError` that names the OAuth error code only.

### AWS IoT SiteWise (`sitewise`)

- The SiteWise data and control plane APIs with `httpx`, signed with Signature Version 4
  by a small module of our own (`connectors/aws_sigv4.py`), tested against AWS's published
  signing examples. No `boto3`.
- Config: `region` (pattern `[a-z]{2}(-[a-z]+)+-\d`), optional `endpoint_url` overrides
  for the two planes (VPC endpoints).

  *Edited during implementation:* two planes need two keys: `api_endpoint_url` (control
  plane, `ListTimeSeries`) and `data_endpoint_url` (data plane, the value history), both
  `https://` only. `requests_per_second` defaults to 10 for this type. Credentials: `access_key_id`, `secret_access_key`,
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

  *Edited during implementation:*

  - The history's range is not `[start, end)`: SiteWise's `startDate` is not part of the
    range, its `endDate` is, and both are whole seconds. The connector asks from the second
    before the window's start to the second its end falls in and keeps the values inside
    the window: the reference gives the bounds in seconds and does not say whether a value
    is compared by its whole instant or by its second, and the wider request is right under
    both. The dates go out as seconds of Unix epoch time, as the reference defines them. No
    `qualities` filter is sent: the parameter takes exactly one item, so leaving it out is
    the only way to read the values of all three qualities in one paging. An alias has at
    most 1000 characters and no control character, as the reference says.
  - `search` also lists a property without an alias, as `<assetId>/<propertyId>`, and
    leaves out string properties.
  - Any error whose name says the key, its token or the signature was refused, and any other
    401 or 403, is an `AuthError`; a 400 `InvalidRequestException` is a non-retryable
    `ConnectorError`, not a point failure, since it says the request was wrong.
  - The signer signs the path as it is sent, encoded once more (the rule for every service
    but S3), and refuses a path with anything to encode: SiteWise has none, and the test
    suite AWS publishes signs such paths by the other rule.

### API and web

- The three types are source types wherever `pi_web_api` is one (creation, the config and
  credentials validation, the capabilities a source reports). A migration only if a
  database constraint lists the source types.
- The source form of the web (spec 024) gets the three types with their fields, in the
  form's existing way; secrets are write-only as for PI.
- `docs/connectors.md` (or the place the PI and OPC UA connectors are documented) gets a
  section per system: what to create there (a read-only user, a client with read scopes,
  an IAM policy with the three read actions), the config, the limits.

  *Edited during implementation:* the place is `deploy/caprover.md` ("Adding a … source",
  with rows in its troubleshooting table), where PI and OPC UA are. The IAM policy has two
  actions, `iotsitewise:ListTimeSeries` and `iotsitewise:GetAssetPropertyValueHistory`: the
  connector calls nothing else, and a policy should not allow what is not used. In the web
  form the metadata import is offered for `cognite` only (the API answers 409
  `not_supported` for the other two), and the search of a SiteWise source says that it
  matches the beginning of an alias.

## Behaviour

1. Each connector passes every applicable point of the contract.
2. No connector sends a request to a host the network policy refuses, including the token
   endpoint of CDF.
3. Credentials are stored in the keyring only, never logged, never in an error.
4. A ClickHouse identifier that is not a plain name is refused at config validation, and
   no value of a point or a window is ever part of the SQL text.
5. Existing sources and connectors behave as before.

## Acceptance criteria

- [x] `connector_contract.py` exists and the synthetic connector passes it.
- [x] `clickhouse` passes the contract against its fixtures; identifiers are validated and
      values are parameters.
- [x] `cognite` passes the contract against its fixtures, including token renewal.
- [x] `sitewise` passes the contract against its fixtures; the SigV4 module reproduces
      AWS's published examples.
- [x] The three types can be created, checked and fetched through the API (database test
      with the fake transports).
- [x] The web's source form offers the three types.
- [x] Documentation per system, ADR-0039 (HTTP with `httpx`, no vendor SDKs; a signer of
      our own), architecture document.
- [x] `make lint` and `make test` pass.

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

*Edited during implementation:* what was taken on trust, system by system, is listed in
`api/tests/fixtures/connectors/README.md`. The ClickHouse fake knows no SQL: it recognises
the connector's statements by their exact text (`fixtures/connectors/clickhouse/queries.json`)
and answers from the query parameters, so the tests show that no value reaches the SQL text
and that pages, types and errors are handled, but not that ClickHouse accepts the
statements. The SigV4 module reproduces the values AWS publishes for the IAM `ListUsers`
example and for eight requests of its test suite; the SiteWise fake verifies every
signature with that same module.

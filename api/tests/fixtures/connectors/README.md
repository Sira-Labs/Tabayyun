# Connector fixtures (spec 092)

The answers of three small systems, served by the fakes in `api/tests/` (`clickhouse_fake.py`,
`cognite_fake.py`, `sitewise_fake.py`) to the connector tests and to the contract suite
(`connector_contract.py`). The project has no ClickHouse server, no CDF project and no AWS
account to test against, so these files are **written from the vendors' published API
references, not recorded from live systems**. Where a reference leaves something open, the
fake takes the reading named below and the connector is written to work under either.

Observations are described, not listed: `{"start", "step_s", "count", "base", "amplitude"}` is
a sine over `count` instants (`connector_fakes.generated`), and `special` replaces single
items by index, in the system's own shape. A day of minute values need not be checked in.

## `clickhouse/`

| File | What it is |
|---|---|
| `table.json` | One table: its columns with their ClickHouse types, the server version, and the rows of three points. The fake builds the Arrow stream of an answer from it (a binary Arrow fixture could not be read in review). |
| `queries.json` | Every statement the connector may send for the fixture's config, with and without a quality column. The fake knows no SQL: it recognises a statement by its exact text and answers from the request's `param_*` values, so a statement with a value in it is refused. A change of the SQL in `connectors/clickhouse/sql.py` has to be made here too, where it can be read whole. |
| `errors.json` | Error answers: HTTP status, `X-ClickHouse-Exception-Code` and the body's `Code: N. DB::Exception: …` line. |

Reference: ClickHouse's "HTTP Interface" (query in the body, `database`, settings and
`param_<name>` in the URL, `X-ClickHouse-User` / `X-ClickHouse-Key`), "Formats" (`ArrowStream`)
and the error codes of `ErrorCodes.cpp`. Taken on trust, without a server to confirm it:

- which HTTP status goes with which exception code (it has changed between versions; the
  connector decides by the exception code and uses the status only without one);
- that a user with a read-only profile gets exception 164 for a request that sets
  `readonly` or `max_execution_time`;
- the escaping of an `Array(String)` parameter (`['a','b']`, backslash escapes inside the
  quotes) and of a `String` parameter (an escaped, tab-separated field);
- that an answer without rows is an Arrow stream with a schema on current servers and an
  empty body on older ones (the connector reads both).

## `cognite/`

| File | Reference action |
|---|---|
| `timeseries.json` | The time series objects of `GET /timeseries`, `POST /timeseries/search` and `POST /timeseries/byids` |
| `datapoints.json` | The datapoints of `POST /timeseries/data/list`, described per `externalId`; `special` holds datapoints with a `status` and one without a `value` |
| `token.json` | The answer of an OAuth 2 token endpoint to the client credentials grant (the fake issues the token itself) |
| `errors.json` | CDF's `{"error": {"code", "message"}}` answers, and an identity provider's `invalid_client` |

Reference: Cognite API v1, "Time series" and "Data points". Taken on trust:

- that `limit` counts per item while at most 100 000 raw datapoints come back for a whole
  request (the fake refuses a request whose limit times its items exceeds that, and the
  connector divides);
- that a good datapoint carries no `status` with `includeStatus`, and the spelling of the
  status symbols (`GoodClamped`, `BadSensorFailure`, …): the connector reads the two severity
  bits of `code` first and only the beginning of `symbol` otherwise;
- that `ignoreBadDataPoints: false` and `treatUncertainAsBad: false` are needed to get bad
  and uncertain datapoints at all, and that a bad datapoint may come without a `value`;
- the shape of `nextCursor` (opaque; the fake's is its own).

## `sitewise/`

| File | Reference action |
|---|---|
| `time_series.json` | The `TimeSeriesSummaries` of `ListTimeSeries` |
| `history.json` | The `assetPropertyValueHistory` of `GetAssetPropertyValueHistory`, described per alias or `assetId/propertyId`; `variant` is the value's type |
| `errors.json` | Error answers: HTTP status, the name in `x-amzn-ErrorType`, the body's `message` |

Reference: the AWS IoT SiteWise API Reference. The key pair in `sitewise_fake.py` is the
example pair of AWS's own documentation (`AKIAIOSFODNN7EXAMPLE`), which signs nothing real.
The fake verifies the Signature Version 4 of every request with
`tabayyun.connectors.aws_sigv4`, which `test_aws_sigv4.py` holds against the examples AWS
publishes. Taken on trust:

- that `ListTimeSeries` is served by the control plane (`api.iotsitewise.…`) under
  `/timeseries/` and `GetAssetPropertyValueHistory` by the data plane
  (`data.iotsitewise.…`) under `/properties/history`;
- that `startDate` is not part of the range and `endDate` is, in whole seconds, and that a
  timestamp in a query is accepted as ISO 8601 (what AWS's own clients send); the connector
  asks for a second more at each end and keeps what lies in its window, so the other reading
  of either bound gives the same rows;
- that the answer's key is `TimeSeriesSummaries` with a capital T (the connector reads both
  spellings);
- the ceilings (`maxResults` 250 for the list and 20 000 for the history).

## Replacing them with real recordings

Run the connector's requests against a real system, keep the field names, and replace host
names, project and account ids, and every id by the ones these files use. The tests assert on
behaviour (pages, qualities, errors, what a request carries), not on the generated numbers.
Never check in a real token, key or password: the fakes' credentials are dummies.

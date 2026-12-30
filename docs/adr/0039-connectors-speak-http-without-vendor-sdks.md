# ADR-0039: Connectors speak HTTP with httpx, without vendor SDKs, and sign AWS requests themselves

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** maintainers (standing decision on technical design)

## Context

Spec 092 adds three systems as sources: a ClickHouse table, a Cognite Data Fusion (CDF)
project and AWS IoT SiteWise. Each vendor ships a Python client: `clickhouse-connect` (and
`clickhouse-driver` for the native protocol), `cognite-sdk`, and `boto3`. The PI Web API
connector (spec 022) already talks to its system with `httpx` alone. Four things were
decided before code.

1. **Whether a connector may bring its vendor's client.** Three clients would be the first
   connector dependencies besides `asyncua` (ADR-0018, taken because OPC UA is a binary
   protocol nobody writes twice).
2. **How every outbound request stays under the network policy.** Spec 021 made one rule:
   a target is resolved once, every address it resolves to is checked, and the connection
   goes to the checked address with redirects off (`NetPolicy.http_client`). The rule holds
   because the connector's HTTP client is ours.
3. **How SiteWise requests are authenticated.** AWS accepts only requests signed with
   Signature Version 4, which `botocore` implements and nothing in the standard library
   does.
4. **How a ClickHouse query is built**, since its HTTP interface takes SQL text.

## Decision

- **A connector to a system with an HTTP API uses `httpx` through `NetPolicy.http_client`
  and no vendor SDK or driver.** This holds for `pi_web_api`, `clickhouse`, `cognite` and
  `sitewise`, and is the rule for the next one. A connector reads and builds the vendor's
  JSON (or Arrow) itself, in a few hundred lines it owns. `httpx` and `pyarrow` were
  dependencies already; spec 092 adds none.

- **Every host a connector calls goes through the policy, also the ones beside the data.**
  The token endpoint of a CDF source is another host than the cluster: it gets its own
  pinned client, checked like any target. A connector never follows a URL a system answers.

- **SigV4 is a module of our own, `connectors/aws_sigv4.py`.** It is pure (the time is an
  argument), small, and tested against the examples AWS publishes: the
  canonical request, string to sign, signing key and signature of the IAM `ListUsers`
  example, and signatures of the `aws-sig-v4-test-suite`. It signs a request exactly as
  `httpx` will send it (its Host header, encoded path and query), at each attempt. It does
  what SiteWise needs and no more: no S3 payload signing, no presigned URLs, no SigV4A, no
  credential providers. A path that would be signed differently by the two encodings in use
  (S3's and everyone else's) is refused, since SiteWise has none.

- **ClickHouse queries are text built from the config alone, with every value a query
  parameter.** Database, table and column names must match `[A-Za-z_][A-Za-z0-9_]*`, are
  checked when the config is validated and again where the statement is built, and are
  written in backticks. Points, the search text, the window and the page's position travel
  as `param_*` beside `{name:Type}` placeholders. A query carries `readonly=1` and `max_execution_time`, with one exception: when ClickHouse
  answers exception 164 (the user's own profile is read-only and takes no settings), the
  connector sends its queries without the two settings from then on and relies on that
  profile to keep the session read-only (see Consequences). The
  statements are built once per connector instance, before any point is known, and the
  tests' fake recognises them by exact text.

- **Credentials go where the protocol puts them and nowhere else:** headers for ClickHouse,
  the form body of the token request and a bearer header for CDF, the signature for
  SiteWise (the secret key is never sent). They are kept out of `repr`, and a system's error
  text is cut and has every credential value replaced before it becomes a message.

- **One contract test suite binds every connector** (`api/tests/connector_contract.py`).
  A connector is done when it passes the suite against a fake of its system; the fake is
  ours too, written from the vendor's reference.

## Alternatives considered

| Option | Pros | Cons | Why not now |
|---|---|---|---|
| `boto3` for SiteWise | pagination, retries, every credential source (profiles, instance roles, STS), kept current by AWS | `botocore` opens its own connections through `urllib3`: the address check, the pinning and "no redirects" of `NetPolicy` would have to be rebuilt in its hooks or would silently not apply, and its credential chain would read the server's own environment, instance metadata and `~/.aws`, which is exactly what a source must never reach (spec 021, decision 2). It is synchronous, so every call needs a thread. A large package with frequent releases | the two operations the connector calls are two signed GETs. The signer is small, frozen by AWS's own test vectors, and has no state |
| `cognite-sdk` | typed objects, chunking of large datapoint reads, protobuf transport, kept current by Cognite | its own HTTP sessions and token handling, outside the network policy; a tree of dependencies of its own | the connector calls four endpoints and reads JSON. Protobuf would be faster for very large reads; a page of 100 000 datapoints as JSON is some megabytes, which the fetch engine's spans already bound |
| `clickhouse-connect` or `clickhouse-driver` | type mapping for every ClickHouse type, compression, the native protocol | the native protocol is plain TCP on another port with its own TLS handling, and the HTTP client opens its own connections: both outside the policy. A driver's parameter binding may substitute values into the SQL text on the client side | `FORMAT ArrowStream` over the HTTP interface gives typed columns that `pyarrow` reads, and server-side parameters keep values out of the text by construction |
| A thin transport adapter that runs a vendor SDK over our pinned client | keeps the SDKs' features | each SDK has another seam (botocore's HTTP session, requests' adapters), each release may move it, and a mistake fails open: requests go out unchecked and nothing reports it | a security boundary should not depend on three libraries' extension points |
| A signing library (`requests-aws4auth`, `aws-requests-auth`, `httpx-auth`) | no signer of our own | small packages with one maintainer each, some bound to `requests`; one more dependency in the path of a secret key | the algorithm is published, short and has official test vectors; owning it costs less than auditing and tracking a dependency |
| ClickHouse SQL written by the admin (a query template in the config) | any schema fits, joins and wide tables too | a workspace admin could then run any statement the database user may; `readonly=1` limits the damage to reading, and reading other tables is the damage | a fixed statement over named columns is what can be reviewed. Wide tables are out of scope of spec 092 |
| Quote identifiers instead of restricting them | any legal ClickHouse name works | correct quoting of backticks and backslashes in identifiers is one more thing to get exactly right, in SQL sent with credentials | plain names cover what tables of observations are called; a view gives any other table plain names |

## Consequences

- A vendor's API change reaches us as a failing fetch, not as a dependency update. The
  fixtures are written from the vendors' references, not recorded: until a connector has
  run against a live system (spec 092, "Not verified"), a detail of an API we read wrongly
  is a bug we have not seen. The fixtures' README lists what was taken on trust.
- What the SDKs do and the connectors do not: IAM role assumption and instance roles
  (SiteWise credentials are an access key, with a session token when temporary, and are not
  refreshed), CDF's protobuf transport and parallel chunking, ClickHouse's native protocol,
  compression and client certificates.
- The signer signs `GET` requests with query strings for SiteWise today. `sign` takes a body
  and extra headers and is tested with them, but a service with other rules (S3) needs more
  than it has, by design.
- A user whose ClickHouse profile is read-only cannot be sent `readonly=1` (exception 164).
  After that answer the connector's queries go without `readonly=1`: what keeps them
  read-only is then the user's profile, not the request. We read exception 164 as given
  only to a session that is read-only already; that reading is not confirmed against a
  server, and the statements are `SELECT`s either way. `max_execution_time` is then the profile's, and the HTTP timeout of
  the connector (the config's `query_timeout_s` plus ten seconds) still bounds the wait.
- `NetPolicy.http_client` gained `listed_only`, for the one connector that accepts
  `http://`: such a URL is used only for a private address inside
  `TABAYYUN_CONNECTOR_ALLOWED_NETWORKS`; a globally routable address is refused for it even
  when an allowed network contains it.
- The PI Web API connector keeps its own client code (spec 022); it was not moved onto the
  shared sender of spec 092, and it and OPC UA are not bound to the contract suite yet.

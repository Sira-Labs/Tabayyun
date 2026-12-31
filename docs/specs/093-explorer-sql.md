# Spec 093 — Explorer: SQL over the cache, read-only with timeouts

Sprint 21, story S21-3. Depends on: 006 (cache and coverage), 025 (chart reads), 028 (authz),
050 (corrections, layers). Packages: `api/`, `web/`, `deploy/`, `docs/`.

## Goal

A member of a workspace picks up to eight series and a time window, writes one SQL `SELECT`
and gets a table back. The query runs in DataFusion over the rows of those series from the
Parquet cache, in a process of its own that holds nothing but those rows: a statement that
writes or defines anything is refused, a query that runs longer than the timeout is killed,
and no SQL a user writes can reach Postgres, a file or the network.

## User story

As a data engineer, I ask an ad hoc question of cached series (gaps per day, a join of two
meters on time, the share of bad quality per hour) without exporting the data first.

## Interface

### API

`POST /api/explorer/query` (action `read`; API tokens allowed). The workspace is the one of
the request, as on every other data route: the `X-Tabayyun-Workspace` header, or the token's.

*Edited during implementation:* the path was `/api/workspaces/{workspace_id}/explorer/query`.
No data route carries the workspace in its path: `require()` (ADR-0007, one authorization
path; the token gate of spec 087 opens a route to tokens only through it) takes it from the
header or the token's grant. A path id would have needed a second way to authorise.

Request:

```json
{
  "sql": "SELECT date_trunc('hour', ts) AS hour, avg(value) FROM a GROUP BY 1 ORDER BY 1",
  "tables": [
    {"name": "a", "series_id": "…", "layer": "raw"},
    {"name": "b", "series_id": "…", "layer": "corrected"}
  ],
  "start": "2026-12-01T00:00:00Z",
  "end": "2026-12-08T00:00:00Z"
}
```

- `sql`: 1 to 20 000 characters, exactly one statement.
- `tables`: 1 to 8 entries. `name` matches `[a-z][a-z0-9_]{0,30}`, unique, and is not a
  reserved name (`information_schema`, `datafusion`, `public`). `layer` is `raw` (default)
  or `corrected` (the series' highest approved correction version composed over raw, as the
  chart and Flight read it; a series without one reads as raw).
- `start` < `end`, both with a zone; the window is `[start, end)`.

Each table has the columns `ts` (`Timestamp(Nanosecond, "UTC")`), `value` (`Float64`, null
where the cache holds NaN) and `quality` (`Utf8`: `good`, `uncertain`, `bad`, `estimated`),
ordered by `ts`.

Response 200:

```json
{
  "columns": [{"name": "hour", "type": "timestamp[ns, tz=UTC]"}, …],
  "rows": [["2026-12-01T00:00:00Z", 4.2], …],
  "row_count": 168,
  "truncated": false,
  "elapsed_ms": 41,
  "tables": [{"name": "a", "rows": 604800}]
}
```

Values are JSON: timestamps and dates as ISO 8601 strings (UTC, `Z`), integers and floats as
numbers (NaN and infinities as null), booleans, strings; decimals, intervals, binary, lists
and structs as their string form. At most `TABAYYUN_EXPLORER_MAX_RESULT_ROWS` rows are
returned; `truncated` says that more existed.

*Edited during implementation:* a column's `type` is the Arrow type as pyarrow writes it
(`timestamp[ns, tz=UTC]`, `double`, `string`), not DataFusion's spelling: the api reads the
result with pyarrow and never loads DataFusion (ADR-0040). A timestamp without a zone has no
`Z`; one with a zone is its instant in UTC. Times and durations are string forms too. A
result within the row limit but over 16 MiB or a million cells (rows × columns) is refused
(`explorer_result_too_large`): rows bound a count, not a size, and the api holds the result
in memory to answer. The size is measured by the child after it decoded every dictionary,
string view and run-end encoding (which say much with few bytes), and the api checks size,
cells and types again and never decodes one itself (review round 1: the limit was 64 MiB,
measured encoded). Dates are Arrow's text of them, so a year beyond 9999 is text and no
error; the same holds for dates, times and durations inside lists, structs and maps.

Errors (problem JSON as elsewhere):

| Status | `code` | When |
|---|---|---|
| 404 | | the workspace or a series is not visible to the caller |
| 422 | `explorer_invalid` | the body breaks a rule (names, counts, window, the SQL's length) |
| 422 | `explorer_not_read_only` | the statement is not a single query (DDL, DML, `SET`, `COPY`, `EXPLAIN`, `SHOW`, `DESCRIBE`, several statements) |
| 422 | `explorer_sql_error` | DataFusion refuses or fails the query; its message is returned, cut to 500 characters |
| 422 | `explorer_too_many_rows` | the tables' rows in the window exceed `TABAYYUN_EXPLORER_MAX_INPUT_ROWS` (by coverage, before anything is read) |
| 408 | `explorer_timeout` | the query ran longer than `TABAYYUN_EXPLORER_TIMEOUT_S` and was killed |
| 422 | `explorer_out_of_memory` | the query exceeded its memory limit |
| 422 | `explorer_result_too_large` | the result is within the row limit and over 16 MiB (decoded) or a million cells |
| 429 | `explorer_busy` | `TABAYYUN_EXPLORER_MAX_CONCURRENT` queries are running in this process |
| 503 | | the cache cannot be read |
| 500 | `explorer_failed` | the query's process could not be started or ended without an answer (logged as `explorer.child_failed`) |

*Edited during implementation:* an error with a code is `{"detail": {"code": …, "message":
…}}`, the object form of `detail` the web client already reads. A body that is not the
shape of the request at all (a missing field, a wrong type, an unknown field, a time without
a zone) gets FastAPI's own 422 with its list, as on every other route; `explorer_invalid` is
for the rules above. `EXPLAIN`, `SHOW` and `DESCRIBE` pass DataFusion's `SQLOptions` and are
refused by the child (behaviour 5). Two codes were added: `explorer_result_too_large` and
`explorer_failed`.

### Settings

| Key | Default | Range | Meaning |
|---|---|---|---|
| `TABAYYUN_EXPLORER_ENABLED` | `true` | | the route answers 404 when false |
| `TABAYYUN_EXPLORER_TIMEOUT_S` | `10` | 1 to 300 | wall time of one query, from the start of its process |
| `TABAYYUN_EXPLORER_MAX_INPUT_ROWS` | `2000000` | 1 000 to 50 000 000 | rows of all tables of one query |
| `TABAYYUN_EXPLORER_MAX_RESULT_ROWS` | `10000` | 1 to 100 000 | rows returned |
| `TABAYYUN_EXPLORER_MEMORY_MB` | `512` | 64 to 16 384 | DataFusion's memory pool, and the child's address-space limit is set from it (behaviour 5) |
| `TABAYYUN_EXPLORER_MAX_CONCURRENT` | `2` | 1 to 16 | queries at once per api process |

The Helm chart and the compose bundle pass them like every other setting.

*Edited during implementation:* in the chart that is the helper's list of named Secret keys
(`tabayyun.workerSecrets`), as for `TABAYYUN_CHART_MAX_ROWS`: the api gets them through
`envFrom`, and the worker, which never reads them, is given the same values rather than a
second list of exceptions in `test_helm_chart.py`.

### Web

Route `/explorer` in the workspace navigation ("Explorer"): a series picker (the existing
one, up to eight, each with a table name that defaults to `s1`, `s2`, … and a layer), the
window (the existing range control, default the last seven days), a SQL text area with an
example, a Run button (Ctrl/Cmd+Enter), and the result as a table with the row count, the
elapsed time and a "truncated" note. Errors show the API's message under the editor. A CSV
download of the shown result is made in the browser.

*Edited during implementation:* "the existing range control" is the pair of From and To
inputs with their helpers (`localInput`, `nsOfInput`), not a shared component: the series
page's `RangeBar` and the compare view's `Controls` each carry zoom, presets and "Back" for
a chart, which this page has not. The table names are checked in the browser by the api's
rule before a request is sent. Text in the CSV that a spreadsheet would run as a formula is
prefixed with an apostrophe, as the api's own CSV exports do.

## Behaviour

1. The route authorises `read` on the workspace, finds every series in that workspace (404
   otherwise) and validates the body.
2. The rows each table would hold are summed from `coverage` for the window; over the limit
   is `explorer_too_many_rows` and nothing is read.
   *Edited during implementation:* coverage estimates (it spreads a write's rows evenly over
   its range), so the rows that were read are counted again and a total over the limit is
   the same refusal before any process starts. The tables are read in slices of time of
   250 000 rows by coverage (as Flight reads) and counted after every slice, so the read
   stops at the slice that crosses the limit (review round 1: it read the whole window
   first). Every read of the cache carries a row limit of its own, enforced by the core's
   reader (`Cache::read_limited`, review round 2): twice the rows the query may still read
   plus 1 000, counted as stored. A slice far denser than its coverage says is refused
   there, before its rows are decoded further, fetched further or handed to Python; for the
   corrected layer the raw read and each correction's read are bounded alike. Twice,
   because the cache counts a timestamp that was written twice as two rows and returns one:
   the exact count stays in the api. A window whose rows were written more than about twice
   over is therefore refused although its rows would fit. Not bounded: the bodies of the
   objects in flight when the reader stops (at most eight; an object is one series' month
   of one write and is fetched whole), and the rows of one read up to its limit.
3. A slot of the concurrency limit is taken without waiting; none free is `explorer_busy`.
4. The tables are read from the cache in a thread (raw: `RunCache.read_series`; corrected:
   `corrections.read_composed`), trimmed to the window, converted to the table schema and
   written as Arrow IPC files into a fresh private temporary directory (mode 0700).
5. **The query runs in a child process** (ADR-0040), started with `spawn` semantics as
   `python -I -m tabayyun.explorer.child`, with an environment that holds nothing of the
   parent's (no `TABAYYUN_*`, no database URL, no proxy variables; only what Python needs to
   start), the temporary directory as its working directory, and its request (the SQL, the
   table names and file names, the limits) on stdin as JSON. The child:
   - sets its address-space limit (`RLIMIT_AS`) and a CPU-time limit a little above the
     timeout, where the platform has them;
   - builds a DataFusion session with a bounded memory pool, no disk spill directory outside
     the temporary directory, `information_schema` off, and registers each IPC file as an
     in-memory table;
   - parses the SQL with `SQLOptions` that allow no DDL, no DML and no statements, and
     refuses anything but one query before executing (`explorer_not_read_only`);
   - executes, takes `max_result_rows + 1` rows, and writes the result as one Arrow IPC
     file plus a small JSON status on stdout.
   The child module imports `datafusion`, `pyarrow` and the standard library only: no
   `tabayyun.settings`, no database code.

   *Edited during implementation:*
   - The request, the status and the child's stderr are files in the temporary directory,
     connected as stdin, stdout and stderr: nothing has to be pumped through pipes while
     the api waits, and a child that writes much cannot fill the api's memory.
   - `RLIMIT_AS` is not `TABAYYUN_EXPLORER_MEMORY_MB` itself: DataFusion's allocator
     reserves about 2 GiB of address space when the library loads, so a limit of 512 MiB
     would end every child at once. The limit is what the process has mapped when it
     starts (read from `/proc/self/statm`) plus the pool, twice the tables and 256 MiB;
     without `/proc` it is not set.
   - `RLIMIT_CPU` counts the processor time of all threads, so "a little above the
     timeout" would end a query that computes on four threads after a quarter of its
     time. It is the timeout times the threads (the processors, at most four) plus 5 s:
     the backstop when the api is gone, not the timeout.
   - `RLIMIT_FSIZE` is set too (twice the result's byte limit), and no core is dumped.
   - Nothing spills to disk: the disk manager is disabled, which is the strictest reading
     of "no spill directory outside the temporary directory". A query that needs more
     than its pool is `explorer_out_of_memory`.
   - After `SQLOptions`, the root of the logical plan must be a query's (projection,
     filter, aggregate, sort, join, union, limit, values, …): `EXPLAIN`, `EXPLAIN ANALYZE`,
     `DESCRIBE` and `SHOW` are not refused by the options in datafusion 56.
   - The api's process never imports the child module (it would load DataFusion there).
   - The child raises its own `oom_score_adj` to 1000 when it starts (Linux, best effort),
     so that at a container's memory limit the kernel prefers it to the api. Preferred,
     not guaranteed.
   - Before the result is measured and written, every dictionary, string or binary view
     and run-end encoding in it is decoded, at any depth; a column that cannot be decoded
     is `explorer_sql_error` and asks for a cast.
6. The parent waits for the child with the timeout. On timeout it kills the child
   (`SIGKILL` to its process group), waits for it and answers `explorer_timeout`. A child
   that dies from its memory limit is `explorer_out_of_memory`. The temporary directory is
   removed in every case, also when the request is cancelled by the client (the child is
   killed then too).
   *Edited during implementation:* the app's middleware is plain ASGI, so nothing cancels a
   handler whose client went away. The route asks `request.is_disconnected()` four times a
   second while the query runs and cancels it then. "Dies from its memory limit" is: the
   child reports DataFusion's `Resources exhausted`, or it is ended by `SIGABRT` (the
   allocator), `SIGSEGV`, `SIGBUS` or a `SIGKILL` the api did not send (the kernel's).
   The place of behaviour 3 is given back when the work has ended, not when the request
   has: a request cancelled while the cache is read keeps its place until that read's
   thread has returned (and reads no further slice), and the directory is removed only
   after the thread that writes the tables has returned.
7. The result file is read, converted to JSON values and returned. A line
   `explorer.query` is logged with the workspace, the principal, the table count, input
   rows, result rows, elapsed time and the outcome, and the SQL's SHA-256 (not the SQL).
8. What user SQL cannot do, each with a test: `CREATE TABLE`, `CREATE EXTERNAL TABLE`,
   `INSERT`, `UPDATE`, `DELETE`, `DROP`, `COPY … TO`, `SET`, two statements, a table that
   is a file path or a URL (`SELECT * FROM '/etc/passwd'`, `'s3://…'`,
   `read_parquet(...)`-style table functions), reading the parent's environment.

## Acceptance criteria

- [x] A write statement is rejected: every statement of behaviour 8 answers 422
      `explorer_not_read_only` (or `explorer_sql_error` for a path or URL table) and
      changes nothing.
- [x] A query that would run longer than the timeout is cancelled: with the timeout set to
      1 s in the test, a deliberately slow query answers 408 within 3 s and no child process
      is left; the default timeout is 10 s.
- [x] A query over two series (join on `ts`, aggregate by hour) returns the expected rows
      for the raw and the corrected layer.
- [x] Input rows over the limit are refused before the cache is read; result rows are cut
      at the limit with `truncated: true`.
- [x] The child's environment holds no `TABAYYUN_*` variable and the child module imports
      nothing of `tabayyun` but itself (test).
- [x] A viewer of another workspace gets 404; an API token with `read` may query.
- [x] The web's Explorer page runs a query and shows result, errors and truncation.
- [x] Security baseline line 28 ticked with what holds; ADR-0040; docs in
      `deploy/README.md` (settings) and the architecture document.
- [x] `make lint` and `make test` pass.

## Test cases

Unit (`api/tests/test_explorer_child.py`): the child run as a process against IPC files:
select, join, aggregate; every refused statement; path and URL tables; result truncation;
value conversion; memory limit; the environment is empty.
Unit (`api/tests/test_explorer_runner.py`): timeout kills the process group and leaves no
child; a cancelled request kills it; the temporary directory is gone afterwards; busy.
Unit (`api/tests/test_explorer_request.py`, *added during implementation*): the request's
rules, the settings' bounds, the schema the cache's rows are given.
Database (`api/tests/db/test_explorer_api.py`): the route end to end over a cache with two
series, raw and corrected; authorisation; the row limits; an API token.
Web (`web/src/__tests__/Explorer.test.tsx`): run, result table, error, truncation, CSV.

## Out of scope

- Saved queries, sharing a query, charts of a result: later, if asked for.
- SQL checks over the cache (research note 04, "SQL checks"): a story of its own.
- Queries over findings, runs or other Postgres tables: user SQL does not reach Postgres.
- Flight SQL: spec 091 serves series over Flight; a SQL endpoint there is not planned.
- Streaming a result larger than the row limit: use Flight or the export.

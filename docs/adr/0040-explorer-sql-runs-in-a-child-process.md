# ADR-0040: Explorer SQL runs in DataFusion's Python package, in a child process per query

- **Status:** Accepted
- **Date:** 2026-12-30
- **Deciders:** maintainers (standing decision on technical design)

## Context

Spec 093 lets a member of a workspace write one SQL `SELECT` over series of the Parquet
cache. It is the first place where text a user writes is executed by an engine, and the
security baseline has had a line waiting for it: sessions read-only, with timeouts, and
user SQL cannot reach Postgres. Three things had to be decided before code.

1. **Which engine, and where it is built.** The stack research (`docs/research/04`) and
   ADR-0002 name DataFusion for SQL over the cache. It could be linked into the Rust core (`tabayyun-core`, reached through the PyO3
   wheel, ADR-0001) or installed as its own Python package (`datafusion` on PyPI).
2. **How a query is stopped.** A DataFusion query is one blocking native call. The api is
   async and answers requests in seconds.
3. **What a query can reach while it runs.** The api process holds the database pool, the
   session secret, the master key of the connector credentials and the cache's store
   credentials.

Facts that bound the choice:

- The core pins Arrow to the major version pyo3-arrow supports (currently 59; the two are
  bumped together). A DataFusion release brings the Arrow major it was built against, which
  is rarely the same one at the same time.
- Python cannot cancel a blocking native call from outside. `asyncio.wait_for` around
  `asyncio.to_thread` stops waiting and leaves the thread running; a thread cannot be
  killed.
- What DataFusion's Python `SessionContext` (datafusion 56.0.0) does with statements was
  established by running them, and is held by `api/tests/test_explorer_child.py`:
  `SQLOptions` without DDL, DML and statements refuses `CREATE` (table, external table,
  view, schema, database, function), `DROP`, `INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`,
  `SELECT … INTO`, `COPY`, `SET`, `RESET`, `PREPARE` and `EXECUTE` when it plans them;
  several statements in one string are refused by the context; a quoted path or URL as a
  table name is an unknown table as long as `enable_url_table` is not called; there is no
  `read_parquet`-style table function (`generate_series`, `range` and `unnest` exist and
  read nothing); `information_schema` is absent when the session is built without it. Not
  refused by the options: `EXPLAIN`, `EXPLAIN ANALYZE` (which executes), `DESCRIBE` and
  `SHOW` (which answers even without `information_schema`).

## Decision

- **The engine is the `datafusion` Python package**, a dependency of the api
  (`datafusion>=56,<57`), not a part of the Rust core. It carries its own Arrow inside its
  extension module; tables cross to it through the Arrow C data interface, which is stable
  across Arrow versions, and files in the Arrow IPC format.

- **Each query runs in a child process of its own**, `python -I -m tabayyun.explorer.child`,
  started by the api with `asyncio.create_subprocess_exec`: no shell, isolated mode, an
  environment that holds nothing of the api's (one locale variable), a new session and so a
  process group of its own, and a fresh private temporary directory (mode 0700) as its
  working directory. Its request (the SQL, the table names and their files, the limits) is
  a file connected as stdin; its status is one line of JSON on stdout; its result is an
  Arrow IPC file in the directory.

- **The timeout is `SIGKILL` to the child's process group**, sent by the api when
  `TABAYYUN_EXPLORER_TIMEOUT_S` has passed since the process started, and also when the
  request's task is cancelled; the api polls for a client that has gone away and cancels
  then. The child is reaped and the directory removed in every case.

- **The child holds the rows and nothing else.** The api reads the chosen series from the
  cache as the chart route does, trims them to the window and writes them as IPC files; the
  child registers them as in-memory tables by name through the API. A table name is
  validated by the api (`[a-z][a-z0-9_]{0,30}`, not a reserved name) and is never put into
  SQL. The child module imports `datafusion`, `pyarrow` and the standard library only, and
  nothing else of `tabayyun` (a test starts it and looks): it has no settings, no database
  driver loaded, no store configuration.

- **Only one query is executed.** The child plans the SQL with `SQLOptions` that allow no
  DDL, no DML and no statements, then looks at the root of the logical plan: it must be one
  of the plans a query is made of (projection, filter, aggregate, sort, join, union,
  limit, …). Everything else, which is what the options let pass (`EXPLAIN`, `DESCRIBE`,
  `SHOW`) and whatever a later DataFusion adds, is refused before anything is executed. The
  session is built without `information_schema`, with a bounded memory pool
  (`TABAYYUN_EXPLORER_MEMORY_MB`) and with the disk manager disabled, so nothing spills to
  disk.

- **The process is limited where the platform can:** `RLIMIT_AS` (the size the process has
  when DataFusion is loaded, plus the pool, the tables and 256 MiB), `RLIMIT_CPU` (the
  timeout times the threads it computes on, plus a margin: the backstop when the api is
  gone and nobody kills), `RLIMIT_FSIZE` (the result's byte limit) and no core dump. The
  api runs at most `TABAYYUN_EXPLORER_MAX_CONCURRENT` children at a time and refuses the
  next request rather than queue it.

- **The api never loads DataFusion.** `tabayyun.explorer.runner` does not import the child
  module; the handful of status codes the two share are written in both and a test holds
  them equal.

## Alternatives considered

| Option | Pros | Cons | Why not now |
|---|---|---|---|
| DataFusion in the Rust core, exposed through the PyO3 wheel | one native library; queries could read Parquet from the store directly, with pushdown, instead of rows the api read first | DataFusion and pyo3-arrow each fix an Arrow major, so every bump of either would wait for the other, or the core would link two Arrow versions and convert between them; the wheel and the image grow for every role, including workers that never run SQL; the core's rule is pure kernels without I/O sessions (the cache reader aside), and a SQL engine with a catalog is neither; a query would still block a thread that cannot be killed, so the child process is needed either way | the Python package is DataFusion's own build, with its Arrow inside, and moves on its own schedule |
| Run the query in a thread of the api (`asyncio.to_thread`) with `asyncio.wait_for` | no process start; no copy of the rows | the wait ends, the thread does not: a runaway query keeps its cores and its memory until it finishes, and the next ones pile up beside it. User SQL would execute inside the process that holds the database pool and every secret, and a bug in the engine (a panic, an allocation failure) takes the api with it | a timeout that does not stop the work is not one |
| A pool of long-lived worker processes that keep a session | no start cost per query (about 0.1 s here) | state survives between queries of different users unless every table, setting and prepared statement is cleared, which is the kind of promise a test cannot hold for an engine's internals; a killed worker has to be replaced anyway, so the pool needs the same start path | a process per query has nothing to clear |
| DuckDB | mature SQL, fast, single file | its default is to read files and URLs named in SQL and to install extensions; closing that is a list of settings to keep complete across releases, where DataFusion's session has no such door unless one is opened. A second Arrow consumer either way | the architecture already names DataFusion, and its closed default is the property wanted here |
| Let the child read the Parquet cache itself (a listing table over the store) | no IPC files; predicate and projection pushdown; larger windows | the child would need the store's location and credentials, and a session that can open files: exactly what user SQL must not be near. The corrected layer is a composition the api computes, not a file | the rows are handed over, bounded by `TABAYYUN_EXPLORER_MAX_INPUT_ROWS` |
| Reuse the plugin sandbox (Landlock and seccomp, ADR-0025) for the child | a second wall: no file outside the directory, no network, whatever the engine does | Landlock restricts the calling thread and what it starts, and DataFusion's runtime threads must all start after it; the layers skip on hosts without them, so the guarantee would differ by host; the plugin sandbox exists for code an operator installs, where the code itself is the risk | here the SQL is parsed by an engine that was given nothing to open; the sandbox is a possible later layer, not what the guarantees rest on |
| Parse the SQL in the api first (a Python SQL parser, or a list of forbidden words) | a refusal without a process start | a second grammar that differs from the engine's is how such filters are bypassed; a word list refuses a column named `update` | the engine that would run the statement is the one that says what it is; the api only bounds its length |
| Pipes for stdin and stdout | nothing on disk but the tables | the api would have to pump and bound three streams while it waits, and a child that writes much blocks or fills memory | files in the private directory need no pump; the status file is read up to 64 KiB |

## Consequences

- One new dependency, `datafusion` (with `cloudpickle`, which it requires): a wheel of
  about 48 MB, about 135 MB installed, in the one image all roles share. The wheel is
  `abi3`, so the image's Python needs no build of its own.
- Every query pays a process start and an import of DataFusion: about 0.1 s on a
  developer machine. It is the floor of `elapsed_ms`.
- The rows exist twice while a query runs: in the api, which read them, and in the child.
  A deployment plans `TABAYYUN_EXPLORER_MAX_CONCURRENT` × (`TABAYYUN_EXPLORER_MEMORY_MB` +
  twice the tables) beside the api's own memory. The tables are also written to the
  temporary directory (the system's, `/tmp` in the image) and read back.
- The result is bounded where it is produced and again where it is used. Arrow can say
  much with few bytes: 10 000 rows that name one 100 kB dictionary entry are 240 kB as
  DataFusion returns them and 1 GB as values (the same for string views and run-end
  encoding). The child therefore decodes every dictionary, view and run-end encoding, at
  any depth, before it measures the result, under its own limits; a column it cannot decode
  (a list view, run-end encoding inside a list) is an SQL error that asks for a cast. A
  result may hold 16 MiB and a million cells (rows × columns: a column of booleans is a bit
  a cell in Arrow and a pointer in Python). The api checks the file's size, the table's
  bytes, its cells and its types again and turns no encoded column into values, whoever
  wrote the file. Within those limits the api's cost is known roughly, not exactly: a
  Python string takes up to four times its UTF-8 bytes, a cell about 60 bytes beside its
  value, and the answer is built once as values and once as JSON: up to about 150 MiB per
  query for the largest result, far less for a usual one.
- The input is bounded by rows in three steps. Coverage refuses a window before anything
  is read. The tables are then read in slices of time of 250 000 rows by coverage, and the
  rows are counted after each slice, before they are converted. And because coverage only
  estimates (it spreads a write's rows evenly over its range, so a burst can be far denser
  than its slice says), every read of the cache carries a row limit that the core's reader
  enforces: `Cache::read_limited` in `tabayyun-core`, `Cache.read(..., max_rows=)` in the
  wheel, `RunCache.read_series` and `read_layer` in the api. The reader counts the rows it
  keeps while it decodes, decodes each object when its body arrives instead of after all
  of them, and stops at the first row over the limit: nothing more is decoded or fetched
  and no row reaches Python (`RowLimitError`, in the api `CacheRowLimitError`, which is
  not a `CacheError` and so never an "unavailable"). The Explorer gives each read twice
  the rows its query may still read, plus 1 000. Twice, because the reader counts rows as
  stored, before the latest write of a timestamp replaces the earlier ones: a series that
  was uploaded twice has two stored rows for each one returned. The exact count stays in
  the api, after that step. For the corrected layer the raw read and the read of every
  correction that touches the slice carry the limit, each by itself.
  What this leaves: a read holds up to its limit in rows (so a query's input is bounded
  by about twice its allowance per read, not by the allowance); a window whose rows were
  written more than about twice over is refused although its rows would fit; the bodies of
  up to eight objects in flight are held when the reader stops, and an object, which is one
  series' month of one write, is always fetched whole. Reads without a limit (charts,
  Flight, runs) behave and are called exactly as before.
- A place of `TABAYYUN_EXPLORER_MAX_CONCURRENT` is held until the work it stood for has
  ended. A cache read runs in a thread that a cancelled request cannot stop, so a request
  whose client left during the read keeps its place until that thread returns, and the
  read goes on to no further slice; the next request is `explorer_busy` meanwhile. The
  writer of the tables is waited for in the same way before their directory is removed.
- A window is bounded by rows, not served by pushdown: the Explorer answers questions over
  millions of rows, not over a year of second data. Flight and the export are for that.
- The memory pool bounds what DataFusion's operators reserve. It does not count everything
  (a constant folded at planning, the result being collected). The address-space limit
  behind it is coarse: DataFusion's allocator reserves about 2 GiB of address space when it
  loads, so the limit is set relative to the size at that moment and the process can still
  touch what was reserved. A container's memory limit is the hard bound, and the
  kernel enforces it by killing a process of its choice. The child writes 1000 to its own
  `/proc/self/oom_score_adj` when it starts (a process may raise its own score without a
  privilege), so the kernel prefers it; a child the kernel kills is answered as
  `explorer_out_of_memory` and the api goes on. Preferred is not guaranteed: the kernel may
  kill the api instead, which fails its requests until it restarts. `setrlimit` and
  `/proc` are Linux's: on another platform (a developer's macOS) the pool and the timeout
  hold and the address-space limit is not set.
- `EXPLAIN` is refused with the write statements, though it changes nothing: the rule is
  "one query", and `EXPLAIN ANALYZE` executes. A plan view would be a story of its own.
- `generate_series`, `range` and `unnest` are available to a query. They read nothing and
  are bounded like everything else, by the pool and the timeout; the tests use them to make
  a query that cannot finish.
- Which statements are refused as "not a single query" and which as an SQL error is read
  from DataFusion's message text, because its Python errors carry no code. Both are
  refusals; a release that rewords a message changes the answer's `code`, not what is
  executed, and the tests name every case.
- The api's request keeps its database transaction, and so one connection of the pool,
  while its query runs: at most `TABAYYUN_EXPLORER_MAX_CONCURRENT` connections for at most
  the timeout.
- If the api process is killed while a query runs, nobody kills the child. It ends by
  itself when the query does or when `RLIMIT_CPU` is reached, and its directory stays in
  the temporary folder until the container is replaced.
- Diagnostics the child writes to stderr (a Python traceback, the allocator's last line)
  are logged by the api, cut to 2 KiB, when the child ends without an answer. The SQL
  itself is never logged; the line `explorer.query` carries its SHA-256.
- An upgrade of `datafusion` to a new major is a deliberate change: the bound is `<57`, and
  the tests in `test_explorer_child.py` are the list of what has to hold again.

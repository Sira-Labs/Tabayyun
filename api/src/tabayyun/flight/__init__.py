"""Arrow Flight service (spec 091, ADR-0038): a process of its own that streams the samples
of one series as Arrow record batches to a client with an API token.

    python -m tabayyun.flight          # TABAYYUN_ROLE=flight in the image

The api and the worker never import this package's `server` module, and so never import
`pyarrow.flight`: the service is off unless its process is started.

- `tickets`: the ticket and descriptor a client sends, the stream's schema, and how a window
  is cut into slices of time. Pure.
- `service`: what a call does against the database and the cache: the token, the series, the
  window, the rows of one slice. Async, and without `pyarrow.flight`.
- `bridge`: one event loop in a thread, on which the threads of the Flight server run that
  async code.
- `server`: the `pyarrow.flight` server: authentication on every call, `do_get`,
  `get_flight_info`, the limit on streams.
"""

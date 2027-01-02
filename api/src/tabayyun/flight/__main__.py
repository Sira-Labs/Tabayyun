"""The Flight service's entry point: `python -m tabayyun.flight` (spec 091, ADR-0038).

Refuses to start in prod without TLS (unless `TABAYYUN_FLIGHT_ALLOW_PLAINTEXT` says a proxy
terminates it) and on a schema that is not at head (exit code 3, like the api and the
worker), then serves until it is stopped (SIGINT or SIGTERM).

The server listens from the moment it is made, on gRPC's own threads. The main thread only
waits for a signal: Python runs a signal handler on the main thread between two bytecodes,
which it never reaches while that thread is inside pyarrow's blocking `serve()`.
"""

from __future__ import annotations

import signal
import threading
from pathlib import Path
from types import FrameType

import structlog

from tabayyun import __version__, logs
from tabayyun.db import guard_schema, make_engine, make_session_factory
from tabayyun.db.roles import check_login
from tabayyun.flight.bridge import LoopThread
from tabayyun.flight.server import SeriesFlightServer
from tabayyun.flight.service import Reader
from tabayyun.licence import Licensing
from tabayyun.services.cache import RunCache, cache_scheme
from tabayyun.settings import Settings, get_settings

log = structlog.get_logger()


def location(settings: Settings) -> str:
    """The URI the server listens on: `grpc+tls://` with a certificate, else `grpc://`. An
    IPv6 address is put in brackets."""
    scheme = "grpc+tls" if settings.flight_tls else "grpc"
    host = settings.flight_host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{scheme}://{host}:{settings.flight_port}"


def tls_certificates(settings: Settings) -> list[tuple[bytes, bytes]] | None:
    """The certificate chain and its key from the files the settings name; None for plaintext.

    Raises:
        SystemExit: a file cannot be read.
    """
    if settings.flight_tls_cert is None or settings.flight_tls_key is None:
        return None
    try:
        return [(Path(settings.flight_tls_cert).read_bytes(), Path(settings.flight_tls_key).read_bytes())]
    except OSError as exc:
        raise SystemExit(f"flight: cannot read the TLS certificate or key: {exc.strerror}") from exc


def make_server(
    settings: Settings, bridge: LoopThread, reader: Reader, licence: Licensing | None = None
) -> SeriesFlightServer:
    """The server of these settings; it listens when this returns. `licence` is the
    process's licence (spec 095): `DoGet` is refused while it does not name `flight`."""
    return SeriesFlightServer(
        location(settings),
        bridge=bridge,
        reader=reader,
        slice_rows=settings.flight_slice_rows,
        max_streams=settings.flight_max_streams,
        tls_certificates=tls_certificates(settings),
        licence=licence,
    )


def wait_for_signal() -> None:
    """Block the main thread until SIGINT or SIGTERM; the handlers that were there before
    are put back afterwards."""
    stop = threading.Event()

    def handle(signum: int, frame: FrameType | None) -> None:
        stop.set()

    before = {name: signal.signal(name, handle) for name in (signal.SIGINT, signal.SIGTERM)}
    try:
        stop.wait()
    finally:
        for name, handler in before.items():
            signal.signal(name, handler)


def main() -> None:
    """Guard the settings and the schema, then serve until the process is stopped."""
    settings = get_settings()
    logs.configure(
        service="flight",
        fmt=settings.resolved_log_format,
        level=settings.log_level,
        commit=settings.commit,
        node=settings.node_name,
    )
    settings.require_flight_in_prod()
    bridge = LoopThread()
    bridge.start()
    engine = make_engine(settings)
    try:
        revision = bridge.run(guard_schema(engine))
        bridge.run(check_login(engine, settings.env))
        if revision is None:
            raise SystemExit("flight: database unreachable, not starting")
        secret = settings.session_secret.get_secret_value() if settings.session_secret else None
        reader = Reader(make_session_factory(engine), RunCache.from_settings(settings), secret)
        licence = Licensing.from_settings(settings)
        server = make_server(settings, bridge, reader, licence)
        log.info(
            "flight.start",
            version=__version__,
            commit=settings.commit,
            revision=revision,
            host=settings.flight_host,
            port=server.port,
            tls=settings.flight_tls,
            node=settings.node_name,
            cache_scheme=cache_scheme(settings.cache_url),
            max_streams=settings.flight_max_streams,
            slice_rows=settings.flight_slice_rows,
            licence=licence.status().state,
        )
        try:
            wait_for_signal()
        finally:
            # Ends the calls that run and refuses new ones.
            server.shutdown()
    finally:
        bridge.run(engine.dispose())
        bridge.stop()
        log.info("flight.stop")


if __name__ == "__main__":
    main()

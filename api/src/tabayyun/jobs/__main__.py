"""Worker entry point: `python -m tabayyun.jobs`.

Refuses to start on a schema that is not at head (exit code 3, like the API), then runs a
Procrastinate worker on the queues of `TABAYYUN_WORKER_QUEUES`: unset, every queue, and
`plugins` only when this worker has a plugin directory (spec 046).

Several of these may run on several nodes against one database (spec 091). Each is named
by `TABAYYUN_NODE_NAME` in Procrastinate and in its log lines, sends a heartbeat every ten
seconds, and counts as dead after `TABAYYUN_WORKER_STALLED_AFTER_S` without one: the
`requeue_stalled_jobs` task of any worker on the `maintenance` queue then puts its jobs back.
"""

from __future__ import annotations

import asyncio

import structlog
from procrastinate.app import WorkerOptions

from tabayyun import __version__, logs
from tabayyun.db import guard_schema, make_engine
from tabayyun.db.roles import check_login
from tabayyun.jobs import app, runtime
from tabayyun.jobs.names import PLUGINS_QUEUE
from tabayyun.plugins import sandbox
from tabayyun.services.cache import cache_scheme
from tabayyun.settings import Settings, get_settings

log = structlog.get_logger()

# Seconds between two heartbeats of a worker (Procrastinate's default). The shortest
# `TABAYYUN_WORKER_STALLED_AFTER_S` is 30: a live worker is three heartbeats from dead.
HEARTBEAT_INTERVAL_S = 10.0


def worker_options(settings: Settings) -> WorkerOptions:
    """How this process runs its Procrastinate worker: the queues it serves, under the node's
    name, with a heartbeat, and (at its own start) pruning only workers that are dead by
    `worker_stalled_after_s`, the same limit `requeue_stalled_jobs` uses."""
    return {
        "queues": list(settings.served_queues),
        "name": settings.node_name,
        "concurrency": settings.worker_concurrency,
        "update_heartbeat_interval": HEARTBEAT_INTERVAL_S,
        "stalled_worker_timeout": float(settings.worker_stalled_after_s),
    }


async def main() -> None:
    """Guard the schema, then serve jobs until the process is stopped."""
    settings = get_settings()
    logs.configure(
        service="worker",
        fmt=settings.resolved_log_format,
        level=settings.log_level,
        commit=settings.commit,
        node=settings.node_name,
    )
    engine = make_engine(settings)
    try:
        revision = await guard_schema(engine)
        await check_login(engine, settings.env)
    finally:
        await engine.dispose()
    if revision is None:
        raise SystemExit("worker: database unreachable, not starting")
    options = worker_options(settings)
    queues = list(options["queues"])
    # A worker cannot tell a cache folder all nodes mount from a private one (spec 091): the
    # line says what this node reads, for an operator to compare across nodes.
    log.info(
        "worker.start",
        version=__version__,
        commit=settings.commit,
        revision=revision,
        concurrency=settings.worker_concurrency,
        queues=queues,
        node=settings.node_name,
        cache_scheme=cache_scheme(settings.cache_url),
        run_partitions=settings.run_partitions,
        stalled_after_s=settings.worker_stalled_after_s,
        # Read here, at start, so that a licence that is missing or not valid is in the log
        # before the first job (spec 095); `off` without a public key.
        licence=runtime.licence().status().state,
    )
    if PLUGINS_QUEUE in queues:
        # Read the manifests and say what this host's sandbox can do before the first run.
        registry = runtime.plugin_registry()
        capabilities = await asyncio.to_thread(sandbox.probe)
        log.info(
            "plugins.sandbox",
            **capabilities.to_json(settings.plugin_sandbox),
            errors=capabilities.errors,
            plugins=sorted(registry.plugins),
        )
        if not registry.plugins:
            log.warning("plugins.none_installed", hint="plugin checks will be skipped as not installed")
    try:
        async with app.open_async():
            await app.run_worker_async(**options)
    finally:
        await runtime.dispose()
        log.info("worker.stop")


if __name__ == "__main__":
    asyncio.run(main())

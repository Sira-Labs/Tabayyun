"""Worker entry point: `python -m tabayyun.jobs`.

Refuses to start on a schema that is not at head (exit code 3, like the API), then runs a
Procrastinate worker on the queues of `TABAYYUN_WORKER_QUEUES`: unset, every queue, and
`plugins` only when this worker has a plugin directory (spec 046).
"""

from __future__ import annotations

import asyncio

import structlog

from tabayyun import __version__, logs
from tabayyun.db import guard_schema, make_engine
from tabayyun.db.roles import check_login
from tabayyun.jobs import app, runtime
from tabayyun.jobs.names import PLUGINS_QUEUE
from tabayyun.plugins import sandbox
from tabayyun.settings import get_settings

log = structlog.get_logger()


async def main() -> None:
    """Guard the schema, then serve jobs until the process is stopped."""
    settings = get_settings()
    logs.configure(
        service="worker", fmt=settings.resolved_log_format, level=settings.log_level, commit=settings.commit
    )
    engine = make_engine(settings)
    try:
        revision = await guard_schema(engine)
        await check_login(engine, settings.env)
    finally:
        await engine.dispose()
    if revision is None:
        raise SystemExit("worker: database unreachable, not starting")
    queues = list(settings.served_queues)
    log.info(
        "worker.start",
        version=__version__,
        commit=settings.commit,
        revision=revision,
        concurrency=settings.worker_concurrency,
        queues=queues,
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
            await app.run_worker_async(queues=queues, concurrency=settings.worker_concurrency)
    finally:
        await runtime.dispose()
        log.info("worker.stop")


if __name__ == "__main__":
    asyncio.run(main())

"""One event loop in a thread, for the Flight server (spec 091, ADR-0038).

`pyarrow.flight`'s server is synchronous and threaded: gRPC calls each handler on a thread
of its own pool, and a stream's generator is pulled on such a thread too. The database
code is async (SQLAlchemy's async engine on psycopg) and an engine's connections belong to
the loop that opened them. So the service runs exactly one loop, on one thread that does
nothing else, and every handler thread hands its coroutines to it and blocks until the
result is there. The engine is used on that loop only. The blocking reads of the cache
leave the loop for its executor (`asyncio.to_thread`), so a slow read of one stream does
not hold up the token check of another.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine
from typing import Any, TypeVar

T = TypeVar("T")


async def _carry(coro: Coroutine[Any, Any, T]) -> tuple[T | None, SystemExit | None]:
    """The coroutine's result, or the `SystemExit` it raised. An exit raised inside a task
    would end the loop's thread and leave the caller waiting for ever; carried back as a
    value, it is raised in the thread that asked (the schema guard exits this way)."""
    try:
        return await coro, None
    except SystemExit as exc:
        return None, exc


class LoopThread:
    """An event loop that runs on its own thread until `stop()`."""

    def __init__(self, name: str = "flight-loop") -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._serve, name=name, daemon=True)
        self._started = False

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def start(self) -> None:
        """Start the thread; calling it again does nothing."""
        if not self._started:
            self._started = True
            self._thread.start()

    def run(self, coro: Coroutine[Any, Any, T]) -> T:
        """Run `coro` on the loop and wait for it; what it raises is raised here, a
        `SystemExit` included.

        Raises:
            RuntimeError: called on the loop's own thread (it would wait for itself), or
                before `start()` or after `stop()`.
        """
        if threading.current_thread() is self._thread:
            coro.close()
            raise RuntimeError("LoopThread.run was called on the loop's own thread")
        if not self._started or self._loop.is_closed():
            coro.close()
            raise RuntimeError("the loop is not running")
        result, exit_ = asyncio.run_coroutine_threadsafe(_carry(coro), self._loop).result()
        if exit_ is not None:
            raise exit_
        return result  # type: ignore[return-value]  # None only when T is None

    def stop(self) -> None:
        """Stop the loop and close it; what still runs on it is abandoned."""
        if not self._started or self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()

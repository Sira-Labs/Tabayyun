"""Per-process database handles for the worker: one engine, created on first use."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from tabayyun.alerts import delivery as alert_delivery
from tabayyun.connectors import NetPolicy
from tabayyun.db import make_engine, make_session_factory
from tabayyun.licence import Licensing
from tabayyun.plugins import host as plugin_host
from tabayyun.plugins.registry import Registry
from tabayyun.secrets import Keyring
from tabayyun.services import publishing
from tabayyun.services.cache import RunCache
from tabayyun.services.dataset_runs import RunFetch
from tabayyun.services.fetches import FetchDeps
from tabayyun.settings import get_settings

_engine: AsyncEngine | None = None
_factory: async_sessionmaker[AsyncSession] | None = None
_cache: RunCache | None = None
_plugins: Registry | None = None
_licence: Licensing | None = None


def engine() -> AsyncEngine:
    """The worker's engine, built from settings on first call."""
    global _engine
    if _engine is None:
        _engine = make_engine(get_settings())
    return _engine


def session_factory() -> async_sessionmaker[AsyncSession]:
    """Session factory bound to the worker's engine."""
    global _factory
    if _factory is None:
        _factory = make_session_factory(engine())
    return _factory


def run_cache() -> RunCache:
    """The worker's Parquet cache handle; the store itself opens on the first write."""
    global _cache
    if _cache is None:
        _cache = RunCache.from_settings(get_settings())
    return _cache


def plugin_registry() -> Registry:
    """The worker's plugins (spec 046), read from `TABAYYUN_PLUGIN_DIR` on first call."""
    global _plugins
    if _plugins is None:
        _plugins = Registry.load(get_settings().plugin_dir)
    return _plugins


def licence() -> Licensing:
    """The worker's licence (spec 095), read from the settings on first call and again when
    its file changes; off without `TABAYYUN_LICENCE_PUBLIC_KEYS`."""
    global _licence
    if _licence is None:
        _licence = Licensing.from_settings(get_settings())
    return _licence


def plugin_deps() -> plugin_host.Deps:
    """What dataset runs in this worker need for their plugin checks: the plugins installed
    here and the limits of the settings."""
    return plugin_host.Deps.from_settings(get_settings(), plugin_registry())


def fetch_deps() -> FetchDeps:
    """What fetches need in the worker: the cache, the network policy, the keyring (spec 021) and the
    file sources folder (spec 026)."""
    settings = get_settings()
    return FetchDeps(
        cache=run_cache(),
        net=NetPolicy.from_settings(settings),
        keyring=Keyring.from_settings(settings),
        files_root=settings.files_root,
        licence=licence(),
    )


def run_fetch() -> RunFetch:
    """How dataset runs in this worker fill their gaps from connectors (spec 021)."""
    return RunFetch(deps=fetch_deps(), budget_s=float(get_settings().run_fetch_budget_s))


def alert_deps() -> alert_delivery.Deps:
    """What delivering alerts needs in the worker (spec 031)."""
    settings = get_settings()
    return alert_delivery.Deps.from_settings(
        settings, net=NetPolicy.from_settings(settings), keyring=Keyring.from_settings(settings)
    )


def publish_deps() -> publishing.Deps:
    """What publications need in the worker: the cache, the publish root and the row limit
    (spec 038), and for historian targets the network policy and the keyring (spec 085)."""
    settings = get_settings()
    return publishing.Deps(
        cache=run_cache(),
        root=settings.publish_path,
        max_rows=settings.publish_max_rows,
        net=NetPolicy.from_settings(settings),
        keyring=Keyring.from_settings(settings),
    )


async def dispose() -> None:
    """Close the engine at worker shutdown."""
    global _engine, _factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _factory = None

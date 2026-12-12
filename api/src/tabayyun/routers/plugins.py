"""Plugin endpoint (spec 046): which plugins this API host has loaded and what its sandbox can do."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel

from tabayyun.plugins import sandbox
from tabayyun.plugins.registry import Registry

router = APIRouter(prefix="/api/plugins", tags=["plugins"])


class SandboxOut(BaseModel):
    """What the sandbox can do on the API's own host; a worker logs its own at start."""

    mode: str
    layers: dict[str, bool]
    landlock_abi: int | None
    usable: bool


class PluginOut(BaseModel):
    """A loaded plugin and the full ids of its checks."""

    id: str
    name: str
    version: str
    checks: list[str]


class LoadErrorOut(BaseModel):
    """A folder of the plugin directory that was not loaded, and why."""

    dir: str
    error: str


class PluginsOut(BaseModel):
    """Body of `GET /api/plugins`."""

    dir_configured: bool
    sandbox: SandboxOut
    plugins: list[PluginOut]
    errors: list[LoadErrorOut]


@router.get("", response_model=PluginsOut)
async def list_plugins(request: Request) -> dict[str, Any]:
    """The plugins loaded from `TABAYYUN_PLUGIN_DIR`, the folders that failed to load, and the
    sandbox layers of this host. Installing or removing a plugin is the operator's job on the
    filesystem (ADR-0025); there is no write endpoint."""
    registry: Registry = request.app.state.plugins
    settings = request.app.state.settings
    # The probe starts a short-lived child the first time; later calls read its cached result.
    capabilities = await asyncio.to_thread(sandbox.probe)
    return {
        "dir_configured": registry.directory is not None,
        "sandbox": capabilities.to_json(settings.plugin_sandbox),
        "plugins": [
            {"id": p.id, "name": p.name, "version": p.version, "checks": [c.full_id for c in p.checks]}
            for p in registry.plugins.values()
        ],
        "errors": [{"dir": e.dir, "error": e.error} for e in registry.errors],
    }

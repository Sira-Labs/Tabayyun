"""The plugins of one process (spec 046): every directory under `TABAYYUN_PLUGIN_DIR` that
holds a valid manifest, and the errors of those that do not.

A registry is loaded once per process (the API keeps it on `app.state`, the worker in
`jobs.runtime`) and handed to whoever needs it; it never imports plugin code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from tabayyun.plugins import PLUGIN_PREFIX
from tabayyun.plugins.manifest import MANIFEST_NAME, ManifestError, Plugin, PluginCheck, load_manifest

log = structlog.get_logger()


@dataclass(frozen=True)
class LoadError:
    """A directory under the plugin directory that was not loaded, and why."""

    dir: str
    error: str


@dataclass(frozen=True)
class Registry:
    """The loaded plugins by id, in directory order, and the directories that failed."""

    directory: Path | None = None
    plugins: dict[str, Plugin] = field(default_factory=dict)
    errors: tuple[LoadError, ...] = ()

    @classmethod
    def load(cls, directory: str | Path | None) -> Registry:
        """Read every manifest under `directory` (unset: no plugins). A directory that fails
        is logged (`plugins.load_failed`) and listed under `errors`; the others load."""
        if directory is None:
            return cls()
        root = Path(directory)
        try:
            # Sorted, so that of two plugins with one id the same one loads on every host.
            entries = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
        except OSError as exc:
            error = f"cannot read the plugin directory: {exc.strerror or type(exc).__name__}"
            log.warning("plugins.load_failed", dir=str(root), error=error)
            return cls(directory=root, errors=(LoadError(dir=".", error=error),))
        plugins: dict[str, Plugin] = {}
        errors: list[LoadError] = []
        for entry in entries:
            try:
                plugin = load_manifest(entry)
                if plugin.id in plugins:
                    other = plugins[plugin.id].path.name
                    raise ManifestError(f"id `{plugin.id}` is already taken by the plugin in `{other}`")
            except ManifestError as exc:
                log.warning("plugins.load_failed", dir=entry.name, error=str(exc))
                errors.append(LoadError(dir=entry.name, error=str(exc)))
                continue
            plugins[plugin.id] = plugin
        log.info(
            "plugins.loaded",
            dir=str(root),
            plugins=sorted(plugins),
            checks=sum(len(p.checks) for p in plugins.values()),
            failed=len(errors),
        )
        return cls(directory=root, plugins=plugins, errors=tuple(errors))

    def find(self, full_id: str) -> tuple[Plugin, PluginCheck] | None:
        """The plugin and check a full id (`plugin.<plugin>.<check>`) names, or None when
        either is not installed here."""
        if not full_id.startswith(PLUGIN_PREFIX):
            return None
        plugin_id, _, check_id = full_id[len(PLUGIN_PREFIX) :].partition(".")
        plugin = self.plugins.get(plugin_id)
        check = None if plugin is None else plugin.check(check_id)
        return None if plugin is None or check is None else (plugin, check)

    def catalogue(self) -> list[dict[str, Any]]:
        """The catalogue entries of the plugin checks (spec 046), in plugin and manifest order."""
        return [
            {
                "id": check.full_id,
                "scope": "series",
                "defaults": dict(check.defaults),
                "auto": {},
                "origin": "plugin",
                "dimension": check.dimension,
                "summary": check.summary,
                "plugin": {"id": plugin.id, "name": plugin.name, "version": plugin.version},
            }
            for plugin in self.plugins.values()
            for check in plugin.checks
        ]


__all__ = ["MANIFEST_NAME", "LoadError", "Registry"]

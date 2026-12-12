"""Plugin checks (spec 046, ADR-0025): Python checks an operator installs under
`TABAYYUN_PLUGIN_DIR`, run in a sandboxed child process of a worker.

- `manifest`: reads and validates a plugin's `plugin.yaml`; validates a suite's parameters.
- `registry`: the plugins of one process, loaded once from the plugin directory.
- `host`: the parent side: starts the child, speaks the framed protocol, validates answers.
- `child`: the child's entry point; it applies the sandbox, then loads the plugin's code.
- `sandbox`: resource limits, Landlock and seccomp, and the probe that says which exist.

This module holds what the rest of the API needs to tell plugin checks from built-in ones.
It imports nothing beyond the standard library: the child imports the package too.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

# Every plugin check's id is `plugin.<plugin>.<check>`; the core refuses findings of other
# ids as extra findings (`tabayyun_core::PLUGIN_PREFIX`).
PLUGIN_PREFIX = "plugin."
_FULL_ID = re.compile(r"^plugin\.[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_]{0,31}$")


def is_plugin_id(check_id: object) -> bool:
    """Whether a check id names a plugin check (installed or not)."""
    return isinstance(check_id, str) and check_id.startswith(PLUGIN_PREFIX)


def is_full_plugin_id(check_id: object) -> bool:
    """Whether the text has the shape of a plugin check's full id, `plugin.<plugin>.<check>`.
    It says nothing about the plugin being installed."""
    return isinstance(check_id, str) and _FULL_ID.fullmatch(check_id) is not None


def builtin_only(checks: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]] | None:
    """The checks without the plugin ones, for callers that hand them to the core, which
    knows built-in checks only. None (a run without a suite) stays None."""
    if checks is None:
        return None
    return [dict(c) for c in checks if not is_plugin_id(c.get("id"))]


def enabled_plugin_checks(checks: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """The enabled plugin checks of a run's or suite's stored checks, in their order."""
    return [dict(c) for c in checks or [] if is_plugin_id(c.get("id")) and c.get("enabled", True)]

"""Tabayyun API package."""

import os
from importlib import metadata


def _version() -> str:
    """The version this install carries.

    `TABAYYUN_VERSION` when the image was built with one (the release tag without its `v`,
    passed as a build argument by the release workflow), else the version of the installed
    package (`api/pyproject.toml`, the base the next-version script counts from). Without
    either the release tag, `/api/version` kept saying 0.1.0 while releases were at 0.6.x.
    """
    env = os.environ.get("TABAYYUN_VERSION", "").strip()
    if env:
        return env.removeprefix("v")
    try:
        return metadata.version("tabayyun-api")
    except metadata.PackageNotFoundError:
        return "0.0.0"


__version__ = _version()

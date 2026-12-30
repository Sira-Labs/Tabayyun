"""What the fake systems of the connector tests share (spec 092).

`fixtures/connectors/<type>/` holds each system's answers as JSON, written from the vendor's
API reference (see the README there). A series of observations is described, not listed:
`generated` turns `{"start", "step_s", "count", "base", "amplitude", "offset_ns"?}` into its
instants and values, and each fake dresses them in its system's shape, with the special
items the description lists by index.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from tabayyun.connectors import NetPolicy

FIXTURES = Path(__file__).parent / "fixtures" / "connectors"
PUBLIC_IP = "93.184.215.14"
SECOND_NS = 1_000_000_000
DAY_NS = 86_400 * SECOND_NS
DAY0 = datetime(2026, 9, 1, tzinfo=UTC)
DAY0_NS = int(DAY0.timestamp()) * SECOND_NS
WINDOW = (DAY0_NS, DAY0_NS + DAY_NS)
EMPTY_WINDOW = (DAY0_NS - DAY_NS, DAY0_NS)


def load(kind: str, name: str) -> Any:
    """A fixture file of one connector type."""
    return json.loads((FIXTURES / kind / name).read_text())


def instant(text: str) -> int:
    """An ISO 8601 instant of a fixture in ns since the epoch."""
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()) * SECOND_NS


def generated(spec: Mapping[str, Any]) -> list[tuple[int, int, float]]:
    """(index, ts in ns, value) of a described series: a sine over its length."""
    start = instant(spec["start"]) + int(spec.get("offset_ns", 0))
    step = int(spec["step_s"]) * SECOND_NS
    count = int(spec["count"])
    return [
        (i, start + i * step, round(spec["base"] + spec["amplitude"] * math.sin(2 * math.pi * i / count), 4))
        for i in range(count)
    ]


def policy(
    handler: Callable[[httpx.Request], httpx.Response], hosts: Iterable[str], **kwargs: Any
) -> NetPolicy:
    """A network policy that resolves `hosts` to a public address, over a fake's transport."""
    known = set(hosts)

    async def resolve(host: str, port: int) -> list[str]:
        if host not in known:
            raise OSError("no such host")
        return [PUBLIC_IP]

    return NetPolicy(resolver=resolve, transport=httpx.MockTransport(handler), **kwargs)


def refusing_policy(handler: Callable[[httpx.Request], httpx.Response]) -> NetPolicy:
    """A policy under which every host resolves to the cloud metadata address: refused."""

    async def resolve(host: str, port: int) -> list[str]:
        return ["169.254.169.254"]

    return NetPolicy(resolver=resolve, transport=httpx.MockTransport(handler))

"""Helpers of the licence tests (spec 095): keys made at run time (none is committed), a
licence signed with one, and a `Licensing` with a clock the test moves."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tabayyun.licence import Licensing
from tabayyun.licence import file as licence_file

KEY_ID = "test-2027"
T0 = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


@dataclass
class Issuer:
    """A vendor's key pair, made for one test."""

    key_id: str = KEY_ID
    private: Ed25519PrivateKey = field(default_factory=Ed25519PrivateKey.generate)

    @property
    def raw_public(self) -> bytes:
        return self.private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )

    @property
    def keys(self) -> dict[str, bytes]:
        return {self.key_id: self.raw_public}

    @property
    def setting(self) -> str:
        """The line of `TABAYYUN_LICENCE_PUBLIC_KEYS`."""
        return f"{self.key_id}:{base64.b64encode(self.raw_public).decode()}"

    def payload(self, **changes: Any) -> dict[str, Any]:
        """A valid payload: issued at T0, 365 days, no limits, nothing optional."""
        values: dict[str, Any] = {
            "licence_id": "L-0001",
            "key_id": self.key_id,
            "customer": "Example Plant GmbH",
            "issued_at": T0,
            "expires_at": T0 + timedelta(days=365),
        }
        values.update(changes)
        return licence_file.build_payload(**values)

    def sign(self, payload: dict[str, Any]) -> str:
        return licence_file.sign(payload, self.private)

    def issue(self, **changes: Any) -> str:
        """The text of a licence of `payload(**changes)`."""
        return self.sign(self.payload(**changes))

    def current(self, **changes: Any) -> str:
        """A licence for a process that reads the system clock: issued now, a year to run
        (so that no test depends on the day it runs), unless `changes` say otherwise."""
        now = datetime.now(UTC).replace(microsecond=0)
        return self.issue(**({"issued_at": now, "expires_at": now + timedelta(days=365)} | changes))

    def settings(self, **changes: Any) -> dict[str, str]:
        """The two settings that switch licensing on with `current(**changes)`."""
        return {"licence_public_keys": self.setting, "licence": self.current(**changes)}


class Clock:
    """A clock a test sets: `now()` for the licence's state, `monotonic()` for the reload."""

    def __init__(self, now: datetime = T0) -> None:
        self.at = now
        self.ticks = 0.0

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return self.ticks

    def advance(self, **delta: float) -> None:
        step = timedelta(**delta)
        self.at += step
        self.ticks += step.total_seconds()


def licensing(
    issuer: Issuer,
    clock: Clock,
    *,
    text: str | None = None,
    file: Path | None = None,
    grace_days: int = 14,
) -> Licensing:
    """A `Licensing` with the issuer's public key and the test's clock."""
    return Licensing(
        issuer.keys, text=text, file=file, grace_days=grace_days, clock=clock.now, monotonic=clock.monotonic
    )

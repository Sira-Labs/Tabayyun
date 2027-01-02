"""What a process knows of its licence (spec 095): the state it is in now and what that allows.

`Licensing` is one per process (the api's `app.state.licence`, the worker's
`jobs.runtime.licence()`, the Flight service's own). It holds the configured public keys and
where the licence comes from, reads the licence at its making and again when the file's
modification time or size changes (looked at no more than once a minute), and answers
`status()`: a `Status` for the clock's now. Without a public key it is off: `status()` is
one constant answer that allows everything, and no file is ever read.

The state comes from the system clock; a clock set back makes an ended licence look valid,
and nothing here tries to see that (spec 095, the threat model).
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import structlog

from tabayyun import plugins as plugin_ids
from tabayyun.licence.file import FEATURES, FREE_PACK, MAX_BYTES, Entitlements, Licence, LicenceError, verify
from tabayyun.settings import Settings

log = structlog.get_logger()

State = Literal["off", "valid", "expiring", "grace", "expired", "not_yet_valid", "invalid", "missing"]
# The states in which what the licence names holds.
ENTITLED: frozenset[State] = frozenset({"valid", "expiring", "grace"})
# From this many days before the end every signed-in user sees the warning.
EXPIRING_DAYS = 30
# How often the licence file is looked at for a change.
RELOAD_INTERVAL_S = 60.0
# The feature a plugin check needs; a plugin check has no pack of its own.
PLUGINS_FEATURE = "plugins"
NO_LICENCE = "no licence is configured (TABAYYUN_LICENCE_FILE or TABAYYUN_LICENCE)"


def utc_now() -> datetime:
    """The system clock, in UTC."""
    return datetime.now(UTC)


def pack_of(check_id: str) -> str:
    """The pack of a built-in check: the first segment of its id (`energy.pv.clipping` is
    `energy`)."""
    return check_id.split(".", 1)[0]


def _day(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d")


@dataclass(frozen=True)
class Status:
    """The licence's state at one instant, and the answers the enforcement points ask for.

    `licence` is set whenever a licence was read and its signature and fields were good,
    whatever its period says; `reason` says in words why the state is `invalid` or `missing`.
    """

    state: State
    licence: Licence | None = None
    reason: str | None = None
    days_left: int | None = None
    grace_days: int = 0

    @property
    def enforced(self) -> bool:
        """Whether licensing is on at all. Off: nothing is gated, limited or counted."""
        return self.state != "off"

    @property
    def entitled(self) -> bool:
        """Whether what the licence names holds now (`valid`, `expiring`, `grace`)."""
        return self.state in ENTITLED

    @property
    def entitlements(self) -> Entitlements | None:
        """What holds now: the licence's entitlements while entitled, else nothing."""
        return self.licence.entitlements if self.entitled and self.licence is not None else None

    @property
    def licence_id(self) -> str | None:
        return None if self.licence is None else self.licence.id

    @property
    def expires_at(self) -> datetime | None:
        return None if self.licence is None else self.licence.expires_at

    def allows_feature(self, feature: str) -> bool:
        """Whether an optional feature may be used: always with licensing off, by the
        licence while entitled, never otherwise."""
        if not self.enforced:
            return True
        held = self.entitlements
        return held is not None and held.allows_feature(feature)

    @property
    def unlicensed_features(self) -> list[str]:
        """The optional features that are off now, in the order of `FEATURES`; none with
        licensing off."""
        return [name for name in FEATURES if not self.allows_feature(name)]

    def allows_pack(self, pack: str) -> bool:
        """Whether checks of a pack may run; the generic pack in every state."""
        if not self.enforced or pack == FREE_PACK:
            return True
        held = self.entitlements
        return held is not None and held.allows_pack(pack)

    def allows_check(self, check_id: str) -> bool:
        """Whether a check may run: a plugin check by the feature `plugins`, a built-in one
        by its pack."""
        if not self.enforced:
            return True
        if plugin_ids.is_plugin_id(check_id):
            return self.allows_feature(PLUGINS_FEATURE)
        return self.allows_pack(pack_of(check_id))

    def limit(self, name: Literal["max_series", "max_seats"]) -> int | None:
        """The limit in force: None for none (licensing off, or a licence without one), the
        licence's number while entitled, and 0 without entitlements (nothing may be added)."""
        if not self.enforced:
            return None
        held = self.entitlements
        if held is None:
            return 0
        return held.max_series if name == "max_series" else held.max_seats

    @property
    def warning(self) -> str | None:
        """The short text every signed-in user sees, or None in the states `off` and `valid`.
        It names dates only: no customer, no limit, and never the reason a file was refused."""
        expires = self.expires_at
        if self.state == "expiring" and expires is not None:
            left = self.days_left or 0
            # Under 24 hours left is not "today": the end can be on the next UTC day.
            when = "in less than a day" if left <= 0 else ("in 1 day" if left == 1 else f"in {left} days")
            return f"The licence of this installation ends {when}, on {_day(expires)}."
        if self.state == "grace" and expires is not None:
            until = expires + timedelta(days=self.grace_days)
            return (
                f"The licence of this installation ended on {_day(expires)}. What it allows stops on "
                f"{_day(until)} unless it is renewed."
            )
        if self.state == "expired" and expires is not None:
            return (
                f"The licence of this installation ended on {_day(expires)}. Nothing can be added and "
                "the licensed features are off until it is renewed; what exists stays readable."
            )
        if self.state == "not_yet_valid" and self.licence is not None and self.licence.not_before is not None:
            return (
                f"The licence of this installation is not valid before {_day(self.licence.not_before)}. "
                "Until then nothing can be added and the licensed features are off."
            )
        if self.state == "invalid":
            return (
                "The licence of this installation is not valid. Nothing can be added and the licensed "
                "features are off; an admin sees the reason under Admin, Licence."
            )
        if self.state == "missing":
            return (
                "This installation has no licence. Nothing can be added and the licensed features "
                "are off until one is installed."
            )
        return None


OFF = Status(state="off")


def evaluate(licence: Licence, now: datetime, grace_days: int) -> Status:
    """The state of a good licence at `now` (the table of spec 095): before `not_before` it
    is `not_yet_valid`; until `expires_at` it is `valid`, or `expiring` with 30 days or
    fewer left; from `expires_at` it is `grace` for the grace days, then `expired`."""
    left = licence.expires_at - now
    days_left = math.floor(left / timedelta(days=1))
    state: State
    if licence.not_before is not None and now < licence.not_before:
        state = "not_yet_valid"
    elif left > timedelta(days=EXPIRING_DAYS):
        state = "valid"
    elif left > timedelta(0):
        state = "expiring"
    elif now < licence.expires_at + timedelta(days=grace_days):
        state = "grace"
    else:
        state = "expired"
    return Status(state=state, licence=licence, days_left=days_left, grace_days=grace_days)


class Licensing:
    """The licence of one process. Safe to ask from several threads (the Flight service's
    calls run on gRPC's)."""

    def __init__(
        self,
        keys: dict[str, bytes] | None = None,
        *,
        file: str | Path | None = None,
        text: str | None = None,
        grace_days: int = 14,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if file is not None and text is not None:
            raise ValueError("a licence comes from a file or from text, not both")
        self._keys = dict(keys or {})
        self._file = None if file is None else Path(file)
        self._text = text
        self._grace_days = grace_days
        self._clock = clock
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._licence: Licence | None = None
        self._problem: tuple[State, str] | None = None
        self._seen: tuple[int, int] | None = None
        self._looked_at: float | None = None
        # What this process last wrote to the database as the state it saw (`licence.record`).
        self.recorded: tuple[str, str | None] | None = None
        # The counts the admin page last showed, with when (`enforce.shown_usage`).
        self.usage_cache: tuple[float, object] | None = None
        if self._keys:
            self._load()

    @classmethod
    def from_settings(cls, settings: Settings) -> Licensing:
        """The licensing of these settings: off without `TABAYYUN_LICENCE_PUBLIC_KEYS`."""
        return cls(
            settings.licence_keys,
            file=settings.licence_file,
            text=None if settings.licence is None else settings.licence.get_secret_value(),
            grace_days=settings.licence_grace_days,
        )

    @property
    def on(self) -> bool:
        """Whether a public key is configured. False: nothing is checked, gated or counted."""
        return bool(self._keys)

    @property
    def grace_days(self) -> int:
        return self._grace_days

    def status(self, now: datetime | None = None) -> Status:
        """The state now (or at `now`). With a licence file, the file is looked at again when
        the last look is a minute old, and read again when its time or size changed."""
        if not self._keys:
            return OFF
        with self._lock:
            if self._file is not None and self._due():
                self._load()
            licence, problem = self._licence, self._problem
        if licence is None:
            state, reason = problem or ("missing", NO_LICENCE)
            return Status(state=state, reason=reason, grace_days=self._grace_days)
        return evaluate(licence, now or self._clock(), self._grace_days)

    def _due(self) -> bool:
        return self._looked_at is None or self._monotonic() - self._looked_at >= RELOAD_INTERVAL_S

    def _load(self) -> None:
        """Read and check the licence. A file that did not change since the last look is not
        read again; whatever is wrong becomes the state, never an exception."""
        self._looked_at = self._monotonic()
        text = self._text
        if self._file is not None:
            try:
                stat = self._file.stat()
            except FileNotFoundError:
                self._set(None, ("missing", "the licence file does not exist"), None)
                return
            except OSError as exc:
                self._set(None, ("missing", f"the licence file cannot be read: {exc.strerror}"), None)
                return
            seen = (stat.st_mtime_ns, stat.st_size)
            if seen == self._seen:
                return
            if stat.st_size > MAX_BYTES:
                self._set(None, ("invalid", "the licence is larger than 16 KiB"), seen)
                return
            try:
                text = self._file.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                self._set(None, ("invalid", "the licence file is not text"), seen)
                return
            except OSError as exc:
                self._set(None, ("missing", f"the licence file cannot be read: {exc.strerror}"), None)
                return
            self._seen = seen
        if text is None or not text.strip():
            reason = NO_LICENCE if self._file is None else "the licence file is empty"
            self._set(None, ("missing", reason), self._seen)
            return
        try:
            licence = verify(text, self._keys)
        except LicenceError as exc:
            self._set(None, ("invalid", str(exc)), self._seen)
            return
        self._set(licence, None, self._seen)

    def _set(
        self, licence: Licence | None, problem: tuple[State, str] | None, seen: tuple[int, int] | None
    ) -> None:
        changed = (licence, problem) != (self._licence, self._problem)
        self._licence, self._problem, self._seen = licence, problem, seen
        if changed:
            # The id and the reason only: never the text or the signature (spec 095).
            log.info(
                "licence.read",
                licence_id=None if licence is None else licence.id,
                key_id=None if licence is None else licence.key_id,
                problem=None if problem is None else problem[0],
                reason=None if problem is None else problem[1],
            )

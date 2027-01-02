"""The licence file (spec 095): its format, its signature and its fields.

One line of text, `TBY1.<payload>.<signature>`. `payload` is the base64url (no padding) of a
UTF-8 JSON object; `signature` is the base64url of the Ed25519 signature over the ASCII
bytes `TBY1.<payload>`. An install holds public keys only (`TABAYYUN_LICENCE_PUBLIC_KEYS`),
each under the id a licence names in `key_id`.

`verify` is the only way a `Licence` is made from text: the signature is checked before a
field other than `key_id` is read, so nothing of an unsigned payload is believed. `sign` is
the other direction, used by the issuing command (`python -m tabayyun.licence`) and by tests.
Nothing here reads a clock: whether a licence is in its period is `licence.state`'s.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

PREFIX = "TBY1"
VERSION = 1
MAX_BYTES = 16 * 1024

# The features a licence can name (`entitlements.features`); anything else is never gated,
# and a name a licence carries that is not one of these is ignored.
FEATURES = ("explorer", "embeds", "flight", "plugins", "api_tokens", "reports", "repair_flows")
ALL = "*"
# The generic checks: their pack needs no entitlement.
FREE_PACK = "tby"
_PACK = re.compile(r"[a-z][a-z0-9_]{0,31}")
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")


class LicenceError(ValueError):
    """A licence that is not accepted; `str()` is the reason in words. It never holds the
    licence's text or its signature."""


@dataclass(frozen=True)
class Entitlements:
    """What a licence allows. `None` for a limit is no limit; `*` in a set allows all."""

    max_series: int | None = None
    max_seats: int | None = None
    check_packs: frozenset[str] = frozenset()
    features: frozenset[str] = frozenset()

    def allows_pack(self, pack: str) -> bool:
        """Whether checks of `pack` may run: the generic pack always, else by the list."""
        return pack == FREE_PACK or ALL in self.check_packs or pack in self.check_packs

    def allows_feature(self, feature: str) -> bool:
        """Whether the optional feature is part of the licence."""
        return ALL in self.features or feature in self.features

    def to_json(self) -> dict[str, Any]:
        """As the admin route shows them."""
        return {
            "max_series": self.max_series,
            "max_seats": self.max_seats,
            "check_packs": sorted(self.check_packs),
            "features": sorted(self.features),
        }


@dataclass(frozen=True)
class Licence:
    """A licence whose signature was good and whose fields are well-formed."""

    id: str
    key_id: str
    customer: str
    issued_at: datetime
    not_before: datetime | None
    expires_at: datetime
    entitlements: Entitlements


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64url(text: str, what: str) -> bytes:
    if not _BASE64URL.fullmatch(text):
        raise LicenceError(f"the {what} is not base64url without padding")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise LicenceError(f"the {what} is not base64url without padding") from None


def split(text: str) -> tuple[str, str]:
    """The payload and the signature parts of a licence's text, still encoded.

    Raises:
        LicenceError: larger than 16 KiB, or not `TBY1.<payload>.<signature>`.
    """
    if len(text.encode("utf-8", "replace")) > MAX_BYTES:
        raise LicenceError("the licence is larger than 16 KiB")
    parts = text.strip().split(".")
    if len(parts) != 3 or parts[0] != PREFIX or not parts[1] or not parts[2]:
        raise LicenceError("the licence is not of the form TBY1.<payload>.<signature>")
    return parts[1], parts[2]


def payload_of(text: str) -> dict[str, Any]:
    """The payload of a licence's text as it is written, without checking the signature
    (`python -m tabayyun.licence show`). Never a basis for a decision.

    Raises:
        LicenceError: the text has not the form of a licence or its payload is not a JSON object.
    """
    encoded, _ = split(text)
    try:
        payload = json.loads(_unb64url(encoded, "payload").decode("utf-8"))
    except LicenceError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        # A payload nested too deep for the parser is as unreadable as one that is not JSON.
        raise LicenceError("the payload is not UTF-8 JSON") from None
    if not isinstance(payload, dict):
        raise LicenceError("the payload is not a JSON object")
    return payload


def public_key(raw: bytes) -> Ed25519PublicKey:
    """The public key of its raw 32 bytes."""
    return Ed25519PublicKey.from_public_bytes(raw)


def _text(payload: dict[str, Any], field: str, longest: int) -> str:
    value = payload.get(field)
    if value is None:
        raise LicenceError(f"the field {field} is missing")
    if not isinstance(value, str) or not 1 <= len(value) <= longest:
        raise LicenceError(f"the field {field} must be text of 1 to {longest} characters")
    return value


def _instant(payload: dict[str, Any], field: str, *, required: bool = True) -> datetime | None:
    value = payload.get(field)
    if value is None:
        if required:
            raise LicenceError(f"the field {field} is missing")
        return None
    problem = LicenceError(f"the field {field} must be an RFC 3339 time in UTC")
    if not isinstance(value, str) or "T" not in value.upper():
        raise problem
    try:
        parsed = datetime.fromisoformat(value.replace("z", "Z"))
    except ValueError:
        raise problem from None
    offset = parsed.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        raise problem
    return parsed.astimezone(UTC)


def _limit(entitlements: dict[str, Any], field: str) -> int | None:
    if field not in entitlements:
        raise LicenceError(f"the field entitlements.{field} is missing")
    value = entitlements[field]
    if value is None:
        return None
    # `True` is an int in Python and no limit anyone meant.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise LicenceError(f"the field entitlements.{field} must be a whole number of at least 1, or null")
    return value


def _names(entitlements: dict[str, Any], field: str) -> list[str]:
    if field not in entitlements:
        raise LicenceError(f"the field entitlements.{field} is missing")
    value = entitlements[field]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise LicenceError(f"the field entitlements.{field} must be a list of text")
    return list(value)


def _entitlements(payload: dict[str, Any]) -> Entitlements:
    raw = payload.get("entitlements")
    if raw is None:
        raise LicenceError("the field entitlements is missing")
    if not isinstance(raw, dict):
        raise LicenceError("the field entitlements must be an object")
    packs = _names(raw, "check_packs")
    if any(pack != ALL and not _PACK.fullmatch(pack) for pack in packs):
        raise LicenceError("the field entitlements.check_packs must hold pack names or *")
    features = _names(raw, "features")
    return Entitlements(
        max_series=_limit(raw, "max_series"),
        max_seats=_limit(raw, "max_seats"),
        check_packs=frozenset(packs),
        # A feature this version does not know gates nothing here: ignored.
        features=frozenset(name for name in features if name == ALL or name in FEATURES),
    )


def _licence(payload: dict[str, Any]) -> Licence:
    """The fields of a payload whose signature was good.

    Raises:
        LicenceError: a required field is missing or a field has a value it may not have.
    """
    version = payload.get("v")
    if version is None:
        raise LicenceError("the field v is missing")
    if isinstance(version, bool) or version != VERSION:
        raise LicenceError(f"the format version {version!r:.20} is not supported (this install reads 1)")
    not_before = _instant(payload, "not_before", required=False)
    expires_at = _instant(payload, "expires_at")
    issued_at = _instant(payload, "issued_at")
    assert expires_at is not None and issued_at is not None  # required above
    if not_before is not None and not_before >= expires_at:
        raise LicenceError("the field not_before must be earlier than expires_at")
    return Licence(
        id=_text(payload, "id", 64),
        key_id=_text(payload, "key_id", 32),
        customer=_text(payload, "customer", 200),
        issued_at=issued_at,
        not_before=not_before,
        expires_at=expires_at,
        entitlements=_entitlements(payload),
    )


def verify(text: str, keys: dict[str, bytes]) -> Licence:
    """The licence of this text, if one of `keys` (key id to raw public key) signed it.

    Raises:
        LicenceError: with the reason in words: the size, the form, the payload's encoding,
            a `key_id` that is missing or not configured, a signature that does not match,
            another format version, or a missing or malformed field.
    """
    encoded, signature_text = split(text)
    payload = payload_of(text)
    key_id = payload.get("key_id")
    if key_id is None:
        raise LicenceError("the field key_id is missing")
    if not isinstance(key_id, str) or not 1 <= len(key_id) <= 32:
        raise LicenceError("the field key_id must be text of 1 to 32 characters")
    raw_key = keys.get(key_id)
    if raw_key is None:
        raise LicenceError(f"the licence is signed with the key {key_id!r}, which is not configured")
    signature = _unb64url(signature_text, "signature")
    try:
        public_key(raw_key).verify(signature, f"{PREFIX}.{encoded}".encode("ascii"))
    except InvalidSignature:
        raise LicenceError(f"the signature does not match the key {key_id!r}") from None
    return _licence(payload)


def sign(payload: dict[str, Any], private_key: Ed25519PrivateKey) -> str:
    """The licence text of `payload`, signed with `private_key`. The payload is written as
    it is given: the caller makes it valid (`build_payload`)."""
    encoded = _b64url(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signature = private_key.sign(f"{PREFIX}.{encoded}".encode("ascii"))
    return f"{PREFIX}.{encoded}.{_b64url(signature)}"


def rfc3339(value: datetime) -> str:
    """A time as the payload writes it: UTC, whole seconds, `Z`."""
    return value.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_payload(
    *,
    licence_id: str,
    key_id: str,
    customer: str,
    issued_at: datetime,
    expires_at: datetime,
    not_before: datetime | None = None,
    max_series: int | None = None,
    max_seats: int | None = None,
    check_packs: list[str] | None = None,
    features: list[str] | None = None,
) -> dict[str, Any]:
    """A version 1 payload of these values."""
    payload: dict[str, Any] = {
        "v": VERSION,
        "id": licence_id,
        "key_id": key_id,
        "customer": customer,
        "issued_at": rfc3339(issued_at),
        "expires_at": rfc3339(expires_at),
        "entitlements": {
            "max_series": max_series,
            "max_seats": max_seats,
            "check_packs": list(check_packs or []),
            "features": list(features or []),
        },
    }
    if not_before is not None:
        payload["not_before"] = rfc3339(not_before)
    return payload

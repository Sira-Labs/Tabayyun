"""Embed keys and their tokens (spec 088, ADR-0035).

A workspace admin makes an embed key and names the origins that may frame its charts. The
key's secret is not stored: it is `base64url(HMAC-SHA256(session secret,
"tabayyun-embed-key-v1:" + id))`, derived again whenever a token is checked, and leaves this
module once, in the result of `create_key`. The customer's server signs a short-lived JWT
(HS256) with it; `verify` checks one in a fixed order and says what it asks for.

The first half of this module is pure (origins, the derivation, the token); the second runs
in the caller's transaction. Nothing here logs, and no error names a token or a secret.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tabayyun.authz.scope import Scope
from tabayyun.db.models import EMBED_ORIGINS_MAX, EmbedKey, Workspace
from tabayyun.services.admin import audit
from tabayyun.services.admin.errors import ConflictError, InvalidError, NotFoundError
from tabayyun.services.admin.names import clean_name
from tabayyun.services.timeconv import EPOCH

MAX_LIVE_KEYS = 20
ORIGIN_MAX = 253
TOKEN_MAX = 2048
ALGORITHM = "HS256"
AUDIENCE = "tabayyun-embed"
# What the derivation of a key's secret is labelled with, before the key's id.
DERIVATION_LABEL = "tabayyun-embed-key-v1:"
# The id whose secret a token is checked against when its `kid` names no key: the work is
# the same as for a key that exists, and no key can have this id (it is no version-4 uuid).
STAND_IN_ID = uuid.UUID("00000000-0000-0000-0000-0000000e3bed")
IAT_LEEWAY_S = 60
DAYS_DEFAULT, DAYS_MAX = 7, 90
SPAN_MAX_DAYS = 366
NONE_SOURCE = "'none'"

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_PORT = r"(?::([1-9][0-9]{0,4}))?"
_HTTPS = re.compile(rf"https://{_LABEL}(?:\.{_LABEL})*{_PORT}")
_LOCAL = re.compile(rf"http://(?:localhost|127\.0\.0\.1){_PORT}")
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# An RFC 3339 instant: a date, `T`, a time, an optional fraction and an offset or `Z`.
_INSTANT = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})")
_HEADER_MEMBERS = frozenset({"alg", "kid", "typ"})
_CLAIMS = frozenset({"iat", "exp", "aud", "resource", "params"})
_RESOURCE_MEMBERS = frozenset({"type", "id"})
_PARAMS = frozenset({"days", "from", "to", "layer", "findings", "title", "theme"})


# Origins


def valid_origin(value: object) -> bool:
    """Whether `value` is an origin a key may name: `https://host[:port]` in lower case, or
    `http://localhost[:port]` and `http://127.0.0.1[:port]`; no path, no query, no user, no
    wildcard, no trailing slash, nothing outside the host's letters, digits, hyphens and
    dots; at most 253 characters. What passes here is safe inside a response header."""
    if not isinstance(value, str) or not 1 <= len(value) <= ORIGIN_MAX:
        return False
    match = _HTTPS.fullmatch(value) or _LOCAL.fullmatch(value)
    return match is not None and (match.group(1) is None or int(match.group(1)) <= 65535)


def clean_origins(values: list[str]) -> list[str]:
    """The origins of a key, each valid, without repeats, in the order given.

    Raises:
        InvalidError: `invalid_origin` for none at all or one that is not an origin,
            `too_many` above ten.
    """
    if not values or not all(valid_origin(v) for v in values):
        raise InvalidError("invalid_origin")
    unique = list(dict.fromkeys(values))
    if len(unique) > EMBED_ORIGINS_MAX:
        raise InvalidError("too_many")
    return unique


def frame_ancestors(origins: list[str] | None) -> str:
    """The sources of `frame-ancestors`: the origins, each checked again here (the header is
    built from nothing that did not pass), or `'none'` without any or when one is not valid."""
    if not origins or len(origins) > EMBED_ORIGINS_MAX or not all(valid_origin(o) for o in origins):
        return NONE_SOURCE
    return " ".join(origins)


# The secret and the token


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def key_secret(session_secret: str, key_id: uuid.UUID) -> str:
    """The secret of the key `key_id`: 43 characters. The customer's server signs with these
    characters as they are (their ASCII bytes are the HMAC key)."""
    digest = hmac.new(
        session_secret.encode(), f"{DERIVATION_LABEL}{key_id}".encode(), hashlib.sha256
    ).digest()
    return _b64(digest)


def sign(secret: str, header: dict[str, Any], claims: dict[str, Any]) -> str:
    """A token over `header` and `claims`, signed with HS256 and `secret`: what the
    customer's server does, here for tests and the documentation's example."""
    parts = [_b64(json.dumps(part, separators=(",", ":")).encode()) for part in (header, claims)]
    signing_input = ".".join(parts)
    signature = hmac.new(secret.encode(), signing_input.encode("ascii"), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(signature)}"


class RefusedError(Exception):
    """A token that is refused; `reason` is for the log, never for the client."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Presented:
    """A token whose shape and header passed: the key it names, what was signed and the
    signature. Nothing of it is trusted yet."""

    key_id: uuid.UUID
    signing_input: bytes
    signature: bytes
    payload: bytes


@dataclass(frozen=True)
class Ask:
    """What a verified token asks for: one series and every parameter of its chart."""

    series_id: uuid.UUID
    from_ns: int
    to_ns: int
    layer: Literal["raw", "corrected"]
    findings: bool
    title: bool
    theme: Literal["light", "dark"]


def _decode(part: str) -> bytes:
    """The bytes of one base64url part without padding; ValueError unless it is canonical."""
    try:
        raw = base64.b64decode(part + "=" * (-len(part) % 4), altchars=b"-_", validate=True)
    except binascii.Error as exc:
        raise ValueError("not base64url") from exc
    if _b64(raw) != part:
        raise ValueError("not canonical")
    return raw


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a member is given twice")
    return found


def _refuse_constant(name: str) -> Any:
    raise ValueError(name)


def _object(raw: bytes) -> dict[str, Any]:
    """`raw` as a JSON object without repeated members; ValueError otherwise."""
    try:
        parsed = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_no_repeats, parse_constant=_refuse_constant
        )
    except RecursionError as exc:
        raise ValueError("nested too deeply") from exc
    if not isinstance(parsed, dict):
        raise ValueError("not an object")
    return parsed


def read_token(token: str | None) -> Presented:
    """The first checks, before any key is looked at: the length, three base64url parts, and
    the header, whose `alg` is compared with the one algorithm before anything else of it is
    read. The algorithm that verifies is never taken from the token.

    Raises:
        RefusedError: `missing`, `too_long`, `malformed`, `algorithm`, `header`.
    """
    if not token:
        raise RefusedError("missing")
    if len(token) > TOKEN_MAX:
        raise RefusedError("too_long")
    parts = token.split(".")
    if len(parts) != 3 or not all(_BASE64URL.fullmatch(p) for p in parts):
        raise RefusedError("malformed")
    try:
        header = _object(_decode(parts[0]))
    except ValueError as exc:
        raise RefusedError("malformed") from exc
    alg = header.get("alg")
    if not isinstance(alg, str) or alg != ALGORITHM:
        raise RefusedError("algorithm")
    try:
        payload, signature = _decode(parts[1]), _decode(parts[2])
    except ValueError as exc:
        raise RefusedError("malformed") from exc
    kid = header.get("kid")
    if (
        set(header) - _HEADER_MEMBERS
        or not isinstance(kid, str)
        or not _UUID.fullmatch(kid)
        or header.get("typ", "JWT") != "JWT"
    ):
        raise RefusedError("header")
    return Presented(
        key_id=uuid.UUID(kid),
        signing_input=f"{parts[0]}.{parts[1]}".encode("ascii"),
        signature=signature,
        payload=payload,
    )


def signature_ok(session_secret: str | None, key_id: uuid.UUID | None, presented: Presented) -> bool:
    """Whether `presented` is signed with the secret of `key_id`, compared in constant time.
    Without a key (`None`) the secret of the stand-in id is derived and compared the same
    way, and the answer is False whatever the comparison says; without a session secret no
    key can have been made, and the answer is False too."""
    secret = key_secret(session_secret or "", STAND_IN_ID if key_id is None else key_id)
    expected = hmac.new(secret.encode(), presented.signing_input, hashlib.sha256).digest()
    same = hmac.compare_digest(expected, presented.signature)
    return same and key_id is not None and bool(session_secret)


def _integer(value: object) -> int:
    """`value` when it is a JSON integer (`true` is none); ValueError otherwise."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("not an integer")
    return value


def _flag(params: dict[str, Any], name: str, default: bool) -> bool:
    value = params.get(name, default)
    if not isinstance(value, bool):
        raise RefusedError("params")
    return value


def _instant_ns(value: object) -> int:
    """An RFC 3339 instant as ns since the epoch; RefusedError("params") for anything else."""
    match = _INSTANT.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise RefusedError("params")
    seconds, fraction, offset = match.groups()
    try:
        parsed = datetime.fromisoformat(seconds + ("+00:00" if offset == "Z" else offset))
        whole = (parsed - EPOCH) // timedelta(seconds=1)
    except (ValueError, OverflowError) as exc:
        raise RefusedError("params") from exc
    # The fraction is read as digits: `fromisoformat` keeps six of them at most.
    return whole * 10**9 + int((fraction or "").ljust(9, "0"))


def _window(params: dict[str, Any], now_s: int) -> tuple[int, int]:
    """The chart's `[from, to)` in ns: `days` back from now (7 without it), or `from` and
    `to`, never both."""
    ns = 10**9
    if "from" in params or "to" in params:
        if "days" in params or not ("from" in params and "to" in params):
            raise RefusedError("params")
        start, end = _instant_ns(params["from"]), _instant_ns(params["to"])
        # Within what a chart can hold: 1970 to 2200, and at most 366 days.
        if not 0 <= start < end <= 7_258_118_400 * ns or end - start > SPAN_MAX_DAYS * 86_400 * ns:
            raise RefusedError("params")
        return start, end
    days = params.get("days", DAYS_DEFAULT)
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= DAYS_MAX:
        raise RefusedError("params")
    return (now_s - days * 86_400) * ns, now_s * ns


def read_claims(payload: bytes, *, now_s: int, max_seconds: int) -> Ask:
    """What the payload of a token with a good signature asks for, each claim checked in
    turn: every claim known, `aud`, `iat` and `exp`, the resource, the parameters.

    Raises:
        RefusedError: `claims`, `audience`, `times`, `not_yet`, `expired`, `too_long_lived`,
            `resource`, `params`.
    """
    try:
        claims = _object(payload)
    except ValueError as exc:
        raise RefusedError("claims") from exc
    if set(claims) - _CLAIMS:
        raise RefusedError("claims")
    aud = claims.get("aud")
    if not isinstance(aud, str) or aud != AUDIENCE:
        raise RefusedError("audience")
    try:
        iat, exp = _integer(claims.get("iat")), _integer(claims.get("exp"))
    except ValueError as exc:
        raise RefusedError("times") from exc
    if iat > now_s + IAT_LEEWAY_S:
        raise RefusedError("not_yet")
    if exp <= now_s:
        raise RefusedError("expired")
    if exp <= iat:
        raise RefusedError("times")
    if exp - iat > max_seconds:
        raise RefusedError("too_long_lived")
    resource = claims.get("resource")
    if (
        not isinstance(resource, dict)
        or set(resource) != _RESOURCE_MEMBERS
        or not isinstance(resource["type"], str)
        or resource["type"] != "series"
        or not isinstance(resource["id"], str)
        or not _UUID.fullmatch(resource["id"])
    ):
        raise RefusedError("resource")
    params = claims.get("params", {})
    if not isinstance(params, dict) or set(params) - _PARAMS:
        raise RefusedError("params")
    layer, theme = params.get("layer", "raw"), params.get("theme", "light")
    if not isinstance(layer, str) or layer not in ("raw", "corrected"):
        raise RefusedError("params")
    if not isinstance(theme, str) or theme not in ("light", "dark"):
        raise RefusedError("params")
    start, end = _window(params, now_s)
    return Ask(
        series_id=uuid.UUID(resource["id"]),
        from_ns=start,
        to_ns=end,
        layer="corrected" if layer == "corrected" else "raw",
        findings=_flag(params, "findings", False),
        title=_flag(params, "title", True),
        theme="dark" if theme == "dark" else "light",
    )


# The key a token names, before any org is known


@dataclass(frozen=True)
class KeyRef:
    """What `tabayyun_embed_key` says of a key id."""

    key_id: uuid.UUID
    org_id: uuid.UUID
    workspace_id: uuid.UUID
    origins: list[str]
    revoked: bool

    @property
    def scope(self) -> Scope:
        """The workspace the frame's reads are made in."""
        return Scope(org_id=self.org_id, workspace_id=self.workspace_id)


LOOKUP_SQL = text("SELECT org_id, workspace_id, origins, revoked FROM tabayyun_embed_key(:id)")
# `last_used_at` is written at most once in five minutes per key (spec 088, behaviour 6).
TOUCH_SQL = text(
    "UPDATE embed_keys SET last_used_at = now() "
    "WHERE id = :id AND revoked_at IS NULL "
    "AND (last_used_at IS NULL OR last_used_at < now() - interval '5 minutes')"
)


async def find_key(db: AsyncSession, key_id: uuid.UUID) -> KeyRef | None:
    """The key `key_id` names, in a transaction without a tenant context; None when there
    is none."""
    row = (await db.execute(LOOKUP_SQL, {"id": key_id})).first()
    if row is None:
        return None
    return KeyRef(
        key_id=key_id,
        org_id=row.org_id,
        workspace_id=row.workspace_id,
        origins=list(row.origins),
        revoked=bool(row.revoked),
    )


async def touch(session: AsyncSession, key_id: uuid.UUID) -> None:
    """Note that the key was used, in its org's transaction."""
    await session.execute(TOUCH_SQL, {"id": key_id})


# Management (a workspace admin's, in the caller's tenant transaction)


@dataclass(frozen=True)
class Created:
    """A key just made: its row and, this once, its secret."""

    row: EmbedKey
    secret: str


async def _lock_workspace(session: AsyncSession, scope: Scope) -> None:
    """Hold the workspace's row until the transaction ends, so that two changes of its keys
    made at once see each other's (names, the limit)."""
    found = await session.scalar(
        select(Workspace.id)
        .where(Workspace.id == scope.workspace_id, Workspace.org_id == scope.org_id)
        .with_for_update()
    )
    if found is None:
        raise NotFoundError


async def list_keys(session: AsyncSession, scope: Scope) -> list[EmbedKey]:
    """The workspace's keys: those that can be used first, then by name."""
    rows = await session.scalars(
        select(EmbedKey)
        .where(EmbedKey.org_id == scope.org_id, EmbedKey.workspace_id == scope.workspace_id)
        .order_by(
            EmbedKey.revoked_at.isnot(None), func.lower(EmbedKey.name), EmbedKey.created_at, EmbedKey.id
        )
    )
    return list(rows)


async def _get(session: AsyncSession, scope: Scope, key_id: uuid.UUID) -> EmbedKey:
    """The key of this workspace, its row locked; NotFoundError for any other id."""
    key = await session.scalar(
        select(EmbedKey)
        .where(
            EmbedKey.id == key_id,
            EmbedKey.org_id == scope.org_id,
            EmbedKey.workspace_id == scope.workspace_id,
        )
        .with_for_update()
    )
    if key is None:
        raise NotFoundError
    return key


async def _name_free(session: AsyncSession, scope: Scope, name: str, *, besides: uuid.UUID | None) -> None:
    """InvalidError("name_taken") when another unrevoked key of the workspace has the name."""
    stmt = select(EmbedKey.id).where(
        EmbedKey.workspace_id == scope.workspace_id, EmbedKey.name == name, EmbedKey.revoked_at.is_(None)
    )
    if besides is not None:
        stmt = stmt.where(EmbedKey.id != besides)
    if await session.scalar(stmt) is not None:
        raise InvalidError("name_taken")


async def create_key(
    session: AsyncSession,
    scope: Scope,
    actor: audit.Actor,
    session_secret: str | None,
    *,
    name: str,
    origins: list[str],
) -> Created:
    """A new key of the workspace for `origins`.

    Raises:
        ConflictError: `embeds_unavailable` without a session secret.
        InvalidError: `invalid_name`, `invalid_origin`, `name_taken`, or `too_many` above ten
            origins or at 20 unrevoked keys in the workspace.
    """
    await _lock_workspace(session, scope)
    if not session_secret:
        raise ConflictError("embeds_unavailable")
    cleaned, allowed = clean_name(name), clean_origins(origins)
    live = await session.scalar(
        select(func.count())
        .select_from(EmbedKey)
        .where(EmbedKey.workspace_id == scope.workspace_id, EmbedKey.revoked_at.is_(None))
    )
    if int(live or 0) >= MAX_LIVE_KEYS:
        raise InvalidError("too_many")
    await _name_free(session, scope, cleaned, besides=None)
    key = EmbedKey(
        id=uuid.uuid4(),
        org_id=scope.org_id,
        workspace_id=scope.workspace_id,
        name=cleaned,
        origins=allowed,
        created_by=actor.user_id,
    )
    session.add(key)
    await session.flush()
    await session.refresh(key)
    await audit.record(
        session,
        actor,
        "embed_key.created",
        "embed_key",
        key.id,
        workspace_id=scope.workspace_id,
        details={"name": cleaned, "origins": allowed},
    )
    return Created(row=key, secret=key_secret(session_secret, key.id))


async def update_key(
    session: AsyncSession,
    scope: Scope,
    actor: audit.Actor,
    key_id: uuid.UUID,
    *,
    name: str | None = None,
    origins: list[str] | None = None,
) -> EmbedKey:
    """Rename the key or change its origins; what is not given stays, and without any change
    no event is written. The next frame is answered with the new origins.

    Raises:
        NotFoundError: no such key in the workspace, or it is revoked.
        InvalidError: `invalid_name`, `invalid_origin`, `name_taken`, `too_many`.
    """
    await _lock_workspace(session, scope)
    key = await _get(session, scope, key_id)
    if key.revoked_at is not None:
        raise NotFoundError
    changes: dict[str, Any] = {}
    if name is not None:
        cleaned = clean_name(name)
        if cleaned != key.name:
            await _name_free(session, scope, cleaned, besides=key.id)
            changes["name"] = audit.change(key.name, cleaned)
            key.name = cleaned
    if origins is not None:
        allowed = clean_origins(origins)
        if allowed != list(key.origins):
            changes["origins"] = audit.change(list(key.origins), allowed)
            key.origins = allowed
    if changes:
        await session.flush()
        await session.refresh(key)
        await audit.record(
            session,
            actor,
            "embed_key.updated",
            "embed_key",
            key.id,
            workspace_id=scope.workspace_id,
            details={"key": key.name, **changes},
        )
    return key


async def revoke_key(session: AsyncSession, scope: Scope, actor: audit.Actor, key_id: uuid.UUID) -> None:
    """Revoke the key now: its next frame is refused. Revoking a revoked one changes nothing
    and writes no event.

    Raises:
        NotFoundError: no such key in the workspace.
    """
    key = await _get(session, scope, key_id)
    if key.revoked_at is not None:
        return
    key.revoked_at = func.now()
    key.revoked_by = actor.user_id
    await session.flush()
    await audit.record(
        session,
        actor,
        "embed_key.revoked",
        "embed_key",
        key.id,
        workspace_id=scope.workspace_id,
        details={"name": key.name},
    )

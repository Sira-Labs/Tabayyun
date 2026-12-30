"""AWS Signature Version 4 for the requests of the `sitewise` connector (spec 092, ADR-0039).

A request is signed by the steps of AWS's "Create a signed AWS API request":

1. the canonical request: method, canonical URI, canonical query string, canonical headers,
   the signed header names and the SHA-256 of the body;
2. the string to sign: the algorithm, the request's time, the credential scope
   (`date/region/service/aws4_request`) and the SHA-256 of the canonical request;
3. the signing key: HMAC-SHA256 chained over the date, the region, the service and
   `aws4_request`, starting from `"AWS4" + secret access key`;
4. the signature: HMAC-SHA256 of the string to sign under the signing key, in the
   `Authorization` header with the access key id, the scope and the signed header names.

Everything is a pure function of its arguments; the time is passed in. `host` and
`x-amz-date` are always signed, `x-amz-security-token` when the credentials are temporary,
and every header the caller passes.

The canonical URI is the path as it is sent, percent-encoded once more: every service but
S3 signs the encoded path encoded again. The paths of SiteWise have nothing to encode, so
both readings sign the same there; a path with a space or a non-ASCII character is refused
rather than signed one way or the other. Paths with `.` or `..` segments or an empty segment
are refused too (no normalisation is done).
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import quote, unquote

ALGORITHM = "AWS4-HMAC-SHA256"
UNRESERVED = "-_.~"


@dataclass(frozen=True)
class AwsCredentials:
    """An access key; the secret parts stay out of `repr`."""

    access_key_id: str
    secret_access_key: str = field(repr=False)
    session_token: str | None = field(default=None, repr=False)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def canonical_uri(path: str) -> str:
    """The canonical URI of a path as it is sent (already percent-encoded).

    Raises:
        ValueError: the path does not start with `/`, has a `.`, `..` or empty segment, or
            holds a character that must be percent-encoded before it is sent.
    """
    if not path.startswith("/"):
        raise ValueError("path must start with /")
    segments = path.split("/")[1:]
    if any(s in (".", "..") for s in segments) or any(s == "" for s in segments[:-1]):
        raise ValueError("path must be normalised")
    if quote(path, safe="/%" + UNRESERVED) != path:
        raise ValueError("path must be percent-encoded")
    return quote(path, safe="/" + UNRESERVED)


def canonical_query(query: str) -> str:
    """The canonical query string of a raw one: every name and value decoded and encoded
    again (all but `A-Z a-z 0-9 - _ . ~`; a space is `%20`), sorted by name, then by value."""
    pairs: list[tuple[str, str]] = []
    for part in query.split("&"):
        if not part:
            continue
        name, _, value = part.partition("=")
        pairs.append((quote(unquote(name), safe=UNRESERVED), quote(unquote(value), safe=UNRESERVED)))
    return "&".join(f"{name}={value}" for name, value in sorted(pairs))


def canonical_headers(headers: Mapping[str, str]) -> tuple[str, str]:
    """The canonical headers (lower-case names, values trimmed with runs of spaces as one,
    sorted by name, one per line) and the signed header names joined by `;`."""
    folded = {name.lower(): " ".join(value.split()) for name, value in headers.items()}
    names = sorted(folded)
    return "".join(f"{name}:{folded[name]}\n" for name in names), ";".join(names)


def canonical_request(method: str, path: str, query: str, headers: Mapping[str, str], body: bytes) -> str:
    """Step 1: the canonical request of a request whose signed headers are `headers`."""
    lines, signed = canonical_headers(headers)
    return "\n".join(
        [method.upper(), canonical_uri(path), canonical_query(query), lines, signed, _sha256(body)]
    )


def scope(now: datetime, region: str, service: str) -> str:
    """The credential scope of a request made at `now`."""
    return f"{now:%Y%m%d}/{region}/{service}/aws4_request"


def string_to_sign(canonical: str, now: datetime, region: str, service: str) -> str:
    """Step 2: what is signed."""
    return "\n".join(
        [ALGORITHM, f"{now:%Y%m%dT%H%M%SZ}", scope(now, region, service), _sha256(canonical.encode())]
    )


def signing_key(secret_access_key: str, now: datetime, region: str, service: str) -> bytes:
    """Step 3: the key of one day, region and service."""
    key = _hmac(f"AWS4{secret_access_key}".encode(), f"{now:%Y%m%d}")
    for part in (region, service, "aws4_request"):
        key = _hmac(key, part)
    return key


def sign(
    method: str,
    host: str,
    path: str,
    query: str,
    *,
    credentials: AwsCredentials,
    region: str,
    service: str,
    now: datetime,
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
) -> dict[str, str]:
    """Step 4: the headers that sign a request (`X-Amz-Date`, `Authorization`, and
    `X-Amz-Security-Token` for temporary credentials), to send with `headers` unchanged.

    `host` is the Host header as it is sent, `path` and `query` the request target as it is
    sent, `now` the request's time (any zone; it is signed in UTC).

    Raises:
        ValueError: the path cannot be signed (see `canonical_uri`).
    """
    now = now.astimezone(UTC)
    stamp = f"{now:%Y%m%dT%H%M%SZ}"
    signed: dict[str, str] = {**(headers or {}), "host": host, "x-amz-date": stamp}
    out = {"X-Amz-Date": stamp}
    if credentials.session_token is not None:
        signed["x-amz-security-token"] = credentials.session_token
        out["X-Amz-Security-Token"] = credentials.session_token
    canonical = canonical_request(method, path, query, signed, body)
    to_sign = string_to_sign(canonical, now, region, service)
    key = signing_key(credentials.secret_access_key, now, region, service)
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    _, names = canonical_headers(signed)
    out["Authorization"] = (
        f"{ALGORITHM} Credential={credentials.access_key_id}/{scope(now, region, service)}, "
        f"SignedHeaders={names}, Signature={signature}"
    )
    return out

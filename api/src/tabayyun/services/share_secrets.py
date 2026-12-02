"""The secrets of a link share (spec 040, ADR-0020): its token and its optional password.

The token is made and hashed by the functions the sessions use (`auth/tokens.py`): 32 random
bytes, of which the table holds HMAC-SHA256 under the session secret. A password is hashed
with scrypt from the standard library and stored with its parameters as
`scrypt$n$r$p$salt$hash` (base64); hashing and checking run in a thread, the comparison is
constant-time, and a stored value that cannot be read verifies as false.

Nothing here logs, and nothing returns a secret except `new_link_token` to the one response
that shows the token.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import re
import secrets
import unicodedata

from tabayyun.auth.tokens import new_token, token_hash

SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
SALT_BYTES = 16
KEY_BYTES = 32
# scrypt needs 128 * n * r bytes (32 MiB here); OpenSSL's default limit is exactly that.
SCRYPT_MAXMEM = 128 * 1024 * 1024
# Bounds on the parameters of a stored hash: a row that asks for more is not computed.
MAX_N = 2**17
MAX_R = 16
MAX_P = 4
PASSWORD_MIN = 8
PASSWORD_MAX = 200
SCHEME = "scrypt"
# `secrets.token_urlsafe(32)`: 43 characters of the URL-safe base64 alphabet, no padding.
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def new_link_token() -> str:
    """A new link token: 32 random bytes, base64url."""
    return new_token()


def well_formed(token: str) -> bool:
    """Whether `token` has the shape of a link token; anything else is not looked up."""
    return _TOKEN.fullmatch(token) is not None


def link_token_hash(secret: str, token: str) -> bytes:
    """What the table stores of a token: its HMAC-SHA256 under the session secret."""
    return token_hash(secret, token)


def password_acceptable(password: str) -> bool:
    """Whether a new password has 8 to 200 characters, none of them a control character (a
    line break could not travel in the header a reader sends it in)."""
    if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        return False
    # Control characters, and lone surrogates: those cannot be encoded for hashing.
    return not any(unicodedata.category(char) in ("Cc", "Cs") for char in password)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=dklen, maxmem=SCRYPT_MAXMEM
    )


def hash_password_sync(password: str) -> str:
    """`scrypt$n$r$p$salt$hash` of `password` with a fresh salt."""
    salt = secrets.token_bytes(SALT_BYTES)
    key = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P, KEY_BYTES)
    return f"{SCHEME}${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(key)}"


def verify_password_sync(stored: str, password: str) -> bool:
    """Whether `password` is the one `stored` was made from. False for a stored value that is
    malformed or names parameters outside the bounds; never raises."""
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != SCHEME:
        return False
    try:
        n, r, p = (int(part) for part in parts[1:4])
        salt = base64.b64decode(parts[4], validate=True)
        expected = base64.b64decode(parts[5], validate=True)
    except (ValueError, binascii.Error):
        return False
    if not (2 <= n <= MAX_N and n & (n - 1) == 0 and 1 <= r <= MAX_R and 1 <= p <= MAX_P):
        return False
    if not salt or not 16 <= len(expected) <= 64:
        return False
    try:
        actual = _scrypt(password, salt, n, r, p, len(expected))
    except (ValueError, MemoryError, OverflowError):
        return False
    return hmac.compare_digest(actual, expected)


async def hash_password(password: str) -> str:
    """`hash_password_sync` off the event loop."""
    return await asyncio.to_thread(hash_password_sync, password)


async def verify_password(stored: str, password: str) -> bool:
    """`verify_password_sync` off the event loop."""
    return await asyncio.to_thread(verify_password_sync, stored, password)

"""The secrets of a link share (spec 040): its token with the keyed hash, and the password
hash (no database)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import threading

import pytest

from tabayyun.auth.tokens import token_hash
from tabayyun.services import share_secrets as secrets_

SECRET = "test-session-secret-0123456789abcdef"


def test_a_token_is_32_random_bytes_in_base64url():
    tokens = {secrets_.new_link_token() for _ in range(50)}
    assert len(tokens) == 50
    for token in tokens:
        assert secrets_.well_formed(token)
        assert len(base64.urlsafe_b64decode(token + "=")) == 32


@pytest.mark.parametrize(
    "token",
    [
        "",
        "short",
        "a" * 42,
        "a" * 44,
        "a" * 42 + "=",
        "a" * 42 + "/",
        "a" * 42 + "+",
        "a" * 42 + " ",
        "a" * 42 + "\n",
        "a" * 42 + "é",
        "../" + "a" * 40,
    ],
)
def test_other_shapes_are_not_tokens(token):
    assert not secrets_.well_formed(token)


def test_the_stored_hash_is_the_keyed_hmac_the_sessions_use():
    token = secrets_.new_link_token()
    stored = secrets_.link_token_hash(SECRET, token)
    assert stored == hmac.new(SECRET.encode(), token.encode(), hashlib.sha256).digest()
    assert stored == token_hash(SECRET, token)
    assert len(stored) == 32
    # Another key or another token gives another hash, and the bare SHA-256 is not it.
    assert stored != secrets_.link_token_hash(SECRET + "x", token)
    assert stored != secrets_.link_token_hash(SECRET, secrets_.new_link_token())
    assert stored != hashlib.sha256(token.encode()).digest()


def test_password_hash_round_trip_and_format():
    stored = secrets_.hash_password_sync("correct horse battery")
    scheme, n, r, p, salt, key = stored.split("$")
    assert (scheme, n, r, p) == ("scrypt", str(2**15), "8", "1")
    assert len(base64.b64decode(salt)) == 16 and len(base64.b64decode(key)) == 32
    assert "correct horse battery" not in stored
    assert secrets_.verify_password_sync(stored, "correct horse battery")
    # A fresh salt every time.
    again = secrets_.hash_password_sync("correct horse battery")
    assert again != stored and secrets_.verify_password_sync(again, "correct horse battery")


@pytest.mark.parametrize("wrong", ["", "correct horse", "correct horse battery ", "Correct horse battery"])
def test_a_wrong_password_does_not_verify(wrong):
    stored = secrets_.hash_password_sync("correct horse battery")
    assert not secrets_.verify_password_sync(stored, wrong)


def test_unicode_passwords_round_trip():
    stored = secrets_.hash_password_sync("pässwörd-ключ-密码")
    assert secrets_.verify_password_sync(stored, "pässwörd-ключ-密码")
    assert not secrets_.verify_password_sync(stored, "passwoerd-ключ-密码")


def _stored(n: str = "32768", r: str = "8", p: str = "1", salt: str | None = None, key: str | None = None):
    good = secrets_.hash_password_sync("correct horse battery").split("$")
    return "$".join(["scrypt", n, r, p, salt if salt is not None else good[4], key or good[5]])


@pytest.mark.parametrize(
    "stored",
    [
        "",
        "plaintext",
        "scrypt",
        "scrypt$32768$8$1$c2FsdA==",  # too few parts
        "scrypt$32768$8$1$c2FsdA==$a2V5$extra",
        "argon2$32768$8$1$c2FsdHNhbHRzYWx0c2FsdA==$" + base64.b64encode(b"k" * 32).decode(),
        "scrypt$n$8$1$c2FsdHNhbHRzYWx0c2FsdA==$" + base64.b64encode(b"k" * 32).decode(),
        "scrypt$32768$8$1$not base64!$" + base64.b64encode(b"k" * 32).decode(),
        "scrypt$32768$8$1$c2FsdHNhbHRzYWx0c2FsdA==$not base64!",
        "scrypt$32768$8$1$$" + base64.b64encode(b"k" * 32).decode(),  # empty salt
        "scrypt$32768$8$1$c2FsdHNhbHRzYWx0c2FsdA==$",  # empty key
        "scrypt$32768$8$1$c2FsdHNhbHRzYWx0c2FsdA==$" + base64.b64encode(b"k" * 8).decode(),  # short key
    ],
)
def test_a_malformed_stored_hash_verifies_as_false(stored):
    assert secrets_.verify_password_sync(stored, "correct horse battery") is False


@pytest.mark.parametrize(
    ("n", "r", "p"),
    [
        ("0", "8", "1"),
        ("1", "8", "1"),
        ("32767", "8", "1"),  # not a power of two
        (str(2**18), "8", "1"),  # more work than a stored hash may ask for
        (str(2**40), "8", "1"),
        ("32768", "0", "1"),
        ("32768", "17", "1"),
        ("32768", "8", "0"),
        ("32768", "8", "5"),
        ("-32768", "8", "1"),
    ],
)
def test_a_stored_hash_with_parameters_out_of_bounds_is_not_computed(n, r, p, monkeypatch):
    stored = _stored(n, r, p)
    called = []
    monkeypatch.setattr(secrets_, "_scrypt", lambda *a: called.append(a) or b"")
    assert secrets_.verify_password_sync(stored, "correct horse battery") is False
    assert called == []


def test_other_parameters_within_bounds_still_verify():
    """The parameters are read from the stored value, so a later change of the defaults does
    not lock out the passwords made before it."""
    salt = b"s" * 16
    key = hashlib.scrypt(b"correct horse battery", salt=salt, n=2**14, r=8, p=2, dklen=32)
    stored = f"scrypt${2**14}$8$2${base64.b64encode(salt).decode()}${base64.b64encode(key).decode()}"
    assert secrets_.verify_password_sync(stored, "correct horse battery")
    assert not secrets_.verify_password_sync(stored, "wrong")


def test_the_comparison_is_constant_time(monkeypatch):
    seen = []
    real = hmac.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(secrets_.hmac, "compare_digest", spy)
    stored = secrets_.hash_password_sync("correct horse battery")
    assert not secrets_.verify_password_sync(stored, "wrong password")
    assert len(seen) == 1


@pytest.mark.parametrize(
    ("password", "ok"),
    [
        ("", False),
        ("1234567", False),
        ("12345678", True),
        ("x" * 200, True),
        ("x" * 201, False),
        ("größer 100 %", True),
        ("1234\n5678", False),
        ("1234\x005678", False),
        ("1234\t5678", False),
        ("1234\u200d5678", True),  # a zero-width joiner, as in emoji sequences
        ("1234\u00a05678", True),  # a no-break space
        ("1234\x7f5678", False),
        ("1234\x855678", False),
        ("1234\ud8005678", False),  # a lone surrogate
    ],
)
def test_a_password_has_8_to_200_characters_and_no_control_character(password, ok):
    assert secrets_.password_acceptable(password) is ok


async def test_hashing_and_verifying_run_off_the_event_loop(monkeypatch):
    loop_thread = threading.get_ident()
    threads = []
    real = secrets_._scrypt

    def spy(*args):
        threads.append(threading.get_ident())
        return real(*args)

    monkeypatch.setattr(secrets_, "_scrypt", spy)
    stored = await secrets_.hash_password("correct horse battery")
    assert await secrets_.verify_password(stored, "correct horse battery") is True
    assert await secrets_.verify_password(stored, "nope nope nope") is False
    assert await secrets_.verify_password("garbage", "correct horse battery") is False
    assert len(threads) == 3 and loop_thread not in threads
    # The loop stays free while a hash is computed.
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0)

    ticker = asyncio.create_task(tick())
    await secrets_.hash_password("another password")
    ticker.cancel()
    assert ticks > 1

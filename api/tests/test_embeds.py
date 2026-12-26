"""Embed keys and their tokens without a database (spec 088): which origins a key may name,
the derivation of its secret, and every check of a token, one by one and in their order.

The tokens here are made by hand, part by part, so that each test changes exactly one thing.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid
from typing import Any

import pytest
from pydantic import ValidationError

from tabayyun.headers import embed_csp
from tabayyun.services import embeds
from tabayyun.services.admin.errors import InvalidError
from tabayyun.settings import Settings

# Not a secret of anything: the key of the derivation in these tests.
INSTALL = "test-session-secret-0123456789abcdef"
KEY = uuid.UUID("7d2f6c1e-3b4a-4c5d-8e9f-0a1b2c3d4e5f")
OTHER_KEY = uuid.UUID("11111111-2222-4333-8444-555555555555")
SERIES = "0b0e3bb1-2f4c-4f0e-9d0b-0a3b0c1d2e3f"
NOW = 1_800_000_000
DAY = 86_400
NS = 10**9


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def header(**changes: Any) -> dict[str, Any]:
    return {"alg": "HS256", "kid": str(KEY), "typ": "JWT"} | changes


def claims(**changes: Any) -> dict[str, Any]:
    base = {
        "iat": NOW - 10,
        "exp": NOW + 290,
        "aud": "tabayyun-embed",
        "resource": {"type": "series", "id": SERIES},
    }
    merged = base | changes
    return {k: v for k, v in merged.items() if v is not ...}


def token(
    head: dict[str, Any] | bytes | None = None,
    body: dict[str, Any] | bytes | None = None,
    *,
    key: uuid.UUID = KEY,
    install: str = INSTALL,
    digest: str = "sha256",
) -> str:
    """A token over the two parts (objects, or bytes put in as they are), signed with the
    secret of `key`."""
    parts = []
    for part, default in ((head, header()), (body, claims())):
        value = default if part is None else part
        parts.append(b64(value if isinstance(value, bytes) else json.dumps(value).encode()))
    signing_input = ".".join(parts).encode()
    secret = embeds.key_secret(install, key)
    return f"{parts[0]}.{parts[1]}.{b64(hmac.new(secret.encode(), signing_input, digest).digest())}"


def shaped(head: bytes) -> str:
    """Three base64url parts whose first is `head`."""
    return f"{b64(head)}.{b64(b'{}')}.{b64(b'x')}"


def ask(body: dict[str, Any] | bytes, max_seconds: int = 3600) -> embeds.Ask:
    payload = body if isinstance(body, bytes) else json.dumps(body).encode()
    return embeds.read_claims(payload, now_s=NOW, max_seconds=max_seconds)


def reason_of(call: Any) -> str:
    with pytest.raises(embeds.RefusedError) as refused:
        call()
    return refused.value.reason


# Origins


@pytest.mark.parametrize(
    "origin",
    [
        "https://portal.example.com",
        "https://portal.example.com:8443",
        "https://a.b-c.example",
        "https://xn--bcher-kva.example",
        "https://10.0.0.7",
        "https://intranet",
        "https://example.com:1",
        "https://example.com:65535",
        "http://localhost",
        "http://localhost:5173",
        "http://127.0.0.1",
        "http://127.0.0.1:8080",
        "https://" + ".".join(["a" * 63] * 3) + ".example.com",
    ],
)
def test_origins_a_key_may_name(origin):
    assert embeds.valid_origin(origin)
    assert embeds.clean_origins([origin]) == [origin]


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "*",
        "https://*",
        "https://*.example.com",
        "https://example.com/",
        "https://example.com/path",
        "https://example.com?x=1",
        "https://example.com#f",
        "https://user@example.com",
        "https://user:pw@example.com",
        "https://Example.com",
        "HTTPS://example.com",
        "http://example.com",
        "http://localhost.example.com",
        "http://127.0.0.2",
        "http://[::1]",
        "https://[::1]",
        "ftp://example.com",
        "example.com",
        "//example.com",
        "https://",
        "https://example.com:",
        "https://example.com:0",
        "https://example.com:65536",
        "https://example.com:080",
        "https://example.com:99999999",
        "https://-example.com",
        "https://example-.com",
        "https://exa_mple.com",
        "https://example..com",
        "https://example.com.",
        "https://bücher.example",
        "https://example.com https://evil.example",
        "https://example.com; script-src *",
        "https://example.com,https://evil.example",
        "https://example.com'",
        'https://example.com"',
        "'self'",
        "'none'",
        "https://example.com\n",
        "https://example.com\r\nX-Injected: 1",
        "https://example.com\t",
        " https://example.com",
        "https://example.com ",
        "https://example.com\x00",
        "data:text/html,x",
        "javascript:alert(1)",
        "https://" + "a" * 64 + ".example.com",
        "https://" + ".".join(["a" * 50] * 5) + ".example",
        None,
        7,
        ["https://example.com"],
    ],
)
def test_origins_that_are_refused(origin):
    assert not embeds.valid_origin(origin)
    with pytest.raises(InvalidError) as refused:
        embeds.clean_origins([origin])
    assert refused.value.code == "invalid_origin"
    # One bad origin among good ones refuses them all; nothing is dropped silently.
    with pytest.raises(InvalidError):
        embeds.clean_origins(["https://ok.example", origin])
    # And such a value never reaches the header, wherever it came from.
    assert embeds.frame_ancestors([origin]) == "'none'"
    assert embeds.frame_ancestors(["https://ok.example", origin]) == "'none'"


def test_the_list_of_origins():
    assert embeds.clean_origins(["https://b.example", "https://a.example", "https://b.example"]) == [
        "https://b.example",
        "https://a.example",
    ]
    ten = [f"https://h{i}.example" for i in range(10)]
    assert embeds.clean_origins(ten) == ten
    for values, code in (([], "invalid_origin"), ([*ten, "https://h10.example"], "too_many")):
        with pytest.raises(InvalidError) as refused:
            embeds.clean_origins(values)
        assert refused.value.code == code


def test_the_header_is_built_from_checked_origins_only():
    assert embeds.frame_ancestors(["https://a.example", "http://localhost:5173"]) == (
        "https://a.example http://localhost:5173"
    )
    assert embeds.frame_ancestors(None) == "'none'" and embeds.frame_ancestors([]) == "'none'"
    assert embeds.frame_ancestors([f"https://h{i}.example" for i in range(11)]) == "'none'"
    assert embed_csp(embeds.frame_ancestors(["https://a.example"])) == (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors https://a.example; "
        "base-uri 'none'; form-action 'none'"
    )


# The secret


def test_the_secret_is_the_documented_derivation():
    """`base64url(HMAC-SHA256(session secret, "tabayyun-embed-key-v1:" + id))`, written out
    here with the standard library alone."""
    expected = (
        base64.urlsafe_b64encode(
            hmac.new(INSTALL.encode(), f"tabayyun-embed-key-v1:{KEY}".encode(), hashlib.sha256).digest()
        )
        .rstrip(b"=")
        .decode()
    )
    secret = embeds.key_secret(INSTALL, KEY)
    assert secret == expected and len(secret) == 43
    assert embeds.key_secret(INSTALL, KEY) == secret
    assert embeds.key_secret(INSTALL, OTHER_KEY) != secret
    assert embeds.key_secret("another-installs-secret", KEY) != secret
    assert str(KEY) == str(KEY).lower() and "-" in str(KEY)


def test_sign_makes_what_the_checks_accept():
    made = embeds.sign(embeds.key_secret(INSTALL, KEY), header(), claims())
    presented = embeds.read_token(made)
    assert presented.key_id == KEY
    assert embeds.signature_ok(INSTALL, KEY, presented)
    assert embeds.read_claims(presented.payload, now_s=NOW, max_seconds=3600).series_id == uuid.UUID(SERIES)


# The first checks: length, shape, header


def test_a_good_token_is_read():
    presented = embeds.read_token(token())
    assert presented.key_id == KEY and len(presented.signature) == 32
    without_typ = {"alg": "HS256", "kid": str(KEY)}
    assert embeds.read_token(token(without_typ)).key_id == KEY


@pytest.mark.parametrize(
    ("made", "reason"),
    [
        (None, "missing"),
        ("", "missing"),
        ("a.b", "malformed"),
        ("a.b.c.d", "malformed"),
        ("a..c", "malformed"),
        ("a.b.", "malformed"),
        ("a b.c.d", "malformed"),
        ("a+b.c/d.e=", "malformed"),
        ("é.b.c", "malformed"),
        # One character cannot be base64; two with stray bits are not canonical.
        ("a.b.c", "malformed"),
        (shaped(b"[1]"), "malformed"),
        (shaped(b"not json"), "malformed"),
        (shaped(b'"HS256"'), "malformed"),
        (shaped(b'{"alg":"HS256","alg":"none"}'), "malformed"),
        (shaped(b"\xff\xfe"), "malformed"),
    ],
)
def test_a_token_without_the_shape_is_refused(made, reason):
    assert reason_of(lambda: embeds.read_token(made)) == reason


def test_the_length_is_checked_first():
    long = token(body=claims(resource={"type": "series", "id": SERIES, "x": "y" * 2000}))
    assert len(long) > embeds.TOKEN_MAX
    assert reason_of(lambda: embeds.read_token(long)) == "too_long"
    assert reason_of(lambda: embeds.read_token("!" * 5000)) == "too_long"
    # Exactly at the limit it is read on (and refused for what it is).
    assert reason_of(lambda: embeds.read_token("!" * embeds.TOKEN_MAX)) == "malformed"


@pytest.mark.parametrize(
    "alg",
    ["none", "None", "NONE", "HS384", "HS512", "RS256", "ES256", "hs256", "HS256 ", "", None, 256, ["HS256"]],
)
def test_any_other_algorithm_is_refused_before_anything_else(alg):
    """`alg` is compared with the one algorithm before the rest of the header and before
    the other two parts are even decoded: a token with another algorithm and nothing else
    right is refused for its algorithm."""
    assert reason_of(lambda: embeds.read_token(token(header(alg=alg)))) == "algorithm"
    head = b64(json.dumps({"alg": alg, "kid": "not-a-uuid", "crit": ["x"]}).encode())
    assert reason_of(lambda: embeds.read_token(f"{head}.e30.e30")) == "algorithm"
    # Not canonical base64 in the other parts: still the algorithm.
    assert reason_of(lambda: embeds.read_token(f"{head}.e31.e31")) == "algorithm"
    assert reason_of(lambda: embeds.read_token(f"{b64(b'{}')}.e30.e30")) == "algorithm"


def test_an_unsigned_token_is_refused():
    """`alg: none` with an empty signature, as the classic attack sends it."""
    head = b64(json.dumps({"alg": "none", "kid": str(KEY)}).encode())
    body = b64(json.dumps(claims()).encode())
    assert reason_of(lambda: embeds.read_token(f"{head}.{body}.")) == "malformed"
    assert reason_of(lambda: embeds.read_token(f"{head}.{body}.AA")) == "algorithm"
    # Signed with the right secret under another digest: the header says so and is refused;
    # with a header that claims HS256 the signature is simply wrong.
    assert reason_of(lambda: embeds.read_token(token(header(alg="HS384"), digest="sha384"))) == "algorithm"
    lying = embeds.read_token(token(digest="sha384"))
    assert not embeds.signature_ok(INSTALL, KEY, lying)


@pytest.mark.parametrize(
    "changes",
    [
        {"kid": ...},
        {"kid": None},
        {"kid": 7},
        {"kid": ""},
        {"kid": "not-a-uuid"},
        {"kid": str(KEY).upper()},
        {"kid": str(KEY).replace("-", "")},
        {"kid": "{" + str(KEY) + "}"},
        {"kid": f"urn:uuid:{KEY}"},
        {"kid": f" {KEY}"},
        {"kid": f"{KEY}\n"},
        {"typ": "JWS"},
        {"typ": "jwt"},
        {"typ": None},
        {"crit": ["exp"]},
        {"jku": "https://evil.example/keys"},
        {"jwk": {"kty": "oct", "k": "AAAA"}},
        {"x5u": "https://evil.example/cert"},
        {"b64": False},
        {"zip": "DEF"},
    ],
)
def test_a_header_that_is_not_exactly_ours_is_refused(changes):
    head = {k: v for k, v in header(**changes).items() if v is not ...}
    assert reason_of(lambda: embeds.read_token(token(head))) == "header"


# The signature


def test_the_signature_is_of_the_named_key_under_this_installs_secret():
    presented = embeds.read_token(token())
    assert embeds.signature_ok(INSTALL, KEY, presented)
    assert not embeds.signature_ok(INSTALL, OTHER_KEY, presented)
    assert not embeds.signature_ok("another-installs-secret", KEY, presented)
    # Signed by another key of the same install, naming this one.
    forged = embeds.read_token(token(key=OTHER_KEY))
    assert forged.key_id == KEY and not embeds.signature_ok(INSTALL, KEY, forged)


def test_a_changed_payload_keeps_no_signature():
    good = token()
    head, body, signature = good.split(".")
    changed = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    changed["resource"]["id"] = str(OTHER_KEY)
    tampered = f"{head}.{b64(json.dumps(changed).encode())}.{signature}"
    assert not embeds.signature_ok(INSTALL, KEY, embeds.read_token(tampered))
    # One character of the payload, or of the signature.
    flipped = body[:-2] + ("A" if body[-2] != "A" else "B") + body[-1]
    for made in (f"{head}.{flipped}.{signature}", f"{head}.{body}.{signature[:-2]}AA"):
        try:
            presented = embeds.read_token(made)
        except embeds.RefusedError as exc:
            assert exc.reason == "malformed"
        else:
            assert not embeds.signature_ok(INSTALL, KEY, presented)
    # A signature of another length is compared and refused, not an error.
    for raw in (b"", b"x", b"x" * 31, b"x" * 33, b"x" * 64):
        if raw:
            short = embeds.read_token(f"{head}.{body}.{b64(raw)}")
            assert not embeds.signature_ok(INSTALL, KEY, short)


def test_a_signature_with_stray_bits_is_not_the_same_token():
    """Base64 lets the last character of 32 bytes carry two unused bits: a second spelling
    of one signature. Only the canonical one is read."""
    head, body, signature = token().split(".")
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    twin = signature[:-1] + alphabet[alphabet.index(signature[-1]) ^ 1]
    padded = twin + "=" * (-len(twin) % 4)
    assert base64.urlsafe_b64decode(padded) == base64.urlsafe_b64decode(signature + "=")
    assert reason_of(lambda: embeds.read_token(f"{head}.{body}.{twin}")) == "malformed"


def test_no_key_and_no_secret_take_the_same_steps_and_never_pass(monkeypatch):
    """Without a key the secret of the stand-in id is derived and compared all the same, and
    even a token signed with exactly that secret is refused."""
    derived: list[uuid.UUID] = []
    compared: list[int] = []
    real_secret, real_compare = embeds.key_secret, hmac.compare_digest

    def spy_secret(install: str, key_id: uuid.UUID) -> str:
        derived.append(key_id)
        return real_secret(install, key_id)

    def spy_compare(a: bytes, b: bytes) -> bool:
        compared.append(len(a))
        return real_compare(a, b)

    presented = embeds.read_token(token())
    stand_in = embeds.read_token(token(header(kid=str(embeds.STAND_IN_ID)), key=embeds.STAND_IN_ID))
    unkeyed = embeds.read_token(token(install=""))
    monkeypatch.setattr(embeds, "key_secret", spy_secret)
    monkeypatch.setattr(embeds.hmac, "compare_digest", spy_compare)
    assert embeds.signature_ok(INSTALL, KEY, presented) is True
    assert embeds.signature_ok(INSTALL, None, presented) is False
    assert derived == [KEY, embeds.STAND_IN_ID] and compared == [32, 32]
    assert embeds.signature_ok(INSTALL, None, stand_in) is False
    # No session secret: nothing was ever issued, and what is signed with "" is refused.
    for none in (None, ""):
        assert embeds.signature_ok(none, KEY, unkeyed) is False
    assert len(compared) == 5
    # The stand-in is no id a key can get: keys are version-4 uuids.
    assert embeds.STAND_IN_ID.version != 4


def test_the_signature_comes_before_the_claims():
    """A token with a wrong signature and wrong claims has nothing of its payload read: the
    two steps are separate functions, and the first knows no claim."""
    wrong = embeds.read_token(token(body=b"not even json", key=OTHER_KEY))
    assert not embeds.signature_ok(INSTALL, KEY, wrong)
    signed = embeds.read_token(token(body=b"not even json"))
    assert embeds.signature_ok(INSTALL, KEY, signed)
    assert reason_of(lambda: embeds.read_claims(signed.payload, now_s=NOW, max_seconds=3600)) == "claims"


# The claims


def test_the_defaults():
    asked = ask(claims())
    assert asked == embeds.Ask(
        series_id=uuid.UUID(SERIES),
        from_ns=(NOW - 7 * DAY) * NS,
        to_ns=NOW * NS,
        layer="raw",
        findings=False,
        title=True,
        theme="light",
    )
    assert ask(claims(params={})) == asked


def test_every_parameter_is_followed():
    asked = ask(
        claims(params={"days": 30, "layer": "corrected", "findings": True, "title": False, "theme": "dark"})
    )
    assert (asked.from_ns, asked.to_ns) == ((NOW - 30 * DAY) * NS, NOW * NS)
    assert (asked.layer, asked.findings, asked.title, asked.theme) == ("corrected", True, False, "dark")
    window = ask(claims(params={"from": "2026-01-01T00:00:00Z", "to": "2026-01-08T12:30:00.250+03:00"}))
    assert window.from_ns == 1_767_225_600 * NS
    assert window.to_ns == (1_767_225_600 + 7 * DAY + 9 * 3600 + 30 * 60) * NS + 250_000_000
    assert ask(claims(params={"days": 1})).from_ns == (NOW - DAY) * NS
    assert ask(claims(params={"days": 90})).from_ns == (NOW - 90 * DAY) * NS
    year = ask(claims(params={"from": "2025-01-01T00:00:00Z", "to": "2026-01-02T00:00:00Z"}))
    assert year.to_ns - year.from_ns == 366 * DAY * NS


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"exp": ...}, "times"),
        ({"iat": ...}, "times"),
        ({"exp": None}, "times"),
        ({"exp": str(NOW + 100)}, "times"),
        ({"exp": NOW + 100.5}, "times"),
        ({"exp": float(NOW + 100)}, "times"),
        ({"iat": True}, "times"),
        ({"exp": NOW}, "expired"),
        ({"exp": NOW - 1}, "expired"),
        ({"iat": NOW - 7200, "exp": NOW - 3600}, "expired"),
        ({"iat": NOW + 61, "exp": NOW + 120}, "not_yet"),
        ({"iat": NOW + 30, "exp": NOW + 20}, "times"),
        ({"iat": NOW - 10, "exp": NOW + 3591}, "too_long_lived"),
        ({"iat": NOW - 86_400, "exp": NOW + 60}, "too_long_lived"),
        ({"iat": -(10**30), "exp": NOW + 60}, "too_long_lived"),
        ({"exp": 10**30}, "too_long_lived"),
        ({"aud": ...}, "audience"),
        ({"aud": "tabayyun"}, "audience"),
        ({"aud": "TABAYYUN-EMBED"}, "audience"),
        ({"aud": ["tabayyun-embed"]}, "audience"),
        ({"aud": ["tabayyun-embed", "other"]}, "audience"),
        ({"aud": None}, "audience"),
        ({"resource": ...}, "resource"),
        ({"resource": SERIES}, "resource"),
        ({"resource": {"type": "series"}}, "resource"),
        ({"resource": {"id": SERIES}}, "resource"),
        ({"resource": {"type": "dataset", "id": SERIES}}, "resource"),
        ({"resource": {"type": "findings", "id": SERIES}}, "resource"),
        ({"resource": {"type": "overview", "id": SERIES}}, "resource"),
        ({"resource": {"type": "Series", "id": SERIES}}, "resource"),
        ({"resource": {"type": ["series"], "id": SERIES}}, "resource"),
        ({"resource": {"type": "series", "id": SERIES.upper()}}, "resource"),
        ({"resource": {"type": "series", "id": "meter-1"}}, "resource"),
        ({"resource": {"type": "series", "id": [SERIES]}}, "resource"),
        ({"resource": {"type": "series", "id": SERIES, "workspace": "x"}}, "resource"),
        ({"resource": [{"type": "series", "id": SERIES}]}, "resource"),
        ({"params": []}, "params"),
        ({"params": "days=7"}, "params"),
        ({"params": None}, "params"),
        ({"params": {"width": 800}}, "params"),
        ({"params": {"days": 7, "zoom": True}}, "params"),
        ({"params": {"Days": 7}}, "params"),
        ({"params": {"days": 0}}, "params"),
        ({"params": {"days": 91}}, "params"),
        ({"params": {"days": -1}}, "params"),
        ({"params": {"days": "7"}}, "params"),
        ({"params": {"days": 7.0}}, "params"),
        ({"params": {"days": True}}, "params"),
        ({"params": {"days": None}}, "params"),
        ({"params": {"days": 7, "from": "2026-01-01T00:00:00Z", "to": "2026-01-02T00:00:00Z"}}, "params"),
        ({"params": {"from": "2026-01-01T00:00:00Z"}}, "params"),
        ({"params": {"to": "2026-01-01T00:00:00Z"}}, "params"),
        ({"params": {"from": "2026-01-02T00:00:00Z", "to": "2026-01-01T00:00:00Z"}}, "params"),
        ({"params": {"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T00:00:00Z"}}, "params"),
        ({"params": {"from": "2025-01-01T00:00:00Z", "to": "2026-01-02T00:00:01Z"}}, "params"),
        ({"params": {"from": "2026-01-01", "to": "2026-01-02"}}, "params"),
        ({"params": {"from": "2026-01-01T00:00:00", "to": "2026-01-02T00:00:00"}}, "params"),
        ({"params": {"from": "2026-01-01 00:00:00Z", "to": "2026-01-02T00:00:00Z"}}, "params"),
        ({"params": {"from": 1_767_225_600, "to": 1_767_312_000}}, "params"),
        ({"params": {"from": "1767225600000000000", "to": "1767312000000000000"}}, "params"),
        ({"params": {"from": "2026-13-01T00:00:00Z", "to": "2026-01-02T00:00:00Z"}}, "params"),
        ({"params": {"from": "2026-01-01T00:00:00+99:00", "to": "2026-01-02T00:00:00Z"}}, "params"),
        ({"params": {"from": "1969-12-31T00:00:00Z", "to": "1970-01-02T00:00:00Z"}}, "params"),
        ({"params": {"from": "9999-01-01T00:00:00Z", "to": "9999-01-02T00:00:00Z"}}, "params"),
        ({"params": {"layer": "corrected@latest"}}, "params"),
        ({"params": {"layer": "corrected@v1"}}, "params"),
        ({"params": {"layer": "estimated"}}, "params"),
        ({"params": {"layer": None}}, "params"),
        ({"params": {"layer": ["raw"]}}, "params"),
        ({"params": {"findings": "true"}}, "params"),
        ({"params": {"findings": 1}}, "params"),
        ({"params": {"title": 0}}, "params"),
        ({"params": {"title": None}}, "params"),
        ({"params": {"theme": "auto"}}, "params"),
        ({"params": {"theme": "Dark"}}, "params"),
        ({"params": {"theme": ["dark"]}}, "params"),
        # A claim that is not one of ours: nothing in a token is passed over.
        ({"nbf": NOW + 1000}, "claims"),
        ({"iss": "portal"}, "claims"),
        ({"sub": "operator-7"}, "claims"),
        ({"workspace": "other"}, "claims"),
    ],
)
def test_each_claim_is_checked(changes, reason):
    assert reason_of(lambda: ask(claims(**changes))) == reason


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"null",
        b"[]",
        b'"x"',
        b"7",
        b"not json",
        b"\xff",
        b'{"iat":NaN}',
        b'{"exp":Infinity}',
        b'{"aud":"tabayyun-embed","aud":"other"}',
        b'{"exp":1,"exp":99999999999}',
        b"[" * 600 + b"]" * 600,
    ],
)
def test_a_payload_that_is_no_plain_object_is_refused(payload):
    assert reason_of(lambda: ask(payload)) == "claims"


def test_a_repeated_member_is_refused_at_any_depth():
    """Two parsers may disagree on which of two members counts: neither is taken."""
    twice = b'{"iat":%d,"exp":%d,"aud":"tabayyun-embed","resource":{"type":"series","id":"%s","id":"%s"}}' % (
        NOW - 10,
        NOW + 100,
        SERIES.encode(),
        str(OTHER_KEY).encode(),
    )
    assert reason_of(lambda: ask(twice)) == "claims"


def test_the_life_of_a_token():
    """`exp` after now, `iat` at most a minute ahead, and the two at most the maximum apart."""
    assert ask(claims(iat=NOW - 10, exp=NOW + 3590))
    assert ask(claims(iat=NOW + 60, exp=NOW + 120))
    assert ask(claims(iat=NOW - 3599, exp=NOW + 1))
    assert ask(claims(iat=NOW - 30, exp=NOW + 30), max_seconds=60)
    assert reason_of(lambda: ask(claims(iat=NOW - 31, exp=NOW + 30), max_seconds=60)) == "too_long_lived"


def test_the_setting():
    assert Settings(env="test").embed_max_seconds == 3600
    assert Settings(env="test", embed_max_seconds=60).embed_max_seconds == 60
    for value in (59, 3601, 0, -1):
        with pytest.raises(ValidationError):
            Settings(env="test", embed_max_seconds=value)


def test_an_instant_keeps_its_nanoseconds():
    """Nine digits of a fraction are read as given; `fromisoformat` would keep six."""
    base = 1_767_225_600 * 10**9  # 2026-01-01T00:00:00Z
    assert embeds._instant_ns("2026-01-01T00:00:00Z") == base
    assert embeds._instant_ns("2026-01-01T00:00:00.5Z") == base + 500_000_000
    assert embeds._instant_ns("2026-01-01T00:00:00.123456Z") == base + 123_456_000
    assert embeds._instant_ns("2026-01-01T00:00:00.000000100Z") == base + 100
    assert embeds._instant_ns("2026-01-01T00:00:00.000000900Z") == base + 900
    assert embeds._instant_ns("2026-01-01T01:00:00.000000001+01:00") == base + 1
    for bad in ("2026-13-01T00:00:00Z", "2026-01-01T00:00:00.Z", "2026-01-01T00:00:00.0000000001Z", 5):
        with pytest.raises(embeds.RefusedError):
            embeds._instant_ns(bad)

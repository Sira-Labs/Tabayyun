"""Signature Version 4 (spec 092) against the examples AWS publishes.

The key pair is AWS's documented example pair (`AKIDEXAMPLE` and the secret below), from the
IAM User Guide's "Signature Version 4 signing process" and the `aws-sig-v4-test-suite`; it
signs nothing real. The expected canonical-request hash, signing key and signatures are
AWS's published values for these requests, all made at 2015-08-30T12:36:00Z in `us-east-1`.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta, timezone

import pytest

from tabayyun.connectors import aws_sigv4
from tabayyun.connectors.aws_sigv4 import AwsCredentials

# AWS's documented example credentials: not a real key.
EXAMPLE = AwsCredentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
NOW = datetime(2015, 8, 30, 12, 36, tzinfo=UTC)
UNRESERVED = "-._~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def signature(authorization: str) -> str:
    return authorization.rsplit("Signature=", 1)[1]


def test_the_iam_example_step_by_step():
    """ "Create a signed AWS API request": `GET iam.amazonaws.com/?Action=ListUsers&Version=2010-05-08`."""
    headers = {
        "content-type": "application/x-www-form-urlencoded; charset=utf-8",
        "host": "iam.amazonaws.com",
        "x-amz-date": "20150830T123600Z",
    }
    canonical = aws_sigv4.canonical_request("GET", "/", "Action=ListUsers&Version=2010-05-08", headers, b"")
    assert canonical == (
        "GET\n"
        "/\n"
        "Action=ListUsers&Version=2010-05-08\n"
        "content-type:application/x-www-form-urlencoded; charset=utf-8\n"
        "host:iam.amazonaws.com\n"
        "x-amz-date:20150830T123600Z\n"
        "\n"
        "content-type;host;x-amz-date\n"
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )
    digest = "f536975d06c0309214f805bb90ccff089219ecd68b2577efef23edd43b7e1a59"
    assert hashlib.sha256(canonical.encode()).hexdigest() == digest
    assert aws_sigv4.string_to_sign(canonical, NOW, "us-east-1", "iam") == (
        f"AWS4-HMAC-SHA256\n20150830T123600Z\n20150830/us-east-1/iam/aws4_request\n{digest}"
    )
    key = aws_sigv4.signing_key(EXAMPLE.secret_access_key, NOW, "us-east-1", "iam")
    assert key.hex() == "c4afb1cc5771d871763a393e44b703571b55cc28424d1a5e86da6ed3c154a4b9"
    signed = aws_sigv4.sign(
        "GET",
        "iam.amazonaws.com",
        "/",
        "Action=ListUsers&Version=2010-05-08",
        credentials=EXAMPLE,
        region="us-east-1",
        service="iam",
        now=NOW,
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
    )
    assert signed == {
        "X-Amz-Date": "20150830T123600Z",
        "Authorization": (
            "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/iam/aws4_request, "
            "SignedHeaders=content-type;host;x-amz-date, "
            "Signature=5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7"
        ),
    }


# The `aws-sig-v4-test-suite`: host `example.amazonaws.com`, service `service`.
SUITE = [
    ("get-vanilla", "GET", "", {}, b"", "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"),
    (
        "get-vanilla-query-order-key-case",
        "GET",
        "Param2=value2&Param1=value1",
        {},
        b"",
        "b97d918cfa904a5beff61c982a1b6f458b799221646efd99d3219ec94cdf2500",
    ),
    (
        "get-vanilla-empty-query-key",
        "GET",
        "Param1=value1",
        {},
        b"",
        "a67d582fa61cc504c4bae71f336f98b97f1ea3c7a6bfe1b6e45aec72011b9aeb",
    ),
    (
        "get-vanilla-query-unreserved",
        "GET",
        f"{UNRESERVED}={UNRESERVED}",
        {},
        b"",
        "9c3e54bfcdf0b19771a7f523ee5669cdf59bc7cc0884027167c21bb143a40197",
    ),
    (
        "get-vanilla-utf8-query",
        "GET",
        "ሴ=bar",
        {},
        b"",
        "2cdec8eed098649ff3a119c94853b13c643bcf08f8b0a1d91e12c9027818dd04",
    ),
    ("post-vanilla", "POST", "", {}, b"", "5da7c1a2acd57cee7505fc6676e4e544621c30862966e37dddb68e92efbe5d6b"),
    (
        "post-vanilla-query",
        "POST",
        "Param1=value1",
        {},
        b"",
        "28038455d6de14eafc1f9222cf5aa6f1a96197d7deb8263271d420d138af7f11",
    ),
    (
        "post-x-www-form-urlencoded",
        "POST",
        "",
        {"Content-Type": "application/x-www-form-urlencoded"},
        b"Param1=value1",
        "ff11897932ad3f4e8b18135d722051e5ac45fc38421b1da7b9d196a0fe09473a",
    ),
]


@pytest.mark.parametrize(
    ("name", "method", "query", "headers", "body", "expected"), SUITE, ids=[s[0] for s in SUITE]
)
def test_the_test_suites_signatures(name, method, query, headers, body, expected):
    signed = aws_sigv4.sign(
        method,
        "example.amazonaws.com",
        "/",
        query,
        credentials=EXAMPLE,
        region="us-east-1",
        service="service",
        now=NOW,
        headers=headers,
        body=body,
    )
    assert signature(signed["Authorization"]) == expected
    assert "Credential=AKIDEXAMPLE/20150830/us-east-1/service/aws4_request" in signed["Authorization"]


def test_the_utf8_query_is_signed_the_same_encoded_or_not():
    """A query is decoded and encoded again: what `httpx` sends (`%E1%88%B4`) signs as `ሴ` does."""
    raw = aws_sigv4.canonical_query("ሴ=bar")
    assert raw == aws_sigv4.canonical_query("%E1%88%B4=bar") == "%E1%88%B4=bar"


def test_a_query_with_characters_that_need_encoding():
    """An alias with `/`, a space and `%`, a date with `:`, a token with `+`, `/` and `=`, and
    one name twice (the signer's rules; the connector itself sends dates as epoch seconds and
    no name twice)."""
    query = (
        "propertyAlias=%2Fsite%20b%2Ftank%202%2Flevel%20%25&startDate=2026-08-31T23%3A59%3A59Z"
        "&qualities=GOOD&qualities=BAD&nextToken=ab%2Bc%2Fd%3D%3D&timeOrdering=ASCENDING"
    )
    assert aws_sigv4.canonical_query(query) == (
        "nextToken=ab%2Bc%2Fd%3D%3D&propertyAlias=%2Fsite%20b%2Ftank%202%2Flevel%20%25"
        "&qualities=BAD&qualities=GOOD&startDate=2026-08-31T23%3A59%3A59Z&timeOrdering=ASCENDING"
    )
    # The same query as a browser would write it: `+` is a plus, not a space, and stays one.
    assert aws_sigv4.canonical_query("a=b+c&a=b c&z=~-._&k") == "a=b%20c&a=b%2Bc&k=&z=~-._"
    assert aws_sigv4.canonical_query("") == ""


def test_canonical_headers_are_lower_case_trimmed_and_sorted():
    lines, names = aws_sigv4.canonical_headers(
        {"X-Amz-Date": "20150830T123600Z", "Host": " example.amazonaws.com ", "My-Header": "a   b  c"}
    )
    assert lines == "host:example.amazonaws.com\nmy-header:a b c\nx-amz-date:20150830T123600Z\n"
    assert names == "host;my-header;x-amz-date"


def test_the_canonical_uri_is_the_sent_path_encoded_once_more():
    assert aws_sigv4.canonical_uri("/") == "/"
    assert aws_sigv4.canonical_uri("/properties/history") == "/properties/history"
    assert aws_sigv4.canonical_uri("/timeseries/") == "/timeseries/"
    assert aws_sigv4.canonical_uri("/a%20b/c") == "/a%2520b/c"
    for bad in ("", "relative", "/a/../b", "/a/./b", "/a//b", "/a b", "/ሴ"):
        with pytest.raises(ValueError, match="path must"):
            aws_sigv4.canonical_uri(bad)


def test_a_session_token_is_sent_and_signed():
    plain = aws_sigv4.sign(
        "GET",
        "example.amazonaws.com",
        "/",
        "",
        credentials=EXAMPLE,
        region="us-east-1",
        service="service",
        now=NOW,
    )
    temporary = AwsCredentials(EXAMPLE.access_key_id, EXAMPLE.secret_access_key, "fixture-only-session-token")
    signed = aws_sigv4.sign(
        "GET",
        "example.amazonaws.com",
        "/",
        "",
        credentials=temporary,
        region="us-east-1",
        service="service",
        now=NOW,
    )
    assert signed["X-Amz-Security-Token"] == "fixture-only-session-token"
    assert "SignedHeaders=host;x-amz-date;x-amz-security-token," in signed["Authorization"]
    assert signature(signed["Authorization"]) != signature(plain["Authorization"])
    other = AwsCredentials(EXAMPLE.access_key_id, EXAMPLE.secret_access_key, "another-session-token")
    again = aws_sigv4.sign(
        "GET",
        "example.amazonaws.com",
        "/",
        "",
        credentials=other,
        region="us-east-1",
        service="service",
        now=NOW,
    )
    assert signature(again["Authorization"]) != signature(signed["Authorization"])


def test_the_time_is_signed_in_utc_and_the_scope_follows_it():
    berlin = NOW.astimezone(timezone(timedelta(hours=2)))
    a = aws_sigv4.sign(
        "GET",
        "example.amazonaws.com",
        "/",
        "",
        credentials=EXAMPLE,
        region="us-east-1",
        service="service",
        now=berlin,
    )
    assert signature(a["Authorization"]) == SUITE[0][5] and a["X-Amz-Date"] == "20150830T123600Z"
    late = datetime(2015, 8, 30, 23, 59, 59, tzinfo=timezone(timedelta(hours=-1)))
    b = aws_sigv4.sign(
        "GET",
        "example.amazonaws.com",
        "/",
        "",
        credentials=EXAMPLE,
        region="eu-central-1",
        service="iotsitewise",
        now=late,
    )
    assert b["X-Amz-Date"] == "20150831T005959Z"
    assert "Credential=AKIDEXAMPLE/20150831/eu-central-1/iotsitewise/aws4_request" in b["Authorization"]


def test_the_secret_stays_out_of_repr():
    text = repr(AwsCredentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "token-value"))
    assert "wJalr" not in text and "token-value" not in text

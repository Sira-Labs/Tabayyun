"""The size limit on request bodies, the upload's stored name, and prod's missing API docs
(spec 051)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from tabayyun.body_limit import (
    MAX_BODY_BYTES,
    MAX_UPLOAD_BODY_BYTES,
    TOO_LARGE,
    UPLOAD_FRAMING_BYTES,
    limit_for,
)
from tabayyun.headers import API_HEADERS
from tabayyun.main import create_app
from tabayyun.services.runs import (
    MAX_CONTENT_TYPE_CHARS,
    MAX_FILENAME_CHARS,
    MAX_UPLOAD_BYTES,
    stored_content_type,
    stored_filename,
)
from tabayyun.settings import Settings

CSV = b"ts,value\n2026-01-01T00:00:00Z,1\n2026-01-01T00:01:00Z,2\n2026-01-01T00:02:00Z,3\n"


@pytest.fixture
def app():
    """The app in test mode: dev auth, no database needed by the routes used here."""
    return create_app(Settings(env="test"))


def client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Tabayyun-Request": "1"}
    )


async def chunks(total: int, size: int = 256 * 1024) -> AsyncIterator[bytes]:
    """`total` bytes in pieces, sent without a Content-Length (chunked)."""
    sent = 0
    while sent < total:
        piece = min(size, total - sent)
        yield b"x" * piece
        sent += piece


def test_the_upload_routes_get_the_upload_limit_and_everything_else_the_small_one():
    assert limit_for("POST", "/api/runs") == MAX_UPLOAD_BODY_BYTES
    assert limit_for("POST", "/api/checks/run") == MAX_UPLOAD_BODY_BYTES
    assert limit_for("POST", "/api/checks/run/") == MAX_UPLOAD_BODY_BYTES
    assert limit_for("PUT", "/api/runs") == MAX_BODY_BYTES
    assert limit_for("POST", "/api/suites/yaml") == MAX_BODY_BYTES
    assert limit_for("POST", "/api/auth/backchannel-logout") == MAX_BODY_BYTES
    # The file's own limit fits inside its request's, and the small one holds a suite's YAML.
    assert MAX_UPLOAD_BODY_BYTES == MAX_UPLOAD_BYTES + UPLOAD_FRAMING_BYTES
    assert MAX_BODY_BYTES >= 4 * 256 * 1024


async def test_a_declared_body_over_the_limit_is_413_before_it_is_read(app):
    """The answer comes from the declared length alone: the body is never asked for."""
    asked = False

    async def body() -> AsyncIterator[bytes]:
        nonlocal asked
        asked = True
        yield b"{}"

    async with client(app) as c:
        r = await c.post(
            "/api/suites/yaml",
            content=body(),
            headers={"Content-Type": "application/json", "Content-Length": str(MAX_BODY_BYTES + 1)},
        )
    assert r.status_code == 413 and r.json() == {"detail": TOO_LARGE}
    assert not asked
    for name, value in API_HEADERS.items():
        assert r.headers[name] == value


async def test_an_upload_declared_over_its_limit_is_413(app):
    async with client(app) as c:
        r = await c.post(
            "/api/checks/run",
            content=b"",
            headers={
                "Content-Type": "multipart/form-data; boundary=x",
                "Content-Length": str(MAX_UPLOAD_BODY_BYTES + 1),
            },
        )
    assert r.status_code == 413 and r.json() == {"detail": TOO_LARGE}


async def test_a_chunked_json_body_is_cut_off_at_the_limit(app):
    """No Content-Length: the read that crosses the limit answers 413, and one byte less
    reaches the route's own validation."""
    async with client(app) as c:
        over = await c.post(
            "/api/suites/yaml",
            content=chunks(MAX_BODY_BYTES + 1),
            headers={"Content-Type": "application/json"},
        )
        within = await c.post(
            "/api/suites/yaml", content=chunks(MAX_BODY_BYTES), headers={"Content-Type": "application/json"}
        )
    assert over.status_code == 413 and over.json() == {"detail": TOO_LARGE}
    assert within.status_code == 422  # two mebibytes of "x" are not JSON


async def test_a_chunked_multipart_upload_is_cut_off_at_the_limit(app):
    """The multipart parser stops with the 413 instead of spooling the rest to disk."""
    head = b'--x\r\nContent-Disposition: form-data; name="file"; filename="big.csv"\r\n\r\n'

    async def body() -> AsyncIterator[bytes]:
        yield head
        async for piece in chunks(MAX_UPLOAD_BODY_BYTES, size=4 * 1024 * 1024):
            yield piece
        yield b"\r\n--x--\r\n"

    async with client(app) as c:
        r = await c.post(
            "/api/checks/run", content=body(), headers={"Content-Type": "multipart/form-data; boundary=x"}
        )
    assert r.status_code == 413 and r.json() == {"detail": TOO_LARGE}


async def test_a_body_within_the_limit_passes_and_a_bad_length_is_400(app):
    async with client(app) as c:
        ok = await c.post("/api/checks/run", files={"file": ("ok.csv", CSV, "text/csv")})
        bad = await c.post(
            "/api/checks/run", content=b"", headers={"Content-Type": "text/plain", "Content-Length": "-5"}
        )
    assert ok.status_code == 200, ok.text
    assert bad.status_code == 400 and bad.json() == {"detail": "invalid_content_length"}


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        ("flow.csv", "flow.csv"),
        (None, "upload.csv"),
        ("", "upload.csv"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\a\\flow.csv", "flow.csv"),
        ("dir/", "upload.csv"),
        ("..", "upload.csv"),
        ("a\r\nb\x00.csv", "ab.csv"),
        ("  spaced name.csv ", "spaced name.csv"),
        ("ö" * 300 + ".csv", "ö" * MAX_FILENAME_CHARS),
    ],
)
def test_an_upload_is_stored_under_a_plain_name(given, stored):
    assert stored_filename(given) == stored


def test_the_stored_content_type_is_short_and_printable():
    assert stored_content_type("text/csv") == "text/csv"
    assert stored_content_type(None) is None
    assert stored_content_type("\r\n") is None
    assert stored_content_type("text/csv\r\nX: y") == "text/csvX: y"
    assert len(stored_content_type("a" * 1000) or "") == MAX_CONTENT_TYPE_CHARS


def prod_settings() -> Settings:
    return Settings(
        env="prod",
        session_secret="s" * 40,
        database_url="postgresql+psycopg://app:a-long-password-of-the-app@db.internal:5432/tabayyun",
        public_url="https://tabayyun.example.org",
        oidc_issuer="https://id.example.org/realms/tabayyun",
        oidc_client_secret="c" * 40,
        admin_email="owner@example.org",
    )


async def test_prod_serves_neither_the_docs_nor_the_schema():
    app = create_app(prod_settings())
    async with client(app) as c:
        for path in ("/api/openapi.json", "/api/docs", "/api/redoc"):
            r = await c.get(path)
            assert r.status_code == 404, path
    # The schema is still built on request by code (the tests that walk every route use it).
    assert "/api/version" in app.openapi()["paths"]


async def test_dev_keeps_the_docs_and_the_schema(app):
    async with client(app) as c:
        assert (await c.get("/api/openapi.json")).status_code == 200
        assert (await c.get("/api/docs")).status_code == 200

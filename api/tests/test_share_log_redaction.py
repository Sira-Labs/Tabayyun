"""A share link's token is in the path of its door (spec 040): the logs that name a request's
path, uvicorn's access log among them, name it without the token (no database)."""

from __future__ import annotations

import json
import logging

import pytest
import structlog
from httpx import ASGITransport, AsyncClient
from uvicorn.logging import AccessFormatter

from logs_support import configured
from tabayyun.body_limit import MAX_BODY_BYTES
from tabayyun.headers import ACCESS_LOGGER, REDACTED, ShareTokenLogFilter, loggable_path, redact_access_log
from tabayyun.main import create_app
from tabayyun.settings import Settings
from tenancy import app_settings

TOKEN = "Zm9vYmFyYmF6cXV4Zm9vYmFyYmF6cXV4Zm9vYmFyYmF6cQ"
ISSUE = "0b0e3bb1-2f4c-4f0e-9d0b-0a3b0c1d2e3f"


@pytest.mark.parametrize(
    ("path", "logged"),
    [
        (f"/api/share/{TOKEN}", f"/api/share/{REDACTED}"),
        (f"/api/share/{TOKEN}/series", f"/api/share/{REDACTED}/series"),
        (f"/api/share/{TOKEN}/chart?from=1&to=2", f"/api/share/{REDACTED}/chart?from=1&to=2"),
        (f"/api/share/{TOKEN}?x={TOKEN[:5]}", f"/api/share/{REDACTED}?x={TOKEN[:5]}"),
        # The routes of a report share (spec 049): the issue's id stays, the token goes.
        (f"/api/share/{TOKEN}/report", f"/api/share/{REDACTED}/report"),
        (f"/api/share/{TOKEN}/report/issues/{ISSUE}", f"/api/share/{REDACTED}/report/issues/{ISSUE}"),
        (
            f"/api/share/{TOKEN}/report/issues/{ISSUE}/report.pdf",
            f"/api/share/{REDACTED}/report/issues/{ISSUE}/report.pdf",
        ),
        (
            f"/api/share/{TOKEN}/report/issues/{ISSUE}/series.csv?x=1",
            f"/api/share/{REDACTED}/report/issues/{ISSUE}/series.csv?x=1",
        ),
        # A token put where an issue's id belongs names no link: only the door's own is one.
        (
            f"/api/share/{TOKEN}/report/issues/{TOKEN[::-1]}",
            f"/api/share/{REDACTED}/report/issues/{TOKEN[::-1]}",
        ),
        # The frame of an embedded chart (spec 088): its token is the query, which goes whole.
        (f"/api/embed/frame?token={TOKEN}", "/api/embed/frame"),
        (f"/api/embed/frame?x=1&token={TOKEN}&y={TOKEN}", "/api/embed/frame"),
        (f"/api/embed/frame?{TOKEN}", "/api/embed/frame"),
        (f"/api/embed/other?token={TOKEN}", "/api/embed/other"),
        ("/api/embed/frame", None),
        # The keys are managed by id, as everything else.
        ("/api/embed-keys/0b0e3bb1-2f4c-4f0e-9d0b-0a3b0c1d2e3f?x=1", None),
        ("/api/share/", f"/api/share/{REDACTED}"),
        ("/api/share/short", f"/api/share/{REDACTED}"),
        # Other routes carry no token: the grant door and the management API name ids.
        ("/api/shared/0b0e3bb1-2f4c-4f0e-9d0b-0a3b0c1d2e3f/series", None),
        (f"/api/shared/0b0e3bb1-2f4c-4f0e-9d0b-0a3b0c1d2e3f/report/issues/{ISSUE}/report.pdf", None),
        (f"/api/reports/{ISSUE}/issues/{ISSUE}/report.pdf", None),
        ("/api/shares/0b0e3bb1-2f4c-4f0e-9d0b-0a3b0c1d2e3f", None),
        ("/api/shares", None),
        ("/api/series/abc/chart", None),
        ("/healthz", None),
        ("", None),
    ],
)
def test_loggable_path(path, logged):
    assert loggable_path(path) == (path if logged is None else logged)
    assert TOKEN not in loggable_path(path)


def test_the_access_log_names_the_link_door_without_its_token():
    record = logging.LogRecord(
        ACCESS_LOGGER,
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("203.0.113.7:4711", "GET", f"/api/share/{TOKEN}/chart?width_px=800", "1.1", 200),
        None,
    )
    assert ShareTokenLogFilter().filter(record) is True
    line = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False).format(
        record
    )
    assert line == f'203.0.113.7:4711 - "GET /api/share/{REDACTED}/chart?width_px=800 HTTP/1.1" 200 OK'
    assert TOKEN not in line and TOKEN not in record.getMessage()
    # A download through the door is logged the same way.
    download = logging.LogRecord(
        ACCESS_LOGGER,
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("203.0.113.7:4711", "GET", f"/api/share/{TOKEN}/report/issues/{ISSUE}/report.pdf", "1.1", 200),
        None,
    )
    assert ShareTokenLogFilter().filter(download) is True
    assert TOKEN not in download.getMessage()
    assert f"/api/share/{REDACTED}/report/issues/{ISSUE}/report.pdf" in download.getMessage()
    # Records of another shape pass untouched.
    for args in (None, ({"a": 1},), ("x", 2), ()):
        other = logging.LogRecord("x", logging.INFO, __file__, 1, "message", args, None)
        before = other.args
        assert ShareTokenLogFilter().filter(other) is True and other.args == before


def test_the_access_log_names_the_embed_frame_without_its_query():
    """uvicorn's access line holds the path with its query string; the token of an embedded
    chart (spec 088) is there. The line names the path alone."""
    record = logging.LogRecord(
        ACCESS_LOGGER,
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("203.0.113.7:4711", "GET", f"/api/embed/frame?token={TOKEN}&theme=dark", "1.1", 200),
        None,
    )
    assert ShareTokenLogFilter().filter(record) is True
    line = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False).format(
        record
    )
    assert line == '203.0.113.7:4711 - "GET /api/embed/frame HTTP/1.1" 200 OK'
    assert TOKEN not in line and TOKEN not in record.getMessage() and "token" not in line


def test_create_app_installs_the_filter_once(caplog):
    logger = logging.getLogger(ACCESS_LOGGER)
    for existing in [f for f in logger.filters if isinstance(f, ShareTokenLogFilter)]:
        logger.removeFilter(existing)
    for _ in range(2):
        create_app(app_settings("postgresql+psycopg://u:p@localhost/x"))
        redact_access_log()
    assert [type(f) for f in logger.filters].count(ShareTokenLogFilter) == 1
    with caplog.at_level(logging.INFO, logger=ACCESS_LOGGER):
        logger.info('%s - "%s %s HTTP/%s" %d', "203.0.113.7:1", "GET", f"/api/share/{TOKEN}", "1.1", 404)
    assert TOKEN not in caplog.text and f"/api/share/{REDACTED}" in caplog.text


# Spec 055: the same scenarios as the lines are written, in both formats. What a client
# sends to prove who it is never reaches a line: the token in the path, a link's password, a
# session cookie, an `Authorization` header, the query string.
PASSWORD = "correct horse battery staple"
COOKIE = "c2Vzc2lvbi1jb29raWUtdmFsdWUtMDEyMzQ1Njc4OQ"
BEARER = "ZXlKaGJHY2lPaUpTVXpJMU5pSjkuc2VjcmV0"
QUERY_SECRET = "cXVlcnktc2VjcmV0LXZhbHVl"
SECRETS = (TOKEN, PASSWORD, COOKIE, BEARER, QUERY_SECRET)
SENT = {
    "X-Tabayyun-Share-Password": PASSWORD,
    "Cookie": f"__Host-tby_session={COOKIE}",
    "Authorization": f"Bearer {BEARER}",
}


async def _requests_through_the_link_door(app) -> None:
    """Requests whose path holds a token and that the api logs for more than their access
    line: refused by the CSRF guard, refused as too large (declared and chunked), not found."""
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test", headers=SENT) as c:
        door = f"/api/share/{TOKEN}"
        assert (await c.get(f"{door}/nothing-here?key={QUERY_SECRET}")).status_code == 404
        assert (
            await c.post(f"{door}/unlock?key={QUERY_SECRET}", json={"password": PASSWORD})
        ).status_code == 403
        csrf = {"X-Tabayyun-Request": "1"}
        big = b"x" * (MAX_BODY_BYTES + 1)
        assert (await c.post(f"{door}/report/issues/{ISSUE}", content=big, headers=csrf)).status_code == 413

        async def chunked():
            yield big

        await c.post(f"{door}/nothing-here", content=chunked(), headers=csrf)
        # uvicorn's own access line for the same request, should a server still write one.
        logging.getLogger(ACCESS_LOGGER).info(
            '%s - "%s %s HTTP/%s" %d', "203.0.113.7:1", "GET", f"{door}/chart?key={QUERY_SECRET}", "1.1", 200
        )


@pytest.mark.parametrize("fmt", ["json", "console"])
async def test_no_written_line_holds_a_secret_in_either_format(fmt, capsys):
    with configured(fmt):
        app = create_app(Settings(env="test", log_format=fmt))
        capsys.readouterr()
        await _requests_through_the_link_door(app)
        out = capsys.readouterr().out
    for secret in SECRETS:
        assert secret not in out, secret
    # The lines are there, and name the door without its token.
    assert out.count("http.request") == 4 and out.count("request.too_large") >= 1
    assert out.count("auth.rejected") == 1 and "csrf_header" in out
    assert out.count(f"/api/share/{REDACTED}") >= 6
    # uvicorn's access line is not written a second time by the api.
    assert "203.0.113.7" not in out
    if fmt == "json":
        lines = [json.loads(line) for line in out.splitlines()]
        assert all(set(line) >= {"timestamp", "level", "event", "logger", "service"} for line in lines)
        paths = {line["path"] for line in lines if "path" in line}
        assert paths == {
            f"/api/share/{REDACTED}/nothing-here",
            f"/api/share/{REDACTED}/unlock",
            f"/api/share/{REDACTED}/report/issues/{ISSUE}",
        }
        # No line has a field for a header, a cookie or a query string at all.
        keys = {key for line in lines for key in line}
        assert not keys & {"headers", "cookie", "cookies", "authorization", "query", "password", "body"}


@pytest.mark.parametrize("fmt", ["json", "console"])
async def test_the_structured_events_of_those_scenarios_hold_no_secret(fmt):
    with configured(fmt):
        app = create_app(Settings(env="test", log_format=fmt))
        with structlog.testing.capture_logs() as events:
            await _requests_through_the_link_door(app)
    assert len([e for e in events if e["event"] == "http.request"]) == 4
    for secret in SECRETS:
        assert secret not in str(events), secret


# Spec 087: a request with `Authorization: Bearer` is an API token's, and the token is looked
# up before the route runs. Here there may be no database at all: the lookup then fails, the
# answer is a 500 and the error is logged with its traceback. Whatever happens, the token is
# in no line. (With a database, `tests/db/test_api_tokens.py` reads the lines of a token
# that is issued, used, refused and revoked.)
API_TOKEN = "tby_c2VjcmV0_c2VjcmV0LXBhcnQtb2YtYS1mYWtlLXRva2VuLTAxMjM0NQ"
API_SECRET_PART = API_TOKEN[13:]


async def _requests_with_an_api_token(app) -> list[int]:
    """Requests that reach the token's lookup: routes open to tokens, closed to them and
    without any caller, a safe and an unsafe method."""
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    headers = {"Authorization": f"Bearer {API_TOKEN}", "X-Tabayyun-Request": "1"}
    statuses = []
    async with AsyncClient(transport=transport, base_url="http://test", headers=headers) as c:
        for method, path in (
            ("GET", f"/api/runs?key={QUERY_SECRET}"),
            ("POST", "/api/datasets"),
            ("GET", "/api/auth/me"),
            ("GET", "/api/version"),
            ("GET", f"/api/share/{TOKEN}"),
        ):
            statuses.append((await c.request(method, path)).status_code)
    return statuses


@pytest.mark.parametrize("fmt", ["json", "console"])
async def test_no_written_line_holds_an_api_token_in_either_format(fmt, capsys):
    with configured(fmt):
        app = create_app(Settings(env="test", log_format=fmt, session_secret="not-a-secret-of-any-install"))
        capsys.readouterr()
        statuses = await _requests_with_an_api_token(app)
        out = capsys.readouterr().out
    # The token is unknown (401) where a database answers, and the lookup fails without one.
    assert set(statuses) <= {401, 500} and len(set(statuses)) == 1, statuses
    for secret in (API_TOKEN, API_SECRET_PART, "Bearer", TOKEN, QUERY_SECRET):
        assert secret not in out, secret[:6]
    assert out.count("http.request") == 5
    if fmt == "json":
        lines = [json.loads(line) for line in out.splitlines()]
        keys = {key for line in lines for key in line}
        assert not keys & {"headers", "cookie", "cookies", "authorization", "query", "password", "body"}
        assert {line["status"] for line in lines if line["event"] == "http.request"} == set(statuses)


@pytest.mark.parametrize("fmt", ["json", "console"])
async def test_the_structured_events_of_an_api_token_hold_no_secret(fmt):
    with configured(fmt):
        app = create_app(Settings(env="test", log_format=fmt, session_secret="not-a-secret-of-any-install"))
        with structlog.testing.capture_logs() as events:
            await _requests_with_an_api_token(app)
    assert len([e for e in events if e["event"] == "http.request"]) == 5
    for secret in (API_TOKEN, API_SECRET_PART, "Bearer"):
        assert secret not in str(events), secret[:6]

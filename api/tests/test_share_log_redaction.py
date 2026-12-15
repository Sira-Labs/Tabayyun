"""A share link's token is in the path of its door (spec 040): the logs that name a request's
path, uvicorn's access log among them, name it without the token (no database)."""

from __future__ import annotations

import logging

import pytest
from uvicorn.logging import AccessFormatter

from tabayyun.headers import ACCESS_LOGGER, REDACTED, ShareTokenLogFilter, loggable_path, redact_access_log
from tabayyun.main import create_app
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

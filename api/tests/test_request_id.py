"""The id of a request and its access line (spec 055): the header in and out for every kind
of answer, one `http.request` per request, a share link's path masked, health at `debug`
(no database: the routes used here answer without one)."""

from __future__ import annotations

import logging
import uuid

import pytest
import structlog
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from structlog.testing import capture_logs

from logs_support import configured, json_lines
from tabayyun.headers import API_HEADERS, REDACTED
from tabayyun.limits import RateLimitedError
from tabayyun.main import create_app
from tabayyun.settings import Settings

TOKEN = "Zm9vYmFyYmF6cXV4Zm9vYmFyYmF6cXV4Zm9vYmFyYmF6cQ"
GIVEN = "1f3a9c2e-7b1d-4c8e-9f00-aa11bb22cc33"
log = structlog.get_logger("tabayyun.tests.request_id")


def make_app(**settings: str):
    """The app in test mode with routes that answer each status without a database."""
    app = create_app(Settings(env="test", **settings))

    @app.get("/t/ok")
    async def ok() -> dict[str, str | None]:
        log.info("route.ran")
        return {"bound": structlog.contextvars.get_contextvars().get("request_id")}

    @app.get("/t/number/{n}")
    async def number(n: int) -> dict[str, int]:
        return {"n": n}

    @app.get("/t/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    @app.get("/t/limited")
    async def limited() -> None:
        raise RateLimitedError("auth.login", 30, html=False)

    @app.get("/t/limited-page")
    async def limited_page() -> None:
        raise RateLimitedError("auth.login", 30, html=True)

    @app.get("/t/gone")
    async def gone() -> None:
        raise HTTPException(status_code=410, detail="gone")

    return app


def client(app, **headers: str) -> AsyncClient:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    return AsyncClient(transport=transport, base_url="http://test", headers=headers)


def access_lines(events: list[dict]) -> list[dict]:
    return [event for event in events if event["event"] == "http.request"]


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/t/ok", 200),
        ("GET", "/api/nothing-here", 404),
        ("GET", "/t/number/x", 422),
        ("GET", "/t/boom", 500),
        ("GET", "/t/limited", 429),
        ("GET", "/t/limited-page", 429),
        ("GET", "/t/gone", 410),
        ("POST", "/t/ok", 403),  # the CSRF guard, a middleware inside this one
        ("PUT", "/t/ok", 403),
        ("GET", "/healthz", 200),
    ],
)
async def test_the_id_is_returned_on_every_answer(method, path, status):
    app = make_app()
    async with client(app) as c:
        made = await c.request(method, path)
        taken = await c.request(method, path, headers={"X-Request-ID": GIVEN})
    assert (made.status_code, taken.status_code) == (status, status)
    assert uuid.UUID(made.headers["x-request-id"]).version == 4
    assert taken.headers["x-request-id"] == GIVEN
    assert made.headers.get_list("x-request-id") == [made.headers["x-request-id"]]
    for name, value in API_HEADERS.items():
        assert taken.headers[name] == value


async def test_a_500_names_the_id_in_its_body_and_nothing_of_the_error():
    app = make_app()
    async with client(app) as c:
        r = await c.get("/t/boom", headers={"X-Request-ID": GIVEN})
        other = await c.get("/t/boom")
    assert r.status_code == 500
    assert r.json() == {"detail": "Internal Server Error", "request_id": GIVEN}
    assert other.json()["request_id"] == other.headers["x-request-id"] != GIVEN
    assert "boom" not in r.text and "RuntimeError" not in r.text


@pytest.mark.parametrize(
    "sent",
    [
        "short",
        "A" * 65,
        "has space in it",
        "<script>alert(1)</script>",
        "evil\r\nSet-Cookie: x=1",
        'quote"and;semicolon',
        "id:with:colons",
        "",
    ],
)
async def test_a_malformed_id_is_replaced_never_echoed(sent):
    app = make_app()
    # Sent as raw bytes: a client library would refuse some of these, an attacker's does not.
    scope_headers = [(b"x-request-id", sent.encode("latin-1"))]
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        request = c.build_request("GET", "/t/ok", headers=scope_headers)
        assert scope_headers[0] in request.headers.raw
        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as events:
            r = await c.send(request)
    returned = r.headers["x-request-id"]
    assert returned != sent and uuid.UUID(returned).version == 4
    assert r.json() == {"bound": returned}
    assert sent == "" or all(sent not in str(event) for event in events)
    assert {event["request_id"] for event in events} == {returned}


async def test_one_access_line_per_request_with_the_id_on_every_line_of_it():
    app = make_app()
    async with client(app) as c:
        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as events:
            first = await c.get("/t/ok?secret=query-value", headers={"X-Request-ID": GIVEN})
            second = await c.get("/t/number/x")
    assert first.json() == {"bound": GIVEN}
    ran, one, two = events
    assert (ran["event"], ran["request_id"]) == ("route.ran", GIVEN)
    assert one == {
        "event": "http.request",
        "log_level": "info",
        "request_id": GIVEN,
        "method": "GET",
        "path": "/t/ok",
        "status": 200,
        "duration_ms": one["duration_ms"],
    }
    assert isinstance(one["duration_ms"], float) and 0 <= one["duration_ms"] < 5000
    # The query string is never logged; the second request has an id of its own.
    assert "query-value" not in str(events)
    assert (two["path"], two["status"], two["request_id"]) == (
        "/t/number/x",
        422,
        second.headers["x-request-id"],
    )
    # Nothing of a request is left bound once it is answered.
    assert structlog.contextvars.get_contextvars() == {}


async def test_an_unhandled_error_is_one_access_line_with_500_and_keeps_the_id_for_the_traceback():
    app = make_app()
    async with client(app) as c:
        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as events:
            r = await c.get("/t/boom", headers={"X-Request-ID": GIVEN})
        [line] = access_lines(events)
        assert (line["status"], line["request_id"], line["path"]) == (500, GIVEN, "/t/boom")
        # The server logs the traceback after the middleware has returned: the id is still
        # bound for that line, and the next request starts clean.
        assert structlog.contextvars.get_contextvars() == {"request_id": GIVEN}
        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as events:
            ok = await c.get("/t/ok")
    assert r.status_code == 500
    assert {event["request_id"] for event in events} == {ok.headers["x-request-id"]}
    assert structlog.contextvars.get_contextvars() == {}


@pytest.mark.parametrize(
    ("path", "logged"),
    [
        (f"/api/share/{TOKEN}/nothing-here", f"/api/share/{REDACTED}/nothing-here"),
        (f"/api/share/{TOKEN}/report/issues/x/nothing", f"/api/share/{REDACTED}/report/issues/x/nothing"),
    ],
)
async def test_the_access_line_masks_a_share_links_token(path, logged):
    app = make_app()
    async with client(app) as c:
        with capture_logs() as events:
            r = await c.get(f"{path}?width_px=800")
    assert r.status_code == 404
    [line] = access_lines(events)
    assert line["path"] == logged and TOKEN not in str(events)


async def test_health_checks_are_logged_at_debug():
    app = make_app()
    async with client(app) as c:
        with capture_logs() as events:
            assert (await c.get("/healthz")).status_code == 200
            assert (await c.get("/api/version")).status_code == 200
    health, version = access_lines(events)
    assert (health["path"], health["log_level"]) == ("/healthz", "debug")
    assert (version["path"], version["log_level"]) == ("/api/version", "info")


async def test_the_lines_of_a_request_as_they_are_written(capsys):
    """End to end in the `json` format: the route's own line, the access line and the
    server's line for an unhandled error all parse, and carry the request's id."""
    with configured("json"):
        app = make_app(log_format="json", commit="c0ffee1")
        capsys.readouterr()
        async with client(app) as c:
            await c.get("/t/ok", headers={"X-Request-ID": GIVEN})
            await c.get("/healthz")
            await c.get("/t/boom", headers={"X-Request-ID": "boom-request-1"})
            # What uvicorn does with the exception Starlette raises on, in the same task.
            logging.getLogger("uvicorn.error").error(
                "Exception in ASGI application\n", exc_info=RuntimeError("boom")
            )
        # The health probe's own warning when no database is reachable is not this test's:
        # what it shows is that the probe has no access line at `info`.
        lines = [line for line in json_lines(capsys) if line["logger"] != "tabayyun.db"]
    assert [(line["event"], line.get("request_id")) for line in lines] == [
        ("route.ran", GIVEN),
        ("http.request", GIVEN),
        ("http.request", "boom-request-1"),
        ("Exception in ASGI application\n", "boom-request-1"),
    ]
    assert all((line["service"], line["commit"]) == ("api", "c0ffee1") for line in lines)
    assert "RuntimeError: boom" in lines[3]["exception"]
    assert (lines[1]["status"], lines[2]["status"]) == (200, 500)


async def test_the_app_configures_the_format_of_its_settings(capsys, monkeypatch):
    for name in ("TABAYYUN_LOG_FORMAT", "TABAYYUN_LOG_LEVEL"):
        monkeypatch.delenv(name, raising=False)
    with configured("console"):
        app = make_app(log_format="json", log_level="debug")
        capsys.readouterr()
        async with client(app) as c:
            await c.get("/healthz")
        lines = json_lines(capsys)
        assert [(line["event"], line["level"]) for line in lines if line["event"] == "http.request"] == [
            ("http.request", "debug")
        ]
        # Without the setting a test (or a developer's) app writes the console format.
        make_app()
        log.info("console.line")
        out = capsys.readouterr().out
        assert "console.line" in out and not out.lstrip().startswith("{")

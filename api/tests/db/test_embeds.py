"""Embedded charts end to end (spec 088, ADR-0035): the api against the test database as the
app login, so row-level security, the grants and the lookup function of migration 0042 apply.
An admin makes keys through the API; frames are asked for by a client that is nobody, on an
app in oidc mode, with tokens signed here as a customer's server would.

No assertion message here holds a token or a secret: where a value could be one, the message
names a label or a status only.
"""

from __future__ import annotations

import json
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError
from structlog.testing import capture_logs

from admin_support import ADAM, ALICE, BOB, MIA, NED, ORG_B, WORKSPACE_B
from db.test_api_tokens import NOT_ALLOWED, account, bearer, issue
from db.test_auth_flow import PUBLIC, auth_settings, browser, sign_in, sql
from db.test_rate_limits import T0, Clock, clocked
from fake_idp import FakeIdp
from logs_support import configured
from tabayyun.db.models import DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID
from tabayyun.main import create_app
from tabayyun.routers import embeds as embeds_router
from tabayyun.services import embed_chart, embeds
from tabayyun.services.cache import CacheError
from tenancy import app_settings

SECRET = "test-session-secret-0123456789abcdef"
ORIGINS = ["https://portal.example.com", "https://ops.example.com:8443"]
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
FRAME = "/api/embed/frame"
PAGE = embed_chart.refusal_page()
NONE = "'none'"
HOUR = timedelta(hours=1)
NS = 10**9


def csp(ancestors: str) -> str:
    return (
        f"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors {ancestors}; "
        "base-uri 'none'; form-action 'none'"
    )


# The instant the `lab` fixture holds the frame's clock at, so that two frames of one test
# draw the same window; without it, the wall clock.
_frozen: datetime | None = None


def instant() -> datetime:
    return _frozen or datetime.now(UTC)


def this_hour() -> datetime:
    return instant().replace(minute=0, second=0, microsecond=0)


def recent_csv(hours: int = 10 * 24) -> bytes:
    """One value an hour up to the last full hour; the hours 30 to 35 before it are
    estimated, and the hours 60 to 71 before it are missing."""
    end = this_hour()
    rows = ["ts,value,quality"]
    for back in range(hours, 0, -1):
        if 60 <= back < 72:
            continue
        quality = "estimated" if 30 <= back < 36 else "good"
        rows.append(f"{(end - back * HOUR).isoformat()},{50 + back % 13},{quality}")
    return ("\n".join(rows) + "\n").encode()


def claims(series: str, **changes: Any) -> dict[str, Any]:
    now = int(instant().timestamp())
    base = {
        "iat": now - 5,
        "exp": now + 300,
        "aud": "tabayyun-embed",
        "resource": {"type": "series", "id": series},
    }
    return {k: v for k, v in (base | changes).items() if v is not ...}


def signed(key: dict[str, Any], body: dict[str, Any], **header: Any) -> str:
    """A token as the customer's server makes it: HS256 with the key's secret."""
    return embeds.sign(key["secret"], {"alg": "HS256", "kid": key["id"], "typ": "JWT"} | header, body)


def polylines(page: str, kind: str | None = None) -> list[list[str]]:
    """The points of each line of the chart, optionally of one class."""
    found = re.findall(r'<polyline class="(\w+)" points="([^"]*)"', page)
    return [points.split() for cls, points in found if kind is None or cls == kind]


def assert_frame_headers(r: Any, ancestors: str) -> None:
    """What every answer of the route carries, refusals included."""
    assert r.headers["content-security-policy"] == csp(ancestors)
    assert r.headers.get_list("content-security-policy") == [csp(ancestors)]
    assert "x-frame-options" not in r.headers
    assert r.headers["cross-origin-resource-policy"] == "cross-origin"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-robots-tag"] == "noindex"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "set-cookie" not in r.headers and "access-control-allow-origin" not in r.headers


def assert_refused(r: Any, ancestors: str = NONE) -> None:
    """The one refusal: 404, the fixed page, nothing else."""
    assert r.status_code == 404
    assert r.headers["content-type"] == "text/html; charset=utf-8"
    assert r.text == PAGE
    assert_frame_headers(r, ancestors)


class Lab:
    """The default workspace with a series that has recent rows, its owner's client, and a
    client that is nobody on an app in oidc mode (no rate limits unless asked for)."""

    def __init__(
        self, env: Any, alice: AsyncClient, anon: AsyncClient, anon_app: Any, cache: str, db_url: str
    ) -> None:
        self.env, self.alice, self.anon, self.anon_app, self.cache = env, alice, anon, anon_app, cache
        self.db_url = db_url
        self.series = ""

    async def upload(self, name: str, csv: bytes, client: AsyncClient | None = None) -> str:
        c = client or self.alice
        r = await c.post(
            "/api/runs",
            files={"file": ("f.csv", csv, "text/csv")},
            data={"series_id": name, "quality_col": "quality"},
        )
        assert r.status_code == 202, r.text
        run = (await c.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded", run
        sid = str(run["series"][0]["id"])
        self.env.sql("DELETE FROM findings WHERE series_id = :s", s=sid)
        return sid

    async def key(
        self, name: str = "portal", origins: list[str] | None = None, client: AsyncClient | None = None
    ) -> dict[str, Any]:
        """A new key; the returned object holds its secret under `secret`."""
        r = await (client or self.alice).post(
            "/api/embed-keys", json={"name": name, "origins": ORIGINS if origins is None else origins}
        )
        assert r.status_code == 201, r.status_code
        return dict(r.json())

    async def frame(self, token: str | None, client: AsyncClient | None = None, **kwargs: Any) -> Any:
        params = kwargs.pop("params", {}) | ({} if token is None else {"token": token})
        return await (client or self.anon).get(FRAME, params=params, **kwargs)

    async def show(self, key: dict[str, Any], **params: Any) -> str:
        """The page of the lab's series with `params`; it must be served."""
        body = claims(self.series, **({"params": params} if params else {}))
        r = await self.frame(signed(key, body))
        assert r.status_code == 200, (r.status_code, params)
        assert_frame_headers(r, " ".join(key["origins"]))
        return str(r.text)

    def finding(
        self, start: datetime, end: datetime, *, status: str = "open", check: str = "tby.gap"
    ) -> None:
        self.env.sql(
            "INSERT INTO findings (org_id, workspace_id, id, series_id, check_id, dimension, severity, "
            "window_start, window_end, summary, status) VALUES (:org, :ws, gen_random_uuid(), :series, "
            ":check, 'completeness', 'high', :start, :end, 'x', :status)",
            org=DEFAULT_ORG_ID,
            ws=DEFAULT_WORKSPACE_ID,
            series=self.series,
            check=check,
            start=start,
            end=end,
            status=status,
        )

    def bare_series(self, name: str, *, org: uuid.UUID, workspace: uuid.UUID) -> str:
        """A series written as the owner, without data."""
        sid = str(uuid.uuid4())
        self.env.sql(
            "INSERT INTO sources (org_id, workspace_id, id, type, name) VALUES (:o, :w, :i, 'upload', :n)",
            o=org,
            w=workspace,
            i=sid,
            n=f"src-{name}",
        )
        self.env.sql(
            "INSERT INTO series (org_id, workspace_id, id, source_id, external_id, name) "
            "VALUES (:o, :w, :i, :i, :n, :n)",
            o=org,
            w=workspace,
            i=sid,
            n=name,
        )
        return sid

    def app(self, **settings: Any) -> Any:
        """Another app in oidc mode on the same cache; rate limits are on unless switched off."""
        app = oidc_app(self.db_url, self.cache, **settings)
        self.env.apps.append(app)
        return app


def oidc_app(db_url: str, cache: str, **settings: Any) -> Any:
    """An app as production runs it: without a session cookie nobody is signed in."""
    app = create_app(auth_settings(db_url, cache_url=cache, **settings), oidc=FakeIdp().client())
    assert app.state.settings.resolved_auth_mode == "oidc"
    return app


def nobody(app: Any, **headers: str) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url=PUBLIC, headers=headers)


@pytest.fixture
async def lab(admin_env, db_url, tmp_path, monkeypatch):
    # One instant for the test's data, its tokens and the frame: a `days` window is then the
    # same in every frame, whatever second the request is made in.
    monkeypatch.setattr(sys.modules[__name__], "_frozen", datetime.now(UTC).replace(microsecond=0))
    monkeypatch.setattr(embeds_router, "_now", instant)
    cache = str(tmp_path)
    anon_app = oidc_app(db_url, cache, rate_limits=False)
    admin_env.apps.append(anon_app)
    async with (
        admin_env.client(ALICE, cache_url=cache, session_secret=SECRET, rate_limits=False) as alice,
        nobody(anon_app) as anon,
    ):
        lab = Lab(admin_env, alice, anon, anon_app, cache, db_url)
        lab.series = await lab.upload("feeder", recent_csv())
        yield lab


# The frame


async def test_a_signed_token_shows_the_chart_and_nothing_else_changes_it(lab):
    key = await lab.key()
    assert len(key["secret"]) == 43 and key["secret"] == embeds.key_secret(SECRET, uuid.UUID(key["id"]))
    token = signed(key, claims(lab.series))
    r = await lab.frame(token)
    assert r.status_code == 200 and r.headers["content-type"] == "text/html; charset=utf-8"
    assert_frame_headers(r, "https://portal.example.com https://ops.example.com:8443")
    page = r.text
    assert page.startswith("<!doctype html>") and page.count("<svg") == 1
    for needle in ("<script", "<img", "<link", "<iframe", "<a ", "href", "src=", "url(", "@import", "http"):
        assert needle not in page.lower(), needle
    assert "feeder" in page and embed_chart.NO_DATA not in page
    # The default is the last seven days: the gap of twelve hours breaks the line once, and
    # the estimated hours are their own stretch in the estimate colour.
    assert len(polylines(page)) >= 3 and len(polylines(page, "est")) == 1
    assert 150 <= sum(len(line) for line in polylines(page)) <= 7 * 24 + 4
    # Nothing in the URL but the token decides what is shown.
    extra = {
        "days": "1",
        "layer": "corrected",
        "theme": "dark",
        "title": "false",
        "findings": "true",
        "series": str(uuid.uuid4()),
        "resource": "x",
        "from": "2020-01-01T00:00:00Z",
        "width_px": "4000",
    }
    assert (await lab.frame(token, params=extra)).text == page
    # A session, a cookie or a workspace header make no difference: the reader is nobody.
    assert (await lab.frame(token, client=lab.alice)).text == page
    r = await lab.frame(token, headers={"Cookie": "__Host-tby_session=x", "X-Tabayyun-Workspace": str(WS2)})
    assert r.status_code == 200 and r.text == page
    # The token opens nothing else.
    for path in ("/api/series", f"/api/series/{lab.series}", "/api/embed-keys", "/api/auth/me"):
        r = await lab.anon.get(path, params={"token": token})
        assert r.status_code == 401, path
    r = await lab.anon.get(f"/api/series/{lab.series}/chart", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
    assert (await lab.anon.get(f"/api/share/{token}")).status_code == 404
    # Only GET: nothing can be sent to the frame.
    assert (await lab.anon.post(FRAME, params={"token": token})).status_code in (403, 405)


async def test_the_chart_follows_each_parameter(lab):
    key = await lab.key()
    week = await lab.show(key)
    assert week == await lab.show(key, days=7)
    # days
    day = await lab.show(key, days=1)
    assert 20 <= sum(len(line) for line in polylines(day)) <= 25 and not polylines(day, "est")
    assert len(polylines(await lab.show(key, days=90))) >= 3
    # from/to: a window before the gap, and one without any row.
    end = this_hour()
    window = {"from": (end - 120 * HOUR).isoformat(), "to": (end - 96 * HOUR).isoformat()}
    assert window["from"].endswith("+00:00")
    exact = await lab.show(key, **window)
    assert [len(line) for line in polylines(exact)] == [24]
    empty = await lab.show(key, **{"from": "2020-01-01T00:00:00Z", "to": "2020-02-01T00:00:00Z"})
    assert embed_chart.NO_DATA in empty and not polylines(empty) and "2020-01-" in empty
    # layer: raw stays raw after a correction is approved; corrected shows it.
    start, stop = end - 20 * HOUR, end - 10 * HOUR
    masked = await lab.alice.post(
        f"/api/series/{lab.series}/corrections",
        json={
            "method": "mask",
            "from": str(int(start.timestamp()) * NS),
            "to": str(int(stop.timestamp()) * NS),
            "reason": "t",
        },
    )
    assert masked.status_code == 201, masked.text
    assert (await lab.alice.post(f"/api/corrections/{masked.json()['id']}/approve")).status_code == 200
    two_days = {"from": (end - 48 * HOUR).isoformat(), "to": end.isoformat()}
    raw = await lab.show(key, **two_days)
    assert raw == await lab.show(key, layer="raw", **two_days)
    corrected = await lab.show(key, layer="corrected", **two_days)
    assert polylines(corrected) != polylines(raw)
    assert sum(len(line) for line in polylines(corrected)) < sum(len(line) for line in polylines(raw))
    # findings: open ones in the window are bands, and only when asked for.
    lab.finding(end - 50 * HOUR, end - 40 * HOUR, check="tby.gap")
    lab.finding(end - 30 * HOUR, end - 29 * HOUR, check="tby.<flat>&line")
    lab.finding(end - 20 * HOUR, end - 19 * HOUR, status="resolved", check="tby.resolved")
    lab.finding(end - 400 * HOUR, end - 399 * HOUR, check="tby.outside")
    assert "<title>tby" not in week and "open finding" not in week
    marked = await lab.show(key, findings=True)
    assert sorted(re.findall(r"<title>(tby[^<]*)</title>", marked)) == [
        "tby.&lt;flat&gt;&amp;line",
        "tby.gap",
    ]
    assert "open finding" in marked and "tby.resolved" not in marked and "tby.outside" not in marked
    assert "open finding" not in await lab.show(key, findings=False)
    # title
    untitled = await lab.show(key, title=False)
    assert 'class="title"' in week and 'class="title"' not in untitled
    # theme
    dark = await lab.show(key, theme="dark")
    assert embed_chart.PALETTES["dark"]["line"] in dark and embed_chart.PALETTES["dark"]["line"] not in week
    assert polylines(dark) == polylines(week)
    assert await lab.show(key, theme="light") == week


async def test_what_the_workspace_named_is_text_in_the_page(lab):
    """A series whose name and unit are markup shows them as text; the page stays inert."""
    hostile = '</svg></title><script>alert(1)</script><img src=x onerror="alert(2)">&'
    r = await lab.alice.patch(f"/api/series/{lab.series}", json={"name": hostile, "unit": '"><script>'})
    assert r.status_code == 200, r.text
    key = await lab.key()
    lab.finding(this_hour() - 5 * HOUR, this_hour() - 4 * HOUR, check="</title><script>x</script>")
    for params in ({}, {"title": False}, {"findings": True}):
        page = await lab.show(key, **params)
        assert "<script" not in page and "<img" not in page and 'onerror="' not in page
        assert "&lt;script&gt;" in page
        tags = set(re.findall(r"<([a-zA-Z][a-zA-Z0-9]*)", page))
        assert tags <= {
            "html", "head", "meta", "title", "style", "body", "svg", "rect", "text", "line", "polyline",
            "circle",
        }  # fmt: skip


async def test_every_refusal_is_the_same_page(lab):
    """The acceptance list, and more: each is 404 with the fixed page and its headers; a
    token whose `kid` names a live key may be framed by that key's origins, any other by
    nobody. The log names the reason and, for a live key, the key."""
    key = await lab.key()
    other = await lab.key("other", ["https://other.example"])
    revoked = await lab.key("revoked", ["https://gone.example"])
    assert (await lab.alice.delete(f"/api/embed-keys/{revoked['id']}")).status_code == 204
    lab.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'second')", i=WS2, o=DEFAULT_ORG_ID
    )
    elsewhere = lab.bare_series("elsewhere", org=DEFAULT_ORG_ID, workspace=WS2)
    foreign = lab.bare_series("foreign", org=ORG_B, workspace=WORKSPACE_B)
    now = int(instant().timestamp())
    good = signed(key, claims(lab.series))
    head, body, signature = good.split(".")
    assert (await lab.frame(good)).status_code == 200
    mine = " ".join(ORIGINS)

    def with_alg(alg: str) -> str:
        made = signed(key, claims(lab.series), alg=alg)
        return made if alg != "none" else made.rsplit(".", 1)[0] + ".AA"

    unknown = {"id": str(uuid.uuid4()), "secret": key["secret"]}
    tampered_body = signed(key, claims(lab.series, params={"days": 90})).split(".")[1]
    one_character = body[:-3] + ("A" if body[-3] != "A" else "B") + body[-2:]
    cases: dict[str, tuple[str | None, str, str]] = {
        # label: (token, frame-ancestors, the log's reason)
        "changed payload, old signature": (f"{head}.{tampered_body}.{signature}", mine, "signature"),
        "one changed character": (f"{head}.{one_character}.{signature}", mine, "signature"),
        "signed by another key": (
            signed({**key, "secret": other["secret"]}, claims(lab.series)),
            mine,
            "signature",
        ),
        "another key's token for this kid": (
            embeds.sign(other["secret"], {"alg": "HS256", "kid": key["id"]}, claims(lab.series)),
            mine,
            "signature",
        ),
        "alg none": (with_alg("none"), NONE, "algorithm"),
        "alg HS384": (with_alg("HS384"), NONE, "algorithm"),
        "alg RS256": (with_alg("RS256"), NONE, "algorithm"),
        "no exp": (signed(key, claims(lab.series, exp=...)), mine, "times"),
        "no iat": (signed(key, claims(lab.series, iat=...)), mine, "times"),
        "expired": (signed(key, claims(lab.series, iat=now - 600, exp=now - 1)), mine, "expired"),
        "lives too long": (signed(key, claims(lab.series, iat=now, exp=now + 3601)), mine, "too_long_lived"),
        "iat in the future": (signed(key, claims(lab.series, iat=now + 600, exp=now + 900)), mine, "not_yet"),
        "wrong aud": (signed(key, claims(lab.series, aud="another-app")), mine, "audience"),
        "no aud": (signed(key, claims(lab.series, aud=...)), mine, "audience"),
        "unknown parameter": (signed(key, claims(lab.series, params={"width": 2000})), mine, "params"),
        "days and from": (
            signed(key, claims(lab.series, params={"days": 1, "from": "2026-01-01T00:00:00Z"})),
            mine,
            "params",
        ),
        "another resource type": (
            signed(key, claims(lab.series, resource={"type": "overview", "id": lab.series})),
            mine,
            "resource",
        ),
        "unknown claim": (signed(key, claims(lab.series, nbf=now + 1000)), mine, "claims"),
        "series of another workspace": (signed(key, claims(elsewhere)), mine, "series"),
        "series of another org": (signed(key, claims(foreign)), mine, "series"),
        "series that does not exist": (signed(key, claims(str(uuid.uuid4()))), mine, "series"),
        "revoked key": (signed(revoked, claims(lab.series)), NONE, "revoked"),
        "unknown key": (signed(unknown, claims(lab.series)), NONE, "unknown_key"),
        "too long": (
            signed(key, claims(lab.series, params={"days": 7}) | {"aud": "tabayyun-embed" + " " * 2000}),
            NONE,
            "too_long",
        ),
        "no token": (None, NONE, "missing"),
        "empty": ("", NONE, "missing"),
        "not a token": ("not-a-token", NONE, "malformed"),
        "two parts": (f"{head}.{body}", NONE, "malformed"),
        "an API token's shape": ("tby_abcdefgh_" + "a" * 43, NONE, "malformed"),
    }
    answers = set()
    for label, (token, ancestors, reason) in cases.items():
        with capture_logs() as logs:
            r = await lab.frame(token)
        assert r.status_code == 404 and r.text == PAGE, label
        assert_refused(r, ancestors)
        answers.add((r.status_code, r.text, r.headers["content-type"]))
        [line] = [e for e in logs if e["event"] == "embed.refused"]
        assert line["reason"] == reason, label
        assert line["key_id"] == (key["id"] if ancestors == mine else None), label
        assert not [e for e in logs if e["event"] == "embed.viewed"], label
        assert token is None or len(token) < 8 or token not in str(logs), label
    assert len(answers) == 1
    # The token given twice is none, whichever of the two is good.
    r = await lab.anon.get(f"{FRAME}?token={good}&token={good}")
    assert_refused(r)
    # A good token on an install with another session secret: every key's secret is another.
    stranger = lab.app(session_secret="another-installs-session-secret-0123", rate_limits=False)
    async with nobody(stranger) as c:
        with capture_logs() as logs:
            r = await c.get(FRAME, params={"token": good})
        assert_refused(r, mine)
        assert [e["reason"] for e in logs if e["event"] == "embed.refused"] == ["signature"]
    # After all of it the good token still shows its chart.
    assert (await lab.frame(good)).status_code == 200
    assert lab.env.scalar("SELECT count(*) FROM embed_keys WHERE revoked_at IS NULL") == 2


async def test_a_key_shows_its_own_workspace_only(lab):
    """Two orgs, each with a key and a series: each key shows its own and refuses the
    other's, although both are signed correctly."""
    async with lab.env.client(BOB, org=ORG_B, cache_url=lab.cache, session_secret=SECRET) as bob:
        theirs = await lab.upload("theirs", recent_csv(48), client=bob)
        key_b = await lab.key("b", ["https://b.example"], client=bob)
    key_a = await lab.key()
    assert lab.env.sql("SELECT org_id, workspace_id FROM embed_keys WHERE id = :i", i=key_b["id"]) == [
        (ORG_B, WORKSPACE_B)
    ]
    assert (await lab.frame(signed(key_a, claims(lab.series)))).status_code == 200
    r = await lab.frame(signed(key_b, claims(theirs)))
    assert r.status_code == 200 and "theirs" in r.text
    assert_frame_headers(r, "https://b.example")
    assert_refused(await lab.frame(signed(key_a, claims(theirs))), " ".join(ORIGINS))
    assert_refused(await lab.frame(signed(key_b, claims(lab.series))), "https://b.example")
    # A key's id under the other key's secret is a wrong signature.
    crossed = embeds.sign(key_b["secret"], {"alg": "HS256", "kid": key_a["id"]}, claims(lab.series))
    assert_refused(await lab.frame(crossed), " ".join(ORIGINS))
    # Org B's admin sees and manages its own keys only.
    async with lab.env.client(BOB, org=ORG_B, session_secret=SECRET) as bob:
        assert [k["id"] for k in (await bob.get("/api/embed-keys")).json()["items"]] == [key_b["id"]]
        assert (await bob.patch(f"/api/embed-keys/{key_a['id']}", json={"name": "x"})).status_code == 404
        assert (await bob.delete(f"/api/embed-keys/{key_a['id']}")).status_code == 404
    assert (await lab.frame(signed(key_a, claims(lab.series)))).status_code == 200


async def test_revoking_and_changing_take_effect_on_the_next_request(lab):
    key = await lab.key()
    token = signed(key, claims(lab.series))
    assert_frame_headers(await lab.frame(token), " ".join(ORIGINS))
    r = await lab.alice.patch(f"/api/embed-keys/{key['id']}", json={"origins": ["http://localhost:5173"]})
    assert r.status_code == 200 and r.json()["origins"] == ["http://localhost:5173"]
    served = await lab.frame(token)
    assert served.status_code == 200
    assert_frame_headers(served, "http://localhost:5173")
    # A refusal that names the key follows at once too.
    assert_refused(await lab.frame(signed(key, claims(lab.series, aud="x"))), "http://localhost:5173")
    assert (await lab.alice.delete(f"/api/embed-keys/{key['id']}")).status_code == 204
    assert_refused(await lab.frame(token))
    # A new key of the same name is another key: the old token stays refused.
    again = await lab.key()
    assert again["id"] != key["id"] and again["secret"] != key["secret"]
    assert_refused(await lab.frame(token))
    assert (await lab.frame(signed(again, claims(lab.series)))).status_code == 200


async def test_last_used_is_written_at_most_once_in_five_minutes(lab):
    key = await lab.key()
    token = signed(key, claims(lab.series))
    used = "SELECT last_used_at FROM embed_keys WHERE id = :i"
    assert lab.env.scalar(used, i=key["id"]) is None
    # A refusal is no use of the key.
    assert_refused(await lab.frame(signed(key, claims(str(uuid.uuid4())))), " ".join(ORIGINS))
    assert lab.env.scalar(used, i=key["id"]) is None
    assert (await lab.frame(token)).status_code == 200
    first = lab.env.scalar(used, i=key["id"])
    assert first is not None
    assert (await lab.frame(token)).status_code == 200
    assert lab.env.scalar(used, i=key["id"]) == first
    lab.env.sql(
        "UPDATE embed_keys SET last_used_at = now() - interval '6 minutes' WHERE id = :i", i=key["id"]
    )
    assert (await lab.frame(token)).status_code == 200
    assert lab.env.scalar(used, i=key["id"]) > first - timedelta(seconds=1)
    assert lab.env.scalar("SELECT last_used_at > now() - interval '1 minute' FROM embed_keys") is True
    listed = (await lab.alice.get("/api/embed-keys")).json()["items"]
    assert listed[0]["last_used_at"] is not None
    # Views are logged, not audited.
    assert not [e for e in lab.env.events() if "view" in e.action]


async def test_frames_are_limited_per_address_and_per_key(lab):
    key = await lab.key()
    token = signed(
        key, claims(lab.series, params={"from": "2020-01-01T00:00:00Z", "to": "2020-01-02T00:00:00Z"})
    )
    app = clocked(lab.app())
    mine = " ".join(ORIGINS)
    async with nobody(app) as c:
        for i in range(120):
            assert (await c.get(FRAME, params={"token": token})).status_code == 200, i
        refused = await c.get(FRAME, params={"token": token})
        assert refused.status_code == 429 and refused.headers["retry-after"] == "30"
        assert refused.text == PAGE and refused.headers["content-type"] == "text/html; charset=utf-8"
        # The address's limit is hit before anything of the token is read: nobody may frame it.
        assert_frame_headers(refused, NONE)
        # Another address has its own count; the key's count goes across addresses.
        for n in range(4):
            for i in range(120):
                r = await c.get(FRAME, params={"token": token}, headers={"X-Real-IP": f"203.0.113.{n}"})
                assert r.status_code == 200, (n, i)
        over = await c.get(FRAME, params={"token": token}, headers={"X-Real-IP": "203.0.113.9"})
        assert over.status_code == 429 and over.headers["retry-after"] == "30" and over.text == PAGE
        # The key's limit is hit by a token that was verified: its origins may frame the page.
        assert_frame_headers(over, mine)
        # Another key is not held back by this one's count.
        second = await lab.key("second")
        r = await c.get(
            FRAME, params={"token": signed(second, claims(lab.series))}, headers={"X-Real-IP": "203.0.113.9"}
        )
        assert r.status_code == 200
        # The next minute everything is open again.
        app.state.clock.now = T0 + timedelta(seconds=30)
        assert (await c.get(FRAME, params={"token": token})).status_code == 200


async def test_refused_tokens_are_limited_per_address(lab):
    """Thirty refusals a minute; after them the address gets 429 whatever it presents, a
    good token included, until the minute ends. Frames that are served count for nothing."""
    key = await lab.key()
    good = signed(
        key, claims(lab.series, params={"from": "2020-01-01T00:00:00Z", "to": "2020-01-02T00:00:00Z"})
    )
    bad = signed(key, claims(lab.series, aud="x"))
    clock = Clock()
    app = clocked(lab.app(), clock)
    async with nobody(app) as c:
        for _ in range(40):
            assert (await c.get(FRAME, params={"token": good})).status_code == 200
        for i in range(30):
            presented = (bad, "garbage", None, good + "x")[i % 4]
            r = await c.get(FRAME, params={} if presented is None else {"token": presented})
            assert r.status_code == 404, i
        for presented in (bad, "garbage", good):
            r = await c.get(FRAME, params={"token": presented})
            assert r.status_code == 429 and r.text == PAGE and r.headers["retry-after"] == "30"
            assert_frame_headers(r, NONE)
        # Another address is not held back, and the next minute this one is not either.
        r = await c.get(FRAME, params={"token": good}, headers={"X-Real-IP": "203.0.113.7"})
        assert r.status_code == 200
        clock.now = T0 + timedelta(seconds=31)
        assert (await c.get(FRAME, params={"token": good})).status_code == 200
    # No counter's key holds a token.
    keys = [row[0] for row in lab.env.sql("SELECT key FROM rate_limits WHERE bucket LIKE 'embed.%'")]
    assert keys and all(len(k) <= 45 for k in keys)
    buckets = {row[0] for row in lab.env.sql("SELECT bucket FROM rate_limits WHERE bucket LIKE 'embed.%'")}
    assert buckets == {"embed.view", "embed.key", "embed.refused"}


async def test_a_store_that_cannot_be_read_is_503_with_the_fixed_page(lab, monkeypatch):
    key = await lab.key()
    token = signed(key, claims(lab.series))

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise CacheError("s3://bucket-name at host.internal: connection refused")

    monkeypatch.setattr(lab.anon_app.state.run_cache, "read_series", broken)
    with capture_logs() as logs:
        r = await lab.frame(token)
    assert r.status_code == 503 and r.text == PAGE and "host.internal" not in r.text
    assert_frame_headers(r, " ".join(ORIGINS))
    assert [e["event"] for e in logs if e["event"].startswith("embed.")] == ["embed.cache_read_failed"]


async def test_a_window_with_more_rows_than_a_chart_may_read_is_refused(lab):
    key = await lab.key()
    small = lab.app(rate_limits=False, chart_max_rows=50)
    async with nobody(small) as c:
        with capture_logs() as logs:
            r = await c.get(FRAME, params={"token": signed(key, claims(lab.series))})
        assert_refused(r, " ".join(ORIGINS))
        assert [e["reason"] for e in logs if e["event"] == "embed.refused"] == ["window_too_large"]
        r = await c.get(FRAME, params={"token": signed(key, claims(lab.series, params={"days": 1}))})
        assert r.status_code == 200


async def test_the_longest_life_is_a_setting(lab):
    key = await lab.key()
    now = int(instant().timestamp())
    minute = signed(key, claims(lab.series, iat=now, exp=now + 60))
    two = signed(key, claims(lab.series, iat=now, exp=now + 120))
    hour = signed(key, claims(lab.series, iat=now, exp=now + 3600))
    assert (await lab.frame(hour)).status_code == 200
    short = lab.app(rate_limits=False, embed_max_seconds=60)
    async with nobody(short) as c:
        assert (await c.get(FRAME, params={"token": minute})).status_code == 200
        for token in (two, hour):
            assert_refused(await c.get(FRAME, params={"token": token}), " ".join(ORIGINS))


# The keys


async def test_the_management_api(lab):
    """Keys through the API: the shapes, every error code, the limits, the audit events."""
    c = lab.alice
    assert (await c.get("/api/embed-keys")).json() == {"items": []}
    made = await lab.key("  ops   portal ", ["https://b.example", "https://a.example", "https://b.example"])
    assert set(made) == {"id", "name", "origins", "created_at", "last_used_at", "revoked_at", "secret"}
    assert (made["name"], made["origins"], made["last_used_at"], made["revoked_at"]) == (
        "ops portal",
        ["https://b.example", "https://a.example"],
        None,
        None,
    )
    listed = (await c.get("/api/embed-keys")).json()["items"]
    assert listed == [{k: v for k, v in made.items() if k != "secret"}]
    keys, one = "/api/embed-keys", f"/api/embed-keys/{made['id']}"

    async def refused(method: str, path: str, body: dict[str, Any], code: str, status: int = 422) -> None:
        r = await c.request(method, path, json=body)
        assert (r.status_code, r.json()) == (status, {"detail": code}), (method, path, code)

    ok = ["https://ok.example"]
    await refused("POST", keys, {"name": "ops portal", "origins": ok}, "name_taken")
    await refused("POST", keys, {"name": "   ", "origins": ok}, "invalid_name")
    await refused("POST", keys, {"name": "x" * 101, "origins": ok}, "invalid_name")
    await refused("PATCH", one, {"name": " "}, "invalid_name")
    for bad in (
        "https://*.example.com",
        "*",
        "http://example.com",
        "https://example.com/",
        "https://example.com/app",
        "https://Example.com",
        "https://user@example.com",
        "https://example.com; script-src *",
        "https://a.example https://b.example",
        "https://a.example,https://b.example",
        "https://example.com'",
        'https://example.com"',
        "https://example.com\r\nX-Injected: 1",
        "'self'",
        "",
    ):
        await refused("POST", keys, {"name": "n", "origins": [bad]}, "invalid_origin")
        await refused("POST", keys, {"name": "n", "origins": [*ok, bad]}, "invalid_origin")
        await refused("PATCH", one, {"origins": [bad]}, "invalid_origin")
    await refused("POST", keys, {"name": "n", "origins": []}, "invalid_origin")
    await refused("PATCH", one, {"origins": []}, "invalid_origin")
    eleven = [f"https://h{i}.example" for i in range(11)]
    await refused("POST", keys, {"name": "n", "origins": eleven}, "too_many")
    await refused("PATCH", one, {"origins": eleven}, "too_many")
    assert (await c.post(keys, json={"name": "n"})).status_code == 422
    assert (await c.post(keys, json={"name": "n", "origins": "https://ok.example"})).status_code == 422
    for path in (f"{keys}/{uuid.uuid4()}", f"{keys}/not-an-id"):
        await refused("PATCH", path, {"name": "x"}, "not found", 404)
        assert (await c.delete(path)).status_code == 404
    assert (await c.get(one)).status_code == 405

    # Rename and origins; a patch that changes nothing writes no event.
    r = await c.patch(one, json={"name": "portal", "origins": [*eleven[:10]]})
    assert r.status_code == 200 and "secret" not in r.json()
    assert (r.json()["name"], r.json()["origins"]) == ("portal", eleven[:10])
    assert (await c.patch(one, json={"name": "portal", "origins": eleven[:10]})).status_code == 200
    assert (await c.patch(one, json={})).status_code == 200
    second = await lab.key("second", ok)
    await refused("PATCH", f"{keys}/{second['id']}", {"name": "portal"}, "name_taken")
    # Revoking twice is quiet; a revoked key is listed last, cannot be changed, and its
    # name is free again.
    for _ in range(2):
        assert (await c.delete(one)).status_code == 204
    await refused("PATCH", one, {"name": "back"}, "not found", 404)
    again = await lab.key("portal", ok)
    listed = (await c.get(keys)).json()["items"]
    assert [(k["name"], k["revoked_at"] is None) for k in listed] == [
        ("portal", True),
        ("second", True),
        ("portal", False),
    ]
    assert all("secret" not in k for k in listed)
    assert (await c.patch(f"{keys}/{second['id']}", json={"name": "portal"})).status_code == 422

    mine = [e for e in lab.env.events() if e.action.startswith("embed_key.")]
    assert [e.action for e in mine] == [
        "embed_key.created",
        "embed_key.updated",
        "embed_key.created",
        "embed_key.revoked",
        "embed_key.created",
    ]
    assert all(e.workspace_id == DEFAULT_WORKSPACE_ID and e.actor_user_id == ALICE for e in mine)
    assert all(e.target_type == "embed_key" for e in mine)
    assert (mine[0].target_id, mine[0].details) == (
        made["id"],
        {"name": "ops portal", "origins": ["https://b.example", "https://a.example"]},
    )
    assert mine[1].details == {
        "key": "portal",
        "name": {"before": "ops portal", "after": "portal"},
        "origins": {"before": ["https://b.example", "https://a.example"], "after": eleven[:10]},
    }
    assert mine[3].details == {"name": "portal"}
    for created in (made, second, again):
        assert created["secret"] not in str(lab.env.events()), created["name"]


async def test_twenty_live_keys_in_a_workspace(lab):
    for n in range(20):
        await lab.key(f"key {n}")
    r = await lab.alice.post("/api/embed-keys", json={"name": "one too many", "origins": ORIGINS})
    assert (r.status_code, r.json()) == (422, {"detail": "too_many"})
    first = (await lab.alice.get("/api/embed-keys")).json()["items"][0]["id"]
    assert (await lab.alice.delete(f"/api/embed-keys/{first}")).status_code == 204
    await lab.key("room again")
    assert lab.env.scalar("SELECT count(*) FROM embed_keys") == 21
    # The database keeps what the API promises.
    for statement in (
        "UPDATE embed_keys SET origins = '{}' WHERE revoked_at IS NULL",
        "UPDATE embed_keys SET origins = array_fill('https://x.example'::text, ARRAY[11])",
        "UPDATE embed_keys SET name = 'room again' WHERE revoked_at IS NULL",
        "UPDATE embed_keys SET revoked_by = :u WHERE revoked_at IS NULL",
    ):
        with pytest.raises(IntegrityError, match="ck_embed_keys|uq_embed_keys"):
            lab.env.sql(statement, u=ALICE)


async def test_who_may_manage_in_the_workspace(lab):
    """The org's owner and admin manage; a viewer and an editor of the workspace are
    refused; a member without a role in it does not see it."""
    key = await lab.key()
    calls = [
        ("GET", "/api/embed-keys", None),
        ("POST", "/api/embed-keys", {"name": "x", "origins": ORIGINS}),
        ("PATCH", f"/api/embed-keys/{key['id']}", {"name": "taken"}),
        ("DELETE", f"/api/embed-keys/{key['id']}", None),
    ]
    async with lab.env.client(MIA, session_secret=SECRET) as viewer:
        for method, path, body in calls:
            r = await viewer.request(method, path, json=body)
            assert (r.status_code, r.json()) == (403, {"detail": "not allowed to manage"}), (method, path)
        lab.env.sql("UPDATE workspace_memberships SET role = 'editor' WHERE user_id = :u", u=MIA)
        for method, path, body in calls:
            r = await viewer.request(method, path, json=body)
            assert (r.status_code, r.json()) == (403, {"detail": "not allowed to manage"}), (method, path)
    async with lab.env.client(NED, session_secret=SECRET) as outsider:
        for method, path, body in calls:
            assert (await outsider.request(method, path, json=body)).status_code == 404, (method, path)
    async with lab.env.client(ADAM, session_secret=SECRET) as admin:
        assert [k["id"] for k in (await admin.get("/api/embed-keys")).json()["items"]] == [key["id"]]
        r = await admin.post("/api/embed-keys", json={"name": "adam's", "origins": ORIGINS})
        assert r.status_code == 201
    # Nothing of what was refused happened.
    assert lab.env.sql("SELECT name, revoked_at FROM embed_keys ORDER BY created_at") == [
        ("portal", None),
        ("adam's", None),
    ]


async def test_a_change_needs_a_fresh_passkey_and_a_token_manages_nothing(env, tmp_path):
    """In oidc mode: nobody without a session; a session without a fresh passkey reads and is
    asked for the passkey on every change; an API token is refused on the keys and, by the
    gate of the whole app, on the frame as well, whatever else the request carries."""
    app = env.make(cache_url=str(tmp_path), inline_jobs=True)
    admin = browser(app)
    assert (await sign_in(env, admin, "passkey")).status_code == 302
    r = await admin.post("/api/embed-keys", json={"name": "portal", "origins": ORIGINS})
    assert r.status_code == 201
    key = r.json()
    changes = [
        ("POST", "/api/embed-keys", {"name": "x", "origins": ORIGINS}),
        ("PATCH", f"/api/embed-keys/{key['id']}", {"name": "y"}),
        ("DELETE", f"/api/embed-keys/{key['id']}", None),
    ]
    reads = [("GET", "/api/embed-keys", None)]
    async with browser(app) as anonymous:
        for method, path, body in changes + reads:
            r = await anonymous.request(method, path, json=body)
            assert (r.status_code, r.json()) == (401, {"detail": "not_authenticated"}), (method, path)
    google = browser(app)
    assert (await sign_in(env, google, "google")).status_code == 302
    for method, path, body in changes:
        r = await google.request(method, path, json=body)
        assert (r.status_code, r.json()) == (403, {"detail": "second-factor-required"}), (method, path)
    assert (await google.get("/api/embed-keys")).status_code == 200
    # A change without the CSRF header is refused before anything.
    async with browser(app, csrf=False) as plain:
        plain.cookies.update(admin.cookies)
        assert (await plain.delete(f"/api/embed-keys/{key['id']}")).status_code == 403
    # API tokens of both roles.
    reader = await issue(admin, await account(admin, "reader", "viewer"))
    writer = await issue(admin, await account(admin, "writer", "editor"))
    series_id = str(uuid.uuid4())
    embed_token = signed(key, claims(series_id))
    for made in (reader, writer):
        async with bearer(app, made["token"]) as c:
            for method, path, body in changes + reads:
                r = await c.request(method, path, json=body)
                assert (r.status_code, r.json()) == (403, NOT_ALLOWED), (method, path)
            # The frame has no `require()`: a request with a bearer token never reaches it.
            r = await c.get(FRAME, params={"token": embed_token})
            assert (r.status_code, r.json()) == (403, NOT_ALLOWED)
            assert_frame_headers(r, NONE)
    async with bearer(app, "tby_unusable") as c:
        r = await c.get(FRAME, params={"token": embed_token})
        assert r.status_code == 401 and r.json() == {"detail": "invalid_token"}
        assert_frame_headers(r, NONE)
    # An embed token is no API token, and an API token is no embed token.
    async with bearer(app, embed_token) as c:
        assert (await c.get("/api/datasets")).status_code == 401
    async with nobody(app) as c:
        assert_refused(await c.get(FRAME, params={"token": reader["token"]}))
        # Without the bearer header the same embed token is read (its series is not there).
        assert_refused(await c.get(FRAME, params={"token": embed_token}), " ".join(ORIGINS))
    assert sql(env, "SELECT name, revoked_at FROM embed_keys") == [("portal", None)]
    for client in (admin, google):
        await client.aclose()


# What is stored and what is logged


async def test_the_database_holds_no_secret_and_no_token(lab):
    """After keys were made, used, refused, changed and revoked, no column of any table
    holds a key's secret, a token or a part of one: every row of the schema is searched as
    text. The secret is the documented derivation, so it can be found nowhere else."""
    key = await lab.key()
    other = await lab.key("other")
    token = signed(key, claims(lab.series))
    bad = signed(key, claims(lab.series, aud="x"))
    limited = lab.app()
    async with nobody(limited) as c:
        assert (await c.get(FRAME, params={"token": token})).status_code == 200
        assert (await c.get(FRAME, params={"token": bad})).status_code == 404
    assert (
        await lab.alice.patch(f"/api/embed-keys/{key['id']}", json={"name": "renamed"})
    ).status_code == 200
    assert (await lab.alice.delete(f"/api/embed-keys/{other['id']}")).status_code == 204
    needles = {
        "secret": key["secret"],
        "secret bytes": key["secret"].encode().hex(),
        "other secret": other["secret"],
        "token": token,
        "signature": token.rsplit(".", 1)[1],
        "payload": token.split(".")[1],
        "refused token": bad,
        "refused signature": bad.rsplit(".", 1)[1],
    }
    tables = [row[0] for row in lab.env.sql("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
    assert {"embed_keys", "audit_events", "rate_limits"} <= set(tables)
    for table in tables:
        for label, needle in needles.items():
            found = lab.env.scalar(
                f'SELECT count(*) FROM "{table}" t WHERE position(:needle in t::text) > 0', needle=needle
            )
            assert found == 0, (table, label)
    # The search finds what is there: the key's id, in its row and its audit events.
    assert (
        lab.env.scalar("SELECT count(*) FROM embed_keys t WHERE position(:n in t::text) > 0", n=key["id"])
        == 1
    )
    assert (
        lab.env.scalar("SELECT count(*) FROM audit_events t WHERE position(:n in t::text) > 0", n=key["id"])
        == 2
    )
    columns = {row[0] for row in lab.env.sql(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'embed_keys'"
    )}  # fmt: skip
    assert columns == {
        "id", "org_id", "workspace_id", "name", "origins", "created_by", "created_at", "last_used_at",
        "revoked_at", "revoked_by",
    }  # fmt: skip
    assert key["secret"] == embeds.key_secret(SECRET, uuid.UUID(key["id"]))


@pytest.mark.parametrize("fmt", ["json", "console"])
async def test_no_log_line_holds_a_token_or_a_secret(env, fmt, capsys, tmp_path):
    """Making a key, a frame served, frames refused and the limit: the lines name the key and
    the series, the path without its query, and never the token, a part of it or the
    secret (both formats)."""
    with configured(fmt):
        app = env.make(log_format=fmt, cache_url=str(tmp_path), inline_jobs=True)
        admin = browser(app)
        assert (await sign_in(env, admin, "passkey")).status_code == 302
        r = await admin.post(
            "/api/runs",
            files={"file": ("f.csv", recent_csv(48), "text/csv")},
            data={"series_id": "feeder", "quality_col": "quality"},
        )
        assert r.status_code == 202
        series = (await admin.get(f"/api/runs/{r.json()['id']}")).json()["series"][0]["id"]
        capsys.readouterr()
        made = (await admin.post("/api/embed-keys", json={"name": "portal", "origins": ORIGINS})).json()
        token = signed(made, claims(series))
        expired = signed(made, claims(series, iat=1, exp=2))
        forged = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
        async with nobody(app) as c:
            assert (await c.get(FRAME, params={"token": token, "theme": "dark"})).status_code == 200
            assert (await c.get(FRAME, params={"token": expired})).status_code == 404
            assert (await c.get(FRAME, params={"token": forged})).status_code == 404
            assert (await c.get(f"{FRAME}/nothing-here", params={"token": token})).status_code == 404
            assert (await c.post(FRAME, params={"token": token})).status_code == 403
            assert (await admin.delete(f"/api/embed-keys/{made['id']}")).status_code == 204
            assert (await c.get(FRAME, params={"token": token})).status_code == 404
        out = capsys.readouterr().out
        await admin.aclose()
    head, body, signature = token.split(".")
    needles = {
        "token": token,
        "header": head,
        "payload": body,
        "signature": signature,
        "expired": expired.split(".")[1],
        "forged": forged.rsplit(".", 1)[1],
        "secret": made["secret"],
        "query": "token=",
        "param": "theme",
    }
    for label, needle in needles.items():
        assert needle not in out, label
    assert out.count("http.request") >= 7 and out.count("embed.refused") == 3 and "embed.viewed" in out
    assert made["id"] in out and series in out and "/api/embed/frame" in out and "?" not in out
    if fmt == "json":
        lines = [json.loads(line) for line in out.splitlines()]
        frames = [
            ln for ln in lines if ln["event"] == "http.request" and ln["path"].startswith("/api/embed/")
        ]
        assert [(ln["path"], ln["status"]) for ln in frames] == [
            (FRAME, 200),
            (FRAME, 404),
            (FRAME, 404),
            (f"{FRAME}/nothing-here", 404),
            (FRAME, 403),
            (FRAME, 404),
        ]
        [viewed] = [ln for ln in lines if ln["event"] == "embed.viewed"]
        assert (viewed["key_id"], viewed["series_id"]) == (made["id"], series)
        assert viewed["request_id"] == frames[0]["request_id"]
        refused = [ln for ln in lines if ln["event"] == "embed.refused"]
        assert [(ln["reason"], ln["key_id"]) for ln in refused] == [
            ("expired", made["id"]),
            ("signature", made["id"]),
            ("revoked", None),
        ]
        # The frame is nobody's: no line of it names a user.
        assert all("user_id" not in ln for ln in frames + refused + [viewed])
        keys = {key for ln in lines for key in ln}
        assert not keys & {"headers", "authorization", "token", "cookie", "body", "query", "secret", "url"}
    # The audit log holds the key's events and nothing of a token or the secret.
    events = sql(env, "SELECT action, details::text FROM audit_events WHERE action LIKE 'embed_key.%'")
    assert [e[0] for e in events] == ["embed_key.created", "embed_key.revoked"]
    everything = str(sql(env, "SELECT row_to_json(a)::text FROM audit_events a"))
    for label, needle in needles.items():
        if label not in ("query", "param"):
            assert needle not in everything, label


async def test_an_error_behind_the_frame_shows_nothing(lab):
    """A 500 on the frame: neither the answer nor the logged lines hold the token, and the
    answer still may not be framed."""
    key = await lab.key()
    token = signed(key, claims(lab.series))
    app = lab.app(rate_limits=False)

    def broken() -> Any:
        raise RuntimeError("no database")

    app.state.session_factory = broken
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url=PUBLIC) as c:
        with capture_logs() as logs:
            r = await c.get(FRAME, params={"token": token})
    assert r.status_code == 500 and token not in r.text and key["secret"] not in r.text
    assert token not in str(logs) and token.split(".")[1] not in str(logs)
    assert_frame_headers(r, NONE)


# Without a session secret, and in dev mode


async def test_without_a_session_secret_there_are_no_embeds(db_url, fresh_schema, tmp_path):
    """Dev mode without a session secret has nothing to derive a key's secret from: no key
    is made, and whatever is presented is refused, also a token signed with the secret an
    empty session secret would give."""
    fresh_schema("auto")
    app = create_app(app_settings(db_url, cache_url=str(tmp_path)))
    try:
        headers = {"X-Tabayyun-Request": "1"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url=PUBLIC, headers=headers) as dev:
            r = await dev.post("/api/embed-keys", json={"name": "portal", "origins": ORIGINS})
            assert (r.status_code, r.json()) == (409, {"detail": "embeds_unavailable"})
            assert (await dev.get("/api/embed-keys")).json() == {"items": []}
            # A key that got into the table some other way cannot be used either.
            key_id = uuid.uuid4()
            with_owner = create_app(app_settings(db_url, session_secret=SECRET))
            try:
                async with AsyncClient(
                    transport=ASGITransport(app=with_owner), base_url=PUBLIC, headers=headers
                ) as other:
                    made = (
                        await other.post("/api/embed-keys", json={"name": "p", "origins": ORIGINS})
                    ).json()
            finally:
                await with_owner.state.engine.dispose()
            key_id = uuid.UUID(made["id"])
            unkeyed = {"id": str(key_id), "secret": embeds.key_secret("", key_id)}
            for key in (made, unkeyed):
                with capture_logs() as logs:
                    r = await dev.get(FRAME, params={"token": signed(key, claims(str(uuid.uuid4())))})
                assert_refused(r, " ".join(ORIGINS))
                assert [e["reason"] for e in logs if e["event"] == "embed.refused"] == ["signature"]
    finally:
        await app.state.engine.dispose()


async def test_in_dev_mode_the_frame_is_still_nobodys(db_url, fresh_schema, tmp_path):
    """In dev mode every request is the bootstrap owner's, except the frame's: without a
    token it shows nothing, and with one it shows the token's chart only."""
    fresh_schema("auto")
    app = create_app(app_settings(db_url, cache_url=str(tmp_path), session_secret=SECRET, inline_jobs=True))
    try:
        headers = {"X-Tabayyun-Request": "1"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url=PUBLIC, headers=headers) as dev:
            assert (await dev.get("/api/series")).status_code == 200
            assert_refused(await dev.get(FRAME))
            assert_refused(await dev.get(FRAME, params={"series": str(uuid.uuid4())}))
            made = (await dev.post("/api/embed-keys", json={"name": "p", "origins": ORIGINS})).json()
            r = await dev.post(
                "/api/runs",
                files={"file": ("f.csv", recent_csv(48), "text/csv")},
                data={"series_id": "feeder", "quality_col": "quality"},
            )
            series = (await dev.get(f"/api/runs/{r.json()['id']}")).json()["series"][0]["id"]
            r = await dev.get(FRAME, params={"token": signed(made, claims(series))})
            assert r.status_code == 200 and "<svg" in r.text
            assert_frame_headers(r, " ".join(ORIGINS))
    finally:
        await app.state.engine.dispose()

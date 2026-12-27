"""Shares (spec 040, ADR-0020): the management API, the link door without login, the grant
door for a user and a team, what a reader sees and cannot widen, the secrets that are never
shown or logged, and the job that ends what has expired.

The management routes run in dev auth mode with the principal overridden (as the admin tests
do); the link door is called through an app in oidc mode without any session, so nothing but
the token lets it in.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from admin_support import ADAM, ALICE, BOB, MIA, NED, ORG_B, WORKSPACE_B
from db.test_auth_flow import PUBLIC, auth_settings
from fake_idp import FakeIdp
from tabayyun.db.models import DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID
from tabayyun.jobs import tasks
from tabayyun.main import create_app
from tabayyun.routers.overview import today
from tabayyun.services import shares as shares_service

SECRET = "test-session-secret-0123456789abcdef"
DAY0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR_NS = 3600 * 10**9
NS0 = int(DAY0.timestamp()) * 10**9
# The scope most tests share: hours 6 to 12 of the day the series has data for.
FROM_NS, TO_NS = NS0 + 6 * HOUR_NS, NS0 + 12 * HOUR_NS
WINDOW = {"from_ns": FROM_NS, "to_ns": TO_NS}
NOT_FOUND = (404, {"detail": "share not found"})
# What `GET /api/series/{id}` answers and a share of the series does not.
NOT_SHARED = {"source_id", "metadata", "asset_type"}
PASSWORD = "correct horse battery"
PASSWORD_HEADER = "X-Tabayyun-Share-Password"
SECRET_WORDS = ("token", "password_hash", "token_hash", "scrypt$")
TEAM = uuid.UUID("00000000-0000-0000-0000-0000000000e1")


def hour(h: float) -> datetime:
    return DAY0 + timedelta(hours=h)


def token_hash(token: str) -> bytes:
    return hmac.new(SECRET.encode(), token.encode(), hashlib.sha256).digest()


class Lab:
    """A workspace with two series made through the API (so the cache holds their rows), the
    owner as its admin, and an anonymous client on an app in oidc mode. That app counts no
    rate limits, so that a test may ask as often as it needs; `limited()` gives one that does."""

    def __init__(self, env, alice: AsyncClient, anon: AsyncClient, anon_app: Any, db_url: str) -> None:
        self.env, self.alice, self.anon, self.anon_app, self.db_url = env, alice, anon, anon_app, db_url
        self.series: dict[str, str] = {}
        self.n = 0

    @property
    def plain(self):
        """The app's session factory without an org: what the job starts from."""
        return self.env.apps[0].state.session_factory

    async def add_series(self, name: str) -> str:
        rows = "ts,value\n" + "".join(f"2026-01-01T{h:02d}:00:00Z,{h}\n" for h in range(24))
        r = await self.alice.post(
            "/api/runs", files={"file": ("f.csv", rows.encode(), "text/csv")}, data={"series_id": name}
        )
        run = (await self.alice.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded", run
        sid = run["series"][0]["id"]
        self.env.sql("DELETE FROM findings WHERE series_id = :s", s=sid)
        self.series[name] = sid
        return sid

    def bare_series(self, name: str = "bare", *, org=DEFAULT_ORG_ID, workspace=DEFAULT_WORKSPACE_ID) -> str:
        """A series written as the owner, without data: one that can be deleted again."""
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
        self.series[name] = sid
        return sid

    def finding(
        self,
        name: str,
        start_h: float,
        end_h: float,
        *,
        severity: str = "high",
        status: str = "open",
        check: str = "tby.flatline",
        assignee: uuid.UUID | None = None,
    ) -> str:
        """One finding of the series over `[start_h, end_h)` of the day."""
        finding_id = str(uuid.uuid4())
        self.env.sql(
            "INSERT INTO findings (org_id, workspace_id, id, series_id, check_id, dimension, severity, "
            "window_start, window_end, summary, status, assignee_id) VALUES (:org, :ws, :id, :series, "
            ":check, 'plausibility', :severity, :start, :end, 'x', :status, :assignee)",
            org=DEFAULT_ORG_ID,
            ws=DEFAULT_WORKSPACE_ID,
            id=finding_id,
            series=self.series[name],
            check=check,
            severity=severity,
            start=hour(start_h),
            end=hour(end_h),
            status=status,
            assignee=assignee,
        )
        return finding_id

    async def share(self, client: AsyncClient | None = None, **body: Any) -> dict[str, Any]:
        r = await (client or self.alice).post("/api/shares", json=body)
        assert r.status_code == 201, r.text
        return r.json()

    async def link(self, name: str = "pump", **body: Any) -> dict[str, Any]:
        """A link to the series, hours 6 to 12 on the raw layer unless `scope` says otherwise."""
        body.setdefault("scope", {"layer": "raw", "window": WINDOW})
        return await self.share(
            resource_type="series", resource_id=self.series[name], subject={"type": "link"}, **body
        )

    async def grant(self, user: uuid.UUID, name: str = "pump", **body: Any) -> dict[str, Any]:
        body.setdefault("scope", {"layer": "raw", "window": WINDOW})
        return await self.share(
            resource_type="series",
            resource_id=self.series[name],
            subject={"type": "user", "id": str(user)},
            **body,
        )

    def row(self, share_id: str) -> Any:
        [row] = self.env.sql("SELECT * FROM shares WHERE id = :i", i=share_id)
        return row

    async def get(self, token: str, path: str = "", **kwargs: Any) -> tuple[int, Any]:
        """A link route as nobody: status and body."""
        r = await self.anon.get(f"/api/share/{token}{path}", **kwargs)
        return r.status_code, r.json()

    def team(self, *members: uuid.UUID, name: str = "contractors", team_id: uuid.UUID = TEAM) -> uuid.UUID:
        self.env.sql(
            "INSERT INTO teams (id, org_id, name) VALUES (:i, :o, :n)", i=team_id, o=DEFAULT_ORG_ID, n=name
        )
        for user in members:
            self.env.sql(
                "INSERT INTO team_members (org_id, team_id, user_id) VALUES (:o, :t, :u)",
                o=DEFAULT_ORG_ID,
                t=team_id,
                u=user,
            )
        return team_id

    def limited(self) -> tuple[Any, AsyncClient]:
        """An app in oidc mode with the rate limits on (the default), and a client without a
        session on it."""
        app = anonymous_app(self.db_url, self.anon_app.state.settings.cache_url)
        assert app.state.settings.rate_limits is True
        self.env.apps.append(app)
        return app, AsyncClient(transport=ASGITransport(app=app), base_url=PUBLIC)

    def share_events(self) -> list[Any]:
        return [e for e in self.env.events() if e.action.startswith("share.")]


def anonymous_app(db_url: str, cache: str, **settings: Any) -> Any:
    """An app in oidc mode, as production runs: without a session cookie nobody is signed in."""
    app = create_app(auth_settings(db_url, cache_url=cache, **settings), oidc=FakeIdp().client())
    assert app.state.settings.resolved_auth_mode == "oidc"
    assert app.state.settings.session_secret.get_secret_value() == SECRET
    return app


@pytest.fixture
async def lab(admin_env, db_url, tmp_path):
    cache = str(tmp_path)
    anon_app = anonymous_app(db_url, cache, rate_limits=False)
    async with (
        admin_env.client(ALICE, cache_url=cache, session_secret=SECRET) as alice,
        AsyncClient(transport=ASGITransport(app=anon_app), base_url=PUBLIC) as anon,
    ):
        admin_env.apps.append(anon_app)
        lab = Lab(admin_env, alice, anon, anon_app, db_url)
        await lab.add_series("pump")
        await lab.add_series("other")
        yield lab


def as_user(lab: Lab, user: uuid.UUID, **kwargs: Any) -> AsyncClient:
    return lab.env.client(
        user, cache_url=lab.anon_app.state.settings.cache_url, session_secret=SECRET, **kwargs
    )


def no_secrets(text: str, *more: str) -> None:
    """Neither a secret's field name nor one of the given values is in `text`."""
    for word in (*SECRET_WORDS, *more):
        assert word not in text, word


# Links: creation


async def test_create_link_shows_token_once_and_stores_hash(lab):
    before = datetime.now(UTC)
    created = await lab.link(label=" for the contractor ")
    token = created["token"]
    assert len(token) == 43 and created["path"] == f"/share/{token}"
    assert created["subject"] == {"type": "link", "id": None, "name": None}
    assert (created["resource_type"], created["resource_id"]) == ("series", lab.series["pump"])
    assert (created["resource_name"], created["role"], created["state"]) == ("pump", "viewer", "active")
    assert created["scope"] == {"layer": "raw", "window": WINDOW}
    assert (created["label"], created["has_password"], created["view_count"]) == (
        "for the contractor",
        False,
        0,
    )
    assert created["created_by"] == {"id": str(ALICE), "name": "alice"}
    # Without an expiry a link gets TABAYYUN_SHARE_LINK_TTL (30 days).
    expires = datetime.fromisoformat(created["expires_at"])
    assert before + timedelta(days=30) <= expires <= datetime.now(UTC) + timedelta(days=30)

    # The table holds the keyed hash of the token and nothing the token could be read from.
    row = lab.row(created["id"])
    assert bytes(row.token_hash) == token_hash(token)
    assert bytes(row.token_hash) != hashlib.sha256(token.encode()).digest()
    assert row.password_hash is None and row.subject_id is None
    assert token not in json.dumps([str(v) for v in row])

    # Never again: not in the share, not in the list, not in the audit event.
    one = await lab.alice.get(f"/api/shares/{created['id']}")
    listed = await lab.alice.get("/api/shares")
    assert one.status_code == 200 and [s["id"] for s in listed.json()["items"]] == [created["id"]]
    for response in (one, listed):
        no_secrets(response.text, token)
    assert one.json() == {k: v for k, v in created.items() if k not in ("token", "path")}
    [event] = lab.env.events("share.created")
    assert (event.actor_user_id, event.target_type, event.target_id) == (ALICE, "share", created["id"])
    assert event.workspace_id == DEFAULT_WORKSPACE_ID
    assert event.details["resource_name"] == "pump" and event.details["label"] == "for the contractor"
    assert (event.details["subject_type"], event.details["subject_id"]) == ("link", None)
    assert event.details["scope"] == created["scope"] and event.details["has_password"] is False
    no_secrets(json.dumps(event.details), token)

    # Two links to the same series are two shares with two tokens.
    second = await lab.link()
    assert second["token"] != token and second["id"] != created["id"]


async def test_a_link_cannot_be_made_without_a_session_secret(lab):
    """Dev mode without TABAYYUN_SESSION_SECRET has no key for the token hash: links are
    refused, grants work, and the link door knows no token."""
    async with lab.env.client(ALICE) as plain:
        body = {"resource_type": "series", "resource_id": lab.series["pump"], "subject": {"type": "link"}}
        r = await plain.post("/api/shares", json=body)
        assert (r.status_code, r.json()) == (409, {"detail": "links_unavailable"})
        r = await plain.post("/api/shares", json=body | {"subject": {"type": "user", "id": str(NED)}})
        assert r.status_code == 201
        token = (await lab.link())["token"]
        r = await plain.get(f"/api/share/{token}")
        assert (r.status_code, r.json()) == NOT_FOUND
    assert lab.env.scalar("SELECT count(*) FROM shares WHERE subject_type = 'link'") == 1


# Links: reading


async def test_link_reads_series_inside_scope_only(lab):
    inside = lab.finding("pump", 7, 8)
    edge = lab.finding("pump", 11, 13, status="resolved")
    lab.finding("pump", 20, 21)  # outside the window
    lab.finding("pump", 12, 13)  # starts where the window ends: outside
    lab.finding("other", 7, 8)  # another series
    token = (await lab.link(label="private note"))["token"]

    status, summary = await lab.get(token)
    assert status == 200
    assert summary == {
        "resource_type": "series",
        "resource_name": "pump",
        "scope": {"layer": "raw", "window": WINDOW},
        "role": "viewer",
        "expires_at": summary["expires_at"],
        "workspace": "default",
        "window": WINDOW,
    }

    # The summary is the series route's answer for this one series.
    status, series = await lab.get(token, "/series")
    assert status == 200
    theirs = (await lab.alice.get(f"/api/series/{lab.series['pump']}")).json()
    # Without the id of its source, its free-form metadata and its asset type (spec 089):
    # none of them was shared.
    assert NOT_SHARED <= theirs.keys()
    assert series == {k: v for k, v in theirs.items() if k not in NOT_SHARED}
    assert series["id"] == lab.series["pump"] and series["name"] == "pump"

    # The chart covers the scope's window on the raw layer, and only it.
    status, chart = await lab.get(token, "/chart")
    assert status == 200
    assert chart["window"] == {"from": str(FROM_NS), "to": str(TO_NS)}
    assert chart["layer"] == "raw" and "layer_version" not in chart
    assert chart["n_raw"] == 6 and chart["values"] == [6.0, 7.0, 8.0, 9.0, 10.0, 11.0]
    assert all(FROM_NS <= int(ts) < TO_NS for ts in chart["ts"])
    # What the cache holds is named only as far as the window reaches.
    assert FROM_NS <= int(chart["extent"]["start"]) and int(chart["extent"]["end"]) <= TO_NS
    whole = (await lab.alice.get(f"/api/series/{lab.series['pump']}/chart")).json()
    assert int(whole["extent"]["start"]) < FROM_NS and int(whole["extent"]["end"]) > TO_NS

    status, profile = await lab.get(token, "/profile")
    assert status == 200
    assert profile["window"] == {"from": str(FROM_NS), "to": str(TO_NS)}
    assert profile["profile"]["n_samples"] == 6 and sum(profile["quality_counts"].values()) == 6
    assert "layer" not in profile

    # Findings of this series whose window overlaps the scope's, whatever their status.
    status, findings = await lab.get(token, "/findings")
    assert status == 200 and findings["next_cursor"] is None
    assert [f["id"] for f in findings["items"]] == [edge, inside]
    assert {f["series_id"] for f in findings["items"]} == {lab.series["pump"]}

    # Nothing of this names the share's token or the admin's note.
    for path in ("", "/series", "/chart", "/profile", "/findings"):
        text_ = (await lab.anon.get(f"/api/share/{token}{path}")).text
        assert token not in text_ and "private note" not in text_, path


async def test_link_reads_the_scope_layer(lab):
    """A share of the corrected layer shows the corrected rows; one of the raw layer the raw
    rows, also after a correction was approved, and no request changes the layer."""
    sid = lab.series["pump"]
    masked = await lab.alice.post(
        f"/api/series/{sid}/corrections",
        json={"method": "mask", "from": str(NS0 + 8 * HOUR_NS), "to": str(NS0 + 10 * HOUR_NS), "reason": "t"},
    )
    assert masked.status_code == 201 and masked.json()["status"] == "computed", masked.text
    assert (await lab.alice.post(f"/api/corrections/{masked.json()['id']}/approve")).status_code == 200
    raw = (await lab.link())["token"]
    corrected = (await lab.link(scope={"layer": "corrected", "window": WINDOW}))["token"]

    _, raw_chart = await lab.get(raw, "/chart", params={"layer": "corrected@latest"})
    _, corrected_chart = await lab.get(corrected, "/chart", params={"layer": "raw"})
    assert raw_chart["layer"] == "raw" and "layer_version" not in raw_chart
    assert (corrected_chart["layer"], corrected_chart["layer_version"]) == ("corrected@latest", 1)
    theirs = (await lab.alice.get(f"/api/series/{sid}/chart", params={"layer": "corrected@latest"})).json()
    mine = (await lab.alice.get(f"/api/series/{sid}/chart")).json()

    def in_window(chart: dict[str, Any]) -> list[Any]:
        points = zip(chart["ts"], chart["values"], strict=True)
        return [v for t, v in points if FROM_NS <= int(t) < TO_NS]

    assert corrected_chart["values"] == in_window(theirs) != raw_chart["values"] == in_window(mine)

    _, corrected_profile = await lab.get(corrected, "/profile", params={"layer": "raw"})
    _, raw_profile = await lab.get(raw, "/profile", params={"layer": "corrected@latest"})
    assert (corrected_profile["layer"], corrected_profile["layer_version"]) == ("corrected@latest", 1)
    assert "layer" not in raw_profile
    assert raw_profile["quality_counts"] != corrected_profile["quality_counts"]


async def test_link_cannot_widen_the_window(lab):
    token = (await lab.link())["token"]
    lab.finding("pump", 20, 21)

    async def chart(**params: Any) -> tuple[int, Any]:
        return await lab.get(token, "/chart", params=params)

    scope_window = {"from": str(FROM_NS), "to": str(TO_NS)}
    # A request around the window, or reaching into it, is clamped into it.
    for start, end in (
        (NS0, NS0 + 24 * HOUR_NS),
        (0, 2**62),
        (NS0, FROM_NS + HOUR_NS),
        (TO_NS - HOUR_NS, 2**62),
    ):
        status, body = await chart(**{"from": str(start), "to": str(end)})
        assert status == 200, body
        window = (int(body["window"]["from"]), int(body["window"]["to"]))
        assert window == (max(start, FROM_NS), min(end, TO_NS))
        assert all(FROM_NS <= int(ts) < TO_NS for ts in body["ts"]) and body["n_raw"] <= 6
    status, body = await chart(**{"from": "2026-01-01T00:00:00Z", "to": "2026-01-02T00:00:00Z"})
    assert status == 200 and body["window"] == scope_window
    # A narrower one is served as asked.
    narrow = {"from": str(FROM_NS + HOUR_NS), "to": str(FROM_NS + 3 * HOUR_NS)}
    status, body = await chart(**narrow)
    theirs = (await lab.alice.get(f"/api/series/{lab.series['pump']}/chart", params=narrow)).json()
    assert status == 200 and body["n_raw"] == 2
    assert (body["window"], body["ts"], body["values"]) == (theirs["window"], theirs["ts"], theirs["values"])
    # One wholly outside is refused, also where it only touches the window's end.
    for start, end in ((NS0, FROM_NS), (TO_NS, NS0 + 24 * HOUR_NS), (NS0 + 20 * HOUR_NS, NS0 + 21 * HOUR_NS)):
        assert await chart(**{"from": str(start), "to": str(end)}) == (422, {"detail": "outside_scope"})
    # Malformed windows are refused as on the series route.
    assert (await chart(**{"from": str(FROM_NS)}))[0] == 422
    assert (await chart(**{"from": str(TO_NS), "to": str(FROM_NS)}))[0] == 422
    assert (await chart(width_px="99"))[0] == 422
    # Parameters the door does not read change nothing.
    plain = await chart()
    for params in (
        {"layer": "corrected@latest"},
        {"series_id": lab.series["other"]},
        {"window": "all", "scope": "{}", "since": "2020-01-01T00:00:00Z"},
    ):
        assert await chart(**params) == plain
    profile = await lab.get(token, "/profile")
    assert (
        await lab.get(token, "/profile", params={"from": str(NS0), "to": str(NS0 + 24 * HOUR_NS)}) == profile
    )
    findings = await lab.get(token, "/findings")
    assert findings[1]["items"] == []
    widened = {
        "since": "2020-01-01T00:00:00Z",
        "until": "2030-01-01T00:00:00Z",
        "status": "all",
        "series_id": "",
    }
    assert await lab.get(token, "/findings", params=widened) == findings


async def test_a_relative_window_moves_with_the_moment_of_reading(lab):
    """`last_days` counts back from now: the series' data of January is outside the last day."""
    lab.finding("pump", 7, 8)
    token = (await lab.link(scope={"window": {"last_days": 1}}))["token"]
    status, summary = await lab.get(token)
    now_ns = int(datetime.now(UTC).timestamp() * 10**9)
    assert status == 200 and summary["scope"] == {"layer": "raw", "window": {"last_days": 1}}
    assert abs(summary["window"]["to_ns"] - now_ns) < 60 * 10**9
    assert summary["window"]["to_ns"] - summary["window"]["from_ns"] == 24 * HOUR_NS
    status, chart = await lab.get(token, "/chart")
    assert status == 200 and (chart["window"], chart["extent"], chart["ts"], chart["n_raw"]) == (
        None,
        None,
        [],
        0,
    )
    status, profile = await lab.get(token, "/profile")
    assert status == 200 and (profile["window"], profile["profile"]) == (None, None)
    assert (await lab.get(token, "/findings"))[1]["items"] == []
    asked = {"from": str(FROM_NS), "to": str(TO_NS)}
    assert await lab.get(token, "/chart", params=asked) == (422, {"detail": "outside_scope"})
    # Without a window the whole series is shown.
    open_token = (await lab.link(scope={"window": None}))["token"]
    _, chart = await lab.get(open_token, "/chart")
    assert chart["n_raw"] == 24
    assert len((await lab.get(open_token, "/findings"))[1]["items"]) == 1


async def test_link_routes_of_other_types_are_404(lab):
    series = (await lab.link())["token"]
    findings = (await lab.share(resource_type="findings", subject={"type": "link"}))["token"]
    overview = (await lab.share(resource_type="overview", subject={"type": "link"}))["token"]
    routes = {"/series", "/chart", "/profile", "/findings", "/overview"}
    allowed = {
        series: {"/series", "/chart", "/profile", "/findings"},
        findings: {"/findings"},
        overview: {"/overview"},
    }
    for token, mine in allowed.items():
        assert (await lab.get(token))[0] == 200
        for path in sorted(routes):
            status, body = await lab.get(token, path)
            if path in mine:
                assert status == 200, (path, body)
            else:
                assert (status, body) == (404, {"detail": "not found"}), path
        # Nothing else is behind the door, whatever is appended to it.
        for path in ("/runs", "/sources", "/series/" + lab.series["other"], "/export", "/scores", "/metrics"):
            assert (await lab.anon.get(f"/api/share/{token}{path}")).status_code == 404, path
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            r = await lab.anon.request(method, f"/api/share/{token}", headers={"X-Tabayyun-Request": "1"})
            assert r.status_code == 405, method


async def test_link_door_needs_no_session_and_opens_nothing_else(lab):
    """The anonymous client's app runs in oidc mode: no cookie, no principal. The token opens
    its own routes and no other route of the API, however it is presented."""
    link = await lab.link()
    token, share_id = link["token"], link["id"]
    grant = await lab.grant(NED)
    assert len(lab.anon.cookies) == 0
    for path in ("", "/series", "/chart", "/profile", "/findings"):
        r = await lab.anon.get(f"/api/share/{token}{path}")
        assert r.status_code == 200, path
        # Never stored, never named to another site, never indexed.
        assert r.headers["cache-control"] == "no-store", path
        assert r.headers["referrer-policy"] == "no-referrer", path
        assert r.headers["x-robots-tag"] == "noindex", path
        assert "set-cookie" not in r.headers and "etag" not in r.headers, path
    assert len(lab.anon.cookies) == 0

    sid = lab.series["pump"]
    elsewhere = [
        f"/api/series/{sid}",
        f"/api/series/{sid}/chart",
        f"/api/series/{sid}/profile",
        f"/api/series/{sid}/export",
        f"/api/findings?series_id={sid}",
        "/api/series",
        "/api/overview",
        "/api/sources",
        "/api/runs",
        "/api/shares",
        f"/api/shares/{share_id}",
        "/api/shared-with-me",
        f"/api/shared/{share_id}",
        f"/api/shared/{share_id}/series",
        f"/api/shared/{grant['id']}",
        f"/api/shared/{token}",
        "/api/workspaces",
        "/api/admin/workspaces",
        "/api/auth/me",
    ]
    presented = [
        {},
        {"Authorization": f"Bearer {token}"},
        {"Cookie": f"__Host-tby_session={token}"},
        {"X-Tabayyun-Share-Token": token, "X-Tabayyun-Share-Password": token},
    ]
    for number, path in enumerate(elsewhere):
        for headers in presented:
            # `Authorization: Bearer` makes a request an API token's (spec 087), and a link's
            # token is none: 401 `invalid_token`. Such failures are limited per address
            # (`auth.token`), so each path presents it from an address of its own.
            as_token = "Authorization" in headers
            sent = headers | ({"X-Real-IP": f"203.0.113.{number + 1}"} if as_token else {})
            for url in (path, path + ("&" if "?" in path else "?") + f"token={token}"):
                r = await lab.anon.get(url, headers=sent)
                assert r.status_code == 401, (url, headers, r.text)
                assert r.json() == {"detail": "invalid_token" if as_token else "not_authenticated"}
    r = await lab.anon.delete(f"/api/shares/{share_id}", headers={"X-Tabayyun-Request": "1"})
    assert r.status_code == 401
    assert lab.row(share_id).ended_at is None

    # The doors do not open each other: a link's id or token is no grant, a grant's id no token.
    async with as_user(lab, NED) as ned, as_user(lab, ALICE) as alice:
        assert (await ned.get(f"/api/shared/{grant['id']}")).status_code == 200
        for client in (ned, alice):
            for key in (share_id, token):
                for path in ("", "/series", "/chart", "/findings"):
                    r = await client.get(f"/api/shared/{key}{path}")
                    assert (r.status_code, r.json()) == NOT_FOUND, (key, path)
    for key in (grant["id"], share_id, share_id.replace("-", ""), str(uuid.uuid4())):
        assert await lab.get(key) == NOT_FOUND
    # In dev mode, where every signed-in route acts as the bootstrap owner, the door still
    # needs the token and gives the same answers.
    async with lab.env.client(
        None, session_secret=SECRET, cache_url=lab.anon_app.state.settings.cache_url
    ) as dev:
        assert (await dev.get(f"/api/share/{token}")).status_code == 200
        assert (await dev.get(f"/api/share/{token.swapcase()}")).status_code == 404
        assert (await dev.get(f"/api/share/{grant['id']}")).status_code == 404


async def test_a_token_of_another_secret_resolves_nothing(lab):
    """The hash is keyed: the same token under another session secret is another hash."""
    token = (await lab.link())["token"]
    async with lab.env.client(ALICE, session_secret="another-session-secret-0123456789") as other:
        r = await other.get(f"/api/share/{token}")
        assert (r.status_code, r.json()) == NOT_FOUND
    assert (await lab.get(token))[0] == 200


async def test_one_404_for_unknown_revoked_expired_disabled_deleted(lab):
    lab.bare_series("doomed")
    lab.bare_series("elsewhere")
    revoked = await lab.link()
    expired = await lab.link()
    disabled = await lab.link("other")
    deleted = await lab.link("doomed", scope={})
    unexpiring = await lab.link()
    stray = await lab.link("elsewhere", scope={})
    protected = await lab.link(password=PASSWORD)
    live = await lab.link()
    for share in (revoked, expired, deleted, unexpiring, stray, protected, live):
        assert (await lab.get(share["token"]))[0] in (200, 401)

    assert (await lab.alice.delete(f"/api/shares/{revoked['id']}")).status_code == 204
    # Expired, and the job has not run: the row is still live in the table.
    lab.env.sql("UPDATE shares SET expires_at = now() - interval '1 second' WHERE id = :i", i=expired["id"])
    assert lab.row(expired["id"]).ended_at is None and lab.row(expired["id"]).token_hash is not None
    # A link without an expiry cannot be made; one that lost it is refused, not endless.
    lab.env.sql("ALTER TABLE shares DROP CONSTRAINT ck_shares_link_expires")
    lab.env.sql("UPDATE shares SET expires_at = NULL WHERE id = :i", i=unexpiring["id"])
    # Its series is gone.
    lab.env.sql("DELETE FROM series WHERE id = :s", s=lab.series["doomed"])
    # Its series is in another workspace than the share now says.
    other_ws = uuid.uuid4()
    lab.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'second')", i=other_ws, o=DEFAULT_ORG_ID
    )
    lab.env.sql("UPDATE series SET workspace_id = :w WHERE id = :s", w=other_ws, s=lab.series["elsewhere"])
    # A revoked link whose password was right before.
    lab.env.sql(
        "UPDATE shares SET ended_at = now(), ended_reason = 'revoked', token_hash = NULL, "
        "password_hash = NULL WHERE id = :i",
        i=protected["id"],
    )

    unknown = [
        "A" * 43,
        live["token"][:-1] + ("A" if live["token"][-1] != "A" else "B"),
        live["token"][:42],
        live["token"] + "A",
        live["token"].swapcase(),
        "x",
        "a" * 42 + "=",
        "%00" * 43,
        "a" * 5000,
        live["id"],
        str(uuid.uuid4()),
        token_hash(live["token"]).hex()[:43],
    ]
    refused = [revoked, expired, deleted, unexpiring, stray, protected]
    answers = set()
    for token in [*unknown, *(s["token"] for s in refused)]:
        for path in ("", "/series", "/chart", "/profile", "/findings", "/overview"):
            for headers in ({}, {PASSWORD_HEADER: PASSWORD}):
                r = await lab.anon.get(f"/api/share/{token}{path}", headers=headers)
                assert (r.status_code, r.json()) == NOT_FOUND, (token, path)
                assert r.headers["cache-control"] == "no-store"
                assert r.headers["referrer-policy"] == "no-referrer"
                assert r.headers["x-robots-tag"] == "noindex"
                answers.add((r.status_code, r.content, r.headers["content-type"]))
    assert len(answers) == 1  # one answer, byte for byte
    # A token with a slash in it is another path: nothing is there either.
    for token in ("a" * 42 + "%2F", "a" * 21 + "/" + "a" * 21, "..%2F..%2Fseries"):
        r = await lab.anon.get(f"/api/share/{token}", follow_redirects=True)
        assert r.status_code == 404, token

    # Switched off for the workspace: every link of it, and only links.
    r = await lab.alice.patch(f"/api/admin/workspaces/{DEFAULT_WORKSPACE_ID}", json={"public_links": False})
    assert r.status_code == 200 and r.json()["public_links"] is False
    for share in (disabled, live):
        for path in ("", "/series", "/chart", "/profile", "/findings"):
            r = await lab.anon.get(f"/api/share/{share['token']}{path}")
            assert (r.status_code, r.content, r.headers["content-type"]) in answers, path
    # None of the refusals counted as a view or wrote an event.
    assert lab.env.scalar("SELECT sum(view_count) FROM shares") == 6
    assert len(lab.env.events("share.viewed")) == 6


# Links: password


async def test_password_required_wrong_right(lab):
    created = await lab.link(password=PASSWORD)
    token = created["token"]
    assert created["has_password"] is True
    stored = lab.row(created["id"]).password_hash
    assert stored.startswith(f"scrypt${2**15}$8$1$") and PASSWORD not in stored
    no_secrets((await lab.alice.get(f"/api/shares/{created['id']}")).text, token, PASSWORD, stored)
    no_secrets(json.dumps(lab.env.events("share.created")[0].details), token, PASSWORD, stored)

    for path in ("", "/series", "/chart", "/profile", "/findings"):
        r = await lab.anon.get(f"/api/share/{token}{path}")
        assert (r.status_code, r.json()) == (401, {"detail": "password_required"}), path
        assert (r.headers["cache-control"], r.headers["x-robots-tag"]) == ("no-store", "noindex")
        assert r.headers["referrer-policy"] == "no-referrer"
    for wrong in (PASSWORD + " ", PASSWORD.upper(), "x", stored, token):
        assert await lab.get(token, headers={PASSWORD_HEADER: wrong}) == (401, {"detail": "password_wrong"})
    assert await lab.get(token, headers={PASSWORD_HEADER: ""}) == (401, {"detail": "password_required"})
    # The password travels in its header only.
    for params in ({"password": PASSWORD}, {PASSWORD_HEADER: PASSWORD}):
        assert (await lab.get(token, params=params))[0] == 401
    r = await lab.anon.get(f"/api/share/{token}", headers={"Authorization": f"Bearer {PASSWORD}"})
    assert r.status_code == 401
    # Nothing was shown, counted or logged as a view so far.
    assert lab.row(created["id"]).view_count == 0 and lab.env.events("share.viewed") == []

    right = {PASSWORD_HEADER: PASSWORD}
    for path in ("", "/series", "/chart", "/profile", "/findings"):
        status, body = await lab.get(token, path, headers=right)
        assert status == 200, (path, body)
        assert PASSWORD not in json.dumps(body)
    # There is no unlock state: the next request without the header is refused again.
    assert (await lab.get(token))[0] == 401
    assert lab.row(created["id"]).view_count == 1
    # The header carries percent-encoded UTF-8, so any printable password can be presented.
    odd = "größer 100 % sicher"
    other = (await lab.link(password=odd))["token"]
    assert (await lab.get(other, headers={PASSWORD_HEADER: quote(odd)}))[0] == 200
    assert await lab.get(other, headers={PASSWORD_HEADER: "gr%FC%DFer"}) == (
        401,
        {"detail": "password_wrong"},
    )
    # The longest password of the widest characters still fits its header.
    longest = "\U0001f512" * 200
    third = (await lab.link(password=longest))["token"]
    assert (await lab.get(third, headers={PASSWORD_HEADER: quote(longest)}))[0] == 200
    body = {"resource_type": "series", "resource_id": lab.series["pump"], "subject": {"type": "link"}}
    r = await lab.alice.post("/api/shares", json=body | {"password": "1234\n5678"})
    assert (r.status_code, r.json()["detail"]) == (422, "invalid_password")
    # A lone surrogate arrives as a JSON escape; it is refused, not hashed.
    raw = json.dumps(body | {"password": "PLACEHOLDER-12345"}).replace("PLACEHOLDER", "\\ud800")
    r = await lab.alice.post("/api/shares", content=raw, headers={"Content-Type": "application/json"})
    assert r.status_code == 422, r.text
    # A link without a password ignores the header.
    assert (await lab.get((await lab.link())["token"], headers={PASSWORD_HEADER: "anything"}))[0] == 200


async def test_password_attempts_are_rate_limited(lab):
    """Ten wrong or missing passwords a minute per link and address; then 429 whatever is
    presented, so the right one does not get through either."""
    token = (await lab.link(password=PASSWORD))["token"]
    other = (await lab.link(password=PASSWORD))["token"]
    minute = datetime(2026, 12, 1, 9, 41, 5, tzinfo=UTC)
    app, anon = lab.limited()
    app.state.clock = lambda: minute
    here = {"X-Real-IP": "203.0.113.7"}
    for attempt in range(10):
        headers = here if attempt % 2 else here | {PASSWORD_HEADER: f"wrong-{attempt}"}
        r = await anon.get(f"/api/share/{token}", headers=headers)
        assert r.status_code == 401, attempt
    for headers in (here | {PASSWORD_HEADER: "wrong"}, here, here | {PASSWORD_HEADER: PASSWORD}):
        r = await anon.get(f"/api/share/{token}/series", headers=headers)
        assert (r.status_code, r.json()) == (429, {"detail": "rate_limited"})
        assert r.headers["retry-after"] == "55"
        assert (r.headers["cache-control"], r.headers["x-robots-tag"]) == ("no-store", "noindex")
    assert lab.env.scalar("SELECT sum(view_count) FROM shares") == 0
    # The count is per link and per address: another address and another link are not held.
    r = await anon.get(f"/api/share/{token}", headers={"X-Real-IP": "203.0.113.8", PASSWORD_HEADER: PASSWORD})
    assert r.status_code == 200
    assert (
        await anon.get(f"/api/share/{other}", headers=here | {PASSWORD_HEADER: PASSWORD})
    ).status_code == 200
    # Right passwords cost nothing: each is counted before it is checked and taken back.
    for _ in range(12):
        r = await anon.get(
            f"/api/share/{token}/series", headers={"X-Real-IP": "203.0.113.8", PASSWORD_HEADER: PASSWORD}
        )
        assert r.status_code == 200
    counted = lab.env.sql("SELECT key, hits FROM rate_limits WHERE bucket = 'share.password' ORDER BY key")
    assert sorted((k.split(":", 1)[1], h) for k, h in counted) == [
        ("203.0.113.7", 0),  # the other link, read with the right password
        ("203.0.113.7", 13),  # ten failures and the three refused attempts
        ("203.0.113.8", 0),
    ]
    # The next minute the address may try again.
    app.state.clock = lambda: minute + timedelta(minutes=1)
    assert (
        await anon.get(f"/api/share/{token}", headers=here | {PASSWORD_HEADER: PASSWORD})
    ).status_code == 200
    await anon.aclose()


async def test_password_attempts_made_at_once_cannot_pass_the_limit_together(lab):
    """Nine failures are counted; of five wrong guesses sent at once, one is still looked at
    and four are refused: an attempt is counted before its password is checked."""
    token = (await lab.link(password=PASSWORD))["token"]
    minute = datetime(2026, 12, 1, 9, 41, 5, tzinfo=UTC)
    app, anon = lab.limited()
    app.state.clock = lambda: minute
    here = {"X-Real-IP": "203.0.113.7"}
    for attempt in range(9):
        r = await anon.get(f"/api/share/{token}", headers=here | {PASSWORD_HEADER: f"wrong-{attempt}"})
        assert r.status_code == 401, attempt
    answers = await asyncio.gather(
        *(anon.get(f"/api/share/{token}", headers=here | {PASSWORD_HEADER: f"guess-{n}"}) for n in range(5))
    )
    assert sorted(r.status_code for r in answers) == [401, 429, 429, 429, 429]
    await anon.aclose()


async def test_the_link_door_is_rate_limited_per_address_and_per_share(lab):
    token = (await lab.link())["token"]
    minute = datetime(2026, 12, 1, 9, 41, 5, tzinfo=UTC)
    app, anon = lab.limited()
    app.state.clock = lambda: minute
    # `share.view`: 120 a minute per address, unknown tokens included, counted before any lookup.
    lab.env.sql(
        "INSERT INTO rate_limits (bucket, key, window_start, hits) "
        "VALUES ('share.view', '203.0.113.7', :w, 119)",
        w=minute.replace(second=0),
    )
    here = {"X-Real-IP": "203.0.113.7"}
    assert (await anon.get(f"/api/share/{token}", headers=here)).status_code == 200
    for path in (f"/api/share/{token}", "/api/share/" + "A" * 43, "/api/share/x/series"):
        r = await anon.get(path, headers=here)
        assert (r.status_code, r.json()) == (429, {"detail": "rate_limited"}), path
        assert (r.headers["cache-control"], r.headers["x-robots-tag"]) == ("no-store", "noindex")
    assert (await anon.get(f"/api/share/{token}", headers={"X-Real-IP": "203.0.113.8"})).status_code == 200
    # `share.token`: 600 a minute per share, whatever the address.
    share_id = lab.env.scalar("SELECT id FROM shares")
    # Two requests of this minute are counted for the share already.
    assert lab.env.scalar("SELECT hits FROM rate_limits WHERE bucket = 'share.token'") == 2
    lab.env.sql(
        "UPDATE rate_limits SET hits = 600 WHERE bucket = 'share.token' AND key = :k", k=str(share_id)
    )
    r = await anon.get(f"/api/share/{token}", headers={"X-Real-IP": "203.0.113.9"})
    assert (r.status_code, r.json()) == (429, {"detail": "rate_limited"})
    assert lab.row(str(share_id)).view_count == 2
    # With the limits off (load tests only) nothing is counted.
    assert (await lab.anon.get(f"/api/share/{token}", headers=here)).status_code == 200
    await anon.aclose()


# Counting and audit


async def test_view_counts_and_audit(lab):
    created = await lab.link(password=PASSWORD, label="note")
    token, right = created["token"], {PASSWORD_HEADER: PASSWORD, "User-Agent": "contractor/1.0"}
    grant = await lab.grant(NED)
    updated_at = lab.row(created["id"]).updated_at
    assert (lab.row(created["id"]).view_count, lab.row(created["id"]).last_viewed_at) == (0, None)

    before = datetime.now(UTC)
    for _ in range(3):
        r = await lab.anon.get(f"/api/share/{token}", headers=right | {"X-Real-IP": "203.0.113.7"})
        assert r.status_code == 200
    row = lab.row(created["id"])
    assert row.view_count == 3 and before <= row.last_viewed_at <= datetime.now(UTC)
    # A view is not a change of the share.
    assert row.updated_at == updated_at
    # The other routes of the link, refused requests and the grant door count nothing.
    for path in ("/series", "/chart", "/profile", "/findings"):
        assert (await lab.anon.get(f"/api/share/{token}{path}", headers=right)).status_code == 200
    assert (await lab.anon.get(f"/api/share/{token}")).status_code == 401
    assert (await lab.anon.get(f"/api/share/{token}", headers={PASSWORD_HEADER: "wrong"})).status_code == 401
    async with as_user(lab, NED) as ned:
        for path in ("", "/series", "/chart", "/profile", "/findings"):
            assert (await ned.get(f"/api/shared/{grant['id']}{path}")).status_code == 200
        assert (await ned.get("/api/shared-with-me")).status_code == 200
    assert lab.row(created["id"]).view_count == 3
    assert (lab.row(grant["id"]).view_count, lab.row(grant["id"]).last_viewed_at) == (0, None)

    viewed = lab.env.events("share.viewed")
    assert len(viewed) == 3
    for event in viewed:
        assert event.actor_user_id is None  # nobody: a link has no user
        assert (event.org_id, event.workspace_id) == (DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID)
        assert (event.target_type, event.target_id) == ("share", created["id"])
        assert (str(event.ip_address), event.user_agent) == ("203.0.113.7", "contractor/1.0")
        assert event.details == {
            "share_id": created["id"],
            "resource_type": "series",
            "resource_id": lab.series["pump"],
        }
    assert (await lab.alice.get(f"/api/shares/{created['id']}")).json()["view_count"] == 3

    # A change and a revocation, then every share event at once: no secret in any of them.
    r = await lab.alice.patch(f"/api/shares/{created['id']}", json={"password": "another password"})
    assert r.status_code == 200
    stored = [lab.row(created["id"]).password_hash]
    assert (await lab.alice.delete(f"/api/shares/{created['id']}")).status_code == 204
    events = lab.share_events()
    assert [e.action for e in events] == [
        "share.created",
        "share.created",
        "share.viewed",
        "share.viewed",
        "share.viewed",
        "share.updated",
        "share.revoked",
    ]
    serialized = json.dumps([[e.action, e.target_id, e.details, e.user_agent] for e in events], default=str)
    assert lab.series["pump"] in serialized
    hashes = [token_hash(token).hex(), base64.b64encode(token_hash(token)).decode()]
    no_secrets(serialized, token, PASSWORD, "another password", *stored, *hashes)
    # The admin's audit log shows the views, without an actor.
    listed = (await lab.alice.get("/api/admin/audit", params={"action": "share."})).json()
    assert {e["action"] for e in listed["items"]} == {
        "share.created",
        "share.viewed",
        "share.updated",
        "share.revoked",
    }
    no_secrets(json.dumps(listed), token, PASSWORD, "another password", *stored)


# Grants


async def test_grant_to_user_and_team(lab):
    lab.finding("pump", 7, 8)
    lab.finding("other", 7, 8)
    team = lab.team(MIA)
    grant = await lab.grant(NED)
    team_grant = await lab.share(
        resource_type="series",
        resource_id=lab.series["other"],
        subject={"type": "team", "id": str(team)},
        scope={"window": WINDOW},
    )
    assert grant["subject"] == {"type": "user", "id": str(NED), "name": "ned"}
    assert team_grant["subject"] == {"type": "team", "id": str(team), "name": "contractors"}
    for created in (grant, team_grant):
        assert "token" not in created and "path" not in created
        assert (created["expires_at"], created["has_password"]) == (None, False)
        assert lab.row(created["id"]).token_hash is None

    async with as_user(lab, NED) as ned, as_user(lab, MIA) as mia, as_user(lab, ADAM) as adam:
        # Ned has no role in the workspace: its routes do not exist for him, his grant does.
        assert (await ned.get(f"/api/series/{lab.series['pump']}")).status_code == 404
        assert (await ned.get("/api/findings")).status_code == 404
        summary = (await ned.get(f"/api/shared/{grant['id']}")).json()
        assert summary == {
            "resource_type": "series",
            "resource_name": "pump",
            "scope": {"layer": "raw", "window": WINDOW},
            "role": "viewer",
            "expires_at": None,
            "workspace": "default",
            "window": WINDOW,
        }
        series = (await ned.get(f"/api/shared/{grant['id']}/series")).json()
        theirs = (await lab.alice.get(f"/api/series/{lab.series['pump']}")).json()
        assert series == {k: v for k, v in theirs.items() if k not in NOT_SHARED}
        chart = (await ned.get(f"/api/shared/{grant['id']}/chart")).json()
        assert chart["window"] == {"from": str(FROM_NS), "to": str(TO_NS)} and chart["n_raw"] == 6
        assert (await ned.get(f"/api/shared/{grant['id']}/profile")).json()["profile"]["n_samples"] == 6
        findings = (await ned.get(f"/api/shared/{grant['id']}/findings")).json()
        assert {f["series_id"] for f in findings["items"]} == {lab.series["pump"]}
        # The scope binds a grantee as it binds a link.
        r = await ned.get(f"/api/shared/{grant['id']}/chart", params={"from": str(NS0), "to": str(FROM_NS)})
        assert (r.status_code, r.json()) == (422, {"detail": "outside_scope"})
        assert (await ned.get(f"/api/shared/{grant['id']}/overview")).status_code == 404
        # Nothing is written through a grant.
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert (await ned.request(method, f"/api/shared/{grant['id']}")).status_code == 405
        # It is Ned's: not the team's, not an admin's, and Ned has not the team's.
        for client in (mia, adam, lab.alice):
            for path in ("", "/series", "/chart", "/profile", "/findings"):
                r = await client.get(f"/api/shared/{grant['id']}{path}")
                assert (r.status_code, r.json()) == NOT_FOUND
        assert (await ned.get(f"/api/shared/{team_grant['id']}")).status_code == 404
        for key in ("x", str(uuid.uuid4()), grant["id"].replace("-", "")[:-1]):
            assert (await ned.get(f"/api/shared/{key}")).status_code == 404

        # Mia reads the team's grant as its member, and loses it with the membership.
        assert (await mia.get(f"/api/shared/{team_grant['id']}")).json()["resource_name"] == "other"
        assert (await mia.get(f"/api/shared/{team_grant['id']}/chart")).json()["n_raw"] == 6
        lab.env.sql("DELETE FROM team_members WHERE team_id = :t AND user_id = :u", t=team, u=MIA)
        for path in ("", "/series", "/chart", "/profile", "/findings"):
            r = await mia.get(f"/api/shared/{team_grant['id']}{path}")
            assert (r.status_code, r.json()) == NOT_FOUND
        lab.env.sql(
            "INSERT INTO team_members (org_id, team_id, user_id) VALUES (:o, :t, :u)",
            o=DEFAULT_ORG_ID,
            t=team,
            u=NED,
        )
        assert (await ned.get(f"/api/shared/{team_grant['id']}")).status_code == 200

        # A grant past its expiry is refused before the job has ended it.
        lab.env.sql(
            "UPDATE shares SET expires_at = now() - interval '1 second' WHERE id = :i", i=team_grant["id"]
        )
        assert (await ned.get(f"/api/shared/{team_grant['id']}/series")).status_code == 404
        lab.env.sql(
            "UPDATE shares SET expires_at = now() + interval '1 hour' WHERE id = :i", i=team_grant["id"]
        )
        assert (await ned.get(f"/api/shared/{team_grant['id']}/series")).status_code == 200

        # A disabled user and somebody who left the org have no grant.
        lab.env.sql("UPDATE users SET disabled_at = now() WHERE id = :u", u=NED)
        assert (await ned.get(f"/api/shared/{grant['id']}")).status_code == 404
        lab.env.sql("UPDATE users SET disabled_at = NULL WHERE id = :u", u=NED)
        assert (await ned.get(f"/api/shared/{grant['id']}")).status_code == 200
        membership = "org_memberships WHERE org_id = :o AND user_id = :u"
        lab.env.sql(f"DELETE FROM {membership}", o=DEFAULT_ORG_ID, u=NED)
        assert (await ned.get(f"/api/shared/{grant['id']}")).status_code == 404
        assert (await ned.get(f"/api/shared/{team_grant['id']}")).status_code == 404
        lab.env.sql(
            "INSERT INTO org_memberships (org_id, user_id, role) VALUES (:o, :u, 'member')",
            o=DEFAULT_ORG_ID,
            u=NED,
        )

        # The share ends: its user loses it at once.
        assert (await ned.get(f"/api/shared/{grant['id']}/chart")).status_code == 200
        assert (await lab.alice.delete(f"/api/shares/{grant['id']}")).status_code == 204
        for path in ("", "/series", "/chart", "/profile", "/findings"):
            r = await ned.get(f"/api/shared/{grant['id']}{path}")
            assert (r.status_code, r.json()) == NOT_FOUND
    # Another org's user never had it, also with the id in hand.
    async with as_user(lab, BOB, org=ORG_B) as bob:
        for share in (grant, team_grant):
            assert (await bob.get(f"/api/shared/{share['id']}")).status_code == 404
    # No grant gave a role: nothing but the share events was written, and no view counted.
    assert {e.action for e in lab.share_events()} == {"share.created", "share.revoked"}
    assert lab.env.scalar("SELECT sum(view_count) FROM shares") == 0


async def test_a_grant_whose_series_is_gone_is_not_found(lab):
    lab.bare_series("doomed")
    grant = await lab.grant(NED, "doomed", scope={})
    async with as_user(lab, NED) as ned:
        assert (await ned.get(f"/api/shared/{grant['id']}")).status_code == 200
        lab.env.sql("DELETE FROM series WHERE id = :s", s=lab.series["doomed"])
        assert (await ned.get(f"/api/shared/{grant['id']}")).status_code == 404
        assert (await ned.get("/api/shared-with-me")).json() == {"items": []}
    state = (await lab.alice.get(f"/api/shares/{grant['id']}")).json()
    assert (state["state"], state["resource_name"]) == ("active", None)


async def test_shared_with_me(lab):
    team = lab.team(NED, MIA)
    mine = await lab.grant(NED, label="admin's note")
    ours = await lab.share(
        resource_type="overview", subject={"type": "team", "id": str(team)}, scope={"days": 7}
    )
    await lab.link()  # a link is nobody's grant
    await lab.grant(ADAM, "other")

    async with as_user(lab, NED) as ned, as_user(lab, MIA) as mia, as_user(lab, ALICE) as alice:
        r = await ned.get("/api/shared-with-me")
        assert r.status_code == 200
        assert r.json() == {
            "items": [
                {
                    "id": ours["id"],
                    "resource_type": "overview",
                    "workspace": "default",
                    "scope": {"days": 7},
                    "role": "viewer",
                    "via": "team",
                    "team": "contractors",
                },
                {
                    "id": mine["id"],
                    "resource_type": "series",
                    "resource_name": "pump",
                    "workspace": "default",
                    "scope": {"layer": "raw", "window": WINDOW},
                    "role": "viewer",
                    "via": "user",
                },
            ]
        }
        no_secrets(r.text, "admin's note")
        # Each listed grant opens through its door.
        for item in r.json()["items"]:
            assert (await ned.get(f"/api/shared/{item['id']}")).status_code == 200
        assert [i["id"] for i in (await mia.get("/api/shared-with-me")).json()["items"]] == [ours["id"]]
        assert (await alice.get("/api/shared-with-me")).json() == {"items": []}

        # Ended and expired grants leave the list; a team's grant leaves with the membership.
        assert (await lab.alice.delete(f"/api/shares/{mine['id']}")).status_code == 204
        assert [i["id"] for i in (await ned.get("/api/shared-with-me")).json()["items"]] == [ours["id"]]
        lab.env.sql("DELETE FROM team_members WHERE user_id = :u", u=NED)
        assert (await ned.get("/api/shared-with-me")).json() == {"items": []}
        lab.env.sql("UPDATE shares SET expires_at = now() - interval '1 second' WHERE id = :i", i=ours["id"])
        assert (await mia.get("/api/shared-with-me")).json() == {"items": []}
    async with as_user(lab, BOB, org=ORG_B) as bob:
        assert (await bob.get("/api/shared-with-me")).json() == {"items": []}


# Findings and overview shares


async def test_findings_share_applies_its_filter(lab):
    wanted = [
        lab.finding("pump", 7, 8, severity="high", status="resolved"),
        lab.finding("pump", 9, 10, severity="critical", assignee=ADAM),
    ]
    lab.finding("pump", 8, 9, severity="low")  # another severity
    lab.finding("pump", 20, 21, severity="high")  # outside the window
    lab.finding("pump", 7, 8, severity="high", check="tby.spikes")  # another check
    lab.finding("other", 7, 8, severity="high")  # another series
    stored = {
        "filter": {
            "series_id": lab.series["pump"],
            "check_id": "tby.flatline",
            "severity": "critical,high",
            "status": "all",
        },
        "window": WINDOW,
    }
    created = await lab.share(resource_type="findings", subject={"type": "link"}, scope=stored)
    token = created["token"]
    assert created["scope"] == {
        "filter": stored["filter"] | {"severity": ["high", "critical"]},
        "window": WINDOW,
    }
    assert (created["resource_id"], created["resource_name"]) == (None, None)

    status, summary = await lab.get(token)
    assert status == 200 and (summary["resource_type"], summary["resource_name"]) == ("findings", None)
    assert summary["scope"] == created["scope"] and summary["window"] == WINDOW
    status, page = await lab.get(token, "/findings")
    assert status == 200 and [f["id"] for f in page["items"]] == wanted[::-1]
    theirs = (
        await lab.alice.get(
            "/api/findings",
            params={
                "series_id": lab.series["pump"],
                "check_id": "tby.flatline",
                "severity": "high,critical",
                "status": "all",
                "since": str(FROM_NS),
                "until": str(TO_NS),
            },
        )
    ).json()
    # The findings route's answer for that filter, without who works on a finding, its triage
    # note and the runs that found it: they are not part of what was shared.
    assert theirs["items"][0]["assignee"] == {"id": str(ADAM), "display_name": "adam"}
    left_out = {"assignee": None, "status_reason": None, "first_run_id": None, "last_run_id": None}
    assert page == theirs | {"items": [f | left_out for f in theirs["items"]]}
    assert str(ADAM) not in json.dumps(page) and "adam" not in json.dumps(page)

    # No filter parameter of the findings list is read.
    for params in (
        {"severity": "low"},
        {"series_id": lab.series["other"]},
        {
            "status": "open",
            "check_id": "tby.spikes",
            "since": "2020-01-01T00:00:00Z",
            "until": "2030-01-01T00:00:00Z",
        },
        {
            "asset": "x",
            "source_id": str(uuid.uuid4()),
            "q": "nothing",
            "assignee": "none",
            "dimension": "validity",
        },
        {"filter": "{}", "scope": "{}"},
    ):
        assert await lab.get(token, "/findings", params=params) == (200, page), params
    # Paging is the reader's.
    status, first = await lab.get(token, "/findings", params={"limit": 1})
    assert [f["id"] for f in first["items"]] == [wanted[1]] and first["next_cursor"]
    status, second = await lab.get(token, "/findings", params={"limit": 1, "cursor": first["next_cursor"]})
    assert [f["id"] for f in second["items"]] == [wanted[0]] and second["next_cursor"] is None
    assert (await lab.get(token, "/findings", params={"cursor": "nonsense"}))[0] == 422
    assert (await lab.get(token, "/findings", params={"limit": 501}))[0] == 422

    # Without a filter: the open and acknowledged findings of the workspace, as the findings page.
    open_token = (await lab.share(resource_type="findings", subject={"type": "link"}))["token"]
    status, page = await lab.get(open_token, "/findings", params={"status": "all"})
    assert status == 200 and len(page["items"]) == 5 and {f["status"] for f in page["items"]} == {"open"}
    # A grant shows the same list.
    granted = await lab.share(
        resource_type="findings", subject={"type": "user", "id": str(NED)}, scope=stored
    )
    async with as_user(lab, NED) as ned:
        r = await ned.get(f"/api/shared/{granted['id']}/findings", params={"severity": "low"})
        assert [f["id"] for f in r.json()["items"]] == wanted[::-1]


async def test_overview_share_uses_its_parameters(lab):
    lab.finding("pump", 7, 8)
    source = lab.env.scalar("SELECT source_id FROM series WHERE id = :s", s=lab.series["pump"])
    day = date(2026, 1, 3)
    for app in (lab.anon_app, *lab.env.apps):
        app.dependency_overrides[today] = lambda: day
    week = await lab.share(resource_type="overview", subject={"type": "link"}, scope={"days": 7})
    narrowed = await lab.share(
        resource_type="overview",
        subject={"type": "link"},
        scope={"days": 90, "asset": "nowhere/", "source": str(source)},
    )
    default = await lab.share(resource_type="overview", subject={"type": "link"})
    assert default["scope"] == {"days": 30}
    assert narrowed["scope"] == {"days": 90, "asset": "nowhere/", "source": str(source)}

    status, summary = await lab.get(week["token"])
    assert (status, summary["resource_type"], summary["scope"], summary["window"]) == (
        200,
        "overview",
        {"days": 7},
        None,
    )
    status, shown = await lab.get(week["token"], "/overview")
    assert status == 200 and shown["window"] == {"days": 7, "start": "2025-12-28", "end": "2026-01-03"}
    assert shown == (await lab.alice.get("/api/overview", params={"days": 7})).json()
    assert shown["series"]["total"] == 2
    # The overview's own parameters are not read.
    for params in ({"days": 90}, {"asset": "x", "source": str(uuid.uuid4())}, {"days": "x"}):
        assert await lab.get(week["token"], "/overview", params=params) == (200, shown), params
    status, shown = await lab.get(narrowed["token"], "/overview", params={"days": 7, "asset": ""})
    assert shown["window"]["days"] == 90 and shown["series"]["total"] == 0
    assert (
        shown
        == (
            await lab.alice.get(
                "/api/overview", params={"days": 90, "asset": "nowhere/", "source": str(source)}
            )
        ).json()
    )
    assert (await lab.get(default["token"], "/overview"))[1]["window"]["days"] == 30


# Management


async def test_roles_on_management_routes(lab):
    link = await lab.link()
    body = {"resource_type": "series", "resource_id": lab.series["pump"], "subject": {"type": "link"}}
    lab.env.sql(
        "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
        "VALUES (:o, :w, :u, 'editor')",
        o=DEFAULT_ORG_ID,
        w=DEFAULT_WORKSPACE_ID,
        u=NED,
    )

    def calls(client: AsyncClient) -> list[Any]:
        return [
            client.post("/api/shares", json=body),
            client.get("/api/shares"),
            client.get(f"/api/shares/{link['id']}"),
            client.patch(f"/api/shares/{link['id']}", json={"label": "taken over"}),
            client.delete(f"/api/shares/{link['id']}"),
        ]

    # A viewer and an editor see the workspace and may not manage its shares.
    for user in (MIA, NED):
        async with as_user(lab, user) as client:
            for call in calls(client):
                r = await call
                assert (r.status_code, r.json()) == (403, {"detail": "not allowed to manage"}), user
    # Without any role in the workspace it does not exist.
    lab.env.sql("DELETE FROM workspace_memberships WHERE user_id = :u", u=NED)
    async with as_user(lab, NED) as client:
        for call in calls(client):
            assert (await call).status_code == 404
    # Another org: its own workspace has no such share, and ours is not visible to it.
    async with as_user(lab, BOB, org=ORG_B) as bob:
        assert (await bob.get("/api/shares")).json() == {"items": [], "next": None}
        assert (await bob.get(f"/api/shares/{link['id']}")).status_code == 404
        assert (await bob.patch(f"/api/shares/{link['id']}", json={"label": "x"})).status_code == 404
        assert (await bob.delete(f"/api/shares/{link['id']}")).status_code == 404
        assert (await bob.post("/api/shares", json=body)).status_code == 404  # our series
        named = {"X-Tabayyun-Workspace": str(DEFAULT_WORKSPACE_ID)}
        for call in (
            bob.get("/api/shares", headers=named),
            bob.post("/api/shares", json=body, headers=named),
        ):
            assert (await call).status_code == 404
    row = lab.row(link["id"])
    assert (row.label, row.ended_at) == (None, None) and row.token_hash is not None
    assert lab.env.scalar("SELECT count(*) FROM shares") == 1
    # An org admin is admin of every workspace; so is a workspace's own admin.
    lab.env.sql(
        "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
        "VALUES (:o, :w, :u, 'admin')",
        o=DEFAULT_ORG_ID,
        w=DEFAULT_WORKSPACE_ID,
        u=NED,
    )
    for user in (ADAM, NED):
        async with as_user(lab, user) as client:
            created = await client.post("/api/shares", json=body)
            assert created.status_code == 201
            assert (await client.get("/api/shares")).status_code == 200
            assert (await client.get(f"/api/shares/{link['id']}")).status_code == 200
            r = await client.patch(f"/api/shares/{created.json()['id']}", json={"label": "mine"})
            assert r.status_code == 200
            assert (await client.delete(f"/api/shares/{created.json()['id']}")).status_code == 204

    # A share of another workspace of the same org is not found from this one.
    second = uuid.uuid4()
    lab.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'second')", i=second, o=DEFAULT_ORG_ID
    )
    there = {"X-Tabayyun-Workspace": str(second)}
    assert (await lab.alice.get("/api/shares", headers=there)).json() == {"items": [], "next": None}
    assert (await lab.alice.get(f"/api/shares/{link['id']}", headers=there)).status_code == 404
    assert (
        await lab.alice.patch(f"/api/shares/{link['id']}", json={"label": "x"}, headers=there)
    ).status_code == 404
    assert (await lab.alice.delete(f"/api/shares/{link['id']}", headers=there)).status_code == 404
    assert (await lab.alice.post("/api/shares", json=body, headers=there)).status_code == 404
    overview = await lab.alice.post(
        "/api/shares", json={"resource_type": "overview", "subject": {"type": "link"}}, headers=there
    )
    assert overview.status_code == 201
    assert lab.row(overview.json()["id"]).workspace_id == second
    assert (await lab.alice.get(f"/api/shares/{overview.json()['id']}")).status_code == 404
    assert lab.row(link["id"]).ended_at is None


async def test_validation_errors(lab):
    pump = lab.series["pump"]
    link = {"resource_type": "series", "resource_id": pump, "subject": {"type": "link"}}
    to_ned = link | {"subject": {"type": "user", "id": str(NED)}}
    lab.env.sql("UPDATE users SET disabled_at = now() WHERE id = :u", u=MIA)
    team_b = uuid.uuid4()
    lab.env.sql("INSERT INTO teams (id, org_id, name) VALUES (:i, :o, 'theirs')", i=team_b, o=ORG_B)
    in_b = lab.bare_series("b-meter", org=ORG_B, workspace=WORKSPACE_B)
    source_b = in_b  # `bare_series` gives the source the series' id
    soon = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    too_late = (datetime.now(UTC) + timedelta(days=366)).isoformat()
    cases: list[tuple[dict[str, Any], int, str | None]] = [
        # The resource must be a series of the caller's workspace.
        (link | {"resource_id": str(uuid.uuid4())}, 404, "not found"),
        (link | {"resource_id": in_b}, 404, "not found"),
        ({"resource_type": "series", "subject": {"type": "link"}}, 404, "not found"),
        (link | {"resource_type": "dataset"}, 422, "invalid_resource"),
        (link | {"resource_type": "overview"}, 422, "invalid_resource"),
        (link | {"resource_type": "findings"}, 422, "invalid_resource"),
        # The subject must be an active member or a team of the org.
        (link | {"subject": {"type": "user", "id": str(BOB)}}, 422, "unknown_subject"),
        (link | {"subject": {"type": "user", "id": str(MIA)}}, 422, "unknown_subject"),
        (link | {"subject": {"type": "user", "id": str(uuid.uuid4())}}, 422, "unknown_subject"),
        (link | {"subject": {"type": "user"}}, 422, "unknown_subject"),
        (link | {"subject": {"type": "team", "id": str(team_b)}}, 422, "unknown_subject"),
        (link | {"subject": {"type": "team", "id": str(NED)}}, 422, "unknown_subject"),
        (link | {"subject": {"type": "team"}}, 422, "unknown_subject"),
        (link | {"subject": {"type": "link", "id": str(NED)}}, 422, "invalid_subject"),
        (link | {"subject": {"type": "everyone"}}, 422, "invalid_subject"),
        (link | {"subject": {"type": "org"}}, 422, "invalid_subject"),
        # Only viewers for now.
        (link | {"role": "editor"}, 422, "role_not_supported"),
        (to_ned | {"role": "editor"}, 422, "role_not_supported"),
        (link | {"role": "admin"}, 422, "role_not_supported"),
        (link | {"role": ""}, 422, "role_not_supported"),
        # Expiry.
        (link | {"expires_at": past}, 422, "invalid_expiry"),
        (link | {"expires_at": too_late}, 422, "invalid_expiry"),
        (to_ned | {"expires_at": past}, 422, "invalid_expiry"),
        # Password.
        (link | {"password": "1234567"}, 422, "invalid_password"),
        (link | {"password": ""}, 422, "invalid_password"),
        (link | {"password": "x" * 201}, 422, "invalid_password"),
        (to_ned | {"password": PASSWORD}, 422, "invalid_password"),
        (link | {"label": "x" * 121}, 422, "invalid_label"),
        # Scope: unknown keys, wrong values, things of another org.
        (link | {"scope": {"layer": "corrected@v1"}}, 422, "invalid_scope"),
        (link | {"scope": {"layer": "raw", "widen": True}}, 422, "invalid_scope"),
        (link | {"scope": {"window": {"from_ns": 2, "to_ns": 1}}}, 422, "invalid_scope"),
        (link | {"scope": {"window": {"last_days": 0}}}, 422, "invalid_scope"),
        (link | {"scope": {"days": 30}}, 422, "invalid_scope"),
        (
            {"resource_type": "overview", "subject": {"type": "link"}, "scope": {"days": 14}},
            422,
            "invalid_scope",
        ),
        (
            {
                "resource_type": "overview",
                "subject": {"type": "link"},
                "scope": {"days": 7, "source": source_b},
            },
            422,
            "invalid_scope",
        ),
        (
            {
                "resource_type": "findings",
                "subject": {"type": "link"},
                "scope": {"filter": {"series_id": in_b}},
            },
            422,
            "invalid_scope",
        ),
        (
            {
                "resource_type": "findings",
                "subject": {"type": "link"},
                "scope": {"filter": {"source": source_b}},
            },
            422,
            "invalid_scope",
        ),
        (
            {"resource_type": "findings", "subject": {"type": "link"}, "scope": {"filter": {"q": "x"}}},
            422,
            "invalid_scope",
        ),
        # Malformed bodies are refused by the request model.
        (link | {"resource_id": "not-an-id"}, 422, None),
        (link | {"subject": "link"}, 422, None),
        (link | {"token": "A" * 43}, 422, None),
        (link | {"token_hash": "00"}, 422, None),
        (link | {"view_count": 5}, 422, None),
        (link | {"scope": "all"}, 422, None),
        (link | {"expires_at": "tomorrow"}, 422, None),
        ({"resource_type": "series", "resource_id": pump}, 422, None),
    ]
    for body, status, detail in cases:
        r = await lab.alice.post("/api/shares", json=body)
        assert r.status_code == status, (body, r.text)
        if detail is not None:
            assert r.json()["detail"] == detail, (body, r.text)
            if detail.startswith("invalid_"):
                [error] = r.json()["errors"]
                assert set(error) == {"field", "message"} and error["field"], r.text
    # A refused password is not echoed by the service's errors.
    r = await lab.alice.post("/api/shares", json=link | {"password": "short17"})
    assert "short17" not in r.text
    # Nothing was made and nothing logged; the same bodies without their fault are accepted.
    assert lab.env.scalar("SELECT count(*) FROM shares") == 0 and lab.share_events() == []
    for body in (
        link | {"expires_at": soon, "password": "12345678", "label": "x" * 120},
        to_ned | {"expires_at": soon},
    ):
        assert (await lab.alice.post("/api/shares", json=body)).status_code == 201, body
    for query in (
        "state=live",
        "resource_type=dataset",
        "subject_type=org",
        "resource_id=x",
        "cursor=nonsense",
    ):
        assert (await lab.alice.get(f"/api/shares?{query}")).status_code == 422, query
    for share_id in ("x", str(uuid.uuid4())):
        assert (await lab.alice.get(f"/api/shares/{share_id}")).status_code == 404
        assert (await lab.alice.patch(f"/api/shares/{share_id}", json={"label": "x"})).status_code == 404
        assert (await lab.alice.delete(f"/api/shares/{share_id}")).status_code == 404


async def test_already_shared_and_links_disabled(lab):
    team = lab.team(NED)
    first = await lab.grant(NED)
    body = {
        "resource_type": "series",
        "resource_id": lab.series["pump"],
        "subject": {"type": "user", "id": str(NED)},
    }
    # A second live grant for the same subject and resource, whatever its scope.
    for extra in ({}, {"scope": {"layer": "corrected"}}, {"label": "again"}):
        r = await lab.alice.post("/api/shares", json=body | extra)
        assert (r.status_code, r.json()) == (409, {"detail": "already_shared"})
    # Another subject, another resource and another resource type are other grants.
    for other in (
        body | {"subject": {"type": "user", "id": str(ADAM)}},
        body | {"subject": {"type": "team", "id": str(team)}},
        body | {"resource_id": lab.series["other"]},
        {"resource_type": "overview", "subject": {"type": "user", "id": str(NED)}},
        {"resource_type": "findings", "subject": {"type": "user", "id": str(NED)}},
    ):
        assert (await lab.alice.post("/api/shares", json=other)).status_code == 201, other
    # A resource without an id counts as one: no second overview grant for Ned here.
    for resource_type in ("overview", "findings"):
        r = await lab.alice.post(
            "/api/shares", json={"resource_type": resource_type, "subject": {"type": "user", "id": str(NED)}}
        )
        assert (r.status_code, r.json()) == (409, {"detail": "already_shared"})
    # In another workspace of the org he can have one too.
    second = uuid.uuid4()
    lab.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'second')", i=second, o=DEFAULT_ORG_ID
    )
    r = await lab.alice.post(
        "/api/shares",
        json={"resource_type": "overview", "subject": {"type": "user", "id": str(NED)}},
        headers={"X-Tabayyun-Workspace": str(second)},
    )
    assert r.status_code == 201
    # The index decides when two requests race past the check.
    with pytest.raises(Exception, match="uq_shares_live_grant"):
        lab.env.sql(
            "INSERT INTO shares (id, org_id, workspace_id, resource_type, subject_type, subject_id) "
            "VALUES (gen_random_uuid(), :o, :w, 'overview', 'user', :u)",
            o=DEFAULT_ORG_ID,
            w=DEFAULT_WORKSPACE_ID,
            u=NED,
        )
    # Once the first has ended, or has expired without the job having run, a new one is made.
    assert (await lab.alice.delete(f"/api/shares/{first['id']}")).status_code == 204
    second_grant = await lab.alice.post("/api/shares", json=body)
    assert second_grant.status_code == 201
    lab.env.sql(
        "UPDATE shares SET expires_at = now() - interval '1 second' WHERE id = :i",
        i=second_grant.json()["id"],
    )
    third = await lab.alice.post("/api/shares", json=body)
    assert third.status_code == 201
    row = lab.row(second_grant.json()["id"])
    assert (row.ended_reason, row.ended_at is not None) == ("expired", True)
    assert lab.row(third.json()["id"]).ended_at is None

    # Links are switched off: none can be made, grants can.
    link = {"resource_type": "series", "resource_id": lab.series["pump"], "subject": {"type": "link"}}
    assert (await lab.alice.post("/api/shares", json=link)).status_code == 201
    lab.env.sql("UPDATE workspaces SET public_links = false WHERE id = :w", w=DEFAULT_WORKSPACE_ID)
    for resource in (link, {"resource_type": "overview", "subject": {"type": "link"}}):
        r = await lab.alice.post("/api/shares", json=resource | {"password": PASSWORD})
        assert (r.status_code, r.json()) == (409, {"detail": "links_disabled"})
    assert (
        await lab.alice.post("/api/shares", json=body | {"resource_id": lab.series["other"]})
    ).status_code == 409
    r = await lab.alice.post("/api/shares", json=body | {"subject": {"type": "user", "id": str(ALICE)}})
    assert r.status_code == 201
    assert lab.env.scalar("SELECT count(*) FROM shares WHERE subject_type = 'link'") == 1


async def test_patch_label_expiry_password(lab):
    link = await lab.link(label="first")
    grant = await lab.grant(NED)
    token, lid, gid = link["token"], link["id"], grant["id"]
    stamp = lab.row(lid).updated_at

    async def patch(share_id: str, **body: Any) -> tuple[int, Any]:
        r = await lab.alice.patch(f"/api/shares/{share_id}", json=body)
        return r.status_code, r.json()

    # Label: set, trimmed, cleared.
    status, body = await patch(lid, label="  for the contractor ")
    assert status == 200 and body["label"] == "for the contractor"
    assert "token" not in body
    assert lab.row(lid).updated_at > stamp
    assert (await patch(lid, label=""))[1]["label"] is None
    assert await patch(lid, label="x" * 121) == (
        422,
        {"detail": "invalid_label", "errors": [{"field": "label", "message": "at most 120 characters"}]},
    )
    # Expiry: a link keeps one, within the longest; a grant may lose it.
    later = datetime.now(UTC) + timedelta(days=90)
    status, body = await patch(lid, expires_at=later.isoformat())
    assert status == 200 and datetime.fromisoformat(body["expires_at"]) == later
    for bad in (None, (datetime.now(UTC) - timedelta(minutes=1)).isoformat()):
        assert (await patch(lid, expires_at=bad))[1]["detail"] == "invalid_expiry"
    assert (await patch(lid, expires_at=(datetime.now(UTC) + timedelta(days=366)).isoformat()))[0] == 422
    assert lab.row(lid).expires_at == later
    status, body = await patch(gid, expires_at=(datetime.now(UTC) + timedelta(days=1000)).isoformat())
    assert status == 200 and body["expires_at"] is not None
    status, body = await patch(gid, expires_at=None)
    assert status == 200 and body["expires_at"] is None
    assert (await patch(gid, expires_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat()))[0] == 422
    # Password: set, replaced, removed; links only.
    assert (await lab.get(token))[0] == 200
    status, body = await patch(lid, password=PASSWORD)
    assert status == 200 and body["has_password"] is True
    no_secrets(json.dumps(body), token, PASSWORD)
    assert (await lab.get(token))[0] == 401
    assert (await lab.get(token, headers={PASSWORD_HEADER: PASSWORD}))[0] == 200
    assert (await patch(lid, password="another password"))[0] == 200
    assert (await lab.get(token, headers={PASSWORD_HEADER: PASSWORD}))[0] == 401
    assert (await lab.get(token, headers={PASSWORD_HEADER: "another password"}))[0] == 200
    for bad in ("short", "x" * 201):
        assert (await patch(lid, password=bad))[1]["detail"] == "invalid_password"
    assert (await lab.get(token, headers={PASSWORD_HEADER: "another password"}))[0] == 200
    status, body = await patch(lid, password=None)
    assert status == 200 and body["has_password"] is False and lab.row(lid).password_hash is None
    assert (await lab.get(token))[0] == 200
    for value in (PASSWORD, None):
        assert (await patch(gid, password=value))[1]["detail"] == "invalid_password"
    # Nothing else of a share can be changed.
    for body in (
        {"scope": {"window": None}},
        {"role": "editor"},
        {"subject": {"type": "user", "id": str(ADAM)}},
        {"resource_id": lab.series["other"]},
        {"resource_type": "overview"},
        {"token": "A" * 43},
        {"view_count": 0},
        {"ended_at": None},
        {"workspace_id": str(uuid.uuid4())},
    ):
        assert (await patch(lid, **body))[0] == 422, body
    row = lab.row(lid)
    assert row.scope == {"layer": "raw", "window": WINDOW} and str(row.resource_id) == lab.series["pump"]
    assert bytes(row.token_hash) == token_hash(token)
    # Unchanged values write no event; each change writes what changed, never a secret.
    before = len(lab.env.events("share.updated"))
    assert (await patch(lid, label=None, password=None, expires_at=later.isoformat()))[0] == 200
    assert (await patch(lid))[0] == 200
    events = lab.env.events("share.updated")
    assert len(events) == before
    assert [e.details for e in events if e.target_id == lid] == [
        {"label": {"before": "first", "after": "for the contractor"}},
        {"label": {"before": "for the contractor", "after": None}},
        {"expires_at": {"before": link["expires_at"].replace("Z", "+00:00"), "after": later.isoformat()}},
        {"password": "set"},
        {"password": "set"},
        {"password": "removed"},
    ]
    assert all(e.actor_user_id == ALICE and e.target_type == "share" for e in events)
    no_secrets(json.dumps([e.details for e in events]), token, PASSWORD, "another password")

    # An ended share, and one that has expired, cannot be changed.
    lab.env.sql("UPDATE shares SET expires_at = now() - interval '1 second' WHERE id = :i", i=gid)
    assert await patch(gid, expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat()) == (
        409,
        {"detail": "ended"},
    )
    assert (await lab.alice.delete(f"/api/shares/{lid}")).status_code == 204
    for body in ({"label": "x"}, {"password": PASSWORD}, {"expires_at": later.isoformat()}, {}):
        assert await patch(lid, **body) == (409, {"detail": "ended"})
    assert lab.row(lid).password_hash is None and lab.row(lid).label is None


async def test_revoke_is_idempotent_and_clears_hashes(lab):
    link = await lab.link(password=PASSWORD, label="kept")
    grant = await lab.grant(NED)
    token = link["token"]
    assert (await lab.get(token, headers={PASSWORD_HEADER: PASSWORD}))[0] == 200
    listed = (await lab.alice.get("/api/shares")).json()
    assert [s["id"] for s in listed["items"]] == [grant["id"], link["id"]] and listed["next"] is None

    assert (await lab.alice.delete(f"/api/shares/{link['id']}")).status_code == 204
    row = lab.row(link["id"])
    assert (row.ended_reason, row.token_hash, row.password_hash) == ("revoked", None, None)
    assert row.ended_at is not None and row.updated_at == row.ended_at
    # The row stays for the inventory, with its count and its label.
    assert (row.view_count, row.label, str(row.resource_id)) == (1, "kept", lab.series["pump"])
    assert await lab.get(token, headers={PASSWORD_HEADER: PASSWORD}) == NOT_FOUND

    # Again: 204, and nothing changes.
    for _ in range(2):
        assert (await lab.alice.delete(f"/api/shares/{link['id']}")).status_code == 204
    assert tuple(lab.row(link["id"])) == tuple(row)
    [event] = lab.env.events("share.revoked")
    assert (event.actor_user_id, event.target_id) == (ALICE, link["id"])
    assert event.details == {
        "resource_type": "series",
        "resource_id": lab.series["pump"],
        "subject_type": "link",
        "subject_id": None,
        "label": "kept",
    }

    # The token can never resolve again: not by a new hash on the row, not for a new link.
    with pytest.raises(Exception, match="ck_shares_hashes"):
        lab.env.sql("UPDATE shares SET token_hash = :h WHERE id = :i", h=token_hash(token), i=link["id"])
    assert (await lab.link())["token"] != token
    assert await lab.get(token) == NOT_FOUND

    # The inventory: ended shares by state, and the filters.
    async def ids(**params: str) -> list[str]:
        r = await lab.alice.get("/api/shares", params=params)
        assert r.status_code == 200, r.text
        no_secrets(r.text, token, PASSWORD)
        return [s["id"] for s in r.json()["items"]]

    newest = lab.env.scalar("SELECT id FROM shares ORDER BY created_at DESC LIMIT 1")
    assert await ids() == [str(newest), grant["id"]]
    assert await ids(state="ended") == [link["id"]]
    assert await ids(state="all") == [str(newest), grant["id"], link["id"]]
    assert await ids(state="all", subject_type="link") == [str(newest), link["id"]]
    assert await ids(subject_type="user") == [grant["id"]]
    assert await ids(subject_type="team") == []
    assert await ids(resource_type="series", resource_id=lab.series["pump"]) == [str(newest), grant["id"]]
    assert await ids(resource_id=lab.series["other"]) == []
    assert await ids(resource_type="overview", state="all") == []
    ended = (await lab.alice.get(f"/api/shares/{link['id']}")).json()
    assert (ended["state"], ended["has_password"], ended["view_count"]) == ("revoked", False, 1)
    assert ended["ended_at"] is not None
    # A grant is revoked the same way.
    assert (await lab.alice.delete(f"/api/shares/{grant['id']}")).status_code == 204
    assert lab.row(grant["id"]).ended_reason == "revoked"
    assert len(lab.env.events("share.revoked")) == 2


async def test_the_list_pages_by_fifty(lab):
    base = datetime(2026, 6, 1, tzinfo=UTC)
    for n in range(120):
        lab.env.sql(
            "INSERT INTO shares (id, org_id, workspace_id, resource_type, subject_type, subject_id, "
            "created_at) VALUES (gen_random_uuid(), :o, :w, 'overview', 'user', :u, :at)",
            o=DEFAULT_ORG_ID,
            w=DEFAULT_WORKSPACE_ID,
            u=uuid.uuid4(),
            at=base + timedelta(minutes=n // 2),  # pairs share a timestamp: the id breaks the tie
        )
    seen: list[str] = []
    cursor = None
    for expected in (50, 50, 20):
        r = await lab.alice.get("/api/shares", params={"cursor": cursor} if cursor else {})
        page = r.json()
        assert len(page["items"]) == expected
        seen += [s["id"] for s in page["items"]]
        cursor = page["next"]
    assert cursor is None and len(set(seen)) == 120
    order = lab.env.sql("SELECT id FROM shares ORDER BY created_at DESC, id DESC")
    assert seen == [str(i) for (i,) in order]


# The job and the workspace switch


async def test_expire_job_ends_expired_and_orphaned(lab, monkeypatch):
    lab.bare_series("doomed")
    lab.bare_series("b-meter", org=ORG_B, workspace=WORKSPACE_B)
    expired = await lab.link(password=PASSWORD)
    orphan = await lab.link("doomed", scope={}, password=PASSWORD)
    both = await lab.grant(NED, "doomed", scope={})
    grant = await lab.grant(NED)
    live = await lab.link(password=PASSWORD)
    endless = await lab.grant(ADAM)
    revoked = await lab.link()
    assert (await lab.alice.delete(f"/api/shares/{revoked['id']}")).status_code == 204
    # A share of another org: the job crosses orgs.
    theirs = str(uuid.uuid4())
    lab.env.sql(
        "INSERT INTO shares (id, org_id, workspace_id, resource_type, resource_id, subject_type, expires_at, "
        "token_hash) VALUES (:i, :o, :w, 'series', :s, 'link', :e, :h)",
        i=theirs,
        o=ORG_B,
        w=WORKSPACE_B,
        s=lab.series["b-meter"],
        e=datetime.now(UTC) + timedelta(days=1),
        h=b"\x01" * 32,
    )
    now = datetime.now(UTC)
    lab.env.sql("UPDATE shares SET expires_at = :e WHERE id = :i", e=now + timedelta(hours=1), i=theirs)
    lab.env.sql(
        "UPDATE shares SET expires_at = :e WHERE id = :i", e=now + timedelta(hours=1), i=expired["id"]
    )
    lab.env.sql("UPDATE shares SET expires_at = :e WHERE id = :i", e=now + timedelta(hours=1), i=grant["id"])
    lab.env.sql("UPDATE shares SET expires_at = :e WHERE id = :i", e=now + timedelta(hours=1), i=both["id"])
    revoked_row = tuple(lab.row(revoked["id"]))

    # Nothing is due yet.
    assert await shares_service.expire_shares(lab.plain, now) == 0
    # The series goes, and an hour passes: the expiry is met exactly (`<=`).
    lab.env.sql("DELETE FROM series WHERE id = :s", s=lab.series["doomed"])
    at = now + timedelta(hours=1)
    assert await shares_service.expire_shares(lab.plain, at - timedelta(microseconds=1)) == 2
    assert {str(i) for (i,) in lab.env.sql("SELECT id FROM shares WHERE ended_at IS NOT NULL")} == {
        orphan["id"],
        both["id"],
        revoked["id"],
    }
    assert await shares_service.expire_shares(lab.plain, at) == 3
    for share, reason in (
        (expired, "expired"),
        (grant, "expired"),
        (orphan, "resource_deleted"),
        (both, "resource_deleted"),
        ({"id": theirs}, "expired"),
    ):
        row = lab.row(share["id"])
        assert row.ended_reason == reason, share["id"]
        assert (row.token_hash, row.password_hash) == (None, None)
        assert row.ended_at in (at, at - timedelta(microseconds=1)) and row.updated_at == row.ended_at
    for share in (live, endless):
        row = lab.row(share["id"])
        assert (row.ended_at, row.ended_reason) == (None, None)
    assert lab.row(live["id"]).token_hash is not None and lab.row(live["id"]).password_hash is not None
    # What had ended before is left as it was, and a second run finds nothing.
    assert tuple(lab.row(revoked["id"])) == revoked_row
    assert await shares_service.expire_shares(lab.plain, at + timedelta(days=4000)) == 1  # `live`, in years
    assert lab.row(endless["id"]).ended_at is None
    assert await shares_service.expire_shares(lab.plain, at + timedelta(days=4000)) == 0

    # The API shows how each ended, and the ended links are gone for their tokens.
    states = {s["id"]: s["state"] for s in (await lab.alice.get("/api/shares?state=all")).json()["items"]}
    assert states == {
        expired["id"]: "expired",
        orphan["id"]: "resource_deleted",
        both["id"]: "resource_deleted",
        grant["id"]: "expired",
        live["id"]: "expired",
        endless["id"]: "active",
        revoked["id"]: "revoked",
    }
    for share in (expired, orphan, live):
        assert await lab.get(share["token"], headers={PASSWORD_HEADER: PASSWORD}) == NOT_FOUND
    # Nobody acted: the job writes no audit event.
    assert {e.action for e in lab.share_events()} == {"share.created", "share.revoked"}

    # The task runs the same function from the worker's session factory.
    fresh = await lab.link()
    lab.env.sql("UPDATE shares SET expires_at = now() - interval '1 second' WHERE id = :i", i=fresh["id"])
    monkeypatch.setattr(tasks.runtime, "session_factory", lambda: lab.plain)
    await tasks.expire_shares.func(0)
    row = lab.row(fresh["id"])
    assert (row.ended_reason, row.token_hash) == ("expired", None)
    await tasks.expire_shares.func(0)


async def test_the_functions_tell_nothing_but_the_share_and_its_org(lab):
    """`tabayyun_share_by_token` crosses orgs for the app login: it names the share and its
    org for the exact hash of a live link, and has nothing else to tell."""
    link = await lab.link(password=PASSWORD)
    ended = await lab.link()
    assert (await lab.alice.delete(f"/api/shares/{ended['id']}")).status_code == 204
    async with lab.plain() as session, session.begin():
        by_token = text("SELECT * FROM tabayyun_share_by_token(:h)")
        rows = (await session.execute(by_token, {"h": token_hash(link["token"])})).mappings().all()
        assert [dict(r) for r in rows] == [{"id": uuid.UUID(link["id"]), "org_id": DEFAULT_ORG_ID}]
        for other in (token_hash(ended["token"]), token_hash(link["token"])[:-1], b"", b"\x00" * 32):
            assert (await session.execute(by_token, {"h": other})).all() == []
        assert (await session.execute(by_token, {"h": None})).all() == []
        # Without an org the table itself shows the app login nothing.
        assert (await session.execute(text("SELECT count(*) FROM shares"))).scalar() == 0


async def test_public_links_switch(lab):
    link = await lab.link()
    grant = await lab.grant(NED)
    token = link["token"]
    url = f"/api/admin/workspaces/{DEFAULT_WORKSPACE_ID}"
    listed = (await lab.alice.get("/api/admin/workspaces")).json()
    assert [w["public_links"] for w in listed] == [True]
    assert (await lab.get(token))[0] == 200

    r = await lab.alice.patch(url, json={"public_links": False})
    assert r.status_code == 200 and r.json()["public_links"] is False
    assert r.json()["name"] == "default"
    [event] = lab.env.events("workspace.updated")
    assert event.details == {"public_links": {"before": True, "after": False}}
    assert (event.actor_user_id, event.workspace_id) == (ALICE, DEFAULT_WORKSPACE_ID)
    # Again: no change, no event.
    assert (await lab.alice.patch(url, json={"public_links": False})).status_code == 200
    assert len(lab.env.events("workspace.updated")) == 1

    # Every link of the workspace answers 404 and none can be made; the rows are untouched.
    for path in ("", "/series", "/chart", "/profile", "/findings"):
        assert await lab.get(token, path) == NOT_FOUND
    body = {"resource_type": "series", "resource_id": lab.series["pump"], "subject": {"type": "link"}}
    r = await lab.alice.post("/api/shares", json=body)
    assert (r.status_code, r.json()) == (409, {"detail": "links_disabled"})
    row = lab.row(link["id"])
    assert (row.ended_at, bytes(row.token_hash)) == (None, token_hash(token))
    assert (await lab.alice.get(f"/api/shares/{link['id']}")).json()["state"] == "active"
    # Grants are untouched, and so are the links of other workspaces.
    async with as_user(lab, NED) as ned:
        assert (await ned.get(f"/api/shared/{grant['id']}/chart")).status_code == 200
        assert len((await ned.get("/api/shared-with-me")).json()["items"]) == 1
    second = uuid.uuid4()
    lab.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'second')", i=second, o=DEFAULT_ORG_ID
    )
    elsewhere = await lab.alice.post(
        "/api/shares",
        json={"resource_type": "overview", "subject": {"type": "link"}},
        headers={"X-Tabayyun-Workspace": str(second)},
    )
    assert elsewhere.status_code == 201
    assert (await lab.get(elsewhere.json()["token"]))[0] == 200

    # Renaming does not switch them back on; switching on does, and the live links work again.
    r = await lab.alice.patch(url, json={"timezone": "Asia/Riyadh"})
    assert r.status_code == 200 and r.json()["public_links"] is False
    assert await lab.get(token) == NOT_FOUND
    r = await lab.alice.patch(url, json={"public_links": True})
    assert r.status_code == 200 and r.json()["public_links"] is True
    assert (await lab.get(token))[0] == 200
    assert (await lab.alice.post("/api/shares", json=body)).status_code == 201
    assert [e.details for e in lab.env.events("workspace.updated")][-1] == {
        "public_links": {"before": False, "after": True}
    }
    assert (await lab.alice.patch(url, json={"public_links": "maybe"})).status_code == 422
    # Only the workspace's admin switches it.
    for user, status in ((MIA, 403), (NED, 404)):
        async with as_user(lab, user) as client:
            assert (await client.patch(url, json={"public_links": False})).status_code == status
    async with as_user(lab, BOB, org=ORG_B) as bob:
        assert (await bob.patch(url, json={"public_links": False})).status_code == 404
    assert lab.env.scalar("SELECT public_links FROM workspaces WHERE id = :w", w=DEFAULT_WORKSPACE_ID) is True
    # A new workspace has links on.
    created = await lab.alice.post("/api/admin/workspaces", json={"name": "third"})
    assert created.status_code == 201 and created.json()["public_links"] is True


# The subjects of a grant (spec 041)


async def test_subjects_search_users_and_teams(lab):
    lab.team(name="Contractors")
    lab.team(name="Maintenance 100%", team_id=uuid.uuid4())
    lab.team(name="b_team", team_id=uuid.uuid4())
    url = "/api/shares/subjects"

    async def found(q: str | None = None) -> tuple[list[str], list[str]]:
        r = await lab.alice.get(url, params=None if q is None else {"q": q})
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"users", "teams"}
        assert all(set(u) == {"id", "name", "email"} for u in body["users"])
        assert all(set(t) == {"id", "name"} for t in body["teams"])
        return [u["name"] for u in body["users"]], [t["name"] for t in body["teams"]]

    # Without `q`: the org's members by name, never the bootstrap user or another org's.
    assert await found() == (["adam", "alice", "mia", "ned"], ["b_team", "Contractors", "Maintenance 100%"])
    listed = (await lab.alice.get(url)).json()
    assert [u["id"] for u in listed["users"]] == [str(ADAM), str(ALICE), str(MIA), str(NED)]
    assert listed["users"][0]["email"] == "adam@example.test"
    # The name or the email, anywhere in it, whatever the case; trimmed.
    assert await found("MI") == (["mia"], [])
    assert await found("  ned@EXAMPLE ") == (["ned"], [])
    assert await found("a") == (
        ["adam", "alice", "mia", "ned"],  # every email holds an "a"
        ["b_team", "Contractors", "Maintenance 100%"],
    )
    assert await found("contr") == ([], ["Contractors"])
    # `%`, `_` and `\` are searched for, not patterns.
    assert await found("%") == ([], ["Maintenance 100%"])
    assert await found("_") == ([], ["b_team"])
    assert await found("\\") == ([], [])
    assert await found("nobody-of-that-name") == ([], [])
    assert await found("   ") == await found()
    # A disabled member is not offered, as `create` would refuse them.
    lab.env.sql("UPDATE users SET disabled_at = now() WHERE id = :u", u=MIA)
    assert (await found())[0] == ["adam", "alice", "ned"]
    assert await found("mia") == ([], [])
    # At most 100 characters.
    assert (await lab.alice.get(url, params={"q": "x" * 100})).status_code == 200
    assert (await lab.alice.get(url, params={"q": "x" * 101})).status_code == 422
    # At most 20 of each, by name.
    for i in range(25):
        user = uuid.uuid4()
        lab.env.sql(
            "INSERT INTO users (id, email, display_name) VALUES (:i, :e, :n)",
            i=user,
            e=f"zed{i:02d}@example.test",
            n=f"zed {i:02d}",
        )
        lab.env.sql(
            "INSERT INTO org_memberships (org_id, user_id, role) VALUES (:o, :u, 'member')",
            o=DEFAULT_ORG_ID,
            u=user,
        )
        lab.team(name=f"zone {i:02d}", team_id=uuid.uuid4())
    users, teams = await found("z")
    assert users == [f"zed {i:02d}" for i in range(20)]
    assert teams == [f"zone {i:02d}" for i in range(20)]
    assert len((await found())[0]) == 20 and len((await found())[1]) == 20
    # Who is found can be granted to.
    picked = (await lab.alice.get(url, params={"q": "ned"})).json()["users"][0]["id"]
    assert picked == str(NED)
    assert (await lab.grant(NED))["subject"]["name"] == "ned"


async def test_subjects_roles_and_other_org(lab):
    lab.team(name="contractors")
    url = "/api/shares/subjects"
    lab.env.sql(
        "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
        "VALUES (:o, :w, :u, 'editor')",
        o=DEFAULT_ORG_ID,
        w=DEFAULT_WORKSPACE_ID,
        u=NED,
    )
    # A viewer and an editor of the workspace learn nothing about who is in the org.
    for user in (MIA, NED):
        async with as_user(lab, user) as client:
            r = await client.get(url, params={"q": "a"})
            assert (r.status_code, r.json()) == (403, {"detail": "not allowed to manage"}), user
    # Without a role in the workspace it does not exist.
    lab.env.sql("DELETE FROM workspace_memberships WHERE user_id = :u", u=NED)
    async with as_user(lab, NED) as client:
        assert (await client.get(url)).status_code == 404
    # An org admin and the workspace's own admin search.
    lab.env.sql(
        "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
        "VALUES (:o, :w, :u, 'admin')",
        o=DEFAULT_ORG_ID,
        w=DEFAULT_WORKSPACE_ID,
        u=NED,
    )
    for user in (ADAM, NED):
        async with as_user(lab, user) as client:
            body = (await client.get(url, params={"q": "contr"})).json()
            assert body == {"users": [], "teams": [{"id": str(TEAM), "name": "contractors"}]}
    # Another org finds its own people and none of ours, whatever it asks for.
    async with as_user(lab, BOB, org=ORG_B) as bob:
        assert (await bob.get(url)).json() == {
            "users": [{"id": str(BOB), "name": "bob", "email": "bob@example.test"}],
            "teams": [],
        }
        for q in ("alice", "example.test", "contractors", "a"):
            body = (await bob.get(url, params={"q": q})).json()
            assert {u["id"] for u in body["users"]} <= {str(BOB)}, q
            assert body["teams"] == [], q
        named = {"X-Tabayyun-Workspace": str(DEFAULT_WORKSPACE_ID)}
        assert (await bob.get(url, headers=named)).status_code == 404
    # Nobody signed in: no answer.
    assert (await lab.anon.get(url)).status_code == 401
    # The search writes nothing.
    assert lab.share_events() == []

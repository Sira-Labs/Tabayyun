"""Shares of a report (spec 049): a report shared by link, with a user and with a team; what
the two doors show of it and what they leave out; the issues that come and go; the report's
deletion, which ends its shares at once; and the job that ends what is left over.

The management routes run in dev auth mode with the principal overridden; the link door is
called through an app in oidc mode without any session (as `test_shares.py` does).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import pytest
import structlog
from httpx import ASGITransport, AsyncClient

from admin_support import ADAM, ALICE, BOB, CSRF, MIA, NED, ORG_B, WORKSPACE_B
from db.test_auth_flow import PUBLIC
from db.test_reports import MONDAY, World, seeded, yesterday
from db.test_shares import NOT_FOUND, PASSWORD, PASSWORD_HEADER, SECRET, anonymous_app, token_hash
from logs_support import configured
from tabayyun.authz.scope import Scope
from tabayyun.db import for_org
from tabayyun.db.models import DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID
from tabayyun.jobs import tasks
from tabayyun.services import shares as shares_service
from tabayyun.services.admin import audit

TEAM = uuid.UUID("00000000-0000-0000-0000-0000000000e2")
LINK_HEADERS = {"cache-control": "no-store", "referrer-policy": "no-referrer", "x-robots-tag": "noindex"}
# What a report and an issue say that a share does not show (spec 049, "What a reader gets").
RECIPIENT = "private-recipient@example.org"
SCHEDULE = "0 6 * * 1"
MAIL_ERROR = "550 5.1.1 the private reply of the mail server"
PRIVATE_KEYS = (
    "recipients",
    "schedule",
    "enabled",
    "next_run_at",
    "trigger",
    "mail_status",
    "mail_error",
    "mail_sent_at",
    "created_by",
)
# Every route of a door under a report share; `{issue}` is an issue's id.
REPORT_ROUTES = ("/report", "/report/issues/{issue}", "/report/issues/{issue}/series.csv")
REPORT_ROUTES += ("/report/issues/{issue}/report.pdf",)
OTHER_ROUTES = ("/series", "/chart", "/profile", "/findings", "/overview")


class Desk:
    """A workspace whose owner shares reports: `world` writes series, scores and issues,
    `alice` is the workspace's admin, `anon` nobody at all on an app in oidc mode."""

    def __init__(self, env, alice: AsyncClient, anon: AsyncClient, anon_app: Any, db_url: str) -> None:
        self.env, self.alice, self.anon, self.anon_app, self.db_url = env, alice, anon, anon_app, db_url
        self.world = World(env, alice)

    @property
    def plain(self):
        """The app's session factory without an org: what the job starts from."""
        return self.world.all_orgs

    async def share(self, report_id: str, subject: dict[str, str], **body: Any) -> dict[str, Any]:
        r = await self.alice.post(
            "/api/shares",
            json={"resource_type": "report", "resource_id": report_id, "subject": subject} | body,
        )
        assert r.status_code == 201, r.text
        return r.json()

    async def link(self, report_id: str, **body: Any) -> dict[str, Any]:
        return await self.share(report_id, {"type": "link"}, **body)

    async def grant(self, report_id: str, user: uuid.UUID, **body: Any) -> dict[str, Any]:
        return await self.share(report_id, {"type": "user", "id": str(user)}, **body)

    async def get(self, token: str, path: str = "", **kwargs: Any) -> tuple[int, Any]:
        """A link route as nobody: status and body."""
        r = await self.anon.get(f"/api/share/{token}{path}", **kwargs)
        return r.status_code, r.json()

    def row(self, share_id: str) -> Any:
        [row] = self.env.sql("SELECT * FROM shares WHERE id = :i", i=share_id)
        return row

    def as_user(self, user: uuid.UUID, **kwargs: Any) -> AsyncClient:
        return self.env.client(user, session_secret=SECRET, **kwargs)

    def bare_report(self, name: str, *, org=DEFAULT_ORG_ID, workspace=DEFAULT_WORKSPACE_ID) -> str:
        """A report written as the owner, in any org or workspace."""
        report_id = str(uuid.uuid4())
        self.env.sql(
            "INSERT INTO reports (org_id, workspace_id, id, name, days) VALUES (:o, :w, :i, :n, 7)",
            o=org,
            w=workspace,
            i=report_id,
            n=name,
        )
        return report_id


@pytest.fixture
async def desk(admin_env, db_url, tmp_path):
    cache = str(tmp_path)
    async with admin_env.client(ALICE, cache_url=cache, session_secret=SECRET) as alice:
        made = Desk(admin_env, alice, alice, None, db_url)
        anon_app = anonymous_app(db_url, cache, rate_limits=False)
        admin_env.apps.append(anon_app)
        async with AsyncClient(transport=ASGITransport(app=anon_app), base_url=PUBLIC) as anon:
            made.anon, made.anon_app = anon, anon_app
            yield made


def routes(issue_id: str) -> list[str]:
    return [path.format(issue=issue_id) for path in REPORT_ROUTES]


async def test_link_lists_and_reads_issues_and_files(desk):
    """An admin shares a report by link; without login the link lists the report's issues and
    reads one, its PDF and its CSV, byte for byte the signed-in downloads."""
    await seeded(desk.world, yesterday())
    report = await desk.world.report(recipients=[RECIPIENT], schedule=SCHEDULE)
    rid = report["id"]
    older = await desk.world.make(rid, MONDAY)
    newest = (await desk.alice.post(f"/api/reports/{rid}/issues", json={})).json()

    created = await desk.link(rid, label="for the asset owner")
    token = created["token"]
    assert (created["resource_type"], created["resource_id"]) == ("report", rid)
    assert (created["resource_name"], created["scope"], created["role"]) == ("Plant A, weekly", {}, "viewer")
    assert created["path"] == f"/share/{token}" and created["state"] == "active"
    assert bytes(desk.row(created["id"]).token_hash) == token_hash(token)
    [made] = desk.env.events("share.created")
    assert (made.details["resource_type"], made.details["resource_id"]) == ("report", rid)
    assert made.details["resource_name"] == "Plant A, weekly" and made.details["scope"] == {}
    assert token not in json.dumps(made.details)

    assert len(desk.anon.cookies) == 0
    status, summary = await desk.get(token)
    assert status == 200
    assert summary == {
        "resource_type": "report",
        "resource_name": "Plant A, weekly",
        "scope": {},
        "role": "viewer",
        "expires_at": summary["expires_at"],
        "workspace": "default",
        "window": None,
    }

    status, listed = await desk.get(token, "/report")
    assert status == 200
    refs = [
        {
            "id": newest["id"],
            "window_start": newest["window_start"],
            "window_end": newest["window_end"],
            "generated_at": newest["created_at"],
        },
        {
            "id": str(older.id),
            "window_start": "2026-12-07",
            "window_end": "2026-12-13",
            "generated_at": "2026-12-14T00:10:00Z",
        },
    ]
    assert listed == {"name": "Plant A, weekly", "days": 7, "asset": None, "source": None, "issues": refs}

    base = f"/api/reports/{rid}/issues/{newest['id']}"
    door = f"/api/share/{token}/report/issues/{newest['id']}"
    status, issue = await desk.get(token, f"/report/issues/{newest['id']}")
    assert status == 200
    theirs = (await desk.alice.get(base)).json()
    assert issue == refs[0] | {"content": theirs["content"]}
    assert (
        issue["content"]["series"]["listed"] == 3 and issue["content"]["report"]["name"] == "Plant A, weekly"
    )

    for name, media in (("series.csv", "text/csv; charset=utf-8"), ("report.pdf", "application/pdf")):
        signed_in = await desk.alice.get(f"{base}/{name}")
        through = await desk.anon.get(f"{door}/{name}")
        assert (signed_in.status_code, through.status_code) == (200, 200), name
        assert through.content == signed_in.content and len(through.content) > 100, name
        assert through.headers["content-type"] == signed_in.headers["content-type"] == media
        disposition = through.headers["content-disposition"]
        assert disposition == signed_in.headers["content-disposition"]
        assert disposition == f'attachment; filename="plant-a-weekly-{newest["window_end"]}.{name[-3:]}"'
        # The files carry the link door's headers too.
        assert {key: through.headers[key] for key in LINK_HEADERS} == LINK_HEADERS, name
        assert "set-cookie" not in through.headers and "etag" not in through.headers
    older_pdf = await desk.anon.get(f"/api/share/{token}/report/issues/{older.id}/report.pdf")
    assert older_pdf.status_code == 200 and older_pdf.content.startswith(b"%PDF")
    assert "plant-a-weekly-2026-12-13.pdf" in older_pdf.headers["content-disposition"]
    for path in routes(newest["id"]):
        r = await desk.anon.get(f"/api/share/{token}{path}")
        assert {key: r.headers[key] for key in LINK_HEADERS} == LINK_HEADERS, path

    # The share is of the report: an issue made after it is part of it.
    later = (await desk.alice.post(f"/api/reports/{rid}/issues", json={})).json()
    listed = (await desk.get(token, "/report"))[1]
    assert [i["id"] for i in listed["issues"]] == [later["id"], newest["id"], str(older.id)]
    assert (await desk.get(token, f"/report/issues/{later['id']}"))[0] == 200

    # Only `GET {door}` is the view: the list, the issues and the downloads count nothing.
    assert desk.row(created["id"]).view_count == 1
    [viewed] = desk.env.events("share.viewed")
    assert viewed.actor_user_id is None and viewed.target_id == created["id"]
    assert viewed.details == {"share_id": created["id"], "resource_type": "report", "resource_id": rid}
    # Nothing is written through the door: without the CSRF header an unsafe method is
    # refused before any route, with it there is no such route.
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        for path in routes(newest["id"]):
            url = f"/api/share/{token}{path}"
            assert (await desk.anon.request(method, url)).status_code == 403
            assert (await desk.anon.request(method, url, headers=CSRF)).status_code == 405
    assert len(desk.anon.cookies) == 0


async def test_a_switched_off_report_and_one_without_issues_can_be_shared(desk):
    """The definition as the door shows it: the asset prefix and the source's name; a report
    that is switched off and has no issue yet lists none."""
    source = (await desk.alice.post("/api/sources", json={"type": "synthetic", "name": "plant-sim"})).json()
    report = await desk.world.report(
        name="Quiet", days=30, asset="plant/a", source_id=source["id"], enabled=False, schedule=SCHEDULE
    )
    assert report["next_run_at"] is None
    token = (await desk.link(report["id"]))["token"]
    assert await desk.get(token, "/report") == (
        200,
        {"name": "Quiet", "days": 30, "asset": "plant/a", "source": "plant-sim", "issues": []},
    )
    assert (await desk.get(token))[1]["resource_name"] == "Quiet"
    # A renamed report is named as it is now; a source that is gone is no longer named.
    assert (
        await desk.alice.patch(f"/api/reports/{report['id']}", json={"name": "Louder"})
    ).status_code == 200
    desk.env.sql("DELETE FROM sources WHERE id = :s", s=source["id"])
    status, listed = await desk.get(token, "/report")
    assert (status, listed["name"], listed["source"]) == (200, "Louder", None)
    shown = (await desk.alice.get("/api/shares", params={"resource_type": "report"})).json()["items"]
    assert [s["resource_name"] for s in shown] == ["Louder"]


async def test_door_leaves_out_private_fields(desk):
    """Each answer of both doors has exactly the keys the spec names: nothing of the report's
    recipients and schedule, and nothing of who made an issue or what became of its email."""
    await seeded(desk.world, yesterday())
    report = await desk.world.report(recipients=[RECIPIENT], schedule=SCHEDULE)
    rid = report["id"]
    issue = (await desk.alice.post(f"/api/reports/{rid}/issues", json={})).json()
    desk.env.sql(
        "UPDATE report_issues SET mail_status = 'failed', mail_error = :e, trigger = 'schedule' "
        "WHERE id = :i",
        e=MAIL_ERROR,
        i=issue["id"],
    )
    # What the signed-in routes say, and a share must not.
    signed_in = (await desk.alice.get(f"/api/reports/{rid}")).json()
    assert signed_in["recipients"] == [RECIPIENT] and signed_in["schedule"] == SCHEDULE
    assert signed_in["enabled"] is True and signed_in["next_run_at"] is not None
    theirs = (await desk.alice.get(f"/api/reports/{rid}/issues/{issue['id']}")).json()
    assert (theirs["mail_status"], theirs["mail_error"], theirs["trigger"]) == (
        "failed",
        MAIL_ERROR,
        "schedule",
    )
    assert desk.world.issues(rid)[0].created_by == ALICE

    token = (await desk.link(rid))["token"]
    grant = await desk.grant(rid, NED)
    async with desk.as_user(NED) as ned:
        doors = (
            (desk.anon, f"/api/share/{token}"),
            (ned, f"/api/shared/{grant['id']}"),
        )
        for client, door in doors:
            summary = await client.get(door)
            listed = await client.get(f"{door}/report")
            one = await client.get(f"{door}/report/issues/{issue['id']}")
            assert [r.status_code for r in (summary, listed, one)] == [200, 200, 200], door
            assert set(summary.json()) == {
                "resource_type",
                "resource_name",
                "scope",
                "role",
                "expires_at",
                "workspace",
                "window",
            }
            assert set(listed.json()) == {"name", "days", "asset", "source", "issues"}
            for ref in listed.json()["issues"]:
                assert set(ref) == {"id", "window_start", "window_end", "generated_at"}
            assert set(one.json()) == {"id", "window_start", "window_end", "generated_at", "content"}
            # The content is the issue's stored copy, with the keys spec 048 gives it.
            content = one.json()["content"]
            assert content == theirs["content"]
            assert set(content) == {"version", "report", "workspace", "generated_at", "overview", "series"}
            assert set(content["report"]) == {"name", "days", "asset", "source"}
            # Around the content, no key and no value of what stays in the workspace; in the
            # content (spec 048's copy of the numbers), none of its values.
            around = json.dumps({k: v for k, v in one.json().items() if k != "content"})
            for text_ in (summary.text, listed.text, around):
                for word in (RECIPIENT, SCHEDULE, MAIL_ERROR, str(ALICE), rid, *PRIVATE_KEYS):
                    assert word not in text_, (door, word)
            for word in (
                RECIPIENT,
                SCHEDULE,
                MAIL_ERROR,
                str(ALICE),
                rid,
                "mail_",
                "created_by",
                "recipients",
            ):
                assert word not in one.text, (door, word)
            # The files are those of the reports API and say no more than it.
            for name in ("series.csv", "report.pdf"):
                file = await client.get(f"{door}/report/issues/{issue['id']}/{name}")
                assert file.status_code == 200
                for word in (RECIPIENT, MAIL_ERROR, str(ALICE)):
                    assert word.encode() not in file.content, (door, name, word)


async def test_issue_of_another_report_is_404(desk):
    """The id of an issue is all a reader may name. An issue of another report, an unknown id
    and an id that is none are the door's one 404, never a 500."""
    report = await desk.world.report()
    other = await desk.world.report(name="Other")
    mine = await desk.world.make(report["id"], MONDAY)
    theirs = await desk.world.make(other["id"], MONDAY)
    token = (await desk.link(report["id"]))["token"]
    grant = await desk.grant(report["id"], NED)
    odd = [
        str(theirs.id),
        str(uuid.uuid4()),
        report["id"],
        "x",
        str(mine.id)[:-1],
        str(mine.id).replace("-", "") + "0",
        f"{mine.id}%00",
        "%00",
        "%F0%9F%94%92",
        "9" * 400,
    ]
    async with desk.as_user(NED) as ned:
        for client, door in ((desk.anon, f"/api/share/{token}"), (ned, f"/api/shared/{grant['id']}")):
            assert (await client.get(f"{door}/report/issues/{mine.id}")).status_code == 200
            for issue_id in odd:
                for tail in ("", "/series.csv", "/report.pdf"):
                    r = await client.get(f"{door}/report/issues/{issue_id}{tail}")
                    assert (r.status_code, r.json()) == NOT_FOUND, (door, issue_id, tail)
            # A slash in the id is another path: no route at all.
            assert (await client.get(f"{door}/report/issues/..%2F{mine.id}")).status_code == 404
            # The other report's issue exists, for whoever may read that report.
            assert str(theirs.id) not in (await client.get(f"{door}/report")).text
        # A query parameter names nothing: the list and the issue are the share's.
        r = await desk.anon.get(
            f"/api/share/{token}/report", params={"report_id": other["id"], "issue_id": str(theirs.id)}
        )
        assert [i["id"] for i in r.json()["issues"]] == [str(mine.id)]
    # A grant's id that is none, with the report routes behind it.
    async with desk.as_user(NED) as ned:
        for share_id in ("x", "%00", str(uuid.uuid4()), grant["id"][:-1]):
            for path in routes(str(mine.id)):
                r = await ned.get(f"/api/shared/{share_id}{path}")
                assert (r.status_code, r.json()) == NOT_FOUND, (share_id, path)
    for bad in ("x", "%00", token[:-1], token + "A", str(uuid.uuid4())):
        for path in routes(str(mine.id)):
            assert await desk.get(bad, path) == NOT_FOUND, (bad, path)


async def test_routes_of_other_types_are_404_both_ways(desk):
    """A report share opens the report routes and no route of a series, a findings list or
    the overview; a share of those opens no report route, also with a real issue's id."""
    series = await desk.world.series("pump")
    report = await desk.world.report()
    issue = await desk.world.make(report["id"], MONDAY)
    token = (await desk.link(report["id"]))["token"]
    grant = await desk.grant(report["id"], NED)
    others = {
        "series": {"resource_type": "series", "resource_id": series},
        "findings": {"resource_type": "findings"},
        "overview": {"resource_type": "overview"},
    }
    links, grants = {}, {}
    for kind, body in others.items():
        made = await desk.alice.post("/api/shares", json=body | {"subject": {"type": "link"}})
        assert made.status_code == 201, made.text
        links[kind] = made.json()["token"]
        made = await desk.alice.post("/api/shares", json=body | {"subject": {"type": "user", "id": str(NED)}})
        assert made.status_code == 201, made.text
        grants[kind] = made.json()["id"]
    async with desk.as_user(NED) as ned:
        for client, door in ((desk.anon, f"/api/share/{token}"), (ned, f"/api/shared/{grant['id']}")):
            for path in routes(str(issue.id)):
                assert (await client.get(f"{door}{path}")).status_code == 200, (door, path)
            for path in OTHER_ROUTES:
                r = await client.get(f"{door}{path}")
                assert (r.status_code, r.json()) == (404, {"detail": "not found"}), (door, path)
        for kind in others:
            for client, door in (
                (desk.anon, f"/api/share/{links[kind]}"),
                (ned, f"/api/shared/{grants[kind]}"),
            ):
                assert (await client.get(door)).status_code == 200, (kind, door)
                for path in routes(str(issue.id)):
                    r = await client.get(f"{door}{path}")
                    assert (r.status_code, r.json()) == (404, {"detail": "not found"}), (kind, door, path)
    # Refusals of the link door carry its headers as its answers do.
    r = await desk.anon.get(f"/api/share/{links['series']}/report/issues/{issue.id}/report.pdf")
    assert {key: r.headers[key] for key in LINK_HEADERS} == LINK_HEADERS
    r = await desk.anon.get(f"/api/share/{token}/overview")
    assert {key: r.headers[key] for key in LINK_HEADERS} == LINK_HEADERS


async def test_grant_to_user_and_team(desk):
    """A user and a team member read a report grant through `/api/shared/{id}` and see it in
    `/api/shared-with-me` without a role in the workspace; nobody else does."""
    await seeded(desk.world, yesterday())
    report = await desk.world.report(recipients=[RECIPIENT])
    rid = report["id"]
    issue = (await desk.alice.post(f"/api/reports/{rid}/issues", json={})).json()
    desk.env.sql("INSERT INTO teams (id, org_id, name) VALUES (:i, :o, 'owners')", i=TEAM, o=DEFAULT_ORG_ID)
    desk.env.sql(
        "INSERT INTO team_members (org_id, team_id, user_id) VALUES (:o, :t, :u)",
        o=DEFAULT_ORG_ID,
        t=TEAM,
        u=MIA,
    )
    desk.env.sql("DELETE FROM workspace_memberships WHERE user_id = :u", u=MIA)
    grant = await desk.grant(rid, NED)
    team_grant = await desk.share(rid, {"type": "team", "id": str(TEAM)})
    assert grant["subject"] == {"type": "user", "id": str(NED), "name": "ned"}
    assert team_grant["subject"] == {"type": "team", "id": str(TEAM), "name": "owners"}
    for created in (grant, team_grant):
        assert "token" not in created and (created["expires_at"], created["scope"]) == (None, {})
        assert desk.row(created["id"]).token_hash is None
    base = f"/api/reports/{rid}/issues/{issue['id']}"
    files = {name: (await desk.alice.get(f"{base}/{name}")).content for name in ("series.csv", "report.pdf")}

    async with desk.as_user(NED) as ned, desk.as_user(MIA) as mia, desk.as_user(ADAM) as adam:
        for reader, share, via in (
            (ned, grant, {"via": "user"}),
            (mia, team_grant, {"via": "team", "team": "owners"}),
        ):
            # No role in the workspace: its routes do not exist for them, the grant does.
            assert (await reader.get(f"/api/reports/{rid}")).status_code == 404
            assert (await reader.get(base)).status_code == 404
            assert (await reader.get("/api/reports")).status_code == 404
            door = f"/api/shared/{share['id']}"
            summary = (await reader.get(door)).json()
            assert summary == {
                "resource_type": "report",
                "resource_name": "Plant A, weekly",
                "scope": {},
                "role": "viewer",
                "expires_at": None,
                "workspace": "default",
                "window": None,
            }
            listed = (await reader.get(f"{door}/report")).json()
            assert [i["id"] for i in listed["issues"]] == [issue["id"]]
            one = (await reader.get(f"{door}/report/issues/{issue['id']}")).json()
            assert one["content"]["series"]["listed"] == 3
            for name, body in files.items():
                file = await reader.get(f"{door}/report/issues/{issue['id']}/{name}")
                assert file.status_code == 200 and file.content == body, name
                assert file.headers["cache-control"] == "no-store"
                assert file.headers["content-disposition"].startswith("attachment; filename=")
            mine = (await reader.get("/api/shared-with-me")).json()["items"]
            assert mine == [
                {
                    "id": share["id"],
                    "resource_type": "report",
                    "resource_name": "Plant A, weekly",
                    "workspace": "default",
                    "scope": {},
                    "role": "viewer",
                }
                | via
            ]
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                assert (await reader.request(method, f"{door}/report")).status_code == 405
        # A grant is its subject's: not another member's, not an admin's, not the owner's.
        for client, share in (
            (mia, grant),
            (adam, grant),
            (desk.alice, grant),
            (ned, team_grant),
            (adam, team_grant),
        ):
            for path in ("", *routes(issue["id"])):
                r = await client.get(f"/api/shared/{share['id']}{path}")
                assert (r.status_code, r.json()) == NOT_FOUND, path
        # The team's grant goes with the membership, a user's with the revocation.
        desk.env.sql("DELETE FROM team_members WHERE team_id = :t AND user_id = :u", t=TEAM, u=MIA)
        assert (await mia.get(f"/api/shared/{team_grant['id']}/report")).status_code == 404
        assert (await mia.get("/api/shared-with-me")).json() == {"items": []}
        assert (await desk.alice.delete(f"/api/shares/{grant['id']}")).status_code == 204
        for path in ("", *routes(issue["id"])):
            r = await ned.get(f"/api/shared/{grant['id']}{path}")
            assert (r.status_code, r.json()) == NOT_FOUND, path
        assert (await ned.get("/api/shared-with-me")).json() == {"items": []}
    async with desk.as_user(BOB, org=ORG_B) as bob:
        for share in (grant, team_grant):
            for path in ("", *routes(issue["id"])):
                assert (await bob.get(f"/api/shared/{share['id']}{path}")).status_code == 404
    revoked = desk.env.events("share.revoked")[0].details
    assert (revoked["resource_type"], revoked["resource_id"]) == ("report", rid)
    # No grant gave a role or counted a view.
    assert desk.env.scalar("SELECT sum(view_count) FROM shares") == 0


async def test_validation_and_roles(desk):
    """A scope with a key is 422; a report of another workspace or org is 404; editors and
    viewers cannot share a report; the list is filtered by the report."""
    report = await desk.world.report()
    other = await desk.world.report(name="Other")
    rid = report["id"]
    link = {"resource_type": "report", "resource_id": rid, "subject": {"type": "link"}}
    for scope in ({"days": 7}, {"window": None}, {"issue": "x"}, {"layer": "raw"}, {"": 1}):
        r = await desk.alice.post("/api/shares", json=link | {"scope": scope})
        assert (r.status_code, r.json()["detail"]) == (422, "invalid_scope"), scope
        assert (
            r.json()["errors"][0]["field"] == "scope" and "unknown keys" in r.json()["errors"][0]["message"]
        )
    r = await desk.alice.post("/api/shares", json=link | {"scope": []})
    assert r.status_code == 422, r.text
    # No scope and an empty one are the same share.
    assert (await desk.link(rid, scope={}))["scope"] == (await desk.link(rid))["scope"] == {}

    # The report must be in the caller's workspace: 404, as for a series.
    second = uuid.uuid4()
    desk.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'second')", i=second, o=DEFAULT_ORG_ID
    )
    elsewhere = [
        desk.bare_report("in-org-b", org=ORG_B, workspace=WORKSPACE_B),
        desk.bare_report("in-the-second-workspace", workspace=second),
        str(uuid.uuid4()),
        None,
    ]
    for resource_id in elsewhere:
        for subject in ({"type": "link"}, {"type": "user", "id": str(NED)}):
            body = {"resource_type": "report", "subject": subject}
            r = await desk.alice.post(
                "/api/shares", json=body | ({"resource_id": resource_id} if resource_id else {})
            )
            assert (r.status_code, r.json()) == (404, {"detail": "not found"}), resource_id
    # A series' id is no report, and an id that is none is refused before anything is read.
    series = await desk.world.series("pump")
    r = await desk.alice.post("/api/shares", json=link | {"resource_id": series})
    assert r.status_code == 404
    for bad in ("x", "\x00", f"{rid}\x00"):
        assert (await desk.alice.post("/api/shares", json=link | {"resource_id": bad})).status_code == 422
    r = await desk.alice.post("/api/shares", json=link | {"role": "editor"})
    assert (r.status_code, r.json()["detail"]) == (422, "role_not_supported")
    r = await desk.alice.post("/api/shares", json=link | {"resource_type": "issue"})
    assert (r.status_code, r.json()["detail"]) == (422, "invalid_resource")
    assert "report" in r.json()["errors"][0]["message"]
    r = await desk.alice.post(
        "/api/shares", json={"resource_type": "overview", "resource_id": rid, "subject": {"type": "link"}}
    )
    assert (r.status_code, r.json()["detail"]) == (422, "invalid_resource")
    # One live grant per subject and report; another report is another resource.
    grant = await desk.grant(rid, NED)
    r = await desk.alice.post("/api/shares", json=link | {"subject": {"type": "user", "id": str(NED)}})
    assert (r.status_code, r.json()) == (409, {"detail": "already_shared"})
    await desk.grant(other["id"], NED)

    # Viewers and editors of the workspace, and a member without a role, cannot share it.
    desk.env.sql(
        "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
        "VALUES (:o, :w, :u, 'editor')",
        o=DEFAULT_ORG_ID,
        w=DEFAULT_WORKSPACE_ID,
        u=NED,
    )
    before = desk.env.scalar("SELECT count(*) FROM shares")
    async with desk.as_user(MIA) as viewer, desk.as_user(NED) as editor, desk.as_user(ADAM) as admin:
        for client in (viewer, editor):
            assert (await client.get(f"/api/reports/{rid}")).status_code == 200
            assert (await client.post("/api/shares", json=link)).status_code == 403
            assert (await client.get("/api/shares", params={"resource_type": "report"})).status_code == 403
            assert (await client.delete(f"/api/shares/{grant['id']}")).status_code == 403
        assert desk.env.scalar("SELECT count(*) FROM shares") == before
        made = await admin.post("/api/shares", json=link | {"label": "by adam"})
        assert made.status_code == 201 and made.json()["created_by"] == {"id": str(ADAM), "name": "adam"}
    async with desk.as_user(BOB, org=ORG_B, headers={"X-Tabayyun-Workspace": str(WORKSPACE_B)}) as bob:
        assert (await bob.post("/api/shares", json=link)).status_code == 404
        assert (await bob.get("/api/shares", params={"resource_id": rid})).json()["items"] == []

    # The list by report: `resource_type=report&resource_id=`.
    listed = (
        await desk.alice.get("/api/shares", params={"resource_type": "report", "resource_id": rid})
    ).json()
    assert len(listed["items"]) == 4 and {s["resource_id"] for s in listed["items"]} == {rid}
    assert {s["resource_name"] for s in listed["items"]} == {"Plant A, weekly"}
    theirs = (
        await desk.alice.get("/api/shares", params={"resource_type": "report", "resource_id": other["id"]})
    ).json()
    assert [s["resource_name"] for s in theirs["items"]] == ["Other"]
    assert (await desk.alice.get("/api/shares", params={"resource_type": "series"})).json()["items"] == []
    assert (await desk.alice.get("/api/shares", params={"resource_type": "issue"})).status_code == 422
    assert (await desk.alice.get("/api/shares", params={"resource_id": "x"})).status_code == 422

    # A change of a report share is its own event, with what changed and no secret.
    patched = await desk.alice.patch(
        f"/api/shares/{made.json()['id']}", json={"label": "renamed", "password": PASSWORD}
    )
    assert patched.status_code == 200 and patched.json()["has_password"] is True
    updated = desk.env.events("share.updated")[-1]
    assert updated.target_id == made.json()["id"] and updated.details["password"] == "set"
    assert PASSWORD not in json.dumps(updated.details)


async def test_deleting_the_report_ends_its_shares(desk):
    """Deleting the report ends its live shares in the same transaction: `resource_deleted`,
    hashes cleared, and the link answers the one 404 at once, before any job has run."""
    report = await desk.world.report()
    other = await desk.world.report(name="Other")
    rid = report["id"]
    issue = await desk.world.make(rid, MONDAY)
    link = await desk.link(rid, password=PASSWORD)
    grant = await desk.grant(rid, NED)
    revoked = await desk.link(rid)
    assert (await desk.alice.delete(f"/api/shares/{revoked['id']}")).status_code == 204
    revoked_row = tuple(desk.row(revoked["id"]))
    kept = await desk.link(other["id"])
    right = {PASSWORD_HEADER: PASSWORD}
    assert (await desk.get(link["token"], "/report", headers=right))[0] == 200
    assert desk.row(link["id"]).password_hash is not None

    before = datetime.now(UTC)
    assert (await desk.alice.delete(f"/api/reports/{rid}")).status_code == 204
    for share in (link, grant):
        row = desk.row(share["id"])
        assert row.ended_reason == "resource_deleted" and before <= row.ended_at <= datetime.now(UTC)
        assert (row.token_hash, row.password_hash) == (None, None) and row.updated_at == row.ended_at
    assert tuple(desk.row(revoked["id"])) == revoked_row
    assert desk.row(kept["id"]).ended_at is None and desk.row(kept["id"]).token_hash is not None

    # One 404 for the link, with and without its password, on every route.
    for path in ("", *routes(str(issue.id))):
        for headers in ({}, right):
            r = await desk.anon.get(f"/api/share/{link['token']}{path}", headers=headers)
            assert (r.status_code, r.json()) == NOT_FOUND, path
            assert {key: r.headers[key] for key in LINK_HEADERS} == LINK_HEADERS
    async with desk.as_user(NED) as ned:
        for path in ("", *routes(str(issue.id))):
            r = await ned.get(f"/api/shared/{grant['id']}{path}")
            assert (r.status_code, r.json()) == NOT_FOUND, path
        assert (await ned.get("/api/shared-with-me")).json() == {"items": []}
    assert (await desk.get(kept["token"], "/report"))[0] == 200

    # The inventory shows how they ended; an ended share cannot be changed.
    states = {s["id"]: s for s in (await desk.alice.get("/api/shares?state=all")).json()["items"]}
    for share in (link, grant):
        shown = states[share["id"]]
        assert (shown["state"], shown["resource_name"], shown["has_password"]) == (
            "resource_deleted",
            None,
            False,
        )
        assert shown["resource_id"] == rid
    assert states[revoked["id"]]["state"] == "revoked" and states[kept["id"]]["state"] == "active"
    r = await desk.alice.patch(f"/api/shares/{link['id']}", json={"label": "x"})
    assert (r.status_code, r.json()) == (409, {"detail": "ended"})
    assert (await desk.alice.delete(f"/api/shares/{link['id']}")).status_code == 204
    assert desk.row(link["id"]).ended_reason == "resource_deleted"

    # The audit log names how many shares the deletion ended, and nothing was revoked by anybody.
    deleted = desk.env.events("report.deleted")[0]
    assert deleted.target_id == rid and deleted.details["shares_ended"] == 2
    assert len(desk.env.events("share.revoked")) == 1
    # The job finds nothing left to end.
    assert await shares_service.expire_shares(desk.plain, datetime.now(UTC)) == 0
    # A report without shares says so.
    assert (await desk.alice.delete(f"/api/reports/{other['id']}")).status_code == 204
    assert desk.env.events("report.deleted")[1].details["shares_ended"] == 1
    lone = await desk.world.report(name="Lone")
    assert (await desk.alice.delete(f"/api/reports/{lone['id']}")).status_code == 204
    assert desk.env.events("report.deleted")[2].details["shares_ended"] == 0


async def test_a_share_made_while_its_report_is_deleted_does_not_outlive_it(desk):
    """Creation reads the report under a share lock and deletion locks it first: a share whose
    transaction is open while the report is deleted is ended by that deletion, not left live."""
    report = await desk.world.report()
    rid = uuid.UUID(report["id"])
    scope = Scope(org_id=DEFAULT_ORG_ID, workspace_id=DEFAULT_WORKSPACE_ID)
    actor = audit.Actor(user_id=ALICE, org_id=DEFAULT_ORG_ID, ip_address=None, user_agent=None)
    policy = shares_service.LinkPolicy(secret=SECRET, ttl=timedelta(days=30), max_ttl=timedelta(days=365))
    new = shares_service.NewShare(
        resource_type="report", resource_id=rid, subject_type="link", subject_id=None
    )
    in_org = for_org(desk.plain, DEFAULT_ORG_ID)
    async with in_org() as session:
        await session.begin()
        share, _token = await shares_service.create(
            session, scope, actor, new, links=policy, now=datetime.now(UTC)
        )
        # The share is written and not yet committed: the deletion has to wait for it.
        deletion = asyncio.create_task(desk.alice.delete(f"/api/reports/{rid}"))
        done, _pending = await asyncio.wait({deletion}, timeout=1.0)
        assert not done
        await session.commit()
    assert (await deletion).status_code == 204
    row = desk.row(str(share.id))
    assert (row.ended_reason, row.token_hash) == ("resource_deleted", None)
    assert desk.env.events("report.deleted")[0].details["shares_ended"] == 1
    # The other order: the report is gone, so there is nothing to share.
    r = await desk.alice.post(
        "/api/shares", json={"resource_type": "report", "resource_id": str(rid), "subject": {"type": "link"}}
    )
    assert r.status_code == 404


async def test_expire_job_ends_orphaned_report_shares(desk, monkeypatch):
    """A report that went without the API (here: deleted as the owner) leaves its shares
    live in the table. Their doors refuse at once; the job ends them as `resource_deleted`."""
    doomed = await desk.world.report(name="Doomed")
    stays = await desk.world.report(name="Stays")
    orphan = await desk.link(doomed["id"], password=PASSWORD)
    orphan_grant = await desk.grant(doomed["id"], NED)
    both = await desk.share(doomed["id"], {"type": "user", "id": str(ADAM)})
    live = await desk.link(stays["id"], password=PASSWORD)
    expired = await desk.grant(stays["id"], NED)
    # A report share of another org: the job crosses orgs.
    theirs_report = desk.bare_report("theirs", org=ORG_B, workspace=WORKSPACE_B)
    theirs = str(uuid.uuid4())
    desk.env.sql(
        "INSERT INTO shares (id, org_id, workspace_id, resource_type, resource_id, subject_type, expires_at, "
        "token_hash) VALUES (:i, :o, :w, 'report', :r, 'link', :e, :h)",
        i=theirs,
        o=ORG_B,
        w=WORKSPACE_B,
        r=theirs_report,
        e=datetime.now(UTC) + timedelta(days=1),
        h=b"\x02" * 32,
    )
    now = datetime.now(UTC)
    for share in (both, expired):
        desk.env.sql(
            "UPDATE shares SET expires_at = :e WHERE id = :i", e=now + timedelta(hours=1), i=share["id"]
        )
    assert await shares_service.expire_shares(desk.plain, now) == 0

    desk.env.sql("DELETE FROM reports WHERE id IN (:a, :b)", a=doomed["id"], b=theirs_report)
    assert desk.row(orphan["id"]).ended_at is None
    # Before the job: the doors already refuse, and the grant is not listed.
    right = {PASSWORD_HEADER: PASSWORD}
    for path in ("", "/report"):
        assert await desk.get(orphan["token"], path, headers=right) == NOT_FOUND
    async with desk.as_user(NED) as ned:
        assert (await ned.get(f"/api/shared/{orphan_grant['id']}/report")).status_code == 404
        assert [i["id"] for i in (await ned.get("/api/shared-with-me")).json()["items"]] == [expired["id"]]
    shown = (await desk.alice.get(f"/api/shares/{orphan['id']}")).json()
    assert (shown["state"], shown["resource_name"]) == ("active", None)

    at = now + timedelta(hours=1)
    assert await shares_service.expire_shares(desk.plain, at) == 5
    for share, reason in (
        (orphan, "resource_deleted"),
        (orphan_grant, "resource_deleted"),
        # Gone and expired: the report's deletion is the reason.
        (both, "resource_deleted"),
        ({"id": theirs}, "resource_deleted"),
        (expired, "expired"),
    ):
        row = desk.row(share["id"])
        assert row.ended_reason == reason, share["id"]
        assert (row.token_hash, row.password_hash) == (None, None) and row.ended_at == at
    row = desk.row(live["id"])
    assert (row.ended_at, row.ended_reason) == (None, None)
    assert row.token_hash is not None and row.password_hash is not None
    assert await shares_service.expire_shares(desk.plain, at) == 0
    assert (await desk.get(live["token"], "/report", headers=right))[0] == 200
    states = {s["id"]: s["state"] for s in (await desk.alice.get("/api/shares?state=all")).json()["items"]}
    assert states == {
        orphan["id"]: "resource_deleted",
        orphan_grant["id"]: "resource_deleted",
        both["id"]: "resource_deleted",
        expired["id"]: "expired",
        live["id"]: "active",
    }
    # Nobody acted: the job writes no audit event.
    assert {e.action for e in desk.env.events() if e.action.startswith("share.")} == {"share.created"}

    # The task runs the same function from the worker's session factory.
    desk.env.sql("DELETE FROM reports WHERE id = :i", i=stays["id"])
    monkeypatch.setattr(tasks.runtime, "session_factory", lambda: desk.plain)
    await tasks.expire_shares.func(0)
    assert desk.row(live["id"]).ended_reason == "resource_deleted"


async def test_password_on_every_route(desk):
    """A password-protected report link needs the header on every route, the files included."""
    report = await desk.world.report()
    issue = await desk.world.make(report["id"], MONDAY)
    created = await desk.link(report["id"], password=PASSWORD)
    token = created["token"]
    assert created["has_password"] is True
    every = ("", *routes(str(issue.id)))
    for path in every:
        r = await desk.anon.get(f"/api/share/{token}{path}")
        assert (r.status_code, r.json()) == (401, {"detail": "password_required"}), path
        assert {key: r.headers[key] for key in LINK_HEADERS} == LINK_HEADERS, path
        assert "content-disposition" not in r.headers
        for wrong in (PASSWORD + " ", "x", token):
            r = await desk.anon.get(f"/api/share/{token}{path}", headers={PASSWORD_HEADER: wrong})
            assert (r.status_code, r.json()) == (401, {"detail": "password_wrong"}), path
        # The password travels in its header only.
        r = await desk.anon.get(f"/api/share/{token}{path}", params={"password": PASSWORD})
        assert r.status_code == 401, path
    assert desk.row(created["id"]).view_count == 0 and desk.env.events("share.viewed") == []
    right = {PASSWORD_HEADER: PASSWORD}
    for path in every:
        r = await desk.anon.get(f"/api/share/{token}{path}", headers=right)
        assert r.status_code == 200, (path, r.text)
        assert PASSWORD.encode() not in r.content
    # No unlock state: the next request without the header is refused again.
    assert (await desk.get(token, "/report"))[0] == 401
    r = await desk.anon.get(f"/api/share/{token}/report/issues/{issue.id}/report.pdf")
    assert r.status_code == 401 and not r.content.startswith(b"%PDF")
    # A password of any printable characters, percent-encoded in the header.
    odd = "größer 100 % sicher"
    other = (await desk.link(report["id"], password=odd))["token"]
    r = await desk.anon.get(
        f"/api/share/{other}/report/issues/{issue.id}/series.csv", headers={PASSWORD_HEADER: quote(odd)}
    )
    assert r.status_code == 200 and r.content.startswith(b"series_id,")
    # A password removed by the admin opens the link without one.
    assert (
        await desk.alice.patch(f"/api/shares/{created['id']}", json={"password": None})
    ).status_code == 200
    assert (await desk.get(token, "/report"))[0] == 200


async def test_wrong_passwords_on_a_file_route_are_rate_limited(desk):
    """The files are behind the same limit of password attempts as the other routes."""
    report = await desk.world.report()
    issue = await desk.world.make(report["id"], MONDAY)
    token = (await desk.link(report["id"], password=PASSWORD))["token"]
    app = anonymous_app(desk.db_url, desk.anon_app.state.settings.cache_url)
    desk.env.apps.append(app)
    path = f"/api/share/{token}/report/issues/{issue.id}/report.pdf"
    async with AsyncClient(transport=ASGITransport(app=app), base_url=PUBLIC) as limited:
        for _ in range(10):
            r = await limited.get(path, headers={PASSWORD_HEADER: "wrong-password"})
            assert (r.status_code, r.json()) == (401, {"detail": "password_wrong"})
        r = await limited.get(path, headers={PASSWORD_HEADER: PASSWORD})
        assert r.status_code == 429 and not r.content.startswith(b"%PDF")
        assert {key: r.headers[key] for key in LINK_HEADERS} == LINK_HEADERS


async def test_pruned_issue_is_404(desk):
    """The list is read at the time of the request: a new issue appears, and one removed by
    the limit of 30 is the door's 404 afterwards, with its files."""
    report = await desk.world.report()
    rid = report["id"]
    made = [await desk.world.make(rid, MONDAY + timedelta(days=i)) for i in range(30)]
    token = (await desk.link(rid))["token"]
    grant = await desk.grant(rid, NED)
    oldest = str(made[0].id)
    listed = (await desk.get(token, "/report"))[1]["issues"]
    assert [i["id"] for i in listed] == [str(i.id) for i in reversed(made)]
    for path in routes(oldest)[1:]:
        assert (await desk.anon.get(f"/api/share/{token}{path}")).status_code == 200, path

    newest = await desk.world.make(rid, MONDAY + timedelta(days=30))
    listed = (await desk.get(token, "/report"))[1]["issues"]
    assert len(listed) == 30 and listed[0]["id"] == str(newest.id) and oldest not in {i["id"] for i in listed}
    async with desk.as_user(NED) as ned:
        for client, door in ((desk.anon, f"/api/share/{token}"), (ned, f"/api/shared/{grant['id']}")):
            for path in routes(oldest)[1:]:
                r = await client.get(f"{door}{path}")
                assert (r.status_code, r.json()) == NOT_FOUND, (door, path)
            assert (await client.get(f"{door}/report/issues/{newest.id}")).status_code == 200


async def test_the_token_is_in_no_log_line_of_the_report_routes(desk):
    """The link's token is in the path of every request of its door. No log line the API
    writes while it answers the report routes holds it, whether they answer or refuse."""
    report = await desk.world.report()
    issue = await desk.world.make(report["id"], MONDAY)
    link = await desk.link(report["id"], password=PASSWORD)
    token = link["token"]
    with structlog.testing.capture_logs() as lines:
        for path in (
            "",
            *routes(str(issue.id)),
            "/report/issues/x",
            f"/report/issues/{uuid.uuid4()}/report.pdf",
        ):
            await desk.anon.get(f"/api/share/{token}{path}")
            await desk.anon.get(f"/api/share/{token}{path}", headers={PASSWORD_HEADER: PASSWORD})
        await desk.anon.get(f"/api/share/{token}/overview", headers={PASSWORD_HEADER: PASSWORD})
        assert (await desk.alice.delete(f"/api/reports/{report['id']}")).status_code == 204
        await desk.anon.get(f"/api/share/{token}/report/issues/{issue.id}/series.csv")
    written = json.dumps(lines, default=str)
    assert {line["event"] for line in lines} >= {"share.refused", "share.resource_deleted"}
    for secret in (token, PASSWORD, "scrypt$", token_hash(token).hex()):
        assert secret not in written


@pytest.mark.parametrize("fmt", ["json", "console"])
async def test_the_token_is_in_no_written_line_of_the_report_routes(desk, capsys, fmt):
    """Spec 055: the same requests as the lines are written to stdout, in both formats, the
    access line of each request among them."""
    report = await desk.world.report()
    issue = await desk.world.make(report["id"], MONDAY)
    link = await desk.link(report["id"], password=PASSWORD)
    token = link["token"]
    with configured(fmt):
        capsys.readouterr()
        for path in ("", *routes(str(issue.id)), "/report/issues/x"):
            await desk.anon.get(f"/api/share/{token}{path}")
            await desk.anon.get(f"/api/share/{token}{path}", headers={PASSWORD_HEADER: PASSWORD})
        assert (await desk.alice.delete(f"/api/reports/{report['id']}")).status_code == 204
        await desk.anon.get(f"/api/share/{token}/report/issues/{issue.id}/series.csv")
        out = capsys.readouterr().out
    for secret in (token, PASSWORD, "scrypt$", token_hash(token).hex()):
        assert secret not in out
    assert "share.refused" in out and "share.resource_deleted" in out
    assert out.count("http.request") >= 2 * (2 + len(routes(str(issue.id)))) + 2
    assert f"/api/share/[token]/report/issues/{issue.id}/series.csv" in out
    if fmt == "json":
        lines = [json.loads(line) for line in out.splitlines()]
        # Every line of a request carries its id; the access lines name the door without the token.
        assert all("request_id" in line for line in lines)
        paths = {line["path"] for line in lines if line["event"] == "http.request"}
        assert all(path.startswith(("/api/share/[token]", "/api/reports/")) for path in paths), paths

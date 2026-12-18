"""Quality reports against the database (spec 048): the routes and their refusals, an issue's
content, CSV and PDF, the schedule, the email with its retries, retention and the audit log."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import UTC, date, datetime, timedelta
from email import message_from_bytes, policy

import pytest
from pypdf import PdfReader
from sqlalchemy import select

from admin_support import ADAM, BOB, MIA, NED, ORG_B, WORKSPACE_B
from fake_smtp import smtp  # noqa: F401  (fixture)
from tabayyun.db import for_org
from tabayyun.db.models import DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID, Report, ReportIssue
from tabayyun.mail import MailError, SmtpConfig
from tabayyun.services import overview as overview_service
from tabayyun.services import report_csv, report_pdf, reports

# A fixed clock for what the services are given: a Monday, ten past midnight UTC.
MONDAY = datetime(2026, 12, 14, 0, 10, tzinfo=UTC)
WEEKLY = "0 6 * * 1"
DUE = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
PUBLIC_URL = "https://tabayyun.example.org"
HEADER = [
    "series_id",
    "name",
    "asset_path",
    "unit",
    "source",
    "overall",
    "completeness",
    "timeliness",
    "validity",
    "accuracy",
    "consistency",
    "plausibility",
    "integrity",
    "open_findings",
    "new_findings",
]


def config_of(inbox) -> SmtpConfig:
    return SmtpConfig(
        host=inbox.host, port=inbox.port, starttls=False, username=None, password=None, sender="t@example.org"
    )


def mail_settings(inbox) -> dict:
    return {
        "smtp_host": inbox.host,
        "smtp_port": inbox.port,
        "smtp_starttls": False,
        "smtp_from": "Tabayyun <tabayyun@example.org>",
        "public_url": PUBLIC_URL,
    }


class World:
    """Series made through the API with nothing scored, and score days and findings written
    as the owner on the days a test names, so each test decides what a report reads."""

    def __init__(self, env, client) -> None:
        self.env, self.client = env, client
        app = env.apps[-1]
        self.all_orgs = app.state.session_factory
        self.factory = for_org(app.state.session_factory, DEFAULT_ORG_ID)

    async def series(self, name: str, asset_path: str | None = None) -> str:
        rows = "ts,value\n" + "".join(f"2026-01-01T{h:02d}:00:00Z,{h}\n" for h in range(24))
        r = await self.client.post(
            "/api/runs", files={"file": ("f.csv", rows.encode(), "text/csv")}, data={"series_id": name}
        )
        run = (await self.client.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded", run
        sid = run["series"][0]["id"]
        if asset_path is not None:
            patched = await self.client.patch(f"/api/series/{sid}", json={"asset_path": asset_path})
            assert patched.status_code == 200
        for table in ("findings", "scores", "score_days"):
            self.env.sql(f"DELETE FROM {table} WHERE series_id = :s", s=sid)
        return sid

    def score(self, series: str, day: date, overall: float, **dimensions: float) -> None:
        at = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
        columns = "".join(f", {d}" for d in dimensions)
        values = "".join(f", :{d}" for d in dimensions)
        self.env.sql(
            "INSERT INTO score_days (org_id, workspace_id, series_id, layer, day, overall, n_findings, "
            f"computed_at{columns}) VALUES (:o, :w, :s, 'raw', :d, :v, 0, :at{values})",
            o=DEFAULT_ORG_ID,
            w=DEFAULT_WORKSPACE_ID,
            s=series,
            d=day,
            v=overall,
            at=at,
            **dimensions,
        )

    def finding(self, series: str, day: date, severity: str, status: str = "open") -> None:
        at = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
        self.env.sql(
            "INSERT INTO findings (org_id, workspace_id, id, series_id, check_id, dimension, severity, "
            "window_start, window_end, summary, status, created_at) VALUES (:o, :w, gen_random_uuid(), :s, "
            "'tby.flatline', 'plausibility', :sev, :a, :b, 'x', :st, :at)",
            o=DEFAULT_ORG_ID,
            w=DEFAULT_WORKSPACE_ID,
            s=series,
            sev=severity,
            a=at - timedelta(hours=1),
            b=at,
            st=status,
            at=at,
        )

    async def report(self, **fields) -> dict:
        r = await self.client.post("/api/reports", json={"name": "Plant A, weekly", "days": 7} | fields)
        assert r.status_code == 201, r.text
        return r.json()

    def due_at(self, report_id: str, at: datetime) -> None:
        """Set the report's next firing, as if it had been created before `at`."""
        self.env.sql("UPDATE reports SET next_run_at = :t WHERE id = :i", t=at, i=report_id)

    async def make(self, report_id: str, now: datetime, **kwargs) -> ReportIssue:
        """An issue made by the service at `now` (the routes use the wall clock)."""
        async with self.factory() as session, session.begin():
            report = await session.get(Report, uuid.UUID(report_id))
            kwargs = {"trigger": "manual", "queue_mail": False} | kwargs
            return await reports.create_issue(session, report, now=now, **kwargs)

    def issues(self, report_id: str) -> list:
        return self.env.sql(
            "SELECT id, trigger, window_start, window_end, mail_status, mail_error, mail_sent_at, created_by "
            "FROM report_issues WHERE report_id = :r ORDER BY created_at, id",
            r=report_id,
        )

    def jobs(self, task: str) -> list:
        return self.env.sql(
            "SELECT args, queue_name, lock FROM procrastinate_jobs WHERE task_name = :t ORDER BY id", t=task
        )


def yesterday() -> date:
    return datetime.now(UTC).date() - timedelta(days=1)


# The routes


async def test_create_read_change_delete(admin_env):
    """A report is created, listed with its next firing, changed field by field and deleted;
    every change is in the audit log."""
    async with admin_env.client() as c:
        world = World(admin_env, c)
        before = datetime.now(UTC)
        created = await world.report(
            name="  Plant A, weekly ",
            asset=" plant/ ",
            schedule=" 0  6 * * 1",
            recipients=["Ops@Example.org", "ops@example.org"],
        )
        assert created["name"] == "Plant A, weekly" and created["days"] == 7
        assert (created["asset"], created["schedule"]) == ("plant/", WEEKLY)
        assert created["recipients"] == ["ops@example.org"] and created["enabled"] is True
        assert (created["source_id"], created["source_name"], created["last_issue"]) == (None, None, None)
        next_run = datetime.fromisoformat(created["next_run_at"])
        assert next_run > before and (next_run.weekday(), next_run.hour, next_run.minute) == (0, 6, 0)
        rid = created["id"]

        listed = (await c.get("/api/reports")).json()
        assert [r["id"] for r in listed["items"]] == [rid] and listed["next_cursor"] is None
        assert (await c.get(f"/api/reports/{rid}")).json() == created

        # A change keeps what it does not name; a null schedule removes it and the firing.
        source = await c.post("/api/sources", json={"type": "synthetic", "name": "plant-sim"})
        changed = await c.patch(
            f"/api/reports/{rid}", json={"days": 30, "schedule": None, "source_id": source.json()["id"]}
        )
        assert changed.status_code == 200, changed.text
        body = changed.json()
        assert (body["days"], body["schedule"], body["next_run_at"]) == (30, None, None)
        assert (body["source_id"], body["source_name"]) == (source.json()["id"], "plant-sim")
        assert body["name"] == "Plant A, weekly" and body["recipients"] == ["ops@example.org"]
        # Switched off, a schedule does not fire; switched on again it does.
        off = await c.patch(f"/api/reports/{rid}", json={"schedule": WEEKLY, "enabled": False})
        assert off.json()["next_run_at"] is None
        on = await c.patch(f"/api/reports/{rid}", json={"enabled": True})
        assert on.json()["next_run_at"] is not None
        # Nothing changed: no event.
        assert (await c.patch(f"/api/reports/{rid}", json={"days": 30})).status_code == 200
        # A deleted source leaves the report, which then covers every source.
        admin_env.sql("DELETE FROM sources WHERE id = :s", s=source.json()["id"])
        assert (await c.get(f"/api/reports/{rid}")).json()["source_id"] is None

        await world.make(rid, MONDAY)
        assert (await c.delete(f"/api/reports/{rid}")).status_code == 204
        assert (await c.get(f"/api/reports/{rid}")).status_code == 404
        assert admin_env.scalar("SELECT count(*) FROM report_issues") == 0
    actions = [e.action for e in admin_env.events() if e.action.startswith("report.")]
    assert actions == ["report.created", *["report.updated"] * 3, "report.deleted"]
    made = admin_env.events("report.created")[0]
    assert made.target_id == rid and made.workspace_id == DEFAULT_WORKSPACE_ID
    assert made.details["recipients"] == ["ops@example.org"] and made.details["schedule"] == WEEKLY
    first_change = admin_env.events("report.updated")[0].details
    assert (first_change["before"]["days"], first_change["after"]["days"]) == (7, 30)


async def test_reports_are_paged_newest_first(admin_env):
    async with admin_env.client() as c:
        world = World(admin_env, c)
        ids = [(await world.report(name=f"r{i}"))["id"] for i in range(3)]
        first = (await c.get("/api/reports", params={"limit": 2})).json()
        assert [r["id"] for r in first["items"]] == ids[:0:-1] and first["next_cursor"]
        rest = (await c.get("/api/reports", params={"limit": 2, "cursor": first["next_cursor"]})).json()
        assert [r["id"] for r in rest["items"]] == ids[:1] and rest["next_cursor"] is None
        assert (await c.get("/api/reports", params={"cursor": "nonsense"})).status_code == 422


ELEVEN = [f"a{i}@example.org" for i in range(11)]


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"name": ""}, "name"),
        ({"name": "x" * 121}, "name"),
        ({"name": "two\nlines"}, "name"),
        ({"name": "nul\x00byte"}, "name"),
        ({"days": 8}, "days"),
        ({"days": 0}, "days"),
        ({"asset": "a" * 201}, "asset"),
        ({"asset": "plant\x00"}, "asset"),
        ({"source_id": str(uuid.UUID(int=99))}, "source_id"),
        ({"source_id": "not-an-id"}, "source_id"),
        ({"source_id": "OTHER_WORKSPACE"}, "source_id"),
        ({"source_id": "OTHER_ORG"}, "source_id"),
        ({"schedule": "every monday"}, "schedule"),
        ({"schedule": "0 */6 * * *"}, "schedule"),
        ({"schedule": "*/5 * * * *"}, "schedule"),
        ({"schedule": "0 6 * * 1 " + "x" * 290}, "schedule"),
        ({"schedule": "0 6 * * 1\x00"}, "schedule"),
        ({"recipients": ELEVEN}, "recipients"),
        ({"recipients": ["a@example.org, b@example.org"]}, "recipients"),
        ({"recipients": ["a@example.org\x00"]}, "recipients"),
        ({"recipients": ["no-address"]}, "recipients"),
    ],
)
async def test_a_wrong_field_is_422_with_its_name(admin_env, change, field):
    """Each rule of the spec's "API": refused on creation and on a change, never stored, never 500."""
    async with admin_env.client() as c:
        world = World(admin_env, c)
        other = uuid.uuid4()
        admin_env.sql(
            "INSERT INTO workspaces (id, org_id, name) VALUES (:id, :o, 'second')", id=other, o=DEFAULT_ORG_ID
        )
        sources = {"OTHER_WORKSPACE": (DEFAULT_ORG_ID, other), "OTHER_ORG": (ORG_B, WORKSPACE_B)}
        if change.get("source_id") in sources:
            org, workspace = sources[change["source_id"]]
            change = {"source_id": str(uuid.uuid4())}
            admin_env.sql(
                "INSERT INTO sources (org_id, workspace_id, id, type, name) "
                "VALUES (:o, :w, :id, 'synthetic', 's')",
                o=org,
                w=workspace,
                id=change["source_id"],
            )
        r = await c.post("/api/reports", json={"name": "Weekly", "days": 7} | change)
        assert r.status_code == 422, r.text
        assert [e["field"] for e in r.json()["detail"]] == [field]
        assert admin_env.scalar("SELECT count(*) FROM reports") == 0
        kept = await world.report(name="Kept")
        r = await c.patch(f"/api/reports/{kept['id']}", json=change)
        assert r.status_code == 422, r.text
        assert [e["field"] for e in r.json()["detail"]] == [field]
        assert (await c.get(f"/api/reports/{kept['id']}")).json() == kept
    assert admin_env.events("report.updated") == []


async def test_requests_of_the_wrong_shape_are_422(admin_env):
    async with admin_env.client() as c:
        world = World(admin_env, c)
        kept = await world.report(name="Kept")
        for body in (
            {"name": "x"},  # no window
            {"name": "x", "days": "seven"},
            {"name": "x", "days": 7, "colour": "red"},
            {"name": "x", "days": 7, "recipients": "a@example.org"},
            {"name": 5, "days": 7},
        ):
            assert (await c.post("/api/reports", json=body)).status_code == 422, body
        for body in ({"name": None}, {"days": None}, {"recipients": None}, {"enabled": None}):
            r = await c.patch(f"/api/reports/{kept['id']}", json=body)
            assert r.status_code == 422 and r.json()["detail"][0]["message"] == "must not be null", body
        for body in ({"send": "perhaps"}, {"sent": True}):
            assert (await c.post(f"/api/reports/{kept['id']}/issues", json=body)).status_code == 422
        assert (await c.get("/api/reports/not-an-id")).status_code == 404
        assert (await c.get(f"/api/reports/{kept['id']}/issues/not-an-id")).status_code == 404
        assert (await c.get(f"/api/reports/{kept['id']}/issues/{uuid.uuid4()}/report.pdf")).status_code == 404
        assert (await c.get(f"/api/reports/{kept['id']}/issues", params={"limit": 31})).status_code == 422


async def test_a_taken_name_is_409_whatever_its_case(admin_env):
    async with admin_env.client() as c:
        world = World(admin_env, c)
        await world.report(name="Weekly")
        other = await world.report(name="Monthly")
        r = await c.post("/api/reports", json={"name": "WEEKLY", "days": 30})
        assert (r.status_code, r.json()["detail"]) == (409, "name_taken")
        r = await c.patch(f"/api/reports/{other['id']}", json={"name": " weekly "})
        assert (r.status_code, r.json()["detail"]) == (409, "name_taken")
        # Its own name in another case is no clash.
        assert (await c.patch(f"/api/reports/{other['id']}", json={"name": "MONTHLY"})).status_code == 200
    # Another workspace may use the name.
    async with admin_env.client(BOB, org=ORG_B, headers={"X-Tabayyun-Workspace": str(WORKSPACE_B)}) as b:
        assert (await b.post("/api/reports", json={"name": "Weekly", "days": 7})).status_code == 201


async def test_reading_needs_viewer_and_writing_the_admin_role(admin_env):
    """As alert rules (spec 031): a viewer reads reports and issues and downloads both files;
    only an admin of the workspace changes a report or makes an issue."""
    async with admin_env.client() as c:
        world = World(admin_env, c)
        report = await world.report(recipients=["ops@example.org"])
        issue = await world.make(report["id"], MONDAY)
    base = f"/api/reports/{report['id']}"
    reads = ["/api/reports", base, f"{base}/issues", f"{base}/issues/{issue.id}"]
    reads += [f"{base}/issues/{issue.id}/series.csv", f"{base}/issues/{issue.id}/report.pdf"]
    writes = [
        ("POST", "/api/reports", {"name": "Mine", "days": 7}),
        ("PATCH", base, {"days": 30}),
        ("POST", f"{base}/issues", {"send": False}),
        ("DELETE", base, None),
    ]
    async with admin_env.client(MIA) as viewer:
        for path in reads:
            assert (await viewer.get(path)).status_code == 200, path
        for method, path, body in writes:
            assert (await viewer.request(method, path, json=body)).status_code == 403, (method, path)
    async with admin_env.client(NED) as nobody:
        for path in reads:
            assert (await nobody.get(path)).status_code == 404, path
    async with admin_env.client(ADAM) as admin:
        assert (await admin.patch(base, json={"days": 30})).status_code == 200
        assert (await admin.post(f"{base}/issues", json={})).status_code == 201
    async with admin_env.client(BOB, org=ORG_B, headers={"X-Tabayyun-Workspace": str(WORKSPACE_B)}) as b:
        for path in reads[1:]:
            assert (await b.get(path)).status_code == 404, path
        assert (await b.get("/api/reports")).json()["items"] == []
    assert admin_env.scalar("SELECT count(*) FROM reports") == 1
    assert admin_env.scalar("SELECT days FROM reports") == 30


# An issue


async def seeded(world: World, end: date) -> dict[str, str]:
    """Three scored series of the window that ends `end`, one never scored, and findings."""
    low = await world.series("feeder-1", "plant/a")
    mid = await world.series("=cmd|' /C calc'!A0", "plant/a")
    high = await world.series("pump-7", "works/b")
    await world.series("never-scored", "plant/a")
    world.score(low, end - timedelta(days=3), 99.0)  # an older day of the same series
    world.score(low, end, 40.0, completeness=35.5, validity=90.0)
    world.score(mid, end - timedelta(days=6), 70.0, completeness=70.0)
    world.score(high, end, 95.0)
    world.finding(low, end, "critical")
    world.finding(low, end - timedelta(days=1), "high", status="acked")
    world.finding(low, end - timedelta(days=20), "low")  # open, but older than the window
    world.finding(mid, end - timedelta(days=2), "medium", status="resolved")
    return {"low": low, "mid": mid, "high": high}


async def test_an_issue_made_now_holds_the_overview_and_the_series(admin_env):
    end = yesterday()
    async with admin_env.client() as c:
        world = World(admin_env, c)
        ids = await seeded(world, end)
        # Scored today only: no part of today is in the report.
        today_only = await world.series("today-only", "plant/a")
        world.score(today_only, end + timedelta(days=1), 1.0)
        report = await world.report()
        r = await c.post(f"/api/reports/{report['id']}/issues", json={"send": False})
        assert r.status_code == 201, r.text
        issue = r.json()
        assert (issue["trigger"], issue["mail_status"], issue["mail_error"]) == ("manual", "none", None)
        assert issue["window_end"] == end.isoformat()
        assert issue["window_start"] == (end - timedelta(days=6)).isoformat()
        content = issue["content"]
        assert content["version"] == 1 and content["workspace"]
        assert content["report"] == {"name": "Plant A, weekly", "days": 7, "asset": None, "source": None}
        # Whole seconds in UTC, as the PDF's head prints it.
        assert content["generated_at"].endswith("Z") and "." not in content["generated_at"]
        # What `GET /api/overview` answers for the window, with yesterday as its last day.
        overview = content["overview"]
        assert overview["window"] == {"days": 7, "start": issue["window_start"], "end": issue["window_end"]}
        assert overview["series"] == {"total": 5, "scored": 3}
        overall = overview["tiles"][0]
        assert (overall["metric"], overall["n_series"], overall["min"]) == ("overall", 3, 40.0)
        assert overall["mean"] == pytest.approx((40.0 + 70.0 + 95.0) / 3)
        assert [p["day"] for p in overall["trend"]][-1] == end.isoformat()
        assert overview["findings"]["open"] == {"critical": 1, "high": 1, "medium": 0, "low": 1}
        assert len(overview["findings"]["days"]) == 7
        assert overview["worst"]["items"][0]["name"] == "feeder-1"
        assert isinstance(overview["worst"]["items"][0]["computed_at"], str)
        # One row per scored series, each one's newest day, lowest overall score first.
        series = content["series"]
        assert (series["total"], series["listed"]) == (3, 3)
        assert [row["series_id"] for row in series["rows"]] == [ids["low"], ids["mid"], ids["high"]]
        first = series["rows"][0]
        assert (first["name"], first["asset_path"], first["unit"]) == ("feeder-1", "plant/a", None)
        assert first["source"] and first["overall"] == 40.0
        assert (first["completeness"], first["validity"], first["accuracy"]) == (35.5, 90.0, None)
        # Unresolved now (also the old one), and first stored in the window (also the acked one).
        assert (first["open_findings"], first["new_findings"]) == (3, 2)
        assert (series["rows"][1]["open_findings"], series["rows"][1]["new_findings"]) == (0, 1)

        # Read back alone and in the list, which leaves the content out.
        base = f"/api/reports/{report['id']}/issues"
        assert (await c.get(f"{base}/{issue['id']}")).json() == issue
        listed = (await c.get(base)).json()
        assert listed == {"items": [{k: v for k, v in issue.items() if k != "content"}], "next_cursor": None}
        last = (await c.get(f"/api/reports/{report['id']}")).json()["last_issue"]
        assert last == listed["items"][0]
    [event] = admin_env.events("report.issue_created")
    assert event.details == {"issue_id": issue["id"], "trigger": "manual", "mail_queued": False}
    assert admin_env.scalar("SELECT created_by FROM report_issues") is not None


async def test_the_summary_and_the_series_come_from_one_read_of_the_scores(admin_env, monkeypatch):
    """A rescoring that commits while an issue is made must not split its two parts."""
    reads = []
    read = overview_service.latest_scores

    async def counted(*args, **kwargs):
        reads.append(args[2:])
        return await read(*args, **kwargs)

    monkeypatch.setattr(overview_service, "latest_scores", counted)
    async with admin_env.client() as c:
        world = World(admin_env, c)
        await seeded(world, yesterday())
        report = await world.report()
        r = await c.post(f"/api/reports/{report['id']}/issues", json={"send": False})
        assert r.status_code == 201, r.text
        content = r.json()["content"]
    assert len(reads) == 1
    assert content["overview"]["series"]["scored"] == content["series"]["total"] == 3


async def test_filters_narrow_the_issue(admin_env):
    end = yesterday()
    async with admin_env.client() as c:
        world = World(admin_env, c)
        ids = await seeded(world, end)
        report = await world.report(asset="works/")
        issue = (await c.post(f"/api/reports/{report['id']}/issues", json={})).json()
        assert issue["content"]["report"]["asset"] == "works/"
        assert [row["series_id"] for row in issue["content"]["series"]["rows"]] == [ids["high"]]
        assert issue["content"]["overview"]["series"] == {"total": 1, "scored": 1}
        # The source list narrows with the report: only the source the matched series
        # belong to, counting only those series.
        narrowed = issue["content"]["overview"]["sources"]
        assert [s["n_series"] for s in narrowed] == [1]
        upload = narrowed[0]["id"]
        # Another source of the workspace is not in the narrowed issue, and there is no
        # source row for it on the share door either: the issue is the only thing a link
        # reader sees.
        extra = (await c.post("/api/sources", json={"type": "synthetic", "name": "Historian"})).json()
        again = (await c.post(f"/api/reports/{report['id']}/issues", json={})).json()
        assert [s["id"] for s in again["content"]["overview"]["sources"]] == [upload]
        # The unfiltered report of the same workspace lists every source.
        whole = await world.report(name="Whole workspace")
        whole_issue = (await c.post(f"/api/reports/{whole['id']}/issues", json={})).json()
        assert {s["id"] for s in whole_issue["content"]["overview"]["sources"]} == {upload, extra["id"]}
        source = admin_env.sql("SELECT id, name FROM sources WHERE id = :s", s=upload)[0]
        named = await world.report(name="By source", source_id=str(source.id))
        made = (await c.post(f"/api/reports/{named['id']}/issues", json={})).json()
        assert made["content"]["report"]["source"] == {"id": str(source.id), "name": source.name}
        assert [s["id"] for s in made["content"]["overview"]["sources"]] == [str(source.id)]
        assert made["content"]["overview"]["sources"][0]["n_series"] == 4


async def test_csv_and_pdf_of_an_issue(admin_env):
    end = yesterday()
    async with admin_env.client() as c:
        world = World(admin_env, c)
        await seeded(world, end)
        report = await world.report()
        issue = (await c.post(f"/api/reports/{report['id']}/issues", json={})).json()
        base = f"/api/reports/{report['id']}/issues/{issue['id']}"
        name = f"plant-a-weekly-{end.isoformat()}"

        sheet = await c.get(f"{base}/series.csv")
        assert sheet.status_code == 200 and sheet.headers["content-type"] == "text/csv; charset=utf-8"
        assert sheet.headers["content-disposition"] == f'attachment; filename="{name}.csv"'
        assert sheet.headers["cache-control"] == "no-store"
        header, *rows = list(csv.reader(io.StringIO(sheet.content.decode("utf-8"), newline="")))
        assert header == HEADER and len(rows) == 3
        assert [row[1] for row in rows] == ["feeder-1", "'=cmd|' /C calc'!A0", "pump-7"]
        assert rows[0][5:8] == ["40.0", "35.5", ""] and rows[0][-2:] == ["3", "2"]

        pdf = await c.get(f"{base}/report.pdf")
        assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf"
        assert pdf.headers["content-disposition"] == f'attachment; filename="{name}.pdf"'
        assert pdf.headers["cache-control"] == "no-store"
        text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf.content)).pages)
        assert "Plant A, weekly" in text and f"{issue['window_start']} to {issue['window_end']}" in text
        assert "Overall 68.3 40.0 3" in text and "feeder-1" in text
        # Drawn from the stored content: a second request gives the same bytes.
        assert (await c.get(f"{base}/report.pdf")).content == pdf.content


async def test_an_issue_is_a_copy(admin_env):
    """Renaming or deleting a series, resolving its findings and renaming the report afterwards
    change neither the issue nor its files."""
    end = yesterday()
    async with admin_env.client() as c:
        world = World(admin_env, c)
        ids = await seeded(world, end)
        report = await world.report()
        issue = (await c.post(f"/api/reports/{report['id']}/issues", json={})).json()
        base = f"/api/reports/{report['id']}/issues/{issue['id']}"
        sheet, pdf = (await c.get(f"{base}/series.csv")).content, (await c.get(f"{base}/report.pdf")).content

        assert (await c.patch(f"/api/series/{ids['low']}", json={"name": "renamed"})).status_code == 200
        admin_env.sql("UPDATE findings SET status = 'resolved'")
        admin_env.sql("DELETE FROM score_days WHERE series_id = :s", s=ids["high"])
        assert (await c.patch(f"/api/reports/{report['id']}", json={"name": "Renamed"})).status_code == 200

        assert (await c.get(base)).json() == issue
        again = await c.get(f"{base}/series.csv")
        assert again.content == sheet and (await c.get(f"{base}/report.pdf")).content == pdf
        # The file keeps the name the report had when the issue was made.
        assert f"plant-a-weekly-{end.isoformat()}.csv" in again.headers["content-disposition"]
        # A new issue reads the present.
        new = (await c.post(f"/api/reports/{report['id']}/issues", json={})).json()
        assert new["content"]["report"]["name"] == "Renamed"
        assert [row["name"] for row in new["content"]["series"]["rows"]] == ["renamed", "=cmd|' /C calc'!A0"]
        assert new["content"]["series"]["rows"][0]["open_findings"] == 0


async def test_the_window_ends_yesterday(admin_env):
    """Made at 00:10 UTC on Monday 14 December, an issue covers 7 to 13 December and nothing
    of the 14th."""
    async with admin_env.client() as c:
        world = World(admin_env, c)
        sunday, monday = date(2026, 12, 13), date(2026, 12, 14)
        old = await world.series("old")
        edge = await world.series("edge")
        fresh = await world.series("fresh")
        world.score(old, date(2026, 12, 6), 10.0)  # the day before the window
        world.score(edge, date(2026, 12, 7), 50.0)  # its first day
        world.score(edge, monday, 5.0)  # today: not read
        world.score(fresh, monday, 20.0)
        world.finding(edge, monday, "critical")
        world.finding(edge, sunday, "low")
        report = await world.report()
        issue = await world.make(report["id"], MONDAY)
        assert (issue.window_start, issue.window_end) == (date(2026, 12, 7), sunday)
        content = issue.content
        assert content["generated_at"] == "2026-12-14T00:10:00Z"
        assert content["overview"]["window"] == {"days": 7, "start": "2026-12-07", "end": "2026-12-13"}
        assert [(row["name"], row["overall"]) for row in content["series"]["rows"]] == [("edge", 50.0)]
        assert [p["day"] for p in content["overview"]["tiles"][0]["trend"]] == ["2026-12-07"]
        days = content["overview"]["findings"]["days"]
        assert [d["day"] for d in days][-1] == "2026-12-13" and sum(d["critical"] for d in days) == 0
        assert content["series"]["rows"][0]["new_findings"] == 1
        # A minute before midnight the window is a day earlier.
        earlier = await world.make(report["id"], MONDAY - timedelta(minutes=11))
        assert (earlier.window_start, earlier.window_end) == (date(2026, 12, 6), date(2026, 12, 12))


async def test_a_workspace_without_scores_gets_an_issue_that_says_so(admin_env):
    async with admin_env.client() as c:
        world = World(admin_env, c)
        report = await world.report()
        issue = (await c.post(f"/api/reports/{report['id']}/issues", json={})).json()
        assert issue["content"]["series"] == {"total": 0, "listed": 0, "rows": []}
        base = f"/api/reports/{report['id']}/issues/{issue['id']}"
        assert (await c.get(f"{base}/series.csv")).text == ",".join(HEADER) + "\r\n"
        pdf = (await c.get(f"{base}/report.pdf")).content
        text = PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
        assert "Plant A, weekly" in text and "No series was scored in this window" in text


async def test_the_31st_issue_removes_the_oldest(admin_env):
    async with admin_env.client() as c:
        world = World(admin_env, c)
        report = await world.report()
        other = await world.report(name="Other")
        kept = await world.make(other["id"], MONDAY - timedelta(days=400))
        made = [await world.make(report["id"], MONDAY + timedelta(days=i)) for i in range(30)]
        assert len(world.issues(report["id"])) == 30
        newest = await world.make(report["id"], MONDAY + timedelta(days=30))
        left = [row.id for row in world.issues(report["id"])]
        assert len(left) == 30 and made[0].id not in left
        assert left == [i.id for i in made[1:]] + [newest.id]
        # Another report's issues are not counted, however old.
        assert [row.id for row in world.issues(other["id"])] == [kept.id]
        # The list's pages follow the same order, newest first.
        base = f"/api/reports/{report['id']}/issues"
        first = (await c.get(base, params={"limit": 20})).json()
        rest = (await c.get(base, params={"limit": 20, "cursor": first["next_cursor"]})).json()
        paged = [i["id"] for i in first["items"] + rest["items"]]
        assert paged == [str(i) for i in reversed(left)] and rest["next_cursor"] is None


async def test_the_limits_agree_between_storing_drawing_and_mailing(admin_env, smtp):  # noqa: F811  (the fixture imported above)
    """Whatever the API stores can be drawn and mailed: the longest name, a name in another
    script, the longest asset prefix, ten recipients, and series names of any length."""
    end = yesterday()
    name = "تقرير 😀 " + "x" * 112
    assert len(name) == 120
    async with admin_env.client(**mail_settings(smtp)) as c:
        world = World(admin_env, c)
        long = await world.series("long")
        admin_env.sql(
            "UPDATE series SET name = :n, asset_path = :a WHERE id = :s", n="n" * 500, a="p" * 200, s=long
        )
        world.score(long, end, 12.5)
        report = await world.report(
            name=name, asset="p" * 200, recipients=[f"a{i}@example.org" for i in range(10)]
        )
        r = await c.post(f"/api/reports/{report['id']}/issues", json={"send": True})
        assert r.status_code == 201, r.text
        base = f"/api/reports/{report['id']}/issues/{r.json()['id']}"
        pdf = await c.get(f"{base}/report.pdf")
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")
        assert pdf.headers["content-disposition"] == f'attachment; filename="{"x" * 112}-{end}.pdf"'
        assert (await c.get(f"{base}/series.csv")).status_code == 200
        assert (await c.get(base)).json()["mail_status"] == "sent"
    [message] = smtp.messages
    parsed = message_from_bytes(message.as_bytes(), policy=policy.default)
    assert parsed["Subject"] == f"[Tabayyun] {name}: {end - timedelta(days=6)} to {end}"
    assert len(parsed["To"].split(",")) == 10


# The schedule and the email


async def test_a_due_report_is_made_and_mailed_once(admin_env, smtp):  # noqa: F811  (the fixture imported above)
    """The tick claims a due report and queues its job; the job stores the schedule's issue
    and queues the email; the email goes out once with both files, and the issue ends `sent`.
    Each step run a second time does nothing."""
    async with admin_env.client() as c:
        world = World(admin_env, c)
        await seeded(world, date(2026, 12, 13))
        report = await world.report(schedule=WEEKLY, recipients=["ops@example.org", "boss@example.org"])
        rid = uuid.UUID(report["id"])
        world.due_at(report["id"], DUE)

        assert await reports.fire_due_reports(world.all_orgs, DUE - timedelta(seconds=1)) == []
        assert await reports.fire_due_reports(world.all_orgs, DUE) == [rid]
        # The claim moved the next firing: nothing is due a moment later, nor in the same minute.
        assert await reports.fire_due_reports(world.all_orgs, DUE) == []
        assert await reports.fire_due_reports(world.all_orgs, DUE + timedelta(minutes=30)) == []
        assert admin_env.scalar("SELECT next_run_at FROM reports") == DUE + timedelta(days=7)
        [job] = world.jobs("tabayyun.generate_report")
        assert job.args == {"report_id": report["id"], "org_id": str(DEFAULT_ORG_ID)}
        # No queue lock: a job left "doing" by a dead worker must not stop later firings.
        assert (job.queue_name, job.lock) == ("maintenance", None)
        assert world.issues(report["id"]) == []

        at = DUE + timedelta(seconds=3)
        issue_id = await reports.generate_scheduled(world.factory, rid, at)
        [row] = world.issues(report["id"])
        assert (row.id, row.trigger, row.mail_status, row.created_by) == (
            issue_id,
            "schedule",
            "queued",
            None,
        )
        assert (row.window_start, row.window_end) == (date(2026, 12, 7), date(2026, 12, 13))
        [mail_job] = world.jobs("tabayyun.send_report_email")
        assert mail_job.args == {"issue_id": str(issue_id), "org_id": str(DEFAULT_ORG_ID)}
        assert (mail_job.queue_name, mail_job.lock) == ("mail", None)
        # The job taken again (a lost worker): the window has its issue, nothing is stored.
        assert await reports.generate_scheduled(world.factory, rid, at + timedelta(minutes=5)) is None
        assert len(world.issues(report["id"])) == 1 and len(world.jobs("tabayyun.send_report_email")) == 1

        sent = await reports.deliver(
            world.factory, config_of(smtp), issue_id, public_url=PUBLIC_URL, final_attempt=False
        )
        assert sent == "sent"
        [row] = world.issues(report["id"])
        assert (row.mail_status, row.mail_error) == ("sent", None) and row.mail_sent_at is not None
        # The mail job run again after it succeeded sends nothing.
        again = await reports.deliver(
            world.factory, config_of(smtp), issue_id, public_url=PUBLIC_URL, final_attempt=True
        )
        assert again is None and len(smtp.messages) == 1

        [message] = smtp.messages
        parsed = message_from_bytes(message.as_bytes(), policy=policy.default)
        assert parsed["To"] == "ops@example.org, boss@example.org"
        assert parsed["Subject"] == "[Tabayyun] Plant A, weekly: 2026-12-07 to 2026-12-13"
        text = parsed.get_body(preferencelist=("plain",)).get_content()
        assert "Overall score: mean 68.3, lowest 40.0, over 3 series scored." in text
        # Read back from jsonb, which reorders an object's keys: still most severe first.
        assert "Unresolved findings now: 1 critical, 1 high, 0 medium, 1 low." in text
        assert f"Open: {PUBLIC_URL}/reports/{report['id']}/issues/{issue_id}" in text
        assert "a report of this workspace names your address" in text
        pdf, sheet = parsed.iter_attachments()
        assert pdf.get_filename() == "plant-a-weekly-2026-12-13.pdf"
        assert sheet.get_filename() == "plant-a-weekly-2026-12-13.csv"
        # The mailed files are the ones the routes give.
        base = f"/api/reports/{report['id']}/issues/{issue_id}"
        assert pdf.get_content() == (await c.get(f"{base}/report.pdf")).content
        assert sheet.get_payload(decode=True) == (await c.get(f"{base}/series.csv")).content
        assert "feeder-1" in PdfReader(io.BytesIO(pdf.get_content())).pages[-1].extract_text()
        listed = (await c.get("/api/reports")).json()["items"][0]["last_issue"]
        assert (listed["id"], listed["mail_status"], listed["trigger"]) == (str(issue_id), "sent", "schedule")
    [event] = admin_env.events("report.issue_created")
    assert event.actor_user_id is None
    assert event.details == {"issue_id": str(issue_id), "trigger": "schedule", "mail_queued": True}


async def test_a_schedule_without_recipients_makes_an_issue_and_no_email(admin_env):
    async with admin_env.client() as c:
        world = World(admin_env, c)
        report = await world.report(schedule=WEEKLY)
        world.due_at(report["id"], DUE)
        assert await reports.fire_due_reports(world.all_orgs, DUE) == [uuid.UUID(report["id"])]
        await reports.generate_scheduled(world.factory, uuid.UUID(report["id"]), DUE)
        [row] = world.issues(report["id"])
        assert (row.trigger, row.mail_status) == ("schedule", "none")
        assert world.jobs("tabayyun.send_report_email") == []


async def test_downtime_gives_one_issue_and_other_reports_wait(admin_env):
    """A report that was due while no worker ran fires once, and its next firing is the first
    after now; a disabled report, one without a schedule and one that is not due do not fire."""
    async with admin_env.client() as c:
        world = World(admin_env, c)
        late = await world.report(name="late", schedule=WEEKLY)
        off = await world.report(name="off", schedule=WEEKLY, enabled=False)
        manual = await world.report(name="manual")
        later = await world.report(name="later", schedule=WEEKLY)
        for report in (late, off, manual):
            world.due_at(report["id"], DUE - timedelta(days=21))
        world.due_at(later["id"], DUE + timedelta(days=7))
        now = DUE + timedelta(hours=2)
        assert await reports.fire_due_reports(world.all_orgs, now) == [uuid.UUID(late["id"])]
        assert len(world.jobs("tabayyun.generate_report")) == 1
        row = admin_env.sql("SELECT next_run_at FROM reports WHERE id = :i", i=late["id"])[0]
        assert row.next_run_at == DUE + timedelta(days=7)
        assert await reports.fire_due_reports(world.all_orgs, now + timedelta(minutes=11)) == []

        # Switched off between the claim and the job: no issue.
        rid = uuid.UUID(late["id"])
        assert (await c.patch(f"/api/reports/{late['id']}", json={"enabled": False})).status_code == 200
        assert await reports.generate_scheduled(world.factory, rid, now) is None
        assert world.issues(late["id"]) == []
        # Deleted between the claim and the job: nothing to do, and no error.
        assert (await c.delete(f"/api/reports/{late['id']}")).status_code == 204
        assert await reports.generate_scheduled(world.factory, rid, now) is None
        assert await reports.queue_report(world.factory, rid, now) is False


async def test_a_lost_claim_fires_again_after_the_lease(admin_env):
    """A worker that dies between the claim and queueing the job leaves the ten-minute lease:
    the report is claimed again when it has passed."""
    async with admin_env.client() as c:
        world = World(admin_env, c)
        report = await world.report(schedule=WEEKLY)
        world.due_at(report["id"], DUE)
        rid = uuid.UUID(report["id"])
        assert await reports.claim_due_reports(world.all_orgs, DUE) == [(rid, DEFAULT_ORG_ID)]
        assert await reports.fire_due_reports(world.all_orgs, DUE + timedelta(minutes=9)) == []
        assert await reports.fire_due_reports(world.all_orgs, DUE + timedelta(minutes=10)) == [rid]


async def test_mail_switched_off_ends_as_skipped(admin_env):
    async with admin_env.client() as c:
        world = World(admin_env, c)
        report = await world.report(recipients=["ops@example.org"])
        issue = await world.make(report["id"], MONDAY, queue_mail=True)
        status = await reports.deliver(world.factory, None, issue.id, public_url=None, final_attempt=False)
        assert status == "skipped"
        [row] = world.issues(report["id"])
        assert (row.mail_status, row.mail_error) == ("skipped", "email is not configured on this server")
        assert row.mail_sent_at is None
        # Through the route with inline jobs, on a server without SMTP settings: the same.
        r = await c.post(f"/api/reports/{report['id']}/issues", json={"send": True})
        assert r.status_code == 201 and r.json()["mail_status"] == "queued"
        shown = (await c.get(f"/api/reports/{report['id']}/issues/{r.json()['id']}")).json()
        assert (shown["mail_status"], shown["mail_error"]) == (
            "skipped",
            "email is not configured on this server",
        )


async def test_recipients_removed_after_queueing_end_as_skipped(admin_env, smtp):  # noqa: F811  (the fixture imported above)
    async with admin_env.client() as c:
        world = World(admin_env, c)
        report = await world.report(recipients=["ops@example.org"])
        issue = await world.make(report["id"], MONDAY, queue_mail=True)
        assert (await c.patch(f"/api/reports/{report['id']}", json={"recipients": []})).status_code == 200
        status = await reports.deliver(
            world.factory, config_of(smtp), issue.id, public_url=None, final_attempt=False
        )
        assert status == "skipped" and smtp.messages == []
        assert world.issues(report["id"])[0].mail_error == "the report has no recipients"


async def test_a_refusing_server_is_retried_then_failed_with_its_reply(admin_env, smtp):  # noqa: F811  (the fixture imported above)
    async with admin_env.client() as c:
        world = World(admin_env, c)
        report = await world.report(recipients=["ops@example.org"])
        issue = await world.make(report["id"], MONDAY, queue_mail=True)
        smtp.refuse.add("ops@example.org")
        config = config_of(smtp)
        for _ in range(reports.MAIL_ATTEMPTS - 1):
            with pytest.raises(MailError, match="550"):
                await reports.deliver(world.factory, config, issue.id, public_url=None, final_attempt=False)
            # Still queued: the queue tries again.
            assert world.issues(report["id"])[0].mail_status == "queued"
        last = await reports.deliver(world.factory, config, issue.id, public_url=None, final_attempt=True)
        assert last == "failed"
        [row] = world.issues(report["id"])
        assert row.mail_status == "failed" and row.mail_error.startswith("550 ") and row.mail_sent_at is None
        assert smtp.messages == []
        # A failed issue is not sent by a late job.
        smtp.refuse.clear()
        assert (
            await reports.deliver(world.factory, config, issue.id, public_url=None, final_attempt=True)
            is None
        )
        assert smtp.messages == []
        shown = (await c.get(f"/api/reports/{report['id']}/issues")).json()["items"][0]
        assert shown["mail_status"] == "failed" and shown["mail_error"].startswith("550 ")


async def test_an_unreachable_server_fails_with_a_reason_that_fits_the_column(admin_env):
    async with admin_env.client() as c:
        world = World(admin_env, c)
        report = await world.report(recipients=["ops@example.org"])
        issue = await world.make(report["id"], MONDAY, queue_mail=True)
        nowhere = SmtpConfig(
            host="127.0.0.1", port=1, starttls=False, username=None, password=None, sender="t@example.org"
        )
        status = await reports.deliver(world.factory, nowhere, issue.id, public_url=None, final_attempt=True)
        [row] = world.issues(report["id"])
        assert status == "failed" and row.mail_status == "failed" and 0 < len(row.mail_error) <= 300


async def test_generate_and_send_through_the_route(admin_env, smtp):  # noqa: F811  (the fixture imported above)
    """`send: true` needs recipients (422); with them and inline jobs the email goes out after
    the response, and the worker's job is not queued twice."""
    async with admin_env.client(**mail_settings(smtp)) as c:
        world = World(admin_env, c)
        await seeded(world, yesterday())
        bare = await world.report(name="No one")
        r = await c.post(f"/api/reports/{bare['id']}/issues", json={"send": True})
        assert r.status_code == 422 and r.json()["detail"] == [
            {"field": "send", "message": "the report has no recipients"}
        ]
        assert world.issues(bare["id"]) == [] and smtp.messages == []

        report = await world.report(recipients=["ops@example.org"])
        r = await c.post(f"/api/reports/{report['id']}/issues", json={"send": True})
        assert r.status_code == 201 and r.json()["mail_status"] == "queued"
        [row] = world.issues(report["id"])
        assert (row.trigger, row.mail_status) == ("manual", "sent") and row.created_by is not None
        [message] = smtp.messages
        assert message["To"] == "ops@example.org"
        assert world.jobs("tabayyun.send_report_email") == []
    assert admin_env.events("report.issue_created")[-1].details["mail_queued"] is True
    # Without inline jobs the route queues the worker's job and sends nothing itself.
    async with admin_env.client(inline_jobs=False, **mail_settings(smtp)) as c:
        r = await c.post(f"/api/reports/{report['id']}/issues", json={"send": True})
        assert r.status_code == 201
        [job] = World(admin_env, c).jobs("tabayyun.send_report_email")
        assert job.args == {"issue_id": r.json()["id"], "org_id": str(DEFAULT_ORG_ID)}
        assert len(smtp.messages) == 1


async def test_the_claim_crosses_orgs_and_each_issue_stays_in_its_own(admin_env):
    """The tick sees due reports of every org; the job of each runs inside its org's row-level
    security and reads that org's workspace only."""
    async with admin_env.client() as a:
        world = World(admin_env, a)
        await seeded(world, date(2026, 12, 13))
        mine = await world.report(schedule=WEEKLY)
        world.due_at(mine["id"], DUE)
    async with admin_env.client(BOB, org=ORG_B, headers={"X-Tabayyun-Workspace": str(WORKSPACE_B)}) as b:
        r = await b.post("/api/reports", json={"name": "Plant B", "days": 7, "schedule": WEEKLY})
        assert r.status_code == 201, r.text
        theirs = r.json()
        world.due_at(theirs["id"], DUE)
        fired = await reports.fire_due_reports(world.all_orgs, DUE)
        assert set(fired) == {uuid.UUID(mine["id"]), uuid.UUID(theirs["id"])}
        jobs = {job.args["report_id"]: job.args["org_id"] for job in world.jobs("tabayyun.generate_report")}
        assert jobs == {mine["id"]: str(DEFAULT_ORG_ID), theirs["id"]: str(ORG_B)}
        # In the wrong org the report does not exist.
        assert await reports.generate_scheduled(world.factory, uuid.UUID(theirs["id"]), DUE) is None
        org_b = for_org(world.all_orgs, ORG_B)
        issue_id = await reports.generate_scheduled(org_b, uuid.UUID(theirs["id"]), DUE)
        async with org_b() as session:
            issue = (
                await session.execute(select(ReportIssue).where(ReportIssue.id == issue_id))
            ).scalar_one()
            assert (issue.org_id, issue.workspace_id) == (ORG_B, WORKSPACE_B)
            content = await session.scalar(select(ReportIssue.content).where(ReportIssue.id == issue_id))
        assert content["workspace"] == "ws-b" and content["series"]["total"] == 0
        assert content["overview"]["sources"] == []
        assert report_pdf.render(content).startswith(b"%PDF-") and report_csv.render(content).count("\n") == 1

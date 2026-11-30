"""Threshold suggestions (spec 039): the job that counts what people decided about findings,
the suggestions it writes and removes, their list and dismissal, and the task across orgs."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from admin_support import ADAM, ALICE, BOB, MIA, NED, ORG_B, WORKSPACE_B
from tabayyun.db import for_org
from tabayyun.db.models import DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID
from tabayyun.jobs import tasks
from tabayyun.services import suggestions
from tabayyun.services.suggestions import Signal, Tally, evidence_of, qualifies, tally

FLATLINE, SPIKES = "tby.flatline", "tby.spikes"
NOTHING = {"inserted": 0, "updated": 0, "deleted": 0}


def ago(days: float = 0.0, **more: float) -> datetime:
    """An instant before now."""
    return datetime.now(UTC) - timedelta(days=days, **more)


class Lab:
    """Series made through the API; findings and corrections written as the owner, so each
    test controls exactly which signals exist and when they were made."""

    def __init__(self, env, client) -> None:
        self.env, self.client = env, client
        self.series: dict[str, str] = {}
        self.n = 0

    @property
    def plain(self):
        """The app's session factory without an org: what the task starts from."""
        return self.env.apps[0].state.session_factory

    @property
    def factory(self):
        return for_org(self.plain, DEFAULT_ORG_ID)

    async def add_series(self, name: str) -> str:
        rows = "ts,value\n" + "".join(f"2026-01-01T{h:02d}:00:00Z,{h}\n" for h in range(24))
        r = await self.client.post(
            "/api/runs", files={"file": ("f.csv", rows.encode(), "text/csv")}, data={"series_id": name}
        )
        run = (await self.client.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded", run
        sid = run["series"][0]["id"]
        self.env.sql("DELETE FROM findings WHERE series_id = :s", s=sid)
        self.series[name] = sid
        return sid

    def series_in_b(self) -> str:
        """A series of org B, written as the owner."""
        sid = str(uuid.uuid4())
        self.env.sql(
            "INSERT INTO sources (org_id, workspace_id, id, type, name) VALUES (:o, :w, :i, 'upload', 'b')",
            o=ORG_B,
            w=WORKSPACE_B,
            i=sid,
        )
        self.env.sql(
            "INSERT INTO series (org_id, workspace_id, id, source_id, external_id, name) "
            "VALUES (:o, :w, :i, :i, 'x', 'b-meter')",
            o=ORG_B,
            w=WORKSPACE_B,
            i=sid,
        )
        self.series["b-meter"] = sid
        return sid

    def finding(
        self, name: str = "meter", check: str = FLATLINE, *, marked: datetime | None = None, org=None
    ) -> str:
        """One finding; `marked` makes it a false positive marked then."""
        self.n += 1
        start = datetime(2026, 5, 1, tzinfo=UTC) + timedelta(hours=self.n)
        finding_id = str(uuid.uuid4())
        self.env.sql(
            "INSERT INTO findings (org_id, workspace_id, id, series_id, check_id, dimension, severity, "
            "window_start, window_end, summary, status, feedback, feedback_at) VALUES (:org, :ws, :id, "
            ":series, :check, 'plausibility', 'high', :start, :end, 'x', 'open', :feedback, :at)",
            org=org or DEFAULT_ORG_ID,
            ws=WORKSPACE_B if org == ORG_B else DEFAULT_WORKSPACE_ID,
            id=finding_id,
            series=self.series[name],
            check=check,
            start=start,
            end=start + timedelta(minutes=30),
            feedback=None if marked is None else "false_positive",
            at=marked,
        )
        return finding_id

    def marks(self, count: int, name: str = "meter", check: str = FLATLINE, *, at: datetime | None = None):
        """`count` findings marked as false positives (a day ago unless given)."""
        return [self.finding(name, check, marked=at or ago(1)) for _ in range(count)]

    def correction(
        self, finding_id: str | None, status: str, *, decided: datetime | None = None, name: str = "meter"
    ) -> str:
        """A correction of the series that answers `finding_id`, decided a day ago unless given."""
        self.n += 1
        correction_id = str(uuid.uuid4())
        is_decided = status in ("approved", "rejected")
        self.env.sql(
            "INSERT INTO corrections (org_id, workspace_id, id, series_id, version, status, method, "
            "window_start_ns, window_end_ns, reason, finding_id, decided_at) VALUES (:org, :ws, :id, "
            ":series, :version, :status, 'mask', 0, 1, 'test', :finding, :at)",
            org=DEFAULT_ORG_ID,
            ws=DEFAULT_WORKSPACE_ID,
            id=correction_id,
            series=self.series[name],
            version=self.n,
            status=status,
            finding=finding_id,
            at=(decided or ago(1)) if is_decided else None,
        )
        return correction_id

    async def run(self, now: datetime | None = None, *, window_days: int = 90, min_signals: int = 3):
        return await suggestions.refresh(
            self.factory, now or datetime.now(UTC), window_days=window_days, min_signals=min_signals
        )

    def rows(self) -> list:
        return self.env.sql("SELECT * FROM threshold_suggestions ORDER BY created_at, id")

    async def listed(self, client=None, name: str = "meter", **params) -> list[dict]:
        r = await (client or self.client).get(
            f"/api/series/{self.series[name]}/threshold-suggestions", params=params
        )
        assert r.status_code == 200, r.text
        return r.json()["items"]


@pytest.fixture
async def lab(admin_env, tmp_path):
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as alice:
        lab = Lab(admin_env, alice)
        await lab.add_series("meter")
        await lab.add_series("other")
        yield lab


# Counting (pure)


def test_tally_and_qualifies():
    """Counts per series and check; a pair qualifies with enough contradicting signals that
    outnumber the approvals, and after a dismissal only with enough newer ones."""
    a, b = uuid.uuid4(), uuid.uuid4()
    t0 = datetime(2026, 6, 1, tzinfo=UTC)
    at = [t0 + timedelta(days=d) for d in range(5)]
    counted = tally(
        [
            Signal(a, FLATLINE, "false_positive", at[0]),
            Signal(a, FLATLINE, "rejected", at[3]),
            Signal(a, FLATLINE, "false_positive", at[1]),
            Signal(a, FLATLINE, "approved", at[4]),
            Signal(a, SPIKES, "false_positive", at[2]),
            Signal(b, FLATLINE, "approved", at[2]),
        ]
    )
    assert set(counted) == {(a, FLATLINE), (a, SPIKES), (b, FLATLINE)}
    flat = counted[(a, FLATLINE)]
    assert (flat.false_positives, flat.rejected_corrections, flat.approved_corrections) == (2, 1, 1)
    assert (flat.contradicting, flat.last_signal_at) == (3, at[3])  # the approval is no "last signal"
    assert evidence_of(flat, 90) == {
        "window_days": 90,
        "false_positives": 2,
        "rejected_corrections": 1,
        "approved_corrections": 1,
        "last_signal_at": at[3].isoformat(),
    }
    assert counted[(b, FLATLINE)].last_signal_at is None
    assert evidence_of(counted[(b, FLATLINE)], 30)["last_signal_at"] is None

    assert qualifies(flat, 3) and not qualifies(flat, 4)
    assert not qualifies(counted[(a, SPIKES)], 3) and qualifies(counted[(a, SPIKES)], 1)
    assert not qualifies(counted[(b, FLATLINE)], 1)
    # Approvals count against: as many as the contradicting signals is not "more".
    assert not qualifies(Tally(2, 1, 3, at[:3]), 3) and qualifies(Tally(2, 2, 3, at[:4]), 3)
    # After a dismissal: that many signals must be newer than it.
    assert not qualifies(flat, 3, dismissed_at=at[0])
    assert qualifies(flat, 2, dismissed_at=at[0]) and not qualifies(flat, 2, dismissed_at=at[1])
    assert not qualifies(flat, 1, dismissed_at=at[3])  # a signal at the dismissal's instant is not newer


# The job


async def test_three_false_positives_make_a_suggestion(lab):
    """Two marks are not enough; the third makes one open row with the counts, in the
    series' org and workspace. Another check and another series are counted on their own."""
    lab.marks(2, at=ago(3))
    lab.marks(1, check=SPIKES)
    lab.marks(2, name="other")
    lab.finding()  # no feedback
    assert await lab.run() == NOTHING and lab.rows() == []

    newest = ago(hours=2)
    lab.marks(1, at=newest)
    assert await lab.run() == NOTHING | {"inserted": 1}
    [row] = lab.rows()
    assert (str(row.series_id), row.check_id, row.direction, row.status) == (
        lab.series["meter"],
        FLATLINE,
        "loosen",
        "open",
    )
    assert (row.org_id, row.workspace_id) == (DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID)
    assert row.evidence == {
        "window_days": 90,
        "false_positives": 3,
        "rejected_corrections": 0,
        "approved_corrections": 0,
        "last_signal_at": newest.isoformat(),
    }
    assert (row.param, row.current_value, row.suggested_value) == (None, None, None)
    assert (row.decided_by, row.decided_at, row.decision_note) == (None, None, None)
    assert row.created_at == row.updated_at
    # The job writes no audit event: no user acted.
    assert [e for e in lab.env.events() if e.action.startswith("threshold_suggestion.")] == []


async def test_the_job_is_idempotent(lab):
    """A second run writes nothing; two runs at once make one open suggestion."""
    lab.marks(3)
    now = datetime.now(UTC)
    first, second = await asyncio.gather(lab.run(now), lab.run(now))
    assert first["inserted"] + second["inserted"] == 1
    assert (first | {"inserted": 0}, second | {"inserted": 0}) == (NOTHING, NOTHING)
    [row] = lab.rows()
    assert await lab.run(now) == NOTHING
    assert await lab.run() == NOTHING
    assert lab.rows() == [row]


async def test_two_refreshes_of_an_org_run_one_after_the_other(lab):
    """A refresh waits for another of its org to end, so it never inserts from signals it
    read before the other's suggestion was made and dismissed."""
    lab.marks(3)
    async with lab.factory() as holder, holder.begin():
        await holder.execute(suggestions.REFRESH_LOCK_SQL)
        job = asyncio.create_task(lab.run())
        try:
            waiting = 0
            for _ in range(400):
                waiting = lab.env.scalar(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                )
                if waiting:
                    break
                await asyncio.sleep(0.05)
            assert waiting == 1 and not job.done() and lab.rows() == []
        except BaseException:
            job.cancel()
            raise
    assert await job == NOTHING | {"inserted": 1}


async def test_counts_follow_new_signals(lab):
    """A new signal updates the open suggestion's counts and `updated_at`; it stays one row."""
    lab.marks(3, at=ago(2))
    await lab.run()
    [before] = lab.rows()
    newest = ago(hours=1)
    lab.marks(1, at=newest)
    assert await lab.run() == NOTHING | {"updated": 1}
    [after] = lab.rows()
    assert (after.id, after.created_at, after.status) == (before.id, before.created_at, "open")
    assert after.evidence == before.evidence | {"false_positives": 4, "last_signal_at": newest.isoformat()}
    assert after.updated_at > before.updated_at
    assert await lab.run() == NOTHING


async def test_rejected_corrections_count_and_approved_ones_count_against(lab):
    """Rejected corrections that answer a finding contradict its check; approved ones count
    against them. A finding both marked and rejected counts once for each."""
    [marked] = lab.marks(1)
    other = lab.finding()
    lab.correction(marked, "rejected")
    # Not signals: no finding, a finding that is gone, a finding of another series, undecided.
    lab.correction(None, "rejected")
    lab.correction(str(uuid.uuid4()), "rejected")
    lab.correction(lab.finding("other"), "rejected")
    lab.correction(other, "proposed")
    lab.correction(other, "computed")
    lab.correction(other, "failed")
    assert await lab.run() == NOTHING

    newest = ago(hours=3)
    lab.correction(other, "rejected", decided=newest)
    assert await lab.run() == NOTHING | {"inserted": 1}
    [row] = lab.rows()
    assert row.check_id == FLATLINE
    assert row.evidence == {
        "window_days": 90,
        "false_positives": 1,
        "rejected_corrections": 2,
        "approved_corrections": 0,
        "last_signal_at": newest.isoformat(),
    }

    # Two approvals: 3 against 2 still qualifies, and an approval is not the last signal.
    lab.correction(other, "approved")
    lab.correction(lab.finding(), "approved", decided=ago(hours=1))
    assert await lab.run() == NOTHING | {"updated": 1}
    assert lab.rows()[0].evidence == row.evidence | {"approved_corrections": 2}
    # A third: the approvals caught up, and the suggestion goes.
    lab.correction(other, "approved")
    assert await lab.run() == NOTHING | {"deleted": 1}
    assert lab.rows() == []


async def test_signals_outside_the_window_do_not_count(lab):
    """Signals older than the window, or made after the job's `now`, are not counted."""
    lab.marks(2)
    lab.marks(1, at=ago(91))
    lab.correction(lab.finding(), "rejected", decided=ago(95))
    assert await lab.run() == NOTHING
    assert await lab.run(window_days=92) == NOTHING | {"inserted": 1}
    assert lab.rows()[0].evidence | {"last_signal_at": None} == {
        "window_days": 92,
        "false_positives": 3,
        "rejected_corrections": 0,
        "approved_corrections": 0,
        "last_signal_at": None,
    }
    assert (await lab.run(window_days=100))["updated"] == 1
    assert lab.rows()[0].evidence["rejected_corrections"] == 1
    # The window ends at `now`: a run "two days ago" sees only the old signals.
    assert await lab.run(ago(2), window_days=100) == NOTHING | {"deleted": 1}


async def test_a_dismissed_suggestion_needs_newer_signals(lab):
    """The signals a suggestion was dismissed with do not open it again; `min_signals` newer
    ones make a new row beside the dismissed one."""
    lab.marks(4)
    await lab.run()
    [first] = lab.rows()
    r = await lab.client.post(f"/api/threshold-suggestions/{first.id}/dismiss", json={"note": "known"})
    assert r.status_code == 200, r.text
    assert await lab.run() == NOTHING

    later = datetime.now(UTC) + timedelta(seconds=30)
    soon = later + timedelta(minutes=1)
    lab.marks(1, at=later)
    lab.correction(lab.finding(), "rejected", decided=later)
    assert await lab.run(soon) == NOTHING  # six in the window, two of them newer
    lab.correction(lab.finding(), "approved", decided=later)  # an approval is not a newer signal
    assert await lab.run(soon) == NOTHING
    lab.marks(1, at=later)
    assert await lab.run(soon) == NOTHING | {"inserted": 1}

    dismissed, opened = lab.rows()
    assert (dismissed.id, dismissed.status, dismissed.decision_note) == (first.id, "dismissed", "known")
    assert dismissed.evidence == first.evidence  # as it was dismissed
    assert (opened.status, opened.decided_at) == ("open", None)
    assert opened.evidence | {"last_signal_at": None} == {
        "window_days": 90,
        "false_positives": 6,
        "rejected_corrections": 1,
        "approved_corrections": 1,
        "last_signal_at": None,
    }
    assert await lab.run(soon) == NOTHING
    # Dismissed again: the newest dismissal counts.
    r = await lab.client.post(f"/api/threshold-suggestions/{opened.id}/dismiss")
    assert r.status_code == 200, r.text
    # The test's signals lie a little in the future: so does this dismissal, after them.
    lab.env.sql("UPDATE threshold_suggestions SET decided_at = :at WHERE id = :id", at=soon, id=opened.id)
    assert await lab.run(soon + timedelta(minutes=1)) == NOTHING
    assert [row.status for row in lab.rows()] == ["dismissed", "dismissed"]


async def test_an_open_suggestion_that_no_longer_qualifies_is_removed(lab):
    """When the signals leave the window or a mark is taken back, the open suggestion is
    deleted; a dismissed one stays."""
    old = lab.marks(3, at=ago(80))
    lab.marks(3, check=SPIKES, at=ago(80))
    await lab.run()
    flat, spikes = sorted(lab.rows(), key=lambda row: row.check_id)
    assert (flat.check_id, spikes.check_id) == (FLATLINE, SPIKES)
    r = await lab.client.post(f"/api/threshold-suggestions/{spikes.id}/dismiss")
    assert r.status_code == 200, r.text

    # A mark taken back: two are left.
    r = await lab.client.patch(f"/api/findings/{old[0]}", json={"feedback": None})
    assert r.status_code == 200, r.text
    assert await lab.run() == NOTHING | {"deleted": 1}
    assert [(row.id, row.status) for row in lab.rows()] == [(spikes.id, "dismissed")]

    # Marked again, it is back; twenty days on, the signals of eighty days ago are gone.
    lab.marks(1, at=ago(80))
    assert await lab.run() == NOTHING | {"inserted": 1}
    assert await lab.run(datetime.now(UTC) + timedelta(days=20)) == NOTHING | {"deleted": 1}
    assert [(row.id, row.status) for row in lab.rows()] == [(spikes.id, "dismissed")]


# The API


async def test_list_and_dismiss_roles_and_audit(lab):
    """Everybody with a role in the workspace reads a series' suggestions; an editor
    dismisses one, once, with an audit event; others get 403 or 404."""
    lab.marks(3)
    lab.marks(3, check=SPIKES)
    await lab.run()
    flat, spikes = sorted(lab.rows(), key=lambda row: row.check_id)
    url = f"/api/threshold-suggestions/{flat.id}/dismiss"

    listed = await lab.listed()
    assert {s["id"] for s in listed} == {str(flat.id), str(spikes.id)}
    one = next(s for s in listed if s["id"] == str(flat.id))
    assert set(one) == {
        "id",
        "series_id",
        "check_id",
        "direction",
        "status",
        "evidence",
        "param",
        "current_value",
        "suggested_value",
        "created_at",
        "updated_at",
        "decided_by",
        "decided_at",
        "decision_note",
    }
    assert (one["series_id"], one["check_id"], one["direction"], one["status"]) == (
        lab.series["meter"],
        FLATLINE,
        "loosen",
        "open",
    )
    assert one["evidence"] == flat.evidence and one["evidence"]["false_positives"] == 3
    assert (one["param"], one["current_value"], one["suggested_value"]) == (None, None, None)
    assert (one["decided_by"], one["decided_at"], one["decision_note"]) == (None, None, None)
    assert await lab.listed(name="other") == []
    for bad in ({"status": "closed"}, {"status": ""}):
        r = await lab.client.get(f"/api/series/{lab.series['meter']}/threshold-suggestions", params=bad)
        assert r.status_code == 422, bad
    assert (await lab.client.get(f"/api/series/{uuid.uuid4()}/threshold-suggestions")).status_code == 404
    assert (await lab.client.get("/api/series/nope/threshold-suggestions")).status_code == 404

    # A viewer reads and may not dismiss; a member without a grant and another org see nothing.
    async with lab.env.client(MIA) as mia:
        assert {s["id"] for s in await lab.listed(mia)} == {str(flat.id), str(spikes.id)}
        r = await mia.post(url, json={"note": "no"})
        assert r.status_code == 403, r.text
    async with lab.env.client(NED) as ned, lab.env.client(BOB, org=ORG_B) as bob:
        for other in (ned, bob):
            assert (
                await other.get(f"/api/series/{lab.series['meter']}/threshold-suggestions")
            ).status_code == 404
            assert (await other.post(url)).status_code == 404
    assert [row.status for row in lab.rows()] == ["open", "open"]
    assert lab.env.events("threshold_suggestion.dismissed") == []

    async with lab.env.client(ADAM) as adam:
        assert (await adam.post(url, json={"note": "x" * 501})).status_code == 422
        assert (await adam.post(url, json={"note": "ok", "more": 1})).status_code == 422
        assert (await adam.post(f"/api/threshold-suggestions/{uuid.uuid4()}/dismiss")).status_code == 404
        assert (await adam.post("/api/threshold-suggestions/nope/dismiss")).status_code == 404
        r = await adam.post(url, json={"note": "  the sensor idles at night  "})
        assert r.status_code == 200, r.text
        done = r.json()
        assert (done["id"], done["status"], done["decision_note"]) == (
            str(flat.id),
            "dismissed",
            "the sensor idles at night",
        )
        assert done["decided_by"] == {"id": str(ADAM), "name": "adam"}
        assert done["decided_at"] is not None and done["evidence"] == flat.evidence
        again = await adam.post(url, json={"note": "twice"})
        assert (again.status_code, again.json()["detail"]) == (409, "not_open")
        # Without a body: no note.
        r = await adam.post(f"/api/threshold-suggestions/{spikes.id}/dismiss")
        assert r.status_code == 200 and r.json()["decision_note"] is None, r.text

    row = next(r for r in lab.rows() if r.id == flat.id)
    assert (row.status, row.decided_by, row.decision_note) == ("dismissed", ADAM, "the sensor idles at night")
    assert row.decided_at is not None and row.updated_at == row.decided_at
    assert await lab.listed() == []
    assert {s["id"] for s in await lab.listed(status="dismissed")} == {str(spikes.id), str(flat.id)}
    assert len(await lab.listed(status="all")) == 2

    first, second = lab.env.events("threshold_suggestion.dismissed")
    assert (first.actor_user_id, first.target_type, first.target_id, first.workspace_id) == (
        ADAM,
        "threshold_suggestion",
        str(flat.id),
        DEFAULT_WORKSPACE_ID,
    )
    assert first.details == {
        "series_id": lab.series["meter"],
        "series": "meter",
        "check_id": FLATLINE,
        "evidence": flat.evidence,
        "note": "the sensor idles at night",
    }
    assert (second.target_id, second.details["check_id"], second.details["note"]) == (
        str(spikes.id),
        SPIKES,
        None,
    )


# Across orgs


async def test_orgs_with_feedback_spans_orgs(lab):
    """The function names every org with a signal since `since`, and those with an open
    suggestion; the app login without an org sees none of the rows itself."""
    assert await suggestions.orgs_with_feedback(lab.plain, ago(90)) == []
    lab.series_in_b()
    lab.finding("b-meter", marked=ago(10), org=ORG_B)
    assert await suggestions.orgs_with_feedback(lab.plain, ago(90)) == [ORG_B]
    assert await suggestions.orgs_with_feedback(lab.plain, ago(5)) == []

    # A decided correction that answers a finding is a signal; one without a finding is not.
    lab.correction(None, "rejected", decided=ago(1))
    lab.correction(lab.finding(), "proposed")
    assert await suggestions.orgs_with_feedback(lab.plain, ago(5)) == []
    lab.correction(lab.finding(), "approved", decided=ago(20))
    assert await suggestions.orgs_with_feedback(lab.plain, ago(90)) == [DEFAULT_ORG_ID, ORG_B]
    assert await suggestions.orgs_with_feedback(lab.plain, ago(15)) == [ORG_B]
    assert await suggestions.orgs_with_feedback(lab.plain, ago(5)) == []

    # An org whose signals are all older still has its open suggestion looked at.
    lab.marks(3, at=ago(30))
    await lab.run()
    assert await suggestions.orgs_with_feedback(lab.plain, ago(5)) == [DEFAULT_ORG_ID]
    async with lab.plain() as session, session.begin():
        for table in ("findings", "corrections", "threshold_suggestions"):
            assert (await session.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one() == 0  # noqa: S608


async def test_the_task_runs_every_org_and_survives_one_failing(lab, monkeypatch):
    """The task refreshes each org inside its own tenant context; when one org fails the
    others still get their suggestions, and the next run makes up for it."""
    lab.series_in_b()
    for _ in range(3):
        lab.finding("b-meter", marked=ago(1), org=ORG_B)
    lab.marks(3)
    monkeypatch.setattr(tasks.runtime, "session_factory", lambda: lab.plain)
    refresh, seen = suggestions.refresh, []

    async def failing_for_the_first(factory, now, **limits):
        seen.append(limits)
        if len(seen) == 1:
            raise OperationalError("SELECT 1", {}, Exception("connection lost"))
        return await refresh(factory, now, **limits)

    monkeypatch.setattr(tasks.suggestions, "refresh", failing_for_the_first)
    await tasks.suggest_thresholds.func(0)
    # The settings' defaults, for both orgs; the default org came first and failed.
    assert seen == [{"window_days": 90, "min_signals": 3}] * 2
    [row] = lab.rows()
    assert (row.org_id, row.workspace_id, str(row.series_id)) == (ORG_B, WORKSPACE_B, lab.series["b-meter"])
    assert row.evidence["false_positives"] == 3

    await tasks.suggest_thresholds.func(0)
    assert sorted((r.org_id, str(r.series_id)) for r in lab.rows()) == sorted(
        [(DEFAULT_ORG_ID, lab.series["meter"]), (ORG_B, lab.series["b-meter"])]
    )
    # Each org sees its own suggestion only.
    assert [s["series_id"] for s in await lab.listed()] == [lab.series["meter"]]
    async with for_org(lab.plain, ORG_B)() as session:
        mine = await suggestions.list_for_series(session, uuid.UUID(lab.series["b-meter"]))
        assert [s.id for s in mine] == [row.id]
        assert await suggestions.list_for_series(session, uuid.UUID(lab.series["meter"])) == []

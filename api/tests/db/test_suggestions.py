"""Threshold suggestions (spec 039): the job that counts what people decided about findings,
the suggestions it writes and removes, their list and dismissal, and the task across orgs.
Spec 086: the value the job computes from a suite's findings, accepting it into the suite as
a rule for the series, and the workspace's list."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from admin_support import ADAM, ALICE, BOB, MIA, NED, ORG_B, WORKSPACE_B
from suggestion_cases import CASES, WINDOW
from tabayyun.db import for_org
from tabayyun.db.models import DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID
from tabayyun.jobs import tasks
from tabayyun.services import suggestion_values, suggestions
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
        "series_name",
        "check_id",
        "direction",
        "status",
        "evidence",
        "suite",
        "param",
        "current_value",
        "suggested_value",
        "effect",
        "acceptable",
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
    # Findings written without a run have no suite, so no value (spec 086).
    assert (one["suite"], one["effect"], one["acceptable"], one["series_name"]) == (
        None,
        None,
        False,
        "meter",
    )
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


# The value and accepting it (spec 086)

RATE = "tby.rate_of_change"
SOON = timedelta(minutes=1)


class Plant:
    """Series with the same data in one dataset, a suite over it, and real runs of the suite:
    the findings, their evidence and their runs are what the product writes."""

    def __init__(self, env, client, check_id: str = SPIKES) -> None:
        self.env, self.client, self.check_id = env, client, check_id
        self.case = CASES[check_id]
        self.rule = suggestion_values.RULES[check_id]
        self.series: dict[str, str] = {}
        self.suite = ""
        self.dataset = ""

    @property
    def factory(self):
        return for_org(self.env.apps[0].state.session_factory, DEFAULT_ORG_ID)

    async def add_series(self, external_id: str) -> str:
        r = await self.client.post(
            "/api/runs",
            files={"file": ("f.csv", self.case.csv(), "text/csv")},
            data={"series_id": external_id},
        )
        assert r.status_code == 202, r.text
        run = (await self.client.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded", run
        series_id = run["series"][0]["id"]
        # Only the suite's runs make findings here.
        self.env.sql("DELETE FROM findings WHERE series_id = :s", s=series_id)
        self.series[external_id] = series_id
        return series_id

    async def build(self, *names: str, checks: list[dict] | None = None) -> Plant:
        """The series `names`, a dataset of them and a suite that runs the case's check."""
        for name in names:
            await self.add_series(name)
        body = {"name": "Plant", "series_ids": list(self.series.values()), "window": WINDOW}
        r = await self.client.post("/api/datasets", json=body)
        assert r.status_code == 201, r.text
        self.dataset = r.json()["id"]
        body = {
            "name": "Plant, hourly",
            "dataset_id": self.dataset,
            "checks": checks or [{"id": self.check_id}],
        }
        r = await self.client.post("/api/suites", json=body)
        assert r.status_code == 201, r.text
        self.suite = r.json()["id"]
        return self

    async def run(self) -> str:
        r = await self.client.post(f"/api/suites/{self.suite}/runs")
        assert r.status_code == 202, r.text
        run = (await self.client.get(f"/api/runs/{r.json()['id']}")).json()
        assert run["status"] == "succeeded", run
        return run["id"]

    async def findings(self, name: str, run_id: str, check_id: str | None = None) -> list[dict]:
        """The findings of the case's check that the run raised on the series."""
        r = await self.client.get(
            "/api/findings", params={"series_id": self.series[name], "status": "all", "limit": 200}
        )
        assert r.status_code == 200, r.text
        wanted = check_id or self.check_id
        return [f for f in r.json()["items"] if f["last_run_id"] == run_id and f["check_id"] == wanted]

    def mild(self, findings: list[dict]) -> list[dict]:
        """The three findings a person would call false positives, in time order."""
        picked = []
        for finding in findings:
            stat = suggestion_values.statistic(self.rule, finding["evidence"])
            if stat is not None and stat < self.case.mild_below:
                picked.append(finding)
        return sorted(picked, key=lambda f: f["window"]["start"])

    async def mark(self, findings: list[dict]) -> None:
        for finding in findings:
            r = await self.client.patch(f"/api/findings/{finding['id']}", json={"feedback": "false_positive"})
            assert r.status_code == 200, r.text

    async def refresh(self) -> dict[str, int]:
        # A minute on: the marks were stamped by the database's clock just now.
        return await suggestions.refresh(
            self.factory, datetime.now(UTC) + SOON, window_days=90, min_signals=3
        )

    async def marked_run(self, name: str) -> tuple[str, list[dict]]:
        """A run of the suite and the series' three mild findings of it, marked."""
        run_id = await self.run()
        mild = self.mild(await self.findings(name, run_id))
        assert len(mild) == 3, mild
        await self.mark(mild)
        return run_id, mild

    async def suggestion(self, name: str, client=None, **params) -> dict:
        r = await (client or self.client).get(
            f"/api/series/{self.series[name]}/threshold-suggestions", params=params
        )
        assert r.status_code == 200, r.text
        [one] = r.json()["items"]
        return one

    async def checks(self) -> list[dict]:
        """The suite's checks as stored."""
        [row] = self.env.sql("SELECT checks FROM check_suites WHERE id = :s", s=self.suite)
        return row.checks

    async def patch_checks(self, checks: list[dict]) -> None:
        r = await self.client.patch(f"/api/suites/{self.suite}", json={"checks": checks})
        assert r.status_code == 200, r.text

    async def accept(self, one: dict, client=None, **body):
        """Accept the suggestion as it was read: the body names the suite, the parameter and
        the values that were seen. A suggestion without a suite or a parameter (which no page
        offers to accept) names this plant's suite and the rule's parameter."""
        seen = {
            "suite_id": one["suite"]["id"] if one["suite"] else self.suite,
            "param": one["param"] or self.rule.param,
            "current_value": one["current_value"],
            "suggested_value": one["suggested_value"],
        }
        return await (client or self.client).post(
            f"/api/threshold-suggestions/{one['id']}/accept", json=seen | body
        )


@pytest.fixture
async def alice(admin_env, tmp_path):
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as client:
        yield client


@pytest.mark.parametrize("check_id", sorted(CASES))
async def test_a_suggestion_gets_a_value_and_accepting_it_silences_that_series_only(
    admin_env, alice, check_id
):
    """The first two acceptance criteria, for every rule: three false-positive marks on a
    series' findings from a suite's runs give the suggestion its suite, parameter, values and
    effect; after accepting it a run of the suite no longer raises the three on that series,
    and still raises them on another series with the same data."""
    plant = await Plant(admin_env, alice, check_id).build("feeder-1", "feeder-2")
    case, rule = plant.case, plant.rule
    first, mild = await plant.marked_run("feeder-1")
    assert len(await plant.findings("feeder-1", first)) == case.findings
    stats = [suggestion_values.statistic(rule, f["evidence"]) for f in mild]
    assert tuple(round(s, 3) for s in stats) == case.mild

    assert await plant.refresh() == NOTHING | {"inserted": 1}
    [row] = admin_env.sql("SELECT * FROM threshold_suggestions")
    effect = {"findings": case.findings, "silenced": case.silenced, "silenced_confirmed": 0, "capped": False}
    assert (str(row.suite_id), row.param, row.current_value, row.suggested_value, row.effect) == (
        plant.suite,
        rule.param,
        case.current,
        case.suggested,
        effect,
    )
    assert type(row.suggested_value) is type(case.suggested)
    one = await plant.suggestion("feeder-1")
    assert one["suite"] == {"id": plant.suite, "name": "Plant, hourly"}
    assert (one["param"], one["current_value"], one["suggested_value"], one["effect"]) == (
        rule.param,
        case.current,
        case.suggested,
        effect,
    )
    assert (one["acceptable"], one["status"], one["series_name"]) == (True, "open", "feeder-1")
    # The job changes no suite, and a second run of it writes nothing.
    assert await plant.checks() == [{"id": check_id, "enabled": True, "params": {}}]
    assert await plant.refresh() == NOTHING

    r = await plant.accept(one)
    assert r.status_code == 200, r.text
    done = r.json()
    assert (done["status"], done["acceptable"], done["suggested_value"]) == (
        "accepted",
        False,
        case.suggested,
    )
    assert done["decided_by"] == {"id": str(ALICE), "name": "alice"} and done["decided_at"] is not None
    assert await plant.checks() == [
        {
            "id": check_id,
            "enabled": True,
            "params": {},
            "rules": [{"where": {"name": "feeder-1"}, "params": {rule.param: case.suggested}}],
        }
    ]
    # No finding was hidden or re-scored by the accept.
    assert len(await plant.findings("feeder-1", first)) == case.findings

    second = await plant.run()
    marked = {f["window"]["start"] for f in mild}
    here = await plant.findings("feeder-1", second)
    there = await plant.findings("feeder-2", second)
    assert marked.isdisjoint(f["window"]["start"] for f in here)
    assert len(here) == case.findings - case.silenced
    assert marked <= {f["window"]["start"] for f in there} and len(there) == case.findings
    used = {f["evidence"].get(rule.compared_with) for f in there} - {None}
    assert used == {suggestion_values.compared(rule, mild[0]["evidence"])}  # the suite's value, unchanged

    # The job leaves the accepted suggestion alone, and the pair needs newer signals for
    # another one, as after a dismissal.
    before = admin_env.sql("SELECT * FROM threshold_suggestions")
    assert await plant.refresh() == NOTHING
    assert admin_env.sql("SELECT * FROM threshold_suggestions") == before
    assert [r.status for r in before] == ["accepted"]


async def test_accept_puts_the_rule_first_keeps_the_earlier_params_and_is_audited(admin_env, alice):
    """The rule for the series goes before the rule that matched it and carries that rule's
    other params; the suite still validates; of two accepts at once one wins and the other
    is `not_open`; roles, tenants and the audit events."""
    earlier = {"where": {"name": "feeder-*"}, "params": {"t": 4.2, "max_width": 2}}
    # As stored: `kind` is a list.
    status_rule = {"where": {"kind": ["status"]}, "skip": True}
    checks = [{"id": SPIKES, "params": {"t": 4.5, "window": 21}, "rules": [status_rule, earlier]}]
    plant = await Plant(admin_env, alice).build("feeder-1", "feeder-2", checks=checks)
    await plant.marked_run("feeder-1")
    assert (await plant.refresh())["inserted"] == 1
    one = await plant.suggestion("feeder-1")
    # The current value is the matching rule's, not the check's 4.5 or the default 4.
    assert (one["current_value"], one["suggested_value"], one["acceptable"]) == (4.2, 7.56, True)
    url = f"/api/threshold-suggestions/{one['id']}/accept"
    seen = {"suite_id": plant.suite, "param": "t", "current_value": 4.2, "suggested_value": 7.56}

    other_workspace = uuid.uuid4()
    admin_env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:id, :o, 'second')",
        id=other_workspace,
        o=DEFAULT_ORG_ID,
    )
    elsewhere = {"X-Tabayyun-Workspace": str(other_workspace)}
    async with admin_env.client(MIA) as mia, admin_env.client(NED) as ned:
        # A viewer reads the value and may not accept it.
        assert (await plant.suggestion("feeder-1", mia))["suggested_value"] == 7.56
        assert (await mia.post(url, json=seen)).status_code == 403
        assert (await ned.post(url, json=seen)).status_code == 404
    async with admin_env.client(BOB, org=ORG_B) as bob, admin_env.client(ALICE, headers=elsewhere) as away:
        # Another org, and the same org's other workspace: not found, nothing listed.
        for other in (bob, away):
            assert (await other.post(url, json=seen)).status_code == 404
            assert (await other.get("/api/threshold-suggestions?status=all")).json()["items"] == []
    # The body must name everything the confirmation named; nothing else but a note is taken.
    for bad in (
        seen | {"note": "x" * 501},
        seen | {"value": 9},
        *({key: value for key, value in seen.items() if key != missing} for missing in seen),
        seen | {"suite_id": "nope"},
        seen | {"suite_id": None},
        seen | {"param": None},
        {"note": "ok"},
        None,
    ):
        assert (await alice.post(url, json=bad)).status_code == 422, bad
    # Other values than the suggestion's: `stale`, whatever differs, and nothing is written.
    for other_values in (
        seen | {"suggested_value": 7.5},
        seen | {"current_value": 4.0},
        seen | {"suggested_value": "7.56"},
        seen | {"suggested_value": None},
        seen | {"current_value": True},
        seen | {"param": "window"},
        seen | {"suite_id": str(uuid.uuid4())},
    ):
        r = await alice.post(url, json=other_values)
        assert (r.status_code, r.json()["detail"]) == (409, "stale"), other_values
    r = await alice.post(f"/api/threshold-suggestions/{uuid.uuid4()}/accept", json=seen)
    assert r.status_code == 404
    assert (await alice.post("/api/threshold-suggestions/nope/accept", json=seen)).status_code == 404
    assert admin_env.sql("SELECT status FROM threshold_suggestions")[0].status == "open"
    assert (await plant.checks()) == [{"id": SPIKES, "enabled": True, **checks[0]}]
    assert admin_env.events("threshold_suggestion.accepted") == []

    # Two accepts at once: the suggestion's lock lets one through.
    async with admin_env.client(ADAM) as adam:
        a, b = await asyncio.gather(
            adam.post(url, json=seen | {"note": " noisy feeder "}), alice.post(url, json=seen)
        )
    assert sorted([a.status_code, b.status_code]) == [200, 409], (a.text, b.text)
    lost = a if a.status_code == 409 else b
    assert lost.json()["detail"] == "not_open"
    for again in (await alice.post(url, json=seen), await alice.post(url.replace("/accept", "/dismiss"))):
        assert (again.status_code, again.json()["detail"]) == (409, "not_open")

    # One new rule, first; the earlier rule's `max_width` is kept, its `t` replaced.
    first = {"where": {"name": "feeder-1"}, "params": {"t": 7.56, "max_width": 2}}
    stored = await plant.checks()
    assert stored == [
        {
            "id": SPIKES,
            "enabled": True,
            "params": checks[0]["params"],
            "rules": [first, status_rule, earlier],
        }
    ]
    # The suite is one the suite API takes back unchanged, in both notations.
    suite = (await alice.get(f"/api/suites/{plant.suite}")).json()
    r = await alice.patch(
        f"/api/suites/{plant.suite}",
        json={
            "checks": [
                {"id": c["id"], "enabled": c["enabled"], "params": c["params"], "rules": c["rules"]}
                for c in suite["checks"]
            ]
        },
    )
    assert r.status_code == 200, r.text
    text_ = (await alice.get(f"/api/suites/{plant.suite}/yaml")).json()["yaml"]
    assert (await alice.put(f"/api/suites/{plant.suite}/yaml", json={"yaml": text_})).status_code == 200
    assert await plant.checks() == stored

    [row] = admin_env.sql("SELECT * FROM threshold_suggestions")
    winner = ADAM if a.status_code == 200 else ALICE
    assert (row.status, row.decided_by) == ("accepted", winner)
    assert row.decided_at is not None and row.updated_at == row.decided_at
    [accepted] = admin_env.events("threshold_suggestion.accepted")
    assert (accepted.actor_user_id, accepted.target_type, accepted.target_id, accepted.workspace_id) == (
        winner,
        "threshold_suggestion",
        one["id"],
        DEFAULT_WORKSPACE_ID,
    )
    assert accepted.details == {
        "series_id": plant.series["feeder-1"],
        "series": "feeder-1",
        "check_id": SPIKES,
        "param": "t",
        "from": 4.2,
        "to": 7.56,
        "suite_id": plant.suite,
        "suite": "Plant, hourly",
        "note": "noisy feeder" if winner == ADAM else None,
    }
    # The suite's ordinary update event, once: the two saves above changed nothing.
    [updated] = admin_env.events("suite.updated")
    assert (updated.actor_user_id, updated.target_type, updated.target_id) == (winner, "suite", plant.suite)
    assert updated.details == {"checks": ["changed", "changed"], "from": "threshold_suggestion"}

    # The next run uses the rule on the one series; the other keeps the earlier rule's 4.2.
    run_id = await plant.run()
    assert {f["evidence"]["t"] for f in await plant.findings("feeder-1", run_id)} == {7.56}
    assert {f["evidence"]["t"] for f in await plant.findings("feeder-2", run_id)} == {4.2}
    assert len(await plant.findings("feeder-2", run_id)) == 4


async def test_accept_refuses_what_changed_since_or_cannot_be_written(admin_env, alice):
    """`stale` after the suite changed (and the job brings the suggestion up to date),
    `too_many_rules`, `ambiguous_series`, `rule_refused`, `suite_gone`; the effect counts the
    findings a person confirmed."""
    long_id = "m" * 201  # longer than a rule's `name` may be
    plant = await Plant(admin_env, alice).build("feeder-1", "feeder-2", "pump*", long_id)
    run_id = await plant.run()
    for name in plant.series:
        await plant.mark(plant.mild(await plant.findings(name, run_id)))
    assert await plant.refresh() == NOTHING | {"inserted": 4}
    one = await plant.suggestion("feeder-1")
    assert (one["current_value"], one["suggested_value"]) == (4.0, 7.56)
    plain = [{"id": SPIKES, "enabled": True, "params": {}}]

    async def refused(name: str = "feeder-1") -> tuple[int, str]:
        r = await plant.accept(await plant.suggestion(name))
        return r.status_code, r.json()["detail"]

    # The suite's value for the series changed: by the check's params, by a rule, by a skip,
    # by switching the check off, by taking it or the series out.
    feeders = {"where": {"name": "feeder-*"}, "params": {"t": 5}}
    skipped = {"where": {"name": "feeder-1"}, "skip": True}
    others = [{"id": "tby.completeness"}]
    for changed in (
        [{"id": SPIKES, "params": {"t": 4.5}}],
        [{"id": SPIKES, "rules": [feeders]}],
        [{"id": SPIKES, "rules": [skipped]}],
        [{"id": SPIKES, "enabled": False}, *others],
        others,
    ):
        await plant.patch_checks(changed)
        assert await refused() == (409, "stale"), changed
        assert (await plant.checks())[0].get("rules", []) == changed[0].get("rules", [])
    await plant.patch_checks(plain)
    r = await alice.patch(f"/api/datasets/{plant.dataset}", json={"series_ids": [plant.series["feeder-2"]]})
    assert r.status_code == 200, r.text
    assert await refused() == (409, "stale")
    r = await alice.patch(f"/api/datasets/{plant.dataset}", json={"series_ids": list(plant.series.values())})
    assert r.status_code == 200, r.text

    # The job brings the open suggestion up to date with the suite, and it can be accepted
    # again; a value the suite has passed already is no suggestion.
    await plant.patch_checks([{"id": SPIKES, "rules": [feeders]}])
    assert await plant.refresh() == NOTHING | {"updated": 2}  # the two feeders
    one = await plant.suggestion("feeder-1")
    assert (one["current_value"], one["suggested_value"], one["acceptable"]) == (5, 7.56, True)
    await plant.patch_checks([{"id": SPIKES, "params": {"t": 7.6}}])
    assert await plant.refresh() == NOTHING | {"updated": 4}
    one = await plant.suggestion("feeder-1")
    assert (one["param"], one["current_value"], one["suggested_value"], one["effect"]) == (
        None,
        None,
        None,
        None,
    )
    assert (one["suite"]["id"], one["acceptable"]) == (plant.suite, False)
    assert admin_env.scalar("SELECT count(*) FROM threshold_suggestions WHERE suggested_value IS NULL") == 4
    assert await refused() == (422, "no_value")
    await plant.patch_checks(plain)
    assert await plant.refresh() == NOTHING | {"updated": 4}

    # A finding a person repaired counts among the silenced ones.
    mild = plant.mild(await plant.findings("feeder-1", run_id))
    admin_env.sql(
        "INSERT INTO corrections (org_id, workspace_id, id, series_id, version, status, method, "
        "window_start_ns, window_end_ns, reason, finding_id, decided_at) VALUES (:org, :ws, :id, :series, "
        "1, 'approved', 'mask', 0, 1, 'test', :finding, now())",
        org=DEFAULT_ORG_ID,
        ws=DEFAULT_WORKSPACE_ID,
        id=uuid.uuid4(),
        series=plant.series["feeder-1"],
        finding=mild[0]["id"],
    )
    assert await plant.refresh() == NOTHING | {"updated": 1}
    one = await plant.suggestion("feeder-1")
    assert one["effect"] == {"findings": 4, "silenced": 3, "silenced_confirmed": 1, "capped": False}
    assert one["evidence"]["approved_corrections"] == 1 and one["acceptable"] is True

    # Fifty rules already: no room for one more.
    full = [{"where": {"name": f"none-{i}"}, "params": {"max_width": 3}} for i in range(50)]
    await plant.patch_checks([{"id": SPIKES, "rules": full}])
    assert await refused() == (422, "too_many_rules")
    assert (await plant.checks())[0]["rules"] == full
    await plant.patch_checks(plain)

    # The external id reads as a glob, or another series of the dataset answers to it.
    assert await refused("pump*") == (422, "ambiguous_series")
    # (An external id is unique within a source, so the twin is moved to another source.)
    twin, second_source = plant.series["feeder-2"], uuid.uuid4()
    [home] = admin_env.sql("SELECT source_id FROM series WHERE id = :s", s=twin)
    admin_env.sql(
        "INSERT INTO sources (org_id, workspace_id, id, type, name) VALUES (:o, :w, :i, 'upload', 'second')",
        o=DEFAULT_ORG_ID,
        w=DEFAULT_WORKSPACE_ID,
        i=second_source,
    )
    for name, external_id, source in (
        ("feeder-1", "feeder-2", home.source_id),
        ("feeder-2", "feeder-1", second_source),
    ):
        rename = "UPDATE series SET name = :n, external_id = :e, source_id = :src WHERE id = :s"
        admin_env.sql(rename, n=name, e=external_id, src=source, s=twin)
        assert await refused() == (422, "ambiguous_series"), (name, external_id)
        admin_env.sql(rename, n="feeder-2", e="feeder-2", src=home.source_id, s=twin)
    # A series outside the dataset with that name is no trouble (checked by the accept below).
    await plant.add_series("spare")
    admin_env.sql("UPDATE series SET name = 'feeder-1' WHERE id = :s", s=plant.series["spare"])

    # The suite's own validation has the last word: this external id is no rule's `name`.
    assert await refused(long_id) == (422, "rule_refused")
    assert await plant.checks() == plain
    assert [r.status for r in admin_env.sql("SELECT status FROM threshold_suggestions")] == ["open"] * 4
    assert admin_env.events("threshold_suggestion.accepted") == [] and admin_env.events("suite.updated") != []

    # Without its suite the suggestion keeps its value and cannot be accepted.
    r = await alice.delete(f"/api/suites/{plant.suite}")
    assert r.status_code == 204, r.text
    one = await plant.suggestion("feeder-2")
    assert (one["suite"], one["suggested_value"], one["acceptable"]) == (None, 7.56, False)
    assert await refused("feeder-2") == (409, "suite_gone")
    # The job then finds no suite for the findings' runs, and no value.
    assert (await plant.refresh())["updated"] == 4
    one = await plant.suggestion("feeder-2")
    assert (one["suite"], one["param"], one["suggested_value"], one["acceptable"]) == (
        None,
        None,
        None,
        False,
    )
    assert await refused("feeder-2") == (422, "no_value")


async def test_no_value_outside_the_rules_without_a_suite_or_from_a_one_off_run(admin_env, alice, lab):
    """A check outside `RULES`, findings without a run, and findings whose last run had no
    suite: the suggestion has its counts, no value, and is not acceptable."""
    plant = await Plant(admin_env, alice).build("feeder-1")
    run_id, _mild = await plant.marked_run("feeder-1")
    # Findings of a check with no rule, raised by the suite's run.
    lab.series["feeder-1"] = plant.series["feeder-1"]
    for finding_id in lab.marks(3, "feeder-1", RATE, at=ago(hours=1)):
        admin_env.sql(
            "UPDATE findings SET last_run_id = :r, evidence = CAST(:e AS jsonb) WHERE id = :f",
            r=run_id,
            e='{"peak_rate": 9.0, "limit": 3.0}',
            f=finding_id,
        )
    # Findings written without any run (the `lab` series).
    lab.marks(3)
    assert await plant.refresh() == NOTHING | {"inserted": 3}
    by_check = {
        (s["series_name"], s["check_id"]): s
        for s in (await alice.get("/api/threshold-suggestions")).json()["items"]
    }
    assert set(by_check) == {("feeder-1", SPIKES), ("feeder-1", RATE), ("meter", FLATLINE)}
    assert by_check[("feeder-1", SPIKES)]["acceptable"] is True
    # Without a value the columns are SQL NULL, as before this spec, not a JSON `null`.
    empty = "param IS NULL AND current_value IS NULL AND suggested_value IS NULL AND effect IS NULL"
    assert admin_env.scalar(f"SELECT count(*) FROM threshold_suggestions WHERE {empty}") == 2
    for key in (("feeder-1", RATE), ("meter", FLATLINE)):
        one = by_check[key]
        assert (one["suite"], one["param"], one["current_value"], one["suggested_value"]) == (None,) * 4, key
        assert (one["effect"], one["acceptable"]) == (None, False)
        assert one["evidence"]["false_positives"] == 3
        r = await plant.accept(one)
        assert (r.status_code, r.json()["detail"]) == (422, "no_value"), key

    # A one-off run of the dataset sees the same spikes: the findings' last run has no suite.
    r = await alice.post("/api/runs", json={"dataset_id": plant.dataset})
    manual = (await alice.get(f"/api/runs/{r.json()['id']}")).json()
    assert manual["status"] == "succeeded", manual
    assert len(plant.mild(await plant.findings("feeder-1", manual["id"]))) == 3
    assert await plant.refresh() == NOTHING | {"updated": 1}
    one = by_check[("feeder-1", SPIKES)]
    listed = (await alice.get("/api/threshold-suggestions")).json()["items"]
    again = next(s for s in listed if s["id"] == one["id"])
    assert (again["suite"], again["suggested_value"], again["acceptable"]) == (None, None, False)
    assert (await plant.accept(again)).json()["detail"] == "no_value"
    assert await plant.checks() == [{"id": SPIKES, "enabled": True, "params": {}}]


async def test_the_workspace_list_pages_filters_and_names_the_series(lab):
    """`GET /api/threshold-suggestions`: the workspace's suggestions newest first, in pages,
    by status, each with its series' name; a viewer reads it, other tenants see nothing."""
    lab.marks(3)
    lab.marks(3, check=SPIKES)
    lab.marks(3, name="other")
    await lab.run()
    for age, row in enumerate(sorted(lab.rows(), key=lambda row: (row.check_id, str(row.series_id)))):
        made = {"at": ago(age), "id": row.id}
        lab.env.sql("UPDATE threshold_suggestions SET created_at = :at WHERE id = :id", **made)
    newest_first = [str(r.id) for r in sorted(lab.rows(), key=lambda row: row.created_at, reverse=True)]

    async def page(client=None, **params) -> dict:
        r = await (client or lab.client).get("/api/threshold-suggestions", params=params)
        assert r.status_code == 200, r.text
        return r.json()

    everything = await page()
    assert [s["id"] for s in everything["items"]] == newest_first and everything["next_cursor"] is None
    assert {(s["series_name"], s["check_id"]) for s in everything["items"]} == {
        ("meter", FLATLINE),
        ("meter", SPIKES),
        ("other", FLATLINE),
    }
    assert all(s["series_id"] == lab.series[s["series_name"]] for s in everything["items"])
    first = await page(limit=2)
    assert [s["id"] for s in first["items"]] == newest_first[:2] and first["next_cursor"]
    second = await page(limit=2, cursor=first["next_cursor"])
    assert [s["id"] for s in second["items"]] == newest_first[2:] and second["next_cursor"] is None
    exact = await page(limit=3)
    assert len(exact["items"]) == 3 and exact["next_cursor"] is None
    for bad in ({"cursor": "nope"}, {"limit": 0}, {"limit": 201}, {"status": "closed"}):
        r = await lab.client.get("/api/threshold-suggestions", params=bad)
        assert r.status_code == 422, bad

    r = await lab.client.post(f"/api/threshold-suggestions/{newest_first[0]}/dismiss")
    assert r.status_code == 200, r.text
    assert [s["id"] for s in (await page())["items"]] == newest_first[1:]
    assert [s["id"] for s in (await page(status="open", limit=1))["items"]] == newest_first[1:2]
    assert [s["id"] for s in (await page(status="dismissed"))["items"]] == newest_first[:1]
    assert (await page(status="accepted"))["items"] == []
    assert [s["id"] for s in (await page(status="all"))["items"]] == newest_first
    # The series' own list knows the new status too.
    assert await lab.listed(status="accepted") == []

    async with lab.env.client(MIA) as mia, lab.env.client(NED) as ned, lab.env.client(BOB, org=ORG_B) as bob:
        assert [s["id"] for s in (await page(mia, status="all"))["items"]] == newest_first
        assert (await ned.get("/api/threshold-suggestions")).status_code == 404
        assert (await page(bob, status="all"))["items"] == []


async def test_accept_writes_only_the_value_the_person_saw(admin_env, alice):
    """The job changes the suggested value between the read and the accept: the accept that
    names the old value is `stale` and writes nothing; one that names the new value is taken."""
    plant = await Plant(admin_env, alice).build("feeder-1", "feeder-2")
    _run, mild = await plant.marked_run("feeder-1")
    assert (await plant.refresh())["inserted"] == 1
    seen = await plant.suggestion("feeder-1")
    assert (seen["current_value"], seen["suggested_value"]) == (4.0, 7.56)

    # The strongest mark is taken back and a rejected correction keeps the count at three:
    # the value now comes from the spike of 6.7 standard deviations.
    strongest = max(mild, key=lambda f: f["evidence"]["peak_z"])
    r = await alice.patch(f"/api/findings/{strongest['id']}", json={"feedback": None})
    assert r.status_code == 200, r.text
    admin_env.sql(
        "INSERT INTO corrections (org_id, workspace_id, id, series_id, version, status, method, "
        "window_start_ns, window_end_ns, reason, finding_id, decided_at) VALUES (:org, :ws, :id, :series, "
        "1, 'rejected', 'mask', 0, 1, 'test', :finding, now())",
        org=DEFAULT_ORG_ID,
        ws=DEFAULT_WORKSPACE_ID,
        id=uuid.uuid4(),
        series=plant.series["feeder-1"],
        finding=strongest["id"],
    )
    assert await plant.refresh() == NOTHING | {"updated": 1}
    now = await plant.suggestion("feeder-1")
    assert (now["id"], now["current_value"], now["suggested_value"]) == (seen["id"], 4.0, 7.09)

    plain = [{"id": SPIKES, "enabled": True, "params": {}}]
    r = await plant.accept(seen)
    assert (r.status_code, r.json()["detail"]) == (409, "stale")
    assert await plant.checks() == plain
    assert [row.status for row in admin_env.sql("SELECT status FROM threshold_suggestions")] == ["open"]
    assert admin_env.events("threshold_suggestion.accepted") == [] and admin_env.events("suite.updated") == []

    # A client writes 4.0 as 4: numbers compare by value.
    r = await plant.accept(now, current_value=4)
    assert r.status_code == 200, r.text
    assert r.json()["suggested_value"] == 7.09
    assert (await plant.checks())[0]["rules"] == [{"where": {"name": "feeder-1"}, "params": {"t": 7.09}}]
    [accepted] = admin_env.events("threshold_suggestion.accepted")
    assert (accepted.details["from"], accepted.details["to"]) == (4.0, 7.09)


def test_same_json_compares_as_the_stored_value():
    same = suggestions.same_json
    assert same(4, 4.0) and same(7.56, 7.56) and same("auto", "auto") and same(None, None)
    assert not same(7.5, 7.56) and not same("7.56", 7.56) and not same(None, 4.0) and not same("auto", None)
    # A boolean is no number.
    assert not same(True, 1) and not same(0, False) and same(True, True)


async def test_refresh_locks_the_suggestions_it_writes_in_id_order(lab):
    """The job locks every open suggestion it will update or delete by ascending id before it
    writes one, the order a suite's deletion locks them in: while the lower row is held
    elsewhere the job holds no other; while the higher is held it holds the lower and waits."""
    lab.marks(3)
    lab.marks(3, check=SPIKES)
    await lab.run()
    low, high = sorted(lab.rows(), key=lambda row: str(row.id))
    assert uuid.UUID(str(low.id)) < uuid.UUID(str(high.id))
    lock = text("SELECT id FROM threshold_suggestions WHERE id = :id FOR UPDATE")

    def free(row) -> bool:
        """Whether nobody holds the row's lock (asked without waiting)."""
        try:
            lab.env.sql("SELECT id FROM threshold_suggestions WHERE id = :id FOR UPDATE NOWAIT", id=row.id)
        except OperationalError:
            return False
        return True

    async def blocked_behind(held, work) -> asyncio.Task:
        """Start a refresh while `held` is locked elsewhere, wait until it waits for a row
        lock, let `work` look, release."""
        async with lab.factory() as holder, holder.begin():
            await holder.execute(lock, {"id": held.id})
            job = asyncio.create_task(lab.run(datetime.now(UTC) + SOON))
            try:
                for _ in range(400):
                    if lab.env.scalar("SELECT count(*) FROM pg_locks WHERE NOT granted"):
                        break
                    await asyncio.sleep(0.05)
                assert lab.env.scalar("SELECT count(*) FROM pg_locks WHERE NOT granted") == 1
                assert not job.done()
                work()
            except BaseException:
                job.cancel()
                raise
        return job

    # Both rows get new counts. The lower one is held: the job waits for it with the higher
    # one still free, though the higher is one it is going to update.
    lab.marks(1)
    lab.marks(1, check=SPIKES)

    def higher_is_free():
        assert free(high)

    job = await blocked_behind(low, higher_is_free)
    assert await job == NOTHING | {"updated": 2}

    # The lower row is to be deleted (a mark of its check is taken back, twice), the higher
    # updated. The higher one is held: the job has the lower one already.
    for row, change in ((low, "take back"), (high, "add")):
        if change == "add":
            lab.marks(1, check=row.check_id)
        else:
            lab.env.sql(
                "UPDATE findings SET feedback = NULL, feedback_at = NULL WHERE id IN ("
                "SELECT id FROM findings WHERE check_id = :c AND feedback IS NOT NULL ORDER BY id LIMIT 2)",
                c=row.check_id,
            )

    def lower_is_taken():
        assert not free(low)

    job = await blocked_behind(high, lower_is_taken)
    assert await job == NOTHING | {"deleted": 1, "updated": 1}
    assert [str(row.id) for row in lab.rows()] == [str(high.id)]


async def test_accept_writes_only_into_the_suite_the_person_saw(admin_env, alice):
    """The job moves the suggestion to another suite, with the same parameter and values,
    between the read and the accept: the accept that names the first suite is `stale` and
    changes neither; one that names the suite the suggestion has now is taken there."""
    plant = await Plant(admin_env, alice).build("feeder-1", "feeder-2")
    await plant.marked_run("feeder-1")
    assert (await plant.refresh())["inserted"] == 1
    seen = await plant.suggestion("feeder-1")
    assert (seen["suite"]["id"], seen["param"], seen["current_value"], seen["suggested_value"]) == (
        plant.suite,
        "t",
        4.0,
        7.56,
    )

    # A second suite over the same dataset finds the same spikes: the marked findings' last
    # run is now its run, so it is the suite of the newest false positive.
    body = {"name": "Plant, nightly", "dataset_id": plant.dataset, "checks": [{"id": SPIKES}]}
    r = await alice.post("/api/suites", json=body)
    assert r.status_code == 201, r.text
    first, second = plant.suite, r.json()["id"]
    plant.suite = second
    await plant.run()
    assert await plant.refresh() == NOTHING | {"updated": 1}
    now = await plant.suggestion("feeder-1")
    assert now["suite"] == {"id": second, "name": "Plant, nightly"}
    # Everything else the confirmation named is as it was.
    assert [now[key] for key in ("id", "param", "current_value", "suggested_value", "effect")] == [
        seen[key] for key in ("id", "param", "current_value", "suggested_value", "effect")
    ]

    def stored() -> dict:
        return {str(row.id): row.checks for row in admin_env.sql("SELECT id, checks FROM check_suites")}

    plain = [{"id": SPIKES, "enabled": True, "params": {}}]
    r = await plant.accept(seen)
    assert (r.status_code, r.json()["detail"]) == (409, "stale")
    assert stored() == {first: plain, second: plain}
    assert [row.status for row in admin_env.sql("SELECT status FROM threshold_suggestions")] == ["open"]
    assert admin_env.events("threshold_suggestion.accepted") == [] and admin_env.events("suite.updated") == []

    # Read again, the same suggestion is acceptable: into the suite it names now, only.
    r = await plant.accept(now)
    assert r.status_code == 200, r.text
    rule = {"where": {"name": "feeder-1"}, "params": {"t": 7.56}}
    assert stored() == {first: plain, second: [plain[0] | {"rules": [rule]}]}
    [accepted] = admin_env.events("threshold_suggestion.accepted")
    assert (accepted.details["suite_id"], accepted.details["suite"]) == (second, "Plant, nightly")
    [updated] = admin_env.events("suite.updated")
    assert updated.target_id == second

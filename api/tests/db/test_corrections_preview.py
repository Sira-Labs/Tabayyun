"""The preview of a correction (spec 037): the counts, ranges and curves of an operation run as
`apply_repair` would run it, with nothing stored and nothing written to the cache."""

from __future__ import annotations

import uuid
from pathlib import Path

from admin_support import ADAM, BOB, MIA, NED, ORG_B
from db.test_corrections_api import DAY, H0, HOUR, HOURS, RAW, at, lab  # noqa: F401
from tabayyun.db.models import DEFAULT_ORG_ID
from tabayyun.services.cache import RunCache


def url(lab) -> str:  # noqa: F811
    return f"/api/series/{lab.sid}/corrections/preview"


def body(method: str, start: int, end: int, **params) -> dict:
    return {"method": method, "params": params, "from": at(start), "to": at(end)}


async def preview(lab, client, method: str, start: int, end: int, **params) -> dict:  # noqa: F811
    r = await client.post(url(lab), json=body(method, start, end, **params))
    assert r.status_code == 200, r.text
    return r.json()


def curve(points: dict) -> dict[float, float | None]:
    """A curve's points as `{hour: value}`."""
    return {(int(t) - H0) / HOUR: v for t, v in zip(points["ts"], points["values"], strict=True)}


def stored(lab) -> tuple:  # noqa: F811
    """Everything a preview could leave behind: correction rows, their ranges, the coverage
    and every file of the cache folder with its size."""
    files = sorted((str(p), p.stat().st_size) for p in Path(lab.cache_url).rglob("*") if p.is_file())
    return (
        lab.env.scalar("SELECT count(*) FROM corrections"),
        lab.env.scalar("SELECT count(*) FROM corrected_ranges"),
        lab.coverage(),
        files,
    )


async def test_preview_counts_and_curves(lab):  # noqa: F811
    """The counts and ranges are those the computed correction gets; the curves cover the
    window and a quarter of it on each side, before and after."""
    async with lab.client() as c:
        seen = await preview(lab, c, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
        assert seen["window"] == {"from": at(8), "to": at(16)}
        assert seen["shown"] == {"from": at(6), "to": at(18)}
        assert seen["base_version"] is None
        assert seen["stats"] == {"rows": 8, "changed": 0, "added": 3, "removed": 0, "unrepaired": 0}
        assert seen["ranges"] == [
            {"from": at(10), "to": str(H0 + 12 * HOUR + 1), "changed": 0, "added": 3, "removed": 0}
        ]
        assert set(seen) == {
            "window",
            "shown",
            "base_version",
            "stats",
            "ranges",
            "before",
            "after",
            "substitution",
        }
        assert seen["substitution"] is None
        before, after = curve(seen["before"]), curve(seen["after"])
        assert (seen["before"]["n_raw"], seen["after"]["n_raw"]) == (9, 12)
        assert all(isinstance(t, str) for t in seen["after"]["ts"])
        present = [h for h in range(6, 18) if h not in (10, 11, 12)]
        assert {h: before[h] for h in present} == {h: float(h) for h in present}
        assert all(before.get(h) is None for h in (10, 11, 12))
        assert {h: after[h] for h in range(6, 18)} == {h: float(h) for h in range(6, 18)}
        assert min(after) >= 6 and max(after) < 18

        # The same proposal, computed, has the same counts and ranges.
        made = await lab.propose(c, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
        one = (await c.get(f"/api/corrections/{made['id']}")).json()
        assert (one["stats"], one["ranges"]) == (seen["stats"], seen["ranges"])

        # An operation that looks at nothing around its window still shows what is around it;
        # the width bounds the points of a curve.
        masked = await preview(lab, c, "mask", 20, 24)
        assert masked["shown"] == {"from": at(19), "to": at(25)}
        assert masked["stats"] == {"rows": 4, "changed": 4, "added": 0, "removed": 0, "unrepaired": 0}
        assert (masked["before"]["n_raw"], masked["after"]["n_raw"]) == (6, 6)
        wide = (await c.post(url(lab), json={**body("mask", 0, HOURS), "width": 100})).json()
        assert wide["before"]["n_raw"] == len(RAW) and len(wide["before"]["ts"]) <= 4 * 100 + 8
        # A window with no samples at all.
        empty = await preview(lab, c, "mask", HOURS + 10, HOURS + 12)
        assert empty["stats"]["rows"] == 0 and empty["before"] == {"ts": [], "values": [], "n_raw": 0}


async def test_preview_stores_nothing(lab):  # noqa: F811
    """No correction row, no range, no coverage and no file of the cache: after a preview,
    after a refused one, after one that is too large and after one the store fails."""
    before = stored(lab)
    raw = await lab.layer(None)
    async with lab.client() as c:
        for _ in range(2):
            await preview(lab, c, "impute.linear", 8, 16)
        await preview(lab, c, "transform.affine", 0, HOURS, scale=2.0)
        assert (await c.post(url(lab), json=body("clamp", 0, 4))).status_code == 422
        assert (await c.post(url(lab), json=body("mask", 4, 4))).status_code == 422
        assert stored(lab) == before
        assert (await c.get(f"/api/series/{lab.sid}/corrections")).json()["items"] == []
        assert lab.env.scalar("SELECT count(*) FROM audit_events WHERE action LIKE 'correction.%'") == 0
    async with lab.client(correction_max_rows=10) as c:
        assert (await c.post(url(lab), json=body("mask", 0, HOURS))).status_code == 422
    assert stored(lab) == before
    async with lab.client() as c:
        good = lab.app.state.run_cache
        lab.app.state.run_cache = RunCache(
            {"url": "s3://Not_A_Bucket", "s3_access_key_id": "k", "s3_secret_access_key": "s"}
        )
        r = await c.post(url(lab), json=body("mask", 0, 4))
        assert (r.status_code, r.json()) == (503, {"detail": "cache_unavailable"})
        lab.app.state.run_cache = good
    assert stored(lab) == before
    assert await lab.layer(None) == raw == RAW
    assert await lab.layer("latest") == RAW


async def test_preview_builds_on_approved(lab):  # noqa: F811
    """The operation runs on the highest approved version, as the computation does; a
    computed or rejected correction is not under it."""
    async with lab.client() as c:
        first = await lab.propose(c, "transform.affine", 0, 8, offset=10.0)
        seen = await preview(lab, c, "transform.affine", 4, 12, scale=2.0)
        assert seen["base_version"] is None
        assert [curve(seen["before"])[h] for h in (4, 7, 8)] == [4.0, 7.0, 8.0]
        assert [curve(seen["after"])[h] for h in (4, 7, 8)] == [8.0, 14.0, 16.0]

        assert (await c.post(f"/api/corrections/{first['id']}/approve")).status_code == 200
        seen = await preview(lab, c, "transform.affine", 4, 12, scale=2.0)
        assert seen["base_version"] == 1
        before, after = curve(seen["before"]), curve(seen["after"])
        # Shown from hour 2: the approved version is under the window and around it.
        assert [before[h] for h in (2, 4, 7, 8, 9)] == [12.0, 14.0, 17.0, 8.0, 9.0]
        assert [after[h] for h in (2, 4, 7, 8, 9)] == [12.0, 28.0, 34.0, 16.0, 18.0]

        # A fill reads its neighbours from the approved layer too.
        shifted = await lab.propose(c, "transform.affine", 13, 14, offset=100.0)
        assert (await c.post(f"/api/corrections/{shifted['id']}/approve")).status_code == 200
        rejected = await lab.propose(c, "transform.affine", 9, 10, offset=1000.0)
        assert (await c.post(f"/api/corrections/{rejected['id']}/reject")).status_code == 200
        filled = await preview(lab, c, "impute.linear", 10, 13)
        assert filled["base_version"] == 2 and filled["stats"]["added"] == 3
        # Between hour 9 (9.0) and hour 13 (113.0) on a straight line.
        assert [curve(filled["after"])[h] for h in (10, 11, 12)] == [35.0, 61.0, 87.0]
        computed = await lab.propose(c, "impute.linear", 10, 13)
        assert (computed["base_version"], computed["stats"]) == (2, filled["stats"])


async def test_preview_validation(lab):  # noqa: F811
    """The same refusals as proposing, with the core's message; no reason and no finding; the
    width is 100 to 4000."""
    async with lab.client() as c:
        good = body("mask", 0, 2)

        async def refused(**changes) -> str:
            answer = await c.post(url(lab), json={**good, **changes})
            assert answer.status_code == 422, (changes, answer.text)
            return str(answer.json()["detail"])

        assert "unknown variant `smooth`" in await refused(method="smooth")
        assert "clamp needs min or max" in await refused(method="clamp")
        assert "days" in await refused(method="impute.like_day", params={"days": 0})
        assert await refused(method="dedupe", params={"keep": "middle"})
        assert "max_gap_ns" in await refused(method="impute.linear", params={"max_gap_ns": "1h"})
        assert "periods" in await refused(method="impute.seasonal", params={"periods": 61})
        assert "period_ns" in await refused(method="impute.seasonal", params={"period_ns": str(HOUR)})
        assert "period_ns" in await refused(method="impute.seasonal", params={"period_ns": 10**9})
        assert "period_ns" in await refused(method="impute.kalman", params={"period_ns": "-1"})
        assert "max_gap_ns" in await refused(method="impute.kalman", params={"max_gap_ns": "0"})
        assert "method" in await refused(params={"method": "clamp"})
        assert "unknown field" in await refused(params={"unexpected": 1})
        assert "later than from" in await refused(**{"from": at(2), "to": at(2)})
        assert "from" in await refused(**{"from": "2026-01-01T00:00:00Z"})
        assert "to" in await refused(to=str(2**63))
        assert await refused(reason="why")
        assert await refused(finding_id=str(uuid.uuid4()))
        assert await refused(surprise=1)
        for width in (99, 4001, "wide"):
            assert await refused(width=width)
        for width in (100, 4000):
            assert (await c.post(url(lab), json={**good, "width": width})).status_code == 200
        # Integers for ns pass, as for proposing.
        answer = await c.post(url(lab), json={**good, "from": H0, "to": H0 + HOUR})
        assert answer.status_code == 200 and answer.json()["window"] == {"from": at(0), "to": at(1)}
        for missing in ("nope", uuid.uuid4()):
            assert (await c.post(f"/api/series/{missing}/corrections/preview", json=good)).status_code == 404


async def test_preview_too_large(lab):  # noqa: F811
    """More rows than `TABAYYUN_CORRECTION_MAX_ROWS`, with the operation's margin as for the
    computation, is 422 `window_too_large`."""
    async with lab.client(correction_max_rows=10) as c:
        for method, start, end, params in (
            ("mask", 0, HOURS, {}),
            # The window is small, what the operation reads around it is not.
            ("impute.linear", 8, 16, {}),
            ("impute.seasonal", 8, 16, {"period_ns": str(2 * HOUR), "periods": 1}),
            ("impute.kalman", 8, 16, {}),
        ):
            r = await c.post(url(lab), json=body(method, start, end, **params))
            assert (r.status_code, r.json()) == (422, {"detail": "window_too_large"}), method
        small = await preview(lab, c, "impute.linear", 8, 16, max_gap_ns=HOUR)
        assert small["stats"]["added"] == 0 and small["stats"]["unrepaired"] == 3
        # The curves end where the read does when a wider one would be too much.
        assert small["shown"] == {"from": at(7), "to": at(17)}
        assert small["before"]["n_raw"] == 7
    assert lab.env.scalar("SELECT count(*) FROM corrections") == 0


async def test_preview_roles_and_tenancy(lab):  # noqa: F811
    """Editors preview; viewers may not; another workspace or org does not know the series."""
    good = body("mask", 0, 2)
    async with lab.client(ADAM) as admin:
        assert (await admin.post(url(lab), json=good)).status_code == 200
    async with lab.client(MIA) as viewer:
        assert (await viewer.post(url(lab), json=good)).status_code == 403
    async with lab.client(NED) as stranger:
        assert (await stranger.post(url(lab), json=good)).status_code == 404
    async with lab.client(BOB, org=ORG_B) as other_org:
        assert (await other_org.post(url(lab), json=good)).status_code == 404
    second = uuid.uuid4()
    lab.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:id, :o, 'second')", id=second, o=DEFAULT_ORG_ID
    )
    async with lab.client(headers={"X-Tabayyun-Workspace": str(second)}) as elsewhere:
        assert (await elsewhere.post(url(lab), json=good)).status_code == 404
    assert lab.env.scalar("SELECT count(*) FROM corrections") == 0

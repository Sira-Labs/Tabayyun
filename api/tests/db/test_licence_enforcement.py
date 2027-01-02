"""Where a licence is enforced (spec 095): the series limit on each path that makes a series,
the seat limit where a person becomes a member, the check packs at run time, each optional
feature's refusal and pass, the `off` state asking nothing, and the states without
entitlements leaving reads and existing runs alone. Keys are made in the test."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow.flight as fl
import pytest
from fastapi.routing import iter_route_contexts
from httpx import AsyncClient
from structlog.testing import capture_logs

from admin_support import ALICE, MIA
from db.test_accept_invitations import invite
from db.test_api_tokens import bearer
from db.test_auth_flow import ADMIN, OTHER, browser, sign_in, sql
from db.test_flight import options, service, ticket  # noqa: F401  (`service` is a fixture)
from db.test_licence_api import acting, licence_statements, statements
from licence_support import Clock, Issuer, licensing
from tabayyun.licence import FEATURES
from tabayyun.licence.enforce import default_checks
from tabayyun.main import FEATURE_ROUTERS

EXAMPLES = Path(__file__).resolve().parents[3] / "deploy" / "examples" / "plugins"
ROUND = "plugin.example.round_numbers"
HOUR0 = datetime(2026, 1, 1, tzinfo=UTC)
HOURS = 6
WINDOW = {"start": HOUR0.isoformat(), "end": (HOUR0 + timedelta(hours=HOURS)).isoformat()}
SESSION_SECRET = "licence-test-session-secret-0123456789"
# A single-series check of the pack `energy`, and the generic one every licence allows.
ENERGY = "energy.pv.clipping"
GENERIC = "tby.completeness"
OLD = 1_700_000_000


def csv() -> bytes:
    """Six hours of minute values with a 20-minute gap."""
    rows = ["ts,value"]
    for minute in range(HOURS * 60):
        if 130 <= minute < 150:
            continue
        rows.append(f"{(HOUR0 + timedelta(minutes=minute)).isoformat()},{50 + minute % 5}")
    return ("\n".join(rows) + "\n").encode()


async def upload(client: AsyncClient, name: str) -> Any:
    return await client.post(
        "/api/runs", files={"file": ("f.csv", csv(), "text/csv")}, data={"series_id": name}
    )


async def uploaded(client: AsyncClient, name: str) -> dict[str, Any]:
    """Upload a series and return its finished run."""
    r = await upload(client, name)
    assert r.status_code == 202, r.text
    run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
    assert run["status"] == "succeeded", run
    return dict(run)


async def suite_run(
    client: AsyncClient, series_ids: list[str], checks: list[dict], name: str
) -> dict[str, Any]:
    """A dataset of the series, a suite of the checks on it, one run of the suite."""
    dataset = await client.post(
        "/api/datasets", json={"name": name, "series_ids": series_ids, "window": WINDOW}
    )
    assert dataset.status_code == 201, dataset.text
    suite = await client.post(
        "/api/suites", json={"name": name, "dataset_id": dataset.json()["id"], "checks": checks}
    )
    assert suite.status_code == 201, suite.text
    started = await client.post(f"/api/suites/{suite.json()['id']}/runs")
    assert started.status_code == 202, started.text
    return dict((await client.get(f"/api/runs/{started.json()['id']}")).json())


def skipped_for_licence(run: dict[str, Any]) -> list[str]:
    """The ids of the checks the run lists as skipped with the reason `licence`."""
    return [s["check"] for s in run["stats"]["skipped_checks"] if s.get("reason") == "licence"]


def limit(allowed: int, used: int, name: str = "max_series") -> dict[str, Any]:
    return {"detail": {"code": "licence_limit", "limit": name, "allowed": allowed, "used": used}}


def required(feature: str) -> dict[str, Any]:
    return {"detail": {"code": "licence_required", "feature": feature}}


# The series limit


async def test_an_upload_that_would_make_one_series_too_many_is_refused(admin_env, tmp_path):
    issuer = Issuer()
    settings = issuer.settings(max_series=2) | {"cache_url": str(tmp_path)}
    async with admin_env.client(ALICE, **settings) as alice:
        await uploaded(alice, "a")
        await uploaded(alice, "b")
        with capture_logs() as logs:
            refused = await upload(alice, "c")
        assert (refused.status_code, refused.json()) == (403, limit(2, 2))
        [line] = [line for line in logs if line["event"] == "licence.refused"]
        assert (line["code"], line["limit"], line["allowed"], line["used"]) == (
            "licence_limit",
            "max_series",
            2,
            2,
        )
        assert (line["method"], line["path"]) == ("POST", "/api/runs")
        # Not an access refusal: the caller's rights were enough.
        assert admin_env.events("auth.refused") == []
        assert admin_env.scalar("SELECT count(*) FROM series") == 2
        assert admin_env.scalar("SELECT count(*) FROM runs") == 2
        # What exists stays usable at the limit: another upload of a series that is there.
        again = await uploaded(alice, "a")
        assert again["status"] == "succeeded"
        assert (await alice.get("/api/series")).json()["items"][0]["name"] in ("a", "b")
    # A series of another org counts too: the limit is the install's.
    async with admin_env.client(
        ALICE, **(issuer.settings(max_series=3) | {"cache_url": str(tmp_path)})
    ) as alice:
        await uploaded(alice, "c")
        assert (await upload(alice, "d")).json() == limit(3, 3)


async def test_registering_points_is_refused_whole_when_the_batch_would_pass_the_limit(admin_env):
    issuer = Issuer()
    points = [{"external_id": f"p{i}", "name": f"Point {i}"} for i in range(4)]
    async with admin_env.client(ALICE, **issuer.settings(max_series=3)) as alice:
        created = await alice.post(
            "/api/sources", json={"type": "synthetic", "name": "plant", "config": {"points": []}}
        )
        assert created.status_code == 201, created.text
        url = f"/api/sources/{created.json()['id']}/series"
        # Four new series against a limit of three: none is made.
        refused = await alice.post(url, json=points)
        assert (refused.status_code, refused.json()) == (403, limit(3, 0))
        assert admin_env.scalar("SELECT count(*) FROM series") == 0
        assert admin_env.events("source.series_registered") == []
        # Three fit; registering them again makes nothing new and is not refused at the limit.
        assert (await alice.post(url, json=points[:3])).json() == {"created": 3, "existing": 0}
        assert (await alice.post(url, json=points[:3])).json() == {"created": 0, "existing": 3}
        # A batch of known points and one new one is refused whole as well.
        mixed = await alice.post(url, json=points[1:])
        assert (mixed.status_code, mixed.json()) == (403, limit(3, 3))
        assert admin_env.scalar("SELECT count(*) FROM series") == 3


def drop(folder: Path, name: str, text: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(text)
    os.utime(path, (OLD, OLD))


async def test_a_scan_makes_no_series_past_the_limit_and_goes_on(admin_env, tmp_path):
    """A file whose new series would pass the limit is recorded as failed with the reason
    and makes none of them; files that fit are read; the scan is `partial`, never an error."""
    issuer = Issuer()
    root = tmp_path / "files"
    folder = root / "drop"
    settings = issuer.settings(max_series=2) | {
        "cache_url": str(tmp_path / "cache"),
        "file_sources_root": str(root),
    }
    drop(folder, "a.csv", "ts,series,value\n2026-01-01T00:00:00Z,flow,1\n2026-01-01T00:00:00Z,temp,20\n")
    drop(folder, "b.csv", "ts,series,value\n2026-01-01T00:01:00Z,flow,2\n2026-01-01T00:01:00Z,level,7\n")
    drop(folder, "c.csv", "ts,series,value\n2026-01-01T00:02:00Z,temp,21\n")
    async with admin_env.client(ALICE, **settings) as alice:
        source = await alice.post(
            "/api/sources", json={"type": "csv_dir", "name": "drop", "config": {"path": "drop"}}
        )
        assert source.status_code == 201, source.text
        sid = source.json()["id"]
        with capture_logs() as logs:
            started = await alice.post(f"/api/sources/{sid}/ingest")
            assert started.status_code == 202, started.text
        scan = (await alice.get(f"/api/sources/{sid}/fetches/{started.json()['id']}")).json()
        assert scan["status"] == "partial", scan
        by_path = {f["path"]: f for f in scan["result"]["files"]}
        assert (by_path["a.csv"]["status"], by_path["a.csv"]["new_series"]) == ("ingested", 2)
        assert by_path["b.csv"]["status"] == "failed"
        assert by_path["b.csv"]["error"].startswith(
            "licence limit: its 1 new series would pass the licence's limit of 2 series (2 in use)"
        )
        # A file of series that exist is read at the limit.
        assert (by_path["c.csv"]["status"], by_path["c.csv"]["rows"]) == ("ingested", 1)
        names = [r[0] for r in admin_env.sql("SELECT external_id FROM series ORDER BY external_id")]
        assert names == ["flow", "temp"]
        [line] = [line for line in logs if line["event"] == "licence.limit"]
        assert (line["path"], line["limit"], line["allowed"], line["used"]) == ("b.csv", "max_series", 2, 2)
        # Nothing of the refused file was written: `flow` has the one row of a.csv.
        assert admin_env.scalar("SELECT sum(rows) FROM coverage") == 3


async def test_with_licensing_off_no_path_counts_or_refuses(admin_env, tmp_path):
    """The default: uploads, registrations, scans and sign-ins run without one statement
    about a licence, and no route carries a dependency that could refuse."""
    root = tmp_path / "files"
    drop(root / "drop", "a.csv", "ts,series,value\n2026-01-01T00:00:00Z,flow,1\n")
    async with admin_env.client(
        ALICE, cache_url=str(tmp_path / "cache"), file_sources_root=str(root)
    ) as alice:
        app = admin_env.apps[-1]
        with statements(app) as seen:
            run = await uploaded(alice, "a")
            source = await alice.post(
                "/api/sources", json={"type": "synthetic", "name": "plant", "config": {"points": []}}
            )
            registered = await alice.post(
                f"/api/sources/{source.json()['id']}/series", json=[{"external_id": "p", "name": "P"}]
            )
            assert registered.json() == {"created": 1, "existing": 0}
            files = await alice.post(
                "/api/sources", json={"type": "csv_dir", "name": "d", "config": {"path": "drop"}}
            )
            assert (await alice.post(f"/api/sources/{files.json()['id']}/ingest")).status_code == 202
            for path in (
                "/api/reports",
                "/api/repair-flows",
                "/api/plugins",
                "/api/embed-keys",
                "/api/licence",
            ):
                assert (await alice.get(path)).status_code == 200, path
            assert (await alice.get("/api/embed/frame")).status_code == 404
        assert len(seen) > 50 and licence_statements(seen) == []
        assert admin_env.scalar("SELECT count(*) FROM series") == 3
        # The upload ran the core's own default set: nothing was left out, nothing marked.
        assert skipped_for_licence(run) == []
        assert all("licensed" not in c for c in (await alice.get("/api/checks/catalogue")).json())
        assert _gated_routes(app) == set()


async def test_with_licensing_off_a_sign_in_tells_the_database_no_seat_limit(env):
    """The default: an invitation is accepted at sign-in as before spec 095."""
    with env.owner.connect() as owner:
        invite(owner, OTHER)
    with statements(env.app) as seen:
        async with browser(env.app) as c:
            assert (await sign_in(env, c, email=OTHER)).status_code == 302
            assert (await c.get("/api/auth/me")).status_code == 200
    assert len(seen) > 5 and licence_statements(seen) == []


def _gated_routes(app: Any) -> set[str]:
    """The paths of the routes that carry the licence's feature dependency."""
    gated = set()
    for context in iter_route_contexts(app.routes):
        # Plain Starlette routes (the docs) have no dependencies.
        calls = [depends.dependency for depends in getattr(context, "dependencies", None) or []]
        if any(getattr(call, "__qualname__", "").startswith("feature_gate.") for call in calls):
            gated.add(str(context.path))
    return gated


async def test_the_feature_routers_are_gated_only_with_licensing_on(admin_env):
    issuer = Issuer()
    async with admin_env.client(ALICE, **issuer.settings()):
        gated = _gated_routes(admin_env.apps[-1])
    prefixes = {
        "explorer": ("/api/explorer",),
        "embeds": ("/api/embed-keys",),
        "plugins": ("/api/plugins",),
        "reports": ("/api/reports",),
        "repair_flows": ("/api/repair-flows",),
        "api_tokens": ("/api/service-accounts", "/api/api-tokens"),
    }
    assert set(prefixes) == set(FEATURE_ROUTERS) and set(FEATURE_ROUTERS) | {"flight"} == set(FEATURES)
    for feature, starts in prefixes.items():
        assert any(path.startswith(starts) for path in gated), feature
    assert all(path.startswith(tuple(p for starts in prefixes.values() for p in starts)) for path in gated)
    assert len(gated) >= 12


# States without entitlements


@pytest.mark.parametrize("state", ["missing", "invalid", "expired", "not_yet_valid"])
async def test_without_entitlements_what_exists_stays_usable_and_nothing_grows(
    admin_env, db_url, tmp_path, state
):
    issuer = Issuer()
    clock = Clock()
    cache = {"cache_url": str(tmp_path)}
    # Made while the licence was good: two series, a suite with a generic and an energy check.
    good = licensing(issuer, clock, text=issuer.issue(check_packs=["energy"], features=["*"]))
    async with acting(admin_env, db_url, good, **cache) as alice:
        first = await uploaded(alice, "a")
        series = [first["series"][0]["id"], (await uploaded(alice, "b"))["series"][0]["id"]]
        dataset = await alice.post(
            "/api/datasets", json={"name": "d", "series_ids": series, "window": WINDOW}
        )
        suite = await alice.post(
            "/api/suites",
            json={
                "name": "s",
                "dataset_id": dataset.json()["id"],
                "checks": [{"id": GENERIC}, {"id": ENERGY}],
            },
        )
        assert suite.status_code == 201, suite.text
        report = await alice.post("/api/reports", json={"name": "Weekly", "days": 7})
        assert report.status_code == 201, report.text
    texts = {
        "missing": None,
        "invalid": Issuer().issue(),
        "expired": issuer.issue(check_packs=["energy"], features=["*"]),
        "not_yet_valid": issuer.issue(not_before=clock.at + timedelta(days=5), features=["*"]),
    }
    if state == "expired":
        clock.advance(days=365 + 15)
    bad = licensing(issuer, clock, text=texts[state])
    assert bad.status().state == state
    async with (
        acting(admin_env, db_url, bad, **cache) as alice,
        acting(admin_env, db_url, bad, MIA, **cache) as mia,
    ):
        # Every read works, for an admin and for a viewer.
        for client in (alice, mia):
            for path in (
                "/api/series",
                "/api/runs",
                "/api/datasets",
                "/api/suites",
                "/api/findings",
                "/api/overview",
            ):
                assert (await client.get(path)).status_code == 200, (state, path)
            assert (await client.get(f"/api/series/{series[0]}")).status_code == 200
            assert (await client.get("/api/licence")).json()["state"] == state
        # The admin area works, the licence page among it.
        for path in (
            "/api/admin/members",
            "/api/admin/audit",
            "/api/admin/licence",
            "/api/admin/access-review",
        ):
            assert (await alice.get(path)).status_code == 200, (state, path)
        # A run of the existing suite succeeds; the check of the pack is skipped, the generic one ran.
        started = await alice.post(f"/api/suites/{suite.json()['id']}/runs")
        assert started.status_code == 202, started.text
        run = (await alice.get(f"/api/runs/{started.json()['id']}")).json()
        assert (run["status"], run["stats"]["n_series"]) == ("succeeded", 2)
        assert skipped_for_licence(run) == [ENERGY, ENERGY]
        # New data of a series that exists is taken.
        assert (await uploaded(alice, "a"))["status"] == "succeeded"
        # Growth is refused: the limit is nothing.
        assert (await upload(alice, "new")).json() == limit(0, 2)
        # Every optional feature is off, what was made with it is still there.
        assert (await alice.get("/api/reports")).json() == required("reports")
        assert admin_env.scalar("SELECT count(*) FROM reports") == 1
        # What exists can be taken away in every state.
        assert (await alice.delete(f"/api/reports/{report.json()['id']}")).status_code == 204
    assert admin_env.scalar("SELECT count(*) FROM series") == 2


# Seats


async def test_an_invitation_is_not_accepted_past_the_seat_limit_and_is_once_a_seat_is_free(env):
    issuer = Issuer()
    full = env.make(**issuer.settings(max_seats=1))
    with env.owner.connect() as owner:
        invitation = invite(owner, OTHER)
    # The first owner takes the first seat.
    async with browser(full) as admin:
        assert (await sign_in(env, admin, "passkey")).status_code == 302
        assert (await admin.get("/api/admin/licence")).json()["usage"] == {
            "series": 0,
            "seats": 1,
            "invited": 1,
        }
        # Inviting is not refused at the limit: the invitation may never be accepted.
        invited = await admin.post(
            "/api/admin/invitations", json={"email": "third@example.org", "org_role": "member"}
        )
        assert invited.status_code == 201, invited.text
    async with browser(full) as c:
        with capture_logs() as logs:
            assert (await sign_in(env, c, email=OTHER)).status_code == 302
        me = await c.get("/api/auth/me")
        assert me.status_code == 403
        assert me.json() == {
            "detail": "no_access",
            "email": OTHER,
            "licence": {"code": "licence_limit", "limit": "max_seats", "allowed": 1, "used": 1},
        }
        assert [
            (line["limit"], line["allowed"], line["used"])
            for line in logs
            if line["event"] == "licence.limit"
        ] == [("max_seats", 1, 1)]
        # The invitation stays open; no membership, no `member.joined`.
        row = sql(env, "SELECT accepted_at, revoked_at FROM invitations WHERE id = :i", i=invitation)[0]
        assert (row.accepted_at, row.revoked_at) == (None, None)
        assert (
            sql(
                env,
                "SELECT count(*) FROM org_memberships m JOIN users u ON u.id = m.user_id WHERE u.email = :e",
                e=OTHER,
            )[0][0]
            == 0
        )
        assert sql(env, "SELECT count(*) FROM audit_events WHERE action = 'member.joined'")[0][0] == 0
        cookies = dict(c.cookies)
    # A licence with a second seat: "Check again" joins without a new sign-in.
    roomy = env.make(**issuer.settings(max_seats=2))
    async with browser(roomy) as c:
        c.cookies.update(cookies)
        me = await c.get("/api/auth/me")
        assert me.status_code == 200 and me.json()["user"]["email"] == OTHER
        assert sql(env, "SELECT accepted_at IS NOT NULL FROM invitations WHERE id = :i", i=invitation)[0][0]
    # Full again: the third person waits, the two who hold a seat sign in as before.
    with env.owner.connect() as owner:
        assert owner.exec_driver_sql("SELECT seats FROM tabayyun_licence_usage()").scalar_one() == 2
    async with browser(roomy) as third:
        assert (await sign_in(env, third, email="third@example.org")).status_code == 302
        assert (await third.get("/api/auth/me")).json()["licence"]["used"] == 2
    async with browser(roomy) as c:
        assert (await sign_in(env, c, email=OTHER)).status_code == 302
        assert (await c.get("/api/auth/me")).status_code == 200


async def test_a_person_who_holds_a_seat_joins_another_org_at_the_limit(env):
    """The seat limit counts people, not memberships: a member of one org accepts an
    invitation to another with every seat taken."""
    issuer = Issuer()
    app = env.make(**issuer.settings(max_seats=1))
    other_org = uuid.uuid4()
    async with browser(app) as admin:
        assert (await sign_in(env, admin, "passkey")).status_code == 302
    sql(env, "INSERT INTO orgs (id, name) VALUES (:i, 'second')", i=other_org)
    with env.owner.connect() as owner:
        owner.exec_driver_sql(
            "INSERT INTO invitations (id, org_id, email, org_role, invited_by, expires_at) "
            "SELECT gen_random_uuid(), %(org)s, %(email)s, 'member', id, now() + interval '1 day' "
            "FROM users WHERE email = %(email)s",
            {"org": other_org, "email": ADMIN},
        )
    async with browser(app) as admin:
        with capture_logs() as logs:
            assert (await sign_in(env, admin, "passkey")).status_code == 302
        assert [line for line in logs if line["event"] == "licence.limit"] == []
    joined = sql(
        env,
        "SELECT count(*) FROM org_memberships m JOIN users u ON u.id = m.user_id WHERE u.email = :e",
        e=ADMIN,
    )
    assert joined[0][0] == 2


async def test_without_entitlements_nobody_new_joins_and_members_still_sign_in(env):
    issuer = Issuer()
    async with browser(env.app) as admin:  # licensing off: the owner signs in
        assert (await sign_in(env, admin, "passkey")).status_code == 302
    with env.owner.connect() as owner:
        invite(owner, OTHER)
    missing = env.make(licence_public_keys=issuer.setting)
    async with browser(missing) as c:
        assert (await sign_in(env, c, email=OTHER)).status_code == 302
        assert (await c.get("/api/auth/me")).json()["licence"] == {
            "code": "licence_limit",
            "limit": "max_seats",
            "allowed": 0,
            "used": 1,
        }
    async with browser(missing) as admin:
        assert (await sign_in(env, admin, "passkey")).status_code == 302
        assert (await admin.get("/api/auth/me")).status_code == 200
        assert (await admin.get("/api/admin/licence")).json()["state"] == "missing"


# Check packs


async def test_a_check_of_a_pack_the_licence_does_not_name_is_skipped_and_the_run_succeeds(
    admin_env, tmp_path
):
    issuer = Issuer()
    cache = {"cache_url": str(tmp_path)}
    checks = [{"id": GENERIC}, {"id": ENERGY}, {"id": "energy.wind.icing"}]
    async with admin_env.client(ALICE, **(issuer.settings() | cache)) as alice:
        # An upload runs the default set: every check of the pack is left out, by name.
        run = await uploaded(alice, "a")
        energy = [c["id"] for c in default_checks(groups=False) if c["id"].startswith("energy.")]
        assert len(energy) >= 5 and skipped_for_licence(run) == energy
        assert run["stats"]["skipped"] == len(run["stats"]["skipped_checks"])
        series = [run["series"][0]["id"], (await uploaded(alice, "b"))["series"][0]["id"]]
        # A suite's run: the generic check ran on both series, the two of the pack on neither.
        run = await suite_run(alice, series, checks, "plain")
        assert (run["status"], run["stats"]["n_series"]) == ("succeeded", 2)
        assert skipped_for_licence(run) == [ENERGY, "energy.wind.icing"] * 2
        assert {
            s["series_id"] for s in run["stats"]["skipped_checks"] if s.get("reason") == "licence"
        } == set(series)
        assert run["stats"]["n_findings"] >= 2  # the gap, on each series
        # The suite editor's catalogue marks what the licence does not allow.
        catalogue = {c["id"]: c for c in (await alice.get("/api/checks/catalogue")).json()}
        assert catalogue[ENERGY]["licensed"] is False and "licensed" not in catalogue[GENERIC]
        assert {i for i, c in catalogue.items() if c.get("licensed") is False} == {
            i for i in catalogue if i.startswith("energy.")
        }
        # The stateless route runs what the licence allows and says what it left out.
        stateless = await alice.post("/api/checks/run", files={"file": ("f.csv", csv(), "text/csv")})
        assert stateless.status_code == 200, stateless.text
        left_out = [s["check"] for s in stateless.json()["skipped"] if s.get("reason") == "licence"]
        assert left_out == energy
        assert not [f for f in stateless.json()["findings"] if f["check_id"].startswith("energy.")]

    async with admin_env.client(ALICE, **(issuer.settings(check_packs=["energy"]) | cache)) as alice:
        run = await suite_run(alice, series, checks, "with-pack")
        assert run["status"] == "succeeded" and skipped_for_licence(run) == []
        assert skipped_for_licence(await uploaded(alice, "a")) == []
        assert all("licensed" not in c for c in (await alice.get("/api/checks/catalogue")).json())
    async with admin_env.client(ALICE, **(issuer.settings(check_packs=["*"]) | cache)) as alice:
        assert skipped_for_licence(await suite_run(alice, series, checks, "with-all")) == []


async def test_a_rule_per_series_decides_where_a_skipped_check_is_listed(admin_env, tmp_path):
    """With rules per series (spec 047) a check the licence leaves out is listed on the
    series it would have run on, not on one a rule skips it for."""
    issuer = Issuer()
    async with admin_env.client(ALICE, **(issuer.settings() | {"cache_url": str(tmp_path)})) as alice:
        a = (await uploaded(alice, "a"))["series"][0]["id"]
        b = (await uploaded(alice, "b"))["series"][0]["id"]
        checks = [
            {"id": GENERIC},
            {"id": ENERGY, "rules": [{"where": {"name": "b"}, "skip": True}]},
        ]
        run = await suite_run(alice, [a, b], checks, "ruled")
        assert run["status"] == "succeeded", run
        listed = [
            (s["series_id"], s["check"])
            for s in run["stats"]["skipped_checks"]
            if s.get("reason") == "licence"
        ]
        assert listed == [(a, ENERGY)]


async def test_plugin_checks_are_skipped_without_the_feature(admin_env, tmp_path):
    issuer = Issuer()
    settings = {"cache_url": str(tmp_path), "plugin_dir": str(EXAMPLES)}
    checks = [{"id": GENERIC}, {"id": ROUND}]
    async with admin_env.client(ALICE, **(issuer.settings(features=["plugins"]) | settings)) as alice:
        series = [(await uploaded(alice, "a"))["series"][0]["id"]]
        entitled = await suite_run(alice, series, checks, "entitled")
        # Whether the plugin ran is the sandbox's matter; the licence did not stop it.
        assert entitled["status"] == "succeeded" and skipped_for_licence(entitled) == []
        assert (await alice.get("/api/plugins")).status_code == 200
        catalogue = {c["id"]: c for c in (await alice.get("/api/checks/catalogue")).json()}
        assert "licensed" not in catalogue[ROUND] and catalogue[ENERGY]["licensed"] is False
        suite_id = admin_env.scalar("SELECT id FROM check_suites WHERE name = 'entitled'")
    async with admin_env.client(ALICE, **(issuer.settings() | settings)) as alice:
        # The suite exists and runs; its plugin check is skipped like a check of a pack.
        started = await alice.post(f"/api/suites/{suite_id}/runs")
        run = (await alice.get(f"/api/runs/{started.json()['id']}")).json()
        assert run["status"] == "succeeded" and skipped_for_licence(run) == [ROUND]
        assert not [
            s for s in run["stats"]["skipped_checks"] if s.get("check") == ROUND and s["reason"] != "licence"
        ]
        assert (await alice.get("/api/plugins")).json() == required("plugins")
        catalogue = {c["id"]: c for c in (await alice.get("/api/checks/catalogue")).json()}
        assert catalogue[ROUND]["licensed"] is False


# Features


async def _explorer(client: AsyncClient, series_id: str) -> Any:
    body = {
        "sql": "SELECT count(*) AS n FROM a",
        "tables": [{"name": "a", "series_id": series_id}],
        "start": WINDOW["start"],
        "end": WINDOW["end"],
    }
    return await client.post("/api/explorer/query", json=body)


async def test_each_feature_is_refused_without_its_entitlement_and_works_with_it(admin_env, tmp_path):
    issuer = Issuer()
    base = {"cache_url": str(tmp_path), "session_secret": SESSION_SECRET}
    async with admin_env.client(ALICE, **(issuer.settings(features=["*"]) | base)) as alice:
        series_id = (await uploaded(alice, "a"))["series"][0]["id"]
        # With every feature: each works.
        asked = await _explorer(alice, series_id)
        assert asked.status_code == 200 and asked.json()["rows"] == [[HOURS * 60 - 20]], asked.text
        key = await alice.post(
            "/api/embed-keys", json={"name": "portal", "origins": ["https://portal.example.org"]}
        )
        assert key.status_code == 201, key.text
        report = await alice.post("/api/reports", json={"name": "Weekly", "days": 7})
        assert report.status_code == 201, report.text
        assert (await alice.get("/api/repair-flows")).status_code == 200
        assert (await alice.get("/api/plugins")).status_code == 200
        account = await alice.post("/api/service-accounts", json={"name": "exporter", "role": "viewer"})
        assert account.status_code == 201, account.text
        made = await alice.post(f"/api/service-accounts/{account.json()['id']}/tokens", json={"name": "job"})
        assert made.status_code == 201, made.text
        token = made.json()["token"]
        async with bearer(admin_env.apps[-1], token) as job:
            assert (await job.get("/api/series")).status_code == 200
        with capture_logs() as logs:
            assert (await alice.get("/api/embed/frame", params={"token": "x"})).status_code == 404
        assert [line["reason"] for line in logs if line["event"] == "embed.refused"] == ["malformed"]

    calls: dict[str, list[tuple[str, str, dict[str, Any] | None]]] = {
        "explorer": [("POST", "/api/explorer/query", {})],
        "embeds": [("POST", "/api/embed-keys", {}), ("PATCH", f"/api/embed-keys/{key.json()['id']}", {})],
        "plugins": [("GET", "/api/plugins", None)],
        "reports": [
            ("GET", "/api/reports", None),
            ("POST", "/api/reports", {}),
            ("GET", f"/api/reports/{report.json()['id']}", None),
            ("POST", f"/api/reports/{report.json()['id']}/issues", {}),
        ],
        "repair_flows": [("GET", "/api/repair-flows", None), ("POST", "/api/repair-flows", {})],
        "api_tokens": [
            ("POST", "/api/service-accounts", {}),
            ("PATCH", f"/api/service-accounts/{account.json()['id']}", {}),
            ("POST", f"/api/service-accounts/{account.json()['id']}/tokens", {}),
        ],
    }
    assert set(calls) | {"flight"} == set(FEATURES)
    for feature, requests in calls.items():
        others = [f for f in calls if f != feature]
        # Without the one feature: its routes answer `licence_required` and name it, before
        # the body is looked at; every other feature's routes still answer.
        async with admin_env.client(ALICE, **(issuer.settings(features=others) | base)) as alice:
            app = admin_env.apps[-1]
            for method, path, body in requests:
                with capture_logs() as logs:
                    r = await alice.request(method, path, json=body)
                assert (r.status_code, r.json()) == (403, required(feature)), (feature, method, path)
                assert [line["feature"] for line in logs if line["event"] == "licence.refused"] == [feature]
            for other in others:
                method, path, _ = calls[other][0]
                if method == "GET":
                    assert (await alice.get(path)).status_code == 200, (feature, path)
            if feature == "embeds":
                # The frame answers as it does to every refusal, and says why in the log only.
                with capture_logs() as logs:
                    frame = await alice.get("/api/embed/frame", params={"token": "x"})
                assert frame.status_code == 404 and "licence" not in frame.text
                assert [line["reason"] for line in logs if line["event"] == "embed.refused"] == ["licence"]
            async with bearer(app, token) as job:
                r = await job.get("/api/series")
                if feature == "api_tokens":
                    # A token that exists stops working too; a person's session does not.
                    assert (r.status_code, r.json()) == (403, required("api_tokens"))
                    assert (await alice.get("/api/series")).status_code == 200
                else:
                    assert r.status_code == 200, (feature, r.text)
    # Refusals by the licence are no access refusals in the audit log.
    assert admin_env.events("auth.refused") == []
    # What exists can be removed whatever the licence says: the key, the report, the token.
    async with admin_env.client(ALICE, **(issuer.settings() | base)) as alice:
        # What an admin manages is listed in every state, so that it can be found to be removed.
        listed = await alice.get("/api/embed-keys")
        assert listed.status_code == 200 and [k["id"] for k in listed.json()["items"]] == [key.json()["id"]]
        accounts = await alice.get("/api/service-accounts")
        assert accounts.status_code == 200 and len(accounts.json()["items"]) == 1
        tokens = await alice.get(f"/api/service-accounts/{account.json()['id']}/tokens")
        assert tokens.status_code == 200 and len(tokens.json()["items"]) == 1
        assert (await alice.get("/api/reports")).json() == required("reports")
        assert (await alice.delete(f"/api/embed-keys/{key.json()['id']}")).status_code == 204
        assert (await alice.delete(f"/api/reports/{report.json()['id']}")).status_code == 204
        assert (await alice.delete(f"/api/api-tokens/{made.json()['id']}")).status_code == 204
        assert (await alice.delete(f"/api/service-accounts/{account.json()['id']}")).status_code == 204
        assert (await alice.post("/api/embed-keys", json={})).json() == required("embeds")


async def test_flight_refuses_do_get_without_the_feature(service):  # noqa: F811
    """`DoGet` is refused with an unauthenticated-style error that names the licence; with
    the feature, and with licensing off, the stream is served."""
    issuer = Issuer()
    clock = Clock()
    lab = service.lab
    whole = service.get()
    assert whole.num_rows > 0
    entitled = licensing(issuer, clock, text=issuer.issue(features=["flight"]))
    with service.serving(licence=entitled) as (_, client):
        assert client.do_get(ticket(lab.sid), options(service.token)).read_all().equals(whole)
    plain = licensing(issuer, clock, text=issuer.issue(features=["explorer", "api_tokens"]))
    with service.serving(licence=plain) as (_, client):
        with capture_logs() as logs, pytest.raises(fl.FlightUnauthenticatedError) as refused:
            client.do_get(ticket(lab.sid), options(service.token)).read_all()
        assert "licence_required: flight is not part of this installation's licence" in str(refused.value)
        assert [line["reason"] for line in logs if line["event"] == "flight.rejected"] == ["licence"]
        # A caller without a token learns nothing about the licence.
        with pytest.raises(fl.FlightUnauthenticatedError) as anonymous:
            client.do_get(ticket(lab.sid), options(None)).read_all()
        assert "licence" not in str(anonymous.value)
    # The licence ends while the server runs: the next call is refused, no restart.
    with service.serving(licence=entitled) as (_, client):
        clock.advance(days=365 + 15)
        with pytest.raises(fl.FlightUnauthenticatedError):
            client.do_get(ticket(lab.sid), options(service.token)).read_all()

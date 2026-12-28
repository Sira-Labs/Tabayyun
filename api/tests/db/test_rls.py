"""Row-level security and authorization across tenants (spec 007).

One module-scoped seed fills every tenant table for the default org (A) through the API,
adds a second org (B) with its own data, and memberships for users with lower roles. The app
runs as the non-owner test login throughout; the owner connection only seeds and inspects.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError

from synth_csv import faulty_csv
from tabayyun.authz import Principal, get_principal, get_workspace_id, visible_workspaces
from tabayyun.db import Base, for_org, make_engine, make_session_factory, migrate
from tabayyun.db.models import BOOTSTRAP_USER_ID, DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID
from tabayyun.main import create_app
from tabayyun.services import suggestions
from tenancy import app_settings, app_url

ORG_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")
WORKSPACE_B = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
USER_B = uuid.UUID("00000000-0000-0000-0000-0000000000b3")
VIEWER = uuid.UUID("00000000-0000-0000-0000-0000000000a4")  # direct viewer in workspace A
TEAM_EDITOR = uuid.UUID("00000000-0000-0000-0000-0000000000a5")  # editor through a team
BYSTANDER = uuid.UUID("00000000-0000-0000-0000-0000000000a6")  # org member, no workspace grant
DISABLED = uuid.UUID("00000000-0000-0000-0000-0000000000a7")  # org admin, but disabled
TEAM_A = uuid.UUID("00000000-0000-0000-0000-0000000000a8")
INVITATION_A = uuid.UUID("00000000-0000-0000-0000-0000000000a9")
HOUR0 = datetime(2026, 1, 1, tzinfo=UTC)
# `sessions` has `org_id` but no row-level security: it is looked up before any org is known
# (spec 013), and only by the HMAC of the cookie's token.
NOT_TENANT = {"sessions"}
TENANT_TABLES = sorted(
    ["orgs", *(t.name for t in Base.metadata.sorted_tables if "org_id" in t.c and t.name not in NOT_TENANT)],
    key=str,
)
INSUFFICIENT_PRIVILEGE = "42501"
# Statements the app login has no privilege for at all (spec 014): refused before any policy.
NO_PRIVILEGE = {"invitations": {"DELETE"}, "audit_events": {"UPDATE", "DELETE"}}
UNIQUE_VIOLATION = "23505"


@dataclass
class Seed:
    """Ids of the seeded rows, per org."""

    owner_url: str
    a: dict[str, str] = field(default_factory=dict)
    b: dict[str, str] = field(default_factory=dict)
    # Spec 087: an editor token of each org's service account, by org ("a", "b"). Kept out
    # of the id maps above, and out of every assertion message.
    tokens: dict[str, str] = field(default_factory=dict)


def _hourly_csv(hours: int = 24) -> bytes:
    rows = ["ts,value"] + [f"{(HOUR0 + timedelta(hours=h)).isoformat()},{h % 7}" for h in range(hours)]
    return ("\n".join(rows) + "\n").encode()


async def _upload(client: AsyncClient, series: str, csv: bytes) -> dict[str, Any]:
    r = await client.post("/api/runs", files={"file": ("f.csv", csv, "text/csv")}, data={"series_id": series})
    assert r.status_code == 202, r.text
    return (await client.get(f"/api/runs/{r.json()['id']}")).json()


async def _seed_org(app: Any, prefix: str, org_id: uuid.UUID, grantee: uuid.UUID) -> dict[str, str]:
    """Series, runs, findings, metrics, scores, coverage, a group and a dataset through the API;
    `grantee` is a member of the org who gets a share of the first series."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Tabayyun-Request": "1"}
    ) as c:
        run = await _upload(c, f"{prefix}-1", faulty_csv(["gap", "flatline"]))
        assert run["status"] == "succeeded", run
        other = await _upload(c, f"{prefix}-2", _hourly_csv())
        s1, s2 = run["series"][0]["id"], other["series"][0]["id"]
        finding = (await c.get("/api/findings", params={"series_id": s1})).json()["items"][0]["id"]
        group = await c.post(
            "/api/series-groups",
            json={
                "name": f"{prefix}-group",
                "kind": "related",
                "members": [{"series_id": s1, "role": "member"}, {"series_id": s2, "role": "member"}],
            },
        )
        assert group.status_code == 201, group.text
        dataset = await c.post(
            "/api/datasets", json={"name": f"{prefix}-set", "series_ids": [s1, s2], "window": {"last": "24h"}}
        )
        assert dataset.status_code == 201, dataset.text
        source = await c.post("/api/sources", json={"type": "synthetic", "name": f"{prefix}-synthetic"})
        assert source.status_code == 201, source.text
        suite = await c.post(
            "/api/suites", json={"name": f"{prefix}-suite", "dataset_id": dataset.json()["id"]}
        )
        assert suite.status_code == 201, suite.text
        # Spec 028: a stored baseline of the first series (computed after the response).
        assert (await c.post(f"/api/series/{s1}/baselines")).status_code == 202
        baselines = (await c.get(f"/api/series/{s1}/baselines")).json()["items"]
        assert [b["version"] for b in baselines] == [1], baselines
        # Spec 029: a saved filter of the findings page.
        saved = await c.post(
            "/api/finding-filters", json={"name": f"{prefix}-filter", "query": "status=open"}
        )
        assert saved.status_code == 201, saved.text
        # Spec 031: an alert rule and one notification of it (a test, skipped without SMTP).
        alert = await c.post(
            "/api/alerts",
            json={
                "name": f"{prefix}-alert",
                "kind": "finding",
                "condition": {"min_severity": "low"},
                "channel": "email",
                "recipients": ["ops@example.test"],
            },
        )
        assert alert.status_code == 201, alert.text
        assert (await c.post(f"/api/alerts/{alert.json()['id']}/test")).status_code == 202
        # Spec 035: a computed correction of the second series, with the range it touched.
        extent = (await c.get(f"/api/series/{s2}/chart")).json()["extent"]
        correction = await c.post(
            f"/api/series/{s2}/corrections",
            json={"method": "mask", "from": extent["start"], "to": extent["end"], "reason": "seed"},
        )
        assert correction.status_code == 201 and correction.json()["status"] == "computed", correction.text
        # Spec 038: a table target, and an approved correction of the second series, which
        # publishes its rows there.
        target = await c.post("/api/publish-targets", json={"name": f"{prefix}-table", "type": "sql_table"})
        assert target.status_code == 201, target.text
        published = await c.post(
            f"/api/series/{s2}/corrections",
            json={"method": "mask", "from": extent["start"], "to": extent["end"], "reason": "seed"},
        )
        assert published.status_code == 201 and published.json()["status"] == "computed", published.text
        approved = await c.post(f"/api/corrections/{published.json()['id']}/approve")
        assert approved.status_code == 200, approved.text
        publications = (await c.get(f"/api/series/{s2}/publications")).json()["items"]
        assert [p["status"] for p in publications] == ["published"], publications
        # Spec 039: a rejected correction that answers the first series' finding, and the
        # suggestion the job makes of it (one signal is enough here).
        answered = await c.post(
            f"/api/series/{s1}/corrections",
            json={
                "method": "mask",
                "from": extent["start"],
                "to": extent["end"],
                "reason": "seed",
                "finding_id": finding,
            },
        )
        assert answered.status_code == 201, answered.text
        assert (await c.post(f"/api/corrections/{answered.json()['id']}/reject")).status_code == 200
        refreshed = await suggestions.refresh(
            for_org(app.state.session_factory, org_id),
            datetime.now(UTC) + timedelta(minutes=1),
            window_days=90,
            min_signals=1,
        )
        assert refreshed["inserted"] == 1, refreshed
        suggested = (await c.get(f"/api/series/{s1}/threshold-suggestions")).json()["items"]
        assert len(suggested) == 1, suggested
        # Spec 040: a grant of the first series to a member of the org.
        share = await c.post(
            "/api/shares",
            json={
                "resource_type": "series",
                "resource_id": s1,
                "subject": {"type": "user", "id": str(grantee)},
                "label": f"{prefix}-share",
            },
        )
        assert share.status_code == 201, share.text
        # Spec 048: a report and one issue of it.
        report = await c.post("/api/reports", json={"name": f"{prefix}-report", "days": 7})
        assert report.status_code == 201, report.text
        issue = await c.post(f"/api/reports/{report.json()['id']}/issues", json={"send": False})
        assert issue.status_code == 201, issue.text
        # Spec 059: a repair flow and one run of it.
        flow = await c.post(
            "/api/repair-flows",
            json={
                "name": f"{prefix}-flow",
                "dataset_id": dataset.json()["id"],
                "steps": [{"op": "mask"}],
                "approval_policy": "editor",
            },
        )
        assert flow.status_code == 201, flow.text
        flow_run = await c.post(f"/api/repair-flows/{flow.json()['id']}/run")
        assert flow_run.status_code == 202, flow_run.text
        # Spec 089: an asset type with a threshold, and the second series of it.
        asset_type = await c.post(
            "/api/asset-types", json={"name": f"{prefix}-type", "thresholds": {"tby.spikes": {"t": 5}}}
        )
        assert asset_type.status_code == 201, asset_type.text
        assigned = await c.put(
            f"/api/asset-types/{asset_type.json()['id']}/series", json={"series_ids": [s2]}
        )
        assert assigned.status_code == 200, assigned.text
    return {
        "asset_type": asset_type.json()["id"],
        "source": source.json()["id"],
        "run": run["id"],
        "series": s1,
        "finding": finding,
        "group": group.json()["id"],
        "dataset": dataset.json()["id"],
        "suite": suite.json()["id"],
        "filter": saved.json()["id"],
        "alert": alert.json()["id"],
        "correction": correction.json()["id"],
        "publish_target": target.json()["id"],
        "threshold_suggestion": suggested[0]["id"],
        "share": share.json()["id"],
        "report": report.json()["id"],
        "report_issue": issue.json()["id"],
        "flow": flow.json()["id"],
        "flow_run": flow_run.json()["id"],
    }


def _owner_sql(owner: Engine, sql: str, **params: Any) -> None:
    with owner.begin() as conn:
        conn.execute(text(sql), params)


def _seed_memberships(owner: Engine) -> None:
    """Org B with its owner, and users of org A with lower or no roles (as the owner: no RLS)."""
    _owner_sql(owner, "INSERT INTO orgs (id, name) VALUES (:id, 'org-b')", id=ORG_B)
    _owner_sql(
        owner,
        "INSERT INTO workspaces (id, org_id, name) VALUES (:id, :org, 'ws-b')",
        id=WORKSPACE_B,
        org=ORG_B,
    )
    for user, email in [
        (USER_B, "b@example.test"),
        (VIEWER, "viewer@example.test"),
        (TEAM_EDITOR, "editor@example.test"),
        (BYSTANDER, "bystander@example.test"),
        (DISABLED, "disabled@example.test"),
    ]:
        _owner_sql(
            owner,
            "INSERT INTO users (id, email, display_name) VALUES (:id, :email, :email)",
            id=user,
            email=email,
        )
    _owner_sql(owner, "UPDATE users SET disabled_at = now() WHERE id = :id", id=DISABLED)
    memberships = [(ORG_B, USER_B, "owner")] + [
        (DEFAULT_ORG_ID, u, r)
        for u, r in [(VIEWER, "member"), (TEAM_EDITOR, "member"), (BYSTANDER, "member"), (DISABLED, "admin")]
    ]
    for org, user, role in memberships:
        _owner_sql(
            owner,
            "INSERT INTO org_memberships (org_id, user_id, role) VALUES (:org, :user, :role)",
            org=org,
            user=user,
            role=role,
        )
    _owner_sql(
        owner,
        "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
        "VALUES (:org, :ws, :user, 'viewer')",
        org=DEFAULT_ORG_ID,
        ws=DEFAULT_WORKSPACE_ID,
        user=VIEWER,
    )
    # Spec 014: an invitation and an audit event per org.
    for org, inviter, invitation in (
        (DEFAULT_ORG_ID, BOOTSTRAP_USER_ID, INVITATION_A),
        (ORG_B, USER_B, uuid.uuid4()),
    ):
        _owner_sql(
            owner,
            "INSERT INTO invitations (id, org_id, email, org_role, invited_by, expires_at) "
            "VALUES (:id, :org, 'invitee@example.test', 'member', :by, now() + interval '1 day')",
            id=invitation,
            org=org,
            by=inviter,
        )
        _owner_sql(
            owner,
            "INSERT INTO audit_events (id, org_id, actor_user_id, action, target_type, target_id) "
            "VALUES (gen_random_uuid(), :org, :by, 'org.renamed', 'org', :org)",
            org=org,
            by=inviter,
        )
    _owner_sql(
        owner, "INSERT INTO teams (id, org_id, name) VALUES (:id, :org, 'ops')", id=TEAM_A, org=DEFAULT_ORG_ID
    )
    _owner_sql(
        owner,
        "INSERT INTO team_members (org_id, team_id, user_id) VALUES (:org, :team, :user)",
        org=DEFAULT_ORG_ID,
        team=TEAM_A,
        user=TEAM_EDITOR,
    )
    _owner_sql(
        owner,
        "INSERT INTO workspace_team_roles (org_id, workspace_id, team_id, role) "
        "VALUES (:org, :ws, :team, 'editor')",
        org=DEFAULT_ORG_ID,
        ws=DEFAULT_WORKSPACE_ID,
        team=TEAM_A,
    )


def _seed_connector_rows(owner_url: str) -> None:
    """Spec 021: credentials and a fetch for each org's upload source (the bytes need not decrypt);
    spec 026: a file it read."""
    owner = create_engine(owner_url)
    try:
        _owner_sql(
            owner,
            "INSERT INTO source_credentials (org_id, source_id, key_id, nonce, ciphertext) "
            "SELECT org_id, id, 'deadbeef', '\\x00'::bytea, '\\x00'::bytea FROM sources",
        )
        _owner_sql(
            owner,
            "INSERT INTO source_fetches "
            "(id, org_id, workspace_id, source_id, trigger, window_start, window_end) "
            "SELECT gen_random_uuid(), org_id, workspace_id, id, 'manual', now() - interval '1 day', now() "
            "FROM sources",
        )
        # Spec 026: a file each source has read.
        _owner_sql(
            owner,
            "INSERT INTO source_files "
            "(id, org_id, workspace_id, source_id, path, size, mtime, sha256, status) "
            "SELECT gen_random_uuid(), org_id, workspace_id, id, 'a.csv', 1, now(), 'x', 'ingested' "
            "FROM sources",
        )
    finally:
        owner.dispose()


async def _seed_tokens(owner_url: str, seed: Seed) -> None:
    """Spec 087: a service account (editor) with a token in each org, made through the API by
    the org's owner. The apps have a session secret: without one no token is issued."""
    app_a = create_app(app_settings(owner_url, session_secret=SHARE_SECRET))
    app_b = _as(create_app(app_settings(owner_url, session_secret=SHARE_SECRET)), USER_B, ORG_B, WORKSPACE_B)
    try:
        for key, app, ids in (("a", app_a, seed.a), ("b", app_b, seed.b)):
            account = await _call(app, "POST", "/api/service-accounts", {"name": "nightly", "role": "editor"})
            assert account.status_code == 201, account.text
            ids["service_account"] = account.json()["id"]
            token = await _call(
                app, "POST", f"/api/service-accounts/{ids['service_account']}/tokens", {"name": "job"}
            )
            assert token.status_code == 201, token.status_code
            ids["api_token"] = token.json()["id"]
            seed.tokens[key] = token.json()["token"]
            # Spec 088: an embed key in each org, made the same way.
            embed_key = await _call(
                app, "POST", "/api/embed-keys", {"name": "portal", "origins": [f"https://{key}.example"]}
            )
            assert embed_key.status_code == 201, embed_key.status_code
            ids["embed_key"] = embed_key.json()["id"]
    finally:
        for app in (app_a, app_b):
            await app.state.engine.dispose()


def _as(app: Any, user: uuid.UUID, org: uuid.UUID, workspace: uuid.UUID) -> Any:
    """Make every request of `app` act as `user` in `org` and `workspace`."""
    app.dependency_overrides[get_principal] = lambda: Principal(user_id=user, org_id=org)
    app.dependency_overrides[get_workspace_id] = lambda: workspace
    return app


async def _seed(owner_url: str, cache_dir: str) -> Seed:
    seed = Seed(owner_url=owner_url)
    owner = create_engine(owner_url)
    try:
        _seed_memberships(owner)
    finally:
        owner.dispose()
    app_a = create_app(app_settings(owner_url, inline_jobs=True, cache_url=cache_dir))
    app_b = _as(
        create_app(app_settings(owner_url, inline_jobs=True, cache_url=cache_dir)), USER_B, ORG_B, WORKSPACE_B
    )
    queued = create_app(app_settings(owner_url, inline_jobs=False))
    try:
        seed.a = await _seed_org(app_a, "a", DEFAULT_ORG_ID, BYSTANDER)
        seed.b = await _seed_org(app_b, "b", ORG_B, USER_B)
        _seed_connector_rows(owner_url)
        await _seed_tokens(owner_url, seed)
        # A queued run keeps its upload row (and its job): the uploads table gets a row.
        async with AsyncClient(
            transport=ASGITransport(app=queued), base_url="http://test", headers={"X-Tabayyun-Request": "1"}
        ) as c:
            seed.a["queued_run"] = (await _upload(c, "a-queued", _hourly_csv()))["id"]
    finally:
        for app in (app_a, app_b, queued):
            await app.state.engine.dispose()
    return seed


@pytest.fixture(scope="module")
def seed(db_url, tmp_path_factory) -> Iterator[Seed]:
    """Two orgs with data in every tenant table; the schema is rebuilt for this module."""
    migrate.downgrade(db_url, "base", timescale="auto")
    migrate.upgrade(db_url, "head", timescale="auto", app_database_url=app_url(db_url))
    yield asyncio.run(_seed(db_url, str(tmp_path_factory.mktemp("cache"))))


# Policies, table by table


def _sqlstate(exc: DBAPIError) -> str | None:
    return getattr(exc.orig, "sqlstate", None)


def _key(table: str) -> str:
    return "id" if table == "orgs" else "org_id"


def _one_row(seed: Seed, table: str) -> dict[str, Any]:
    """One row of org A in `table`, read as the owner."""
    owner = create_engine(seed.owner_url)
    try:
        with owner.connect() as conn:
            row = conn.execute(
                text(f"SELECT row_to_json(t)::text FROM {table} t WHERE {_key(table)} = :org LIMIT 1"),  # noqa: S608
                {"org": DEFAULT_ORG_ID},
            ).scalar()
    finally:
        owner.dispose()
    assert row is not None, f"the seed left {table} empty for org A"
    return json.loads(row)


def _as_app(seed: Seed, org: uuid.UUID | None, sql: str, **params: Any) -> Any:
    """Run one statement as the app login in `org`'s context (none when None); rolled back."""
    engine = create_engine(app_url(seed.owner_url))
    try:
        with engine.connect() as conn, conn.begin() as tx:
            if org is not None:
                conn.execute(text("SELECT set_config('app.org_id', :org, true)"), {"org": str(org)})
            try:
                result = conn.execute(text(sql), params)
                return result.rowcount if result.returns_rows is False else result.scalar()
            finally:
                tx.rollback()
    finally:
        engine.dispose()


def _insert_error(seed: Seed, org: uuid.UUID | None, table: str, row: dict[str, Any]) -> str | None:
    """SQLSTATE of re-inserting an existing row of org A in `org`'s context."""
    sql = f"INSERT INTO {table} SELECT * FROM json_populate_record(NULL::{table}, CAST(:row AS json))"  # noqa: S608
    try:
        _as_app(seed, org, sql, row=json.dumps(row))
    except DBAPIError as exc:
        return _sqlstate(exc)
    return None


def test_every_tenant_table_has_rls(seed):
    """Every table with `org_id` (and `orgs`) has RLS on; `users` has not. A new tenant table
    without a policy fails here."""
    owner = create_engine(seed.owner_url)
    try:
        with owner.connect() as conn:
            protected = set(conn.execute(text("SELECT relname FROM pg_class WHERE relrowsecurity")).scalars())
    finally:
        owner.dispose()
    assert set(TENANT_TABLES) <= protected
    assert "users" not in protected


@pytest.mark.parametrize("table", TENANT_TABLES)
def test_policy_without_context_hides_and_rejects(seed, table):
    """Without `app.org_id` a tenant table is empty and takes no rows."""
    row = _one_row(seed, table)
    assert _as_app(seed, None, f"SELECT count(*) FROM {table}") == 0  # noqa: S608
    assert _insert_error(seed, None, table, row) == INSUFFICIENT_PRIVILEGE


@pytest.mark.parametrize("table", TENANT_TABLES)
def test_policy_other_org_cannot_see_insert_update_or_delete(seed, table):
    """In org B's context org A's rows are invisible and untouchable."""
    row = _one_row(seed, table)
    key = _key(table)
    where = f"{key} = CAST(:a AS uuid)"
    a = str(DEFAULT_ORG_ID)
    assert _as_app(seed, ORG_B, f"SELECT count(*) FROM {table} WHERE {where}", a=a) == 0  # noqa: S608
    assert _insert_error(seed, ORG_B, table, row) == INSUFFICIENT_PRIVILEGE
    for verb, sql in (
        ("UPDATE", f"UPDATE {table} SET {key} = {key} WHERE {where}"),  # noqa: S608
        ("DELETE", f"DELETE FROM {table} WHERE {where}"),  # noqa: S608
    ):
        if verb in NO_PRIVILEGE.get(table, set()):
            with pytest.raises(DBAPIError) as err:
                _as_app(seed, ORG_B, sql, a=a)
            assert _sqlstate(err.value) == INSUFFICIENT_PRIVILEGE, (table, verb)
        else:
            assert _as_app(seed, ORG_B, sql, a=a) == 0, (table, verb)


@pytest.mark.parametrize("table", TENANT_TABLES)
def test_policy_own_org_passes(seed, table):
    """In org A's context its rows are visible, and a duplicate insert gets past the policy to
    the unique constraint."""
    row = _one_row(seed, table)
    assert _as_app(seed, DEFAULT_ORG_ID, f"SELECT count(*) FROM {table}") > 0  # noqa: S608
    assert _insert_error(seed, DEFAULT_ORG_ID, table, row) == UNIQUE_VIOLATION


def test_chunks_are_not_readable_directly(seed, timescale_available):
    """A TimescaleDB chunk named directly shows nothing to the app login, with or without context."""
    if not timescale_available:
        pytest.skip("TimescaleDB not available")
    owner = create_engine(seed.owner_url)
    try:
        with owner.connect() as conn:
            chunks = list(
                conn.execute(
                    text(
                        "SELECT format('%I.%I', chunk_schema, chunk_name) FROM timescaledb_information.chunks"
                    )
                ).scalars()
            )
    finally:
        owner.dispose()
    assert chunks, "the seed created no chunks"
    for chunk in chunks:
        for org in (None, DEFAULT_ORG_ID):
            assert _as_app(seed, org, f"SELECT count(*) FROM {chunk}") == 0, chunk  # noqa: S608


# Routes


ROUTES = [
    ("GET", "/api/runs/{run_id}", "run", None),
    ("GET", "/api/findings/{finding_id}", "finding", None),
    ("PATCH", "/api/findings/{finding_id}", "finding", {"status": "acked"}),
    ("GET", "/api/series/{series_id}", "series", None),
    ("PATCH", "/api/series/{series_id}", "series", {"unit": "bar"}),
    ("GET", "/api/series/{series_id}/metrics", "series", None),
    ("GET", "/api/series/{series_id}/scores", "series", None),
    # Spec 025: chart points and the profile.
    ("GET", "/api/series/{series_id}/chart", "series", None),
    ("GET", "/api/series/{series_id}/profile", "series", None),
    # Spec 090: the operating modes of a window.
    ("GET", "/api/series/{series_id}/modes", "series", None),
    ("GET", "/api/series-groups/{group_id}", "group", None),
    ("PATCH", "/api/series-groups/{group_id}", "group", {"name": "renamed"}),
    ("DELETE", "/api/series-groups/{group_id}", "group", None),
    ("GET", "/api/datasets/{dataset_id}", "dataset", None),
    ("PATCH", "/api/datasets/{dataset_id}", "dataset", {"name": "renamed"}),
    ("DELETE", "/api/datasets/{dataset_id}", "dataset", None),
    # Spec 021: connector sources.
    ("GET", "/api/sources/{source_id}", "source", None),
    ("PATCH", "/api/sources/{source_id}", "source", {"name": "renamed"}),
    ("PUT", "/api/sources/{source_id}/credentials", "source", {"token": "t"}),
    ("DELETE", "/api/sources/{source_id}/credentials", "source", None),
    ("POST", "/api/sources/{source_id}/series", "source", [{"external_id": "x", "name": "x"}]),
    ("POST", "/api/sources/{source_id}/check", "source", None),
    (
        "POST",
        "/api/sources/{source_id}/fetches",
        "source",
        {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"},
    ),
    ("GET", "/api/sources/{source_id}/fetches", "source", None),
    # Spec 022: searches, metadata imports and one job.
    ("POST", "/api/sources/{source_id}/search", "source", {"query": "flow"}),
    ("POST", "/api/sources/{source_id}/metadata", "source", {}),
    ("GET", "/api/sources/{source_id}/fetches/{fetch_id}", "source", None),
    # Spec 023: the OPC UA client certificate.
    ("GET", "/api/sources/{source_id}/client-certificate", "source", None),
    # Spec 026: scans of file-drop sources and their files.
    ("POST", "/api/sources/{source_id}/ingest", "source", None),
    ("GET", "/api/sources/{source_id}/files", "source", None),
    # Spec 018: the residual of a group.
    ("GET", "/api/series-groups/{group_id}/residual", "group", None),
    # Spec 058: the monthly estimated share of a meter's interval series.
    ("GET", "/api/series-groups/{group_id}/estimated-share", "group", None),
    # Spec 027: check suites.
    ("GET", "/api/suites/{suite_id}", "suite", None),
    ("PATCH", "/api/suites/{suite_id}", "suite", {"name": "renamed"}),
    ("DELETE", "/api/suites/{suite_id}", "suite", None),
    ("POST", "/api/suites/{suite_id}/runs", "suite", None),
    # Spec 047: a suite's YAML form.
    ("GET", "/api/suites/{suite_id}/yaml", "suite", None),
    (
        "PUT",
        "/api/suites/{suite_id}/yaml",
        "suite",
        {"yaml": "suite: taken over\nchecks:\n  - check: tby.spikes\n"},
    ),
    # Spec 089: how a suite resolves its thresholds for one series (the suite is looked up
    # before the series the query names).
    ("GET", "/api/suites/{suite_id}/thresholds", "suite", None),
    # Spec 028: baselines of a series.
    ("GET", "/api/series/{series_id}/baselines", "series", None),
    ("POST", "/api/series/{series_id}/baselines", "series", None),
    # Spec 031: alert rules.
    ("GET", "/api/alerts/{rule_id}", "alert", None),
    ("PATCH", "/api/alerts/{rule_id}", "alert", {"enabled": False}),
    ("DELETE", "/api/alerts/{rule_id}", "alert", None),
    ("POST", "/api/alerts/{rule_id}/test", "alert", None),
    ("GET", "/api/alerts/{rule_id}/notifications", "alert", None),
    # Spec 035: corrections.
    (
        "POST",
        "/api/series/{series_id}/corrections",
        "series",
        {"method": "mask", "from": "0", "to": "1", "reason": "x"},
    ),
    ("GET", "/api/series/{series_id}/corrections", "series", None),
    ("GET", "/api/corrections/{correction_id}", "correction", None),
    ("POST", "/api/corrections/{correction_id}/approve", "correction", None),
    ("POST", "/api/corrections/{correction_id}/reject", "correction", None),
    # Spec 037: the preview of a correction.
    (
        "POST",
        "/api/series/{series_id}/corrections/preview",
        "series",
        {"method": "mask", "from": "0", "to": "1"},
    ),
    # Spec 038: publish targets, publications and downloads.
    ("GET", "/api/publish-targets/{target_id}", "publish_target", None),
    ("PATCH", "/api/publish-targets/{target_id}", "publish_target", {"enabled": False}),
    ("DELETE", "/api/publish-targets/{target_id}", "publish_target", None),
    ("POST", "/api/series/{series_id}/publish", "series", {"target_id": str(uuid.uuid4())}),
    ("GET", "/api/series/{series_id}/publications", "series", None),
    ("GET", "/api/series/{series_id}/export", "series", None),
    # Spec 039: threshold suggestions.
    ("GET", "/api/series/{series_id}/threshold-suggestions", "series", None),
    ("POST", "/api/threshold-suggestions/{suggestion_id}/dismiss", "threshold_suggestion", {"note": "x"}),
    # Spec 086: accepting a suggestion's value into its suite.
    (
        "POST",
        "/api/threshold-suggestions/{suggestion_id}/accept",
        "threshold_suggestion",
        {
            "note": "x",
            "suite_id": str(uuid.uuid4()),
            "param": "t",
            "current_value": None,
            "suggested_value": None,
        },
    ),
    # Spec 040: the management routes of shares.
    ("GET", "/api/shares/{share_id}", "share", None),
    ("PATCH", "/api/shares/{share_id}", "share", {"label": "taken over"}),
    ("DELETE", "/api/shares/{share_id}", "share", None),
    # Spec 048: reports and their issues. The issue id of these templates is a random one;
    # `test_other_org_cannot_read_a_report_or_its_issues` names org A's real issue.
    ("GET", "/api/reports/{report_id}", "report", None),
    ("PATCH", "/api/reports/{report_id}", "report", {"days": 30}),
    ("DELETE", "/api/reports/{report_id}", "report", None),
    ("POST", "/api/reports/{report_id}/issues", "report", {"send": False}),
    ("GET", "/api/reports/{report_id}/issues", "report", None),
    ("GET", "/api/reports/{report_id}/issues/{issue_id}", "report", None),
    ("GET", "/api/reports/{report_id}/issues/{issue_id}/series.csv", "report", None),
    ("GET", "/api/reports/{report_id}/issues/{issue_id}/report.pdf", "report", None),
    # Spec 059: repair flows and their runs.
    ("GET", "/api/repair-flows/{flow_id}", "flow", None),
    ("PATCH", "/api/repair-flows/{flow_id}", "flow", {"enabled": False}),
    ("DELETE", "/api/repair-flows/{flow_id}", "flow", None),
    ("POST", "/api/repair-flows/{flow_id}/run", "flow", None),
    ("GET", "/api/repair-flows/{flow_id}/runs", "flow", None),
    ("GET", "/api/repair-flows/{flow_id}/runs/{run_id}", "flow", None),
    # Spec 087: service accounts and their tokens.
    ("PATCH", "/api/service-accounts/{account_id}", "service_account", {"disabled": True}),
    ("DELETE", "/api/service-accounts/{account_id}", "service_account", None),
    ("GET", "/api/service-accounts/{account_id}/tokens", "service_account", None),
    ("POST", "/api/service-accounts/{account_id}/tokens", "service_account", {"name": "taken over"}),
    ("DELETE", "/api/api-tokens/{token_id}", "api_token", None),
    # Spec 088: embed keys.
    ("PATCH", "/api/embed-keys/{key_id}", "embed_key", {"origins": ["https://taken-over.example"]}),
    ("DELETE", "/api/embed-keys/{key_id}", "embed_key", None),
    # Spec 089: asset types and their series.
    ("GET", "/api/asset-types/{type_id}", "asset_type", None),
    ("PATCH", "/api/asset-types/{type_id}", "asset_type", {"name": "taken over", "thresholds": {}}),
    ("DELETE", "/api/asset-types/{type_id}", "asset_type", None),
    ("PUT", "/api/asset-types/{type_id}/series", "asset_type", {"series_ids": [str(uuid.uuid4())]}),
    ("DELETE", "/api/asset-types/{type_id}/series", "asset_type", {"series_ids": [str(uuid.uuid4())]}),
]
READ_BACK = {
    "run": "/api/runs/{}",
    "finding": "/api/findings/{}",
    "series": "/api/series/{}",
    "group": "/api/series-groups/{}",
    "dataset": "/api/datasets/{}",
    "source": "/api/sources/{}",
    "suite": "/api/suites/{}",
    "alert": "/api/alerts/{}",
    "correction": "/api/corrections/{}",
    "publish_target": "/api/publish-targets/{}",
    # A suggestion is read through its series (a named key of the seed).
    "threshold_suggestion": "/api/series/{series}/threshold-suggestions",
    "share": "/api/shares/{}",
    "report": "/api/reports/{}",
    "flow": "/api/repair-flows/{}",
    "service_account": "/api/service-accounts/{}/tokens",
    # A token is read through its account (a named key of the seed).
    "api_token": "/api/service-accounts/{service_account}/tokens",
    # An embed key has no route of its own to read it: the list holds it (checked below).
    "embed_key": "/api/embed-keys",
    "asset_type": "/api/asset-types/{}",
}
# Scoped to the signed-in user, not to a tenant: `test_auth_flow.py` checks that another user's
# session gives 404 (spec 013).
# A saved filter (spec 029) belongs to one user too: the test below it checks the other org.
USER_SCOPED_ROUTES = {
    ("DELETE", "/api/auth/sessions/{session_id}"),
    ("DELETE", "/api/finding-filters/{filter_id}"),
}
# The two doors of a share (spec 040, ADR-0020) are not workspace routes: the caller needs no
# role in the share's workspace, so "org B's owner gets 404 and org A's owner reads it back"
# does not describe them. The link door (`/api/share/{token}`) has no caller at all and finds
# its org through the token's hash; the grant door (`/api/shared/{share_id}`) opens for the
# share's user or team. The tests after `test_other_org_cannot_manage_shares` cover both
# across orgs; `tests/db/test_shares.py` covers who gets in within an org.
# The last four are those of a report share (spec 049); `{issue_id}` is filled by `_door_reads`.
SHARE_DOOR_READS = (
    "",
    "/series",
    "/chart",
    "/profile",
    "/findings",
    "/overview",
    "/report",
    "/report/issues/{issue_id}",
    "/report/issues/{issue_id}/series.csv",
    "/report/issues/{issue_id}/report.pdf",
)
SHARE_DOOR_ROUTES = {
    ("GET", door + path)
    for door in ("/api/share/{token}", "/api/shared/{share_id}")
    for path in SHARE_DOOR_READS
}
SHARE_SECRET = "test-session-secret-0123456789abcdef"


def _door_reads(issue_id: str) -> list[str]:
    """Every read of a door, with a real issue's id where a route names one."""
    return [path.replace("{issue_id}", issue_id) for path in SHARE_DOOR_READS]


# Admin routes (spec 014) with ids of org A: placeholders are filled by name, and org B's owner
# (an org admin of B) must get 404 from each, leaving org A unchanged.
ADMIN_ROUTES = [
    ("PATCH", "/api/admin/members/{user_id}", {"role": "admin"}),
    ("DELETE", "/api/admin/members/{user_id}", None),
    ("PATCH", "/api/admin/teams/{team_id}", {"name": "renamed"}),
    ("DELETE", "/api/admin/teams/{team_id}", None),
    ("PUT", "/api/admin/teams/{team_id}/members/{user_id}", None),
    ("DELETE", "/api/admin/teams/{team_id}/members/{user_id}", None),
    ("PATCH", "/api/admin/workspaces/{workspace_id}", {"name": "renamed"}),
    ("DELETE", "/api/admin/workspaces/{workspace_id}", None),
    ("GET", "/api/admin/workspaces/{workspace_id}/access", None),
    ("PUT", "/api/admin/workspaces/{workspace_id}/members/{user_id}", {"role": "viewer"}),
    ("DELETE", "/api/admin/workspaces/{workspace_id}/members/{user_id}", None),
    ("PUT", "/api/admin/workspaces/{workspace_id}/teams/{team_id}", {"role": "viewer"}),
    ("DELETE", "/api/admin/workspaces/{workspace_id}/teams/{team_id}", None),
    ("POST", "/api/admin/invitations/{invitation_id}/resend", None),
    ("DELETE", "/api/admin/invitations/{invitation_id}", None),
]
ADMIN_IDS = {
    "user_id": VIEWER,
    "team_id": TEAM_A,
    "workspace_id": DEFAULT_WORKSPACE_ID,
    "invitation_id": INVITATION_A,
}
LISTS = [
    "/api/runs",
    "/api/findings",
    "/api/series",
    "/api/sources",
    "/api/series-groups",
    "/api/datasets",
    "/api/suites",
    "/api/alerts",
    "/api/publish-targets",
    "/api/shares",
    "/api/reports",
    "/api/repair-flows",
    "/api/threshold-suggestions",
    "/api/service-accounts",
    "/api/asset-types",
]


def _url(template: str, value: str) -> str:
    """The template with its first id filled by `value`, any later one by a random id."""
    head, _, rest = template.partition("{")
    tail = rest.partition("}")[2]
    return head + value + re.sub(r"\{[a-z_]+\}", str(uuid.uuid4()), tail)


async def _call(app: Any, method: str, url: str, body: Any = None) -> Any:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Tabayyun-Request": "1"}
    ) as c:
        return await c.request(method, url, json=body)


@pytest.fixture
async def app_for(seed):
    """Factory of apps acting as a given user; engines disposed after the test."""
    apps = []

    def make(user: uuid.UUID, org: uuid.UUID = DEFAULT_ORG_ID, workspace: uuid.UUID = DEFAULT_WORKSPACE_ID):
        app = _as(create_app(app_settings(seed.owner_url, inline_jobs=True)), user, org, workspace)
        apps.append(app)
        return app

    yield make
    for app in apps:
        await app.state.engine.dispose()


def test_every_route_with_a_path_id_is_covered():
    """A new route with a path id must join `ROUTES` so its cross-tenant behaviour is tested."""
    app = create_app(app_settings("postgresql+psycopg://u:p@localhost/x"))
    found = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        if "{" in path
        for method in operations
    }
    covered = {(m, p) for m, p, _, _ in ROUTES} | {(m, p) for m, p, _ in ADMIN_ROUTES}
    assert found - USER_SCOPED_ROUTES - SHARE_DOOR_ROUTES == covered
    # The exemption names real routes only, and every route under the two doors: a new one
    # joins `SHARE_DOOR_READS` and with it the cross-org tests of the doors.
    assert SHARE_DOOR_ROUTES <= found
    doors = {(m, p) for m, p in found if p.startswith(("/api/share/", "/api/shared/"))}
    assert doors == SHARE_DOOR_ROUTES


@pytest.mark.parametrize(("method", "template", "kind", "body"), ROUTES)
async def test_other_org_gets_404_for_every_route(seed, app_for, method, template, kind, body):
    """Org B's owner cannot read, change or delete org A's rows by id; A's rows stay as they were."""
    b = app_for(USER_B, ORG_B, WORKSPACE_B)
    r = await _call(b, method, _url(template, seed.a[kind]), body)
    assert r.status_code == 404, (method, template, r.text)
    owner_a = app_for(BOOTSTRAP_USER_ID)
    assert (await _call(owner_a, "GET", READ_BACK[kind].format(seed.a[kind], **seed.a))).status_code == 200


async def test_other_org_cannot_compare_series_by_id(seed, app_for):
    """The compare chart takes its series ids in the query (spec 018): org A's are unknown to B."""
    b = app_for(USER_B, ORG_B, WORKSPACE_B)
    r = await _call(b, "GET", f"/api/compare/chart?series={seed.a['series']}&series={seed.b['series']}")
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["unknown"] == [seed.a["series"]]


@pytest.mark.parametrize(("method", "template", "body"), ADMIN_ROUTES)
async def test_other_org_gets_404_for_every_admin_route(seed, app_for, method, template, body):
    """Org B's owner cannot read or change org A's members, teams or workspaces by id."""
    b = app_for(USER_B, ORG_B, WORKSPACE_B)
    r = await _call(b, method, template.format(**ADMIN_IDS), body)
    assert r.status_code == 404, (method, template, r.text)
    owner = create_engine(seed.owner_url)
    try:
        with owner.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT role FROM org_memberships WHERE user_id = :u"), {"u": VIEWER}
                ).scalar()
                == "member"
            )
            assert conn.execute(text("SELECT name FROM teams WHERE id = :t"), {"t": TEAM_A}).scalar() == "ops"
            open_a = "SELECT revoked_at IS NULL FROM invitations WHERE id = :i"
            assert conn.execute(text(open_a), {"i": INVITATION_A}).scalar() is True
            # Only the seeded events: the refused request wrote none in org B.
            seeded = (
                "('org.renamed', 'source.created', 'suite.created', 'series.baseline_refresh_requested', "
                "'alert_rule.created', 'alert_rule.tested', 'correction.proposed', "
                "'correction.approved', 'correction.rejected', 'publish_target.create', "
                "'repair_flow.created', 'repair_flow.run', "
                "'share.created', 'share.viewed', 'report.created', 'report.issue_created', "
                "'service_account.created', 'api_token.created', 'embed_key.created', "
                "'asset_type.created', 'asset_type.assigned')"
            )
            assert (
                conn.execute(
                    text(f"SELECT count(*) FROM audit_events WHERE org_id = :o AND action NOT IN {seeded}"),  # noqa: S608
                    {"o": ORG_B},
                ).scalar()
                == 0
            )
    finally:
        owner.dispose()


@pytest.mark.parametrize("path", LISTS)
async def test_lists_show_only_the_own_org(seed, app_for, path):
    """Lists as org B contain none of org A's ids and some of its own."""
    b = app_for(USER_B, ORG_B, WORKSPACE_B)
    body = (await _call(b, "GET", path)).json()
    listed = {item["id"] for item in body.get("items", [])}
    assert not listed & set(seed.a.values()), path
    assert listed, f"org B sees nothing in {path}"


async def test_other_org_cannot_touch_findings_in_bulk_or_filters(seed, app_for):
    """Spec 029: org A's finding inside org B's bulk request is `not_found` and stays as it
    was; org B neither lists nor deletes org A's saved filter."""
    b = app_for(USER_B, ORG_B, WORKSPACE_B)
    body = {"ids": [seed.a["finding"]], "change": {"status": "resolved", "feedback": "false_positive"}}
    r = await _call(b, "POST", "/api/findings/bulk", body)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "updated": [],
        "failed": [{"id": seed.a["finding"], "error": "not_found", "status": None}],
    }
    owner_a = app_for(BOOTSTRAP_USER_ID)
    finding = (await _call(owner_a, "GET", f"/api/findings/{seed.a['finding']}")).json()
    assert (finding["status"], finding["feedback"]) == ("open", None)
    assert (await _call(b, "DELETE", f"/api/finding-filters/{seed.a['filter']}")).status_code == 404
    listed = (await _call(b, "GET", "/api/finding-filters")).json()["items"]
    assert [f["id"] for f in listed] == [seed.b["filter"]]
    mine = (await _call(owner_a, "GET", "/api/finding-filters")).json()["items"]
    assert [f["id"] for f in mine] == [seed.a["filter"]]
    for path in ("/api/findings/groups?by=series&status=all", "/api/findings/assignees"):
        text_ = (await _call(b, "GET", path)).text
        assert seed.a["series"] not in text_ and str(BOOTSTRAP_USER_ID) not in text_, path
    assert seed.a["finding"] not in (await _call(b, "GET", "/api/findings/export?status=all")).text


async def test_other_org_neither_sees_nor_dismisses_a_suggestion(seed, app_for):
    """Spec 039, spec 086: org B lists only its own suggestion, and org A's stays open
    whatever B sends."""
    b = app_for(USER_B, ORG_B, WORKSPACE_B)
    url = "/api/series/{}/threshold-suggestions?status=all"
    assert (await _call(b, "GET", url.format(seed.a["series"]))).status_code == 404
    mine = (await _call(b, "GET", url.format(seed.b["series"]))).json()["items"]
    assert [s["id"] for s in mine] == [seed.b["threshold_suggestion"]]
    seen = {"suite_id": seed.a["suite"], "param": "t", "current_value": None, "suggested_value": None}
    for decision, body in (("dismiss", None), ("accept", seen)):
        r = await _call(
            b, "POST", f"/api/threshold-suggestions/{seed.a['threshold_suggestion']}/{decision}", body
        )
        assert r.status_code == 404, r.text
    # Spec 086: the workspace's list is org B's own, whatever status it asks for.
    listed = (await _call(b, "GET", "/api/threshold-suggestions?status=all")).json()["items"]
    assert [s["id"] for s in listed] == [seed.b["threshold_suggestion"]]
    owner_a = app_for(BOOTSTRAP_USER_ID)
    theirs = (await _call(owner_a, "GET", url.format(seed.a["series"]))).json()["items"]
    assert [(s["id"], s["status"]) for s in theirs] == [(seed.a["threshold_suggestion"], "open")]


async def test_other_org_cannot_manage_shares(seed, app_for):
    """Spec 040: org B neither lists, changes nor ends org A's share, cannot share org A's
    series, and cannot name org A's users or teams as the subject of its own shares."""
    b = app_for(USER_B, ORG_B, WORKSPACE_B)
    owner_a = app_for(BOOTSTRAP_USER_ID)
    before = (await _call(owner_a, "GET", f"/api/shares/{seed.a['share']}")).json()
    assert (before["state"], before["label"], before["subject"]["id"]) == (
        "active",
        "a-share",
        str(BYSTANDER),
    )
    for state in ("active", "ended", "all"):
        listed = (await _call(b, "GET", f"/api/shares?state={state}")).json()["items"]
        assert seed.a["share"] not in {s["id"] for s in listed}
    assert (await _call(b, "PATCH", f"/api/shares/{seed.a['share']}", {"label": "x"})).status_code == 404
    assert (await _call(b, "DELETE", f"/api/shares/{seed.a['share']}")).status_code == 404
    # Naming org A's workspace does not help: it does not exist for org B.
    named = app_for(USER_B, ORG_B, DEFAULT_WORKSPACE_ID)
    assert (await _call(named, "GET", "/api/shares")).status_code == 404
    assert (await _call(named, "DELETE", f"/api/shares/{seed.a['share']}")).status_code == 404
    # Spec 041: the subject search names org B's own people and teams, none of org A's.
    subjects = (await _call(b, "GET", "/api/shares/subjects")).json()
    found = {s["id"] for s in subjects["users"] + subjects["teams"]}
    assert str(USER_B) in found
    assert not found & {str(VIEWER), str(BYSTANDER), str(TEAM_A), str(BOOTSTRAP_USER_ID)}
    assert (await _call(named, "GET", "/api/shares/subjects")).status_code == 404
    theirs = {"resource_type": "series", "resource_id": seed.a["series"], "subject": {"type": "link"}}
    assert (await _call(b, "POST", "/api/shares", theirs)).status_code == 404
    assert (await _call(named, "POST", "/api/shares", theirs)).status_code == 404
    mine = {"resource_type": "series", "resource_id": seed.b["series"]}
    for subject in (
        {"type": "user", "id": str(VIEWER)},
        {"type": "user", "id": str(BOOTSTRAP_USER_ID)},
        {"type": "team", "id": str(TEAM_A)},
    ):
        r = await _call(b, "POST", "/api/shares", mine | {"subject": subject})
        assert (r.status_code, r.json()) == (422, {"detail": "unknown_subject"}), subject
    scoped = {"resource_type": "findings", "subject": {"type": "user", "id": str(USER_B)}}
    for scope in ({"filter": {"series_id": seed.a["series"]}}, {"filter": {"source": seed.a["source"]}}):
        r = await _call(b, "POST", "/api/shares", scoped | {"scope": scope})
        assert (r.status_code, r.json()["detail"]) == (422, "invalid_scope"), scope
    assert (await _call(owner_a, "GET", f"/api/shares/{seed.a['share']}")).json() == before
    assert _as_app(seed, ORG_B, "SELECT count(*) FROM shares WHERE id = :i", i=seed.a["share"]) == 0


async def test_other_org_cannot_read_a_report_or_its_issues(seed, app_for):
    """Org B's owner cannot read, list, download, change or add to org A's report, also when
    it names A's real issue, or puts A's issue under its own report; the database shows B
    neither row, and A's stay as they were."""
    b = app_for(USER_B, ORG_B, WORKSPACE_B)
    owner_a = app_for(BOOTSTRAP_USER_ID)
    report, issue = seed.a["report"], seed.a["report_issue"]
    base = f"/api/reports/{report}"
    before = (await _call(owner_a, "GET", f"{base}/issues/{issue}")).json()
    assert before["id"] == issue and before["content"]["report"]["name"] == "a-report"
    for path in (
        "",
        "/issues",
        f"/issues/{issue}",
        f"/issues/{issue}/series.csv",
        f"/issues/{issue}/report.pdf",
    ):
        assert (await _call(b, "GET", base + path)).status_code == 404, path
        assert (await _call(owner_a, "GET", base + path)).status_code == 200, path
    for path in ("", "/series.csv", "/report.pdf"):
        mixed = f"/api/reports/{seed.b['report']}/issues/{issue}{path}"
        assert (await _call(b, "GET", mixed)).status_code == 404, path
    assert (await _call(b, "POST", f"{base}/issues", {"send": False})).status_code == 404
    assert (await _call(b, "PATCH", base, {"name": "taken over"})).status_code == 404
    assert (await _call(b, "DELETE", base)).status_code == 404
    # A's ids named with A's workspace by B's owner: not a workspace B's owner can see.
    named = app_for(USER_B, ORG_B, DEFAULT_WORKSPACE_ID)
    assert (await _call(named, "GET", "/api/reports")).status_code == 404
    assert (await _call(named, "GET", f"{base}/issues/{issue}")).status_code == 404
    listed = (await _call(b, "GET", "/api/reports")).json()["items"]
    assert [r["id"] for r in listed] == [seed.b["report"]]
    assert listed[0]["last_issue"]["id"] == seed.b["report_issue"]
    for table, row in (("reports", report), ("report_issues", issue)):
        count = f"SELECT count(*) FROM {table} WHERE id = :i"
        assert _as_app(seed, ORG_B, count, i=row) == 0
        assert _as_app(seed, None, count, i=row) == 0
        assert _as_app(seed, DEFAULT_ORG_ID, count, i=row) == 1
    # The scheduler's claim names ids and orgs only, and nothing is due here.
    assert _as_app(seed, ORG_B, "SELECT count(*) FROM tabayyun_claim_due_reports(now())") == 0
    assert (await _call(owner_a, "GET", f"{base}/issues/{issue}")).json() == before
    assert len((await _call(owner_a, "GET", f"{base}/issues")).json()["items"]) == 1


async def test_other_org_cannot_read_a_grant_by_id(seed, app_for):
    """Spec 040: the grant door opens for the share's user in the share's org. Org B's owner
    gets 404 for org A's grant with its id in hand, on every route of the door; so does a
    user of org A acting in org B."""
    grantee = app_for(BYSTANDER)
    summary = await _call(grantee, "GET", f"/api/shared/{seed.a['share']}")
    assert summary.status_code == 200 and summary.json()["resource_name"] == "a-1"
    assert (await _call(grantee, "GET", f"/api/shared/{seed.a['share']}/series")).json()["id"] == seed.a[
        "series"
    ]
    for intruder in (
        app_for(USER_B, ORG_B, WORKSPACE_B),
        app_for(USER_B, ORG_B, DEFAULT_WORKSPACE_ID),
        app_for(BYSTANDER, ORG_B, WORKSPACE_B),
        app_for(USER_B, DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID),
    ):
        for path in _door_reads(seed.a["report_issue"]):
            r = await _call(intruder, "GET", f"/api/shared/{seed.a['share']}{path}")
            assert (r.status_code, r.json()) == (404, {"detail": "share not found"}), path
        listed = (await _call(intruder, "GET", "/api/shared-with-me")).json()["items"]
        assert seed.a["share"] not in {item["id"] for item in listed}
    # Org B's owner reads his own grant, and only it is listed for him.
    mine = app_for(USER_B, ORG_B, WORKSPACE_B)
    assert (await _call(mine, "GET", f"/api/shared/{seed.b['share']}/series")).json()["id"] == seed.b[
        "series"
    ]
    listed = (await _call(mine, "GET", "/api/shared-with-me")).json()["items"]
    assert [item["id"] for item in listed] == [seed.b["share"]]
    # The grantee of org A cannot read org B's.
    for path in _door_reads(seed.b["report_issue"]):
        assert (await _call(grantee, "GET", f"/api/shared/{seed.b['share']}{path}")).status_code == 404


async def test_a_link_token_resolves_only_its_own_share(seed, tmp_path):
    """Spec 040: the link door has no caller and no org of its own; the token's keyed hash
    names one share, and the door answers from that share's org and workspace only, whichever
    app or org the request otherwise looks like."""
    apps = {
        org: _as(
            create_app(
                app_settings(
                    seed.owner_url, inline_jobs=True, session_secret=SHARE_SECRET, cache_url=str(tmp_path)
                )
            ),
            user,
            org,
            workspace,
        )
        for org, user, workspace in (
            (DEFAULT_ORG_ID, BOOTSTRAP_USER_ID, DEFAULT_WORKSPACE_ID),
            (ORG_B, USER_B, WORKSPACE_B),
        )
    }
    try:
        tokens, ids = {}, {}
        for org, side in ((DEFAULT_ORG_ID, seed.a), (ORG_B, seed.b)):
            created = await _call(
                apps[org],
                "POST",
                "/api/shares",
                {"resource_type": "series", "resource_id": side["series"], "subject": {"type": "link"}},
            )
            assert created.status_code == 201, created.text
            tokens[org], ids[org] = created.json()["token"], created.json()["id"]
        assert tokens[DEFAULT_ORG_ID] != tokens[ORG_B]
        for org, side, name, other in (
            (DEFAULT_ORG_ID, seed.a, "a-1", seed.b),
            (ORG_B, seed.b, "b-1", seed.a),
        ):
            # Through the app that acts as the other org's owner, and through its own.
            for app in apps.values():
                summary = await _call(app, "GET", f"/api/share/{tokens[org]}")
                assert summary.status_code == 200 and summary.json()["resource_name"] == name
                series = await _call(app, "GET", f"/api/share/{tokens[org]}/series")
                assert series.json()["id"] == side["series"]
                findings = (await _call(app, "GET", f"/api/share/{tokens[org]}/findings")).json()["items"]
                assert {f["series_id"] for f in findings} <= {side["series"]}
                for path in ("", "/series", "/chart", "/profile", "/findings"):
                    text_ = (await _call(app, "GET", f"/api/share/{tokens[org]}{path}")).text
                    assert not {v for v in other.values() if v in text_}, path
            # The lookup names the share and its org; the row is its own org's only.
            other_org = ORG_B if org == DEFAULT_ORG_ID else DEFAULT_ORG_ID
            assert _as_app(seed, org, "SELECT count(*) FROM shares WHERE id = :i", i=ids[org]) == 1
            assert _as_app(seed, other_org, "SELECT count(*) FROM shares WHERE id = :i", i=ids[org]) == 0
            assert _as_app(seed, None, "SELECT count(*) FROM shares WHERE id = :i", i=ids[org]) == 0
        # The other org can neither end the link nor see it; ended by its own, the token is dead.
        b = apps[ORG_B]
        assert (await _call(b, "DELETE", f"/api/shares/{ids[DEFAULT_ORG_ID]}")).status_code == 404
        assert (await _call(b, "GET", f"/api/share/{tokens[DEFAULT_ORG_ID]}")).status_code == 200
        assert (
            await _call(apps[DEFAULT_ORG_ID], "DELETE", f"/api/shares/{ids[DEFAULT_ORG_ID]}")
        ).status_code == 204
        for app in apps.values():
            r = await _call(app, "GET", f"/api/share/{tokens[DEFAULT_ORG_ID]}")
            assert (r.status_code, r.json()) == (404, {"detail": "share not found"})
            assert (await _call(app, "GET", f"/api/share/{tokens[ORG_B]}")).status_code == 200
        # A link's id is nobody's grant, in either org.
        for app in apps.values():
            assert (await _call(app, "GET", f"/api/shared/{ids[ORG_B]}")).status_code == 404
    finally:
        for app in apps.values():
            await app.state.engine.dispose()


async def test_a_report_share_stays_in_its_org_through_both_doors(seed, tmp_path):
    """Spec 049: a report shared by link and with a user of its org. Each door shows its own
    org's report and issue; the other org's issue id is unknown to it, the other org's owner
    gets 404 for the grant on every route, and org B cannot share org A's report."""
    apps = {
        org: _as(
            create_app(
                app_settings(
                    seed.owner_url, inline_jobs=True, session_secret=SHARE_SECRET, cache_url=str(tmp_path)
                )
            ),
            user,
            org,
            workspace,
        )
        for org, user, workspace in (
            (DEFAULT_ORG_ID, BOOTSTRAP_USER_ID, DEFAULT_WORKSPACE_ID),
            (ORG_B, USER_B, WORKSPACE_B),
        )
    }
    grantees = {DEFAULT_ORG_ID: BYSTANDER, ORG_B: USER_B}
    sides = {DEFAULT_ORG_ID: seed.a, ORG_B: seed.b}
    readers = []
    try:
        # Org B cannot share org A's report, by link or with one of its own users.
        for subject in ({"type": "link"}, {"type": "user", "id": str(USER_B)}):
            body = {"resource_type": "report", "resource_id": seed.a["report"], "subject": subject}
            assert (await _call(apps[ORG_B], "POST", "/api/shares", body)).status_code == 404
        tokens, grants = {}, {}
        for org, side in sides.items():
            body = {"resource_type": "report", "resource_id": side["report"]}
            link = await _call(apps[org], "POST", "/api/shares", body | {"subject": {"type": "link"}})
            assert link.status_code == 201, link.text
            subject = {"type": "user", "id": str(grantees[org])}
            grant = await _call(apps[org], "POST", "/api/shares", body | {"subject": subject})
            assert grant.status_code == 201, grant.text
            tokens[org], grants[org] = link.json()["token"], grant.json()["id"]
        for org, side in sides.items():
            other_org = ORG_B if org == DEFAULT_ORG_ID else DEFAULT_ORG_ID
            other = sides[other_org]
            reader = _as(
                create_app(app_settings(seed.owner_url, inline_jobs=True)),
                grantees[org],
                org,
                DEFAULT_WORKSPACE_ID if org == DEFAULT_ORG_ID else WORKSPACE_B,
            )
            intruder = _as(
                create_app(app_settings(seed.owner_url, inline_jobs=True)),
                grantees[other_org],
                other_org,
                DEFAULT_WORKSPACE_ID if other_org == DEFAULT_ORG_ID else WORKSPACE_B,
            )
            readers += [reader, intruder]
            doors = [(app, f"/api/share/{tokens[org]}") for app in apps.values()]
            doors.append((reader, f"/api/shared/{grants[org]}"))
            for app, door in doors:
                listed = await _call(app, "GET", f"{door}/report")
                assert listed.status_code == 200, door
                assert [i["id"] for i in listed.json()["issues"]] == [side["report_issue"]]
                for path in _door_reads(side["report_issue"])[6:]:
                    r = await _call(app, "GET", f"{door}{path}")
                    assert r.status_code == 200, path
                    assert not {v for v in other.values() if v.encode() in r.content}, path
                # The other org's issue is not this report's, whoever asks through this door.
                for path in _door_reads(other["report_issue"])[7:]:
                    r = await _call(app, "GET", f"{door}{path}")
                    assert (r.status_code, r.json()) == (404, {"detail": "share not found"}), path
            # The other org's user has the grant's id and both issue ids, and gets nothing.
            for issue in (side["report_issue"], other["report_issue"]):
                for path in _door_reads(issue):
                    r = await _call(intruder, "GET", f"/api/shared/{grants[org]}{path}")
                    assert (r.status_code, r.json()) == (404, {"detail": "share not found"}), path
            listed = (await _call(intruder, "GET", "/api/shared-with-me")).json()["items"]
            assert grants[org] not in {item["id"] for item in listed}
            # The rows are their own org's only.
            count = "SELECT count(*) FROM shares WHERE id = :i"
            assert _as_app(seed, org, count, i=grants[org]) == 1
            assert _as_app(seed, other_org, count, i=grants[org]) == 0
        # Org B cannot delete org A's report, so it cannot end A's shares that way either.
        gone = f"/api/reports/{seed.a['report']}"
        assert (await _call(apps[ORG_B], "DELETE", gone)).status_code == 404
        assert (
            await _call(apps[ORG_B], "GET", f"/api/share/{tokens[DEFAULT_ORG_ID]}/report")
        ).status_code == 200
    finally:
        for app in [*apps.values(), *readers]:
            await app.state.engine.dispose()


def _bearer(app: Any, token: str, **headers: str) -> AsyncClient:
    """A client that presents an API token and nothing else."""
    sent = {"X-Tabayyun-Request": "1", "Authorization": f"Bearer {token}"} | headers
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=sent)


@pytest.fixture
async def token_app(seed):
    """An app with the secret the seeded tokens were issued under; no principal is overridden,
    so who a request acts for is decided by its token alone."""
    app = create_app(app_settings(seed.owner_url, session_secret=SHARE_SECRET, inline_jobs=True))
    yield app
    await app.state.engine.dispose()


async def test_a_token_of_another_org_reaches_nothing_of_this_org(seed, token_app, app_for):
    """Spec 087: org B's editor token against every route with an id of org A. A route open
    to tokens answers 404, as for a row that does not exist; a route closed to tokens answers
    403 `token_not_allowed` before it looks anything up. None answers with org A's data, and
    org A's rows stay as they were."""
    owner_a = app_for(BOOTSTRAP_USER_ID)
    answers = set()
    async with _bearer(token_app, seed.tokens["b"]) as b:
        for method, template, kind, body in ROUTES:
            r = await b.request(method, _url(template, seed.a[kind]), json=body)
            assert r.status_code in (403, 404), (method, template, r.status_code)
            if r.status_code == 403:
                assert r.json() == {"detail": "token_not_allowed"}, (method, template)
            answers.add(r.status_code)
            read_back = await _call(owner_a, "GET", READ_BACK[kind].format(seed.a[kind], **seed.a))
            assert read_back.status_code == 200, (method, template)
        assert answers == {403, 404}
        # Naming org A's workspace is a workspace the token cannot see.
        there = {"X-Tabayyun-Workspace": str(DEFAULT_WORKSPACE_ID)}
        for path in LISTS:
            r = await b.get(path, headers=there)
            assert r.status_code in (403, 404), path
        r = await b.get(f"/api/series/{seed.a['series']}", headers=there)
        assert (r.status_code, r.json()) == (404, {"detail": "not found"})
        # Its lists hold its own org's rows and none of org A's.
        for path in LISTS:
            r = await b.get(path)
            if r.status_code == 403:
                assert r.json() == {"detail": "token_not_allowed"}, path
                continue
            listed = {item["id"] for item in r.json().get("items", [])}
            assert listed and not listed & set(seed.a.values()), path
        r = await b.get(f"/api/compare/chart?series={seed.a['series']}&series={seed.b['series']}")
        assert r.status_code == 404 and r.json()["detail"]["unknown"] == [seed.a["series"]]
        # A write with org A's ids inside its body changes nothing of org A.
        body = {"ids": [seed.a["finding"]], "change": {"status": "resolved"}}
        r = await b.post("/api/findings/bulk", json=body)
        assert r.status_code == 200 and r.json()["updated"] == [], r.text
    finding = (await _call(owner_a, "GET", f"/api/findings/{seed.a['finding']}")).json()
    assert finding["status"] == "open"
    # Org A's token was neither revoked nor its account disabled or deleted by any of it.
    owner = create_engine(seed.owner_url)
    try:
        with owner.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT t.revoked_at, a.disabled_at, t.last_used_at FROM api_tokens t "
                    "JOIN service_accounts a ON a.user_id = t.service_account_id WHERE t.id = :id"
                ),
                {"id": seed.a["api_token"]},
            ).one()
            assert tuple(row)[:2] == (None, None)
    finally:
        owner.dispose()


async def test_each_orgs_token_acts_in_its_own_org_only(seed, token_app):
    """Each token reads its own org's series by id and gets 404 for the other's; what a token
    writes lands in its own org and workspace."""
    for mine, theirs, key in ((seed.a, seed.b, "a"), (seed.b, seed.a, "b")):
        async with _bearer(token_app, seed.tokens[key]) as c:
            assert (await c.get(f"/api/series/{mine['series']}")).status_code == 200, key
            assert (await c.get(f"/api/series/{theirs['series']}")).status_code == 404, key
            listed = {item["id"] for item in (await c.get("/api/series")).json()["items"]}
            assert mine["series"] in listed and theirs["series"] not in listed, key
            r = await c.patch(f"/api/series/{theirs['series']}", json={"unit": "bar"})
            assert r.status_code == 404, key
    owner = create_engine(seed.owner_url)
    try:
        with owner.connect() as conn:
            # The lookup names the account's org and workspace, each token its own.
            rows = conn.execute(
                text(
                    "SELECT a.org_id, a.workspace_id, u.kind, m.role FROM api_tokens t "
                    "JOIN service_accounts a ON a.user_id = t.service_account_id "
                    "JOIN users u ON u.id = a.user_id "
                    "JOIN org_memberships m ON m.user_id = u.id ORDER BY a.org_id"
                )
            ).all()
            assert [tuple(row) for row in rows] == [
                (DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID, "service", "member"),
                (ORG_B, WORKSPACE_B, "service", "member"),
            ]
    finally:
        owner.dispose()


def test_the_app_login_reads_a_token_of_another_org_only_through_the_lookup(seed):
    """`api_tokens` and `service_accounts` are under row-level security: in org B's context
    org A's are not there. The lookup function crosses orgs by design, and gives a hash the
    token's id, its account's org, workspace and user, its role and three flags: no name, no
    prefix, no hash."""
    for table in ("api_tokens", "service_accounts"):
        seen = _as_app(seed, ORG_B, f"SELECT count(*) FROM {table} WHERE org_id = :a", a=str(DEFAULT_ORG_ID))
        assert seen == 0, table
        assert _as_app(seed, ORG_B, f"SELECT count(*) FROM {table}") == 1, table
    owner = create_engine(seed.owner_url)
    try:
        with owner.connect() as conn:
            stored = conn.execute(
                text("SELECT token_hash FROM api_tokens WHERE id = :id"), {"id": seed.a["api_token"]}
            ).scalar_one()
    finally:
        owner.dispose()
    found = _as_app(
        seed, ORG_B, "SELECT row_to_json(t)::text FROM tabayyun_api_token(:hash) t", hash=bytes(stored)
    )
    assert json.loads(found) == {
        "token_id": seed.a["api_token"],
        "org_id": str(DEFAULT_ORG_ID),
        "workspace_id": str(DEFAULT_WORKSPACE_ID),
        "user_id": seed.a["service_account"],
        "role": "editor",
        "expired": False,
        "revoked": False,
        "disabled": False,
    }
    # The function is all the app login has across orgs: it cannot write a service user.
    for sql in (
        "INSERT INTO users (id, kind, display_name) VALUES (gen_random_uuid(), 'service', 'x')",
        f"UPDATE users SET kind = 'service', email = NULL WHERE id = '{USER_B}'",
    ):
        with pytest.raises(DBAPIError) as refused:
            _as_app(seed, ORG_B, sql)
        assert _sqlstate(refused.value) == INSUFFICIENT_PRIVILEGE
    # And an account of another org cannot be made from this one's context.
    with pytest.raises(DBAPIError) as refused:
        _as_app(
            seed,
            ORG_B,
            "INSERT INTO service_accounts (user_id, org_id, workspace_id, name) "
            "VALUES (gen_random_uuid(), :a, :ws, 'planted')",
            a=str(DEFAULT_ORG_ID),
            ws=str(DEFAULT_WORKSPACE_ID),
        )
    assert _sqlstate(refused.value) == INSUFFICIENT_PRIVILEGE


async def test_the_app_login_reads_an_embed_key_of_another_org_only_through_the_lookup(seed, app_for):
    """`embed_keys` is under row-level security (spec 088): in org B's context org A's key is
    not there. The lookup function crosses orgs by design, and gives a key id the key's org,
    workspace and origins and whether it is revoked: no name, no creator, no time of use.
    Only the app role may call it. Org A's key is as it was after org B's owner tried every
    route on it."""
    a, b = str(DEFAULT_ORG_ID), seed.a["embed_key"]
    assert _as_app(seed, ORG_B, "SELECT count(*) FROM embed_keys WHERE org_id = :a", a=a) == 0
    assert _as_app(seed, ORG_B, "SELECT count(*) FROM embed_keys") == 1
    assert _as_app(seed, None, "SELECT count(*) FROM embed_keys") == 0
    for org in (ORG_B, None):
        found = _as_app(
            seed, org, "SELECT row_to_json(t)::text FROM tabayyun_embed_key(CAST(:id AS uuid)) t", id=b
        )
        assert json.loads(found) == {
            "org_id": a,
            "workspace_id": str(DEFAULT_WORKSPACE_ID),
            "origins": ["https://a.example"],
            "revoked": False,
        }
    unknown = "SELECT count(*) FROM tabayyun_embed_key(CAST(:id AS uuid))"
    assert _as_app(seed, None, unknown, id=str(uuid.uuid4())) == 0
    # A key of another org cannot be made, changed or revoked from this one's context.
    with pytest.raises(DBAPIError) as refused:
        _as_app(
            seed,
            ORG_B,
            "INSERT INTO embed_keys (id, org_id, workspace_id, name, origins) "
            "VALUES (gen_random_uuid(), :a, :ws, 'planted', ARRAY['https://evil.example'])",
            a=a,
            ws=str(DEFAULT_WORKSPACE_ID),
        )
    assert _sqlstate(refused.value) == INSUFFICIENT_PRIVILEGE
    changed = _as_app(
        seed,
        ORG_B,
        "UPDATE embed_keys SET origins = ARRAY['https://evil.example'], revoked_at = now() "
        "WHERE id = CAST(:id AS uuid)",
        id=b,
    )
    assert changed == 0
    listed = (await _call(app_for(BOOTSTRAP_USER_ID), "GET", "/api/embed-keys")).json()["items"]
    assert [(k["id"], k["origins"], k["revoked_at"]) for k in listed] == [(b, ["https://a.example"], None)]
    theirs = (await _call(app_for(USER_B, ORG_B, WORKSPACE_B), "GET", "/api/embed-keys")).json()["items"]
    assert [k["id"] for k in theirs] == [seed.b["embed_key"]]


async def test_dataset_run_of_another_org_is_not_found(seed, app_for):
    """Org B cannot start a run of org A's dataset."""
    b = app_for(USER_B, ORG_B, WORKSPACE_B)
    r = await _call(b, "POST", "/api/runs", {"dataset_id": seed.a["dataset"]})
    assert r.status_code == 404


async def test_viewer_reads_but_cannot_write(seed, app_for):
    """A direct viewer reads (200) and is refused writes (403)."""
    viewer = app_for(VIEWER)
    assert (await _call(viewer, "GET", f"/api/series/{seed.a['series']}")).status_code == 200
    assert (
        await _call(viewer, "PATCH", f"/api/series/{seed.a['series']}", {"unit": "bar"})
    ).status_code == 403
    assert (await _call(viewer, "DELETE", f"/api/datasets/{seed.a['dataset']}")).status_code == 403


async def test_team_editor_writes(seed, app_for):
    """An editor through a team may write."""
    editor = app_for(TEAM_EDITOR)
    r = await _call(editor, "PATCH", f"/api/findings/{seed.a['finding']}", {"status": "acked"})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("user", [BYSTANDER, DISABLED, USER_B])
async def test_no_role_in_the_workspace_is_404(seed, app_for, user):
    """An org member without a grant, a disabled admin and another org's owner see nothing."""
    app = app_for(user)
    assert (await _call(app, "GET", "/api/runs")).status_code == 404
    assert (await _call(app, "GET", f"/api/runs/{seed.a['run']}")).status_code == 404


@pytest.mark.parametrize(
    ("user", "org", "expected"),
    [
        (BOOTSTRAP_USER_ID, DEFAULT_ORG_ID, {DEFAULT_WORKSPACE_ID}),
        (VIEWER, DEFAULT_ORG_ID, {DEFAULT_WORKSPACE_ID}),
        (TEAM_EDITOR, DEFAULT_ORG_ID, {DEFAULT_WORKSPACE_ID}),
        (BYSTANDER, DEFAULT_ORG_ID, set()),
        (DISABLED, DEFAULT_ORG_ID, set()),
        (USER_B, ORG_B, {WORKSPACE_B}),
        (USER_B, DEFAULT_ORG_ID, set()),
    ],
)
async def test_visible_workspaces(seed, user, org, expected):
    """`visible_workspaces` lists exactly the workspaces in which the principal has a role."""
    engine = make_engine(app_settings(seed.owner_url))
    try:
        async with for_org(make_session_factory(engine), org)() as session:
            stmt = visible_workspaces(Principal(user_id=user, org_id=org))
            ids = set((await session.execute(stmt)).scalars())
    finally:
        await engine.dispose()
    assert ids == expected


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO users (id, email, display_name) VALUES (gen_random_uuid(), 'x@example.test', 'x')",
        "UPDATE users SET display_name = 'renamed'",
        "DELETE FROM users WHERE email = 'b@example.test'",
    ],
)
def test_users_are_read_only_to_the_app_login(seed, sql):
    """`users` spans orgs and has no RLS, so the app login may read it but not write it."""
    with pytest.raises(DBAPIError) as excinfo:
        _as_app(seed, DEFAULT_ORG_ID, sql)
    assert _sqlstate(excinfo.value) == INSUFFICIENT_PRIVILEGE

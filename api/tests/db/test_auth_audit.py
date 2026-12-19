"""Sign-in events in the audit log and the request id on a job's lines (spec 055): who signed
in and out, whose session was ended and why, which sign-ins failed, and the 403 of a signed-in
caller, at most once per user, route and minute; nothing for a 404."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import structlog
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text

from admin_support import ADAM, ALICE, MIA, NED, WORKSPACE_B
from db.test_auth_flow import ADMIN, OTHER, _bad_signature, browser, sign_in, sql, start
from logs_support import STAMP, configured, json_lines
from synth_csv import faulty_csv
from tabayyun import logs
from tabayyun.auth import SESSION_COOKIE
from tabayyun.auth import events as auth_events_module
from tabayyun.db.models import DEFAULT_ORG_ID
from tabayyun.jobs import make_app
from tabayyun.jobs.names import RUN_CHECKS_TASK, RUNS_QUEUE
from tabayyun.main import create_app
from tabayyun.services.runs import DEFER_JOB_SQL
from tenancy import app_settings, org_session

FROM = {"X-Real-IP": "203.0.113.9", "User-Agent": "audit-test/1.0"}
EVENTS = "SELECT * FROM audit_events WHERE action LIKE 'auth.%' ORDER BY created_at, id"


def auth_events(env) -> list[Any]:
    """The `auth.*` audit events, oldest first, read as the owner."""
    return sql(env, EVENTS)


def user_id(env, email: str) -> uuid.UUID:
    return sql(env, "SELECT id FROM users WHERE email = :e", e=email)[0][0]


def shape(event: Any) -> tuple[str, uuid.UUID | None, str, str, dict[str, Any]]:
    return (event.action, event.actor_user_id, event.target_type, event.target_id, event.details)


@pytest.mark.parametrize("method", ["google", "passkey"])
async def test_a_sign_in_is_an_event_with_who_how_and_from_where(env, method):
    async with browser(env.app) as c:
        c.headers.update(FROM)
        await sign_in(env, c, method)
    admin = user_id(env, ADMIN)
    [event] = auth_events(env)
    assert shape(event) == ("auth.signed_in", admin, "user", str(admin), {"method": method})
    assert (event.org_id, str(event.ip_address), event.user_agent) == (
        DEFAULT_ORG_ID,
        "203.0.113.9",
        "audit-test/1.0",
    )
    # Nothing of the session: no id, no hash, no token.
    stored = sql(env, "SELECT encode(id_hash, 'hex'), id::text, id_token, idp_sid FROM sessions")[0]
    assert not any(value in json.dumps(event.details) for value in stored)


async def test_a_user_without_a_membership_is_recorded_in_the_default_org(env):
    """The audit log belongs to an org, and somebody who is no member yet has none: the one
    organisation of the install records who signed in."""
    async with browser(env.app) as c:
        await sign_in(env, c, "google", email=OTHER)
        assert (await c.get("/api/auth/me")).status_code == 403
        # A route behind the principal refuses them: they are signed in, so it is recorded.
        assert (await c.get("/api/sources")).json() == {"detail": "no_access"}
    other = user_id(env, OTHER)
    signed_in, refused = auth_events(env)
    assert shape(signed_in) == ("auth.signed_in", other, "user", str(other), {"method": "google"})
    assert signed_in.org_id == refused.org_id == DEFAULT_ORG_ID
    assert (refused.action, refused.actor_user_id, refused.details["required"]) == (
        "auth.refused",
        other,
        "org member",
    )


async def test_sign_out_is_an_event_once(env):
    async with browser(env.app) as c:
        await sign_in(env, c, "github")
        c.headers.update(FROM)
        await c.post("/api/auth/logout")
        await c.post("/api/auth/logout")  # no session any more: nobody signs out
    admin = user_id(env, ADMIN)
    assert [shape(e) for e in auth_events(env)] == [
        ("auth.signed_in", admin, "user", str(admin), {"method": "github"}),
        ("auth.signed_out", admin, "user", str(admin), {"method": "github"}),
    ]
    assert str(auth_events(env)[1].ip_address) == "203.0.113.9"


async def test_sessions_ended_from_another_device_say_by_whom_and_why(env):
    async with browser(env.app) as c1, browser(env.app) as c2, browser(env.app) as c3:
        for c in (c1, c2, c3):
            await sign_in(env, c)
        admin = user_id(env, ADMIN)
        devices = (await c1.get("/api/auth/sessions")).json()
        another = next(d["id"] for d in devices if not d["current"])
        assert (await c1.delete(f"/api/auth/sessions/{another}")).status_code == 204
        assert (await c1.delete(f"/api/auth/sessions/{another}")).status_code == 404  # no second event
        assert (await c1.post("/api/auth/sessions/revoke-others")).status_code == 204
        assert (await c1.post("/api/auth/sessions/revoke-others")).status_code == 204  # none left to end
        current = next(d["id"] for d in devices if d["current"])
        assert (await c1.delete(f"/api/auth/sessions/{current}")).status_code == 204
    revoked = [e for e in auth_events(env) if e.action == "auth.session_revoked"]
    assert [shape(e) for e in revoked] == [
        (
            "auth.session_revoked",
            admin,
            "user",
            str(admin),
            {"reason": "device", "count": 1, "current": False},
        ),
        ("auth.session_revoked", admin, "user", str(admin), {"reason": "others", "count": 1}),
        (
            "auth.session_revoked",
            admin,
            "user",
            str(admin),
            {"reason": "device", "count": 1, "current": True},
        ),
    ]


async def test_a_new_sign_in_in_the_same_browser_names_both_users(env):
    """On a shared browser the session a sign-in replaces can be another user's: the event's
    target is the user whose session ended, its actor the one who signed in."""
    async with browser(env.app) as c:
        await sign_in(env, c, "google", email=OTHER)
        await sign_in(env, c, "google", email=ADMIN)
    admin, other = user_id(env, ADMIN), user_id(env, OTHER)
    first, *second = [shape(e) for e in auth_events(env)]
    assert first == ("auth.signed_in", other, "user", str(other), {"method": "google"})
    # One transaction, so one instant: the two events of the second sign-in have no order.
    assert sorted(second, key=lambda event: event[0], reverse=True) == [
        ("auth.signed_in", admin, "user", str(admin), {"method": "google"}),
        ("auth.session_revoked", admin, "user", str(other), {"reason": "replaced", "count": 1}),
    ]


async def test_back_channel_logout_is_an_event_without_an_actor(env):
    async with browser(env.app) as c1, browser(env.app) as c2, browser(env.app, csrf=False) as idp_side:
        await sign_in(env, c1, sid="s1")
        await sign_in(env, c2, "passkey", sid="s2")
        await sign_in(env, c2, "passkey", sid="s2")  # the browser's earlier session is replaced
        admin = user_id(env, ADMIN)
        hook = "/api/auth/backchannel-logout"
        idp_side.headers.update(FROM)
        assert (await idp_side.post(hook, data={"logout_token": "garbage"})).status_code == 400
        assert (
            await idp_side.post(hook, data={"logout_token": env.idp.logout_token(sid="s1")})
        ).status_code == 200
        # Nothing left under that sid: nothing ended, no event.
        assert (
            await idp_side.post(hook, data={"logout_token": env.idp.logout_token(sid="s1")})
        ).status_code == 200
        by_sub = env.idp.logout_token(sub=f"kc-{ADMIN}")
        assert (await idp_side.post(hook, data={"logout_token": by_sub})).status_code == 200
    ended = [e for e in auth_events(env) if e.details.get("reason") == "backchannel"]
    assert [shape(e) for e in ended] == [
        ("auth.session_revoked", None, "user", str(admin), {"reason": "backchannel", "count": 1}),
        ("auth.session_revoked", None, "user", str(admin), {"reason": "backchannel", "count": 1}),
    ]
    assert {str(e.ip_address) for e in ended} == {"203.0.113.9"}


async def test_a_disabled_user_loses_their_sessions_and_cannot_sign_in_as_events(env):
    async with browser(env.app) as c1, browser(env.app) as c2:
        await sign_in(env, c1)
        await sign_in(env, c2, "passkey")
        admin = user_id(env, ADMIN)
        sql(env, "UPDATE users SET disabled_at = now() WHERE email = :e", e=ADMIN)
        assert (await c1.get("/api/sources")).status_code == 401
        assert (await c2.get("/api/sources")).status_code == 401
        again = await sign_in(env, c2)
        assert again.status_code == 403
    events = [shape(e) for e in auth_events(env)][2:]
    assert events == [
        ("auth.session_revoked", None, "user", str(admin), {"reason": "user_disabled", "count": 2}),
        (
            "auth.sign_in_failed",
            None,
            "user",
            str(admin),
            {"reason": "account_disabled", "method": "google"},
        ),
    ]


async def test_an_admin_removing_a_member_ends_their_sessions_as_an_event(admin_env):
    for n in range(2):
        admin_env.sql(
            "INSERT INTO sessions (id, id_hash, user_id, org_id, sign_in_method, expires_at) "
            "VALUES (gen_random_uuid(), decode(:h, 'hex'), :u, :o, 'google', now() + interval '1 day')",
            h=f"{n:064x}",
            u=MIA,
            o=DEFAULT_ORG_ID,
        )
    async with admin_env.client(ALICE, headers=FROM) as alice:
        assert (await alice.delete(f"/api/admin/members/{MIA}")).status_code == 204
        assert (await alice.delete(f"/api/admin/members/{NED}")).status_code == 204  # no session
    # The removal and the end of the sessions are one transaction, so one instant.
    recorded = {(e.action, e.actor_user_id, e.target_id): e.details for e in admin_env.events()}
    assert set(recorded) == {
        ("auth.session_revoked", ALICE, str(MIA)),
        ("member.removed", ALICE, str(MIA)),
        ("member.removed", ALICE, str(NED)),
    }
    assert recorded["auth.session_revoked", ALICE, str(MIA)] == {"reason": "member_removed", "count": 2}
    assert admin_env.scalar("SELECT count(*) FROM sessions WHERE revoked_at IS NULL") == 0


@pytest.mark.parametrize(
    ("case", "method", "claims", "reason"),
    [
        ("bad_signature", "google", {"signer": _bad_signature}, "invalid_token"),
        ("wrong_nonce", "github", {"nonce": "other"}, "invalid_token"),
        ("passkey_with_password", "passkey", {"amr": ["pwd"]}, "passkey_required"),
        ("google_via_github", "google", {"identity_provider": "github"}, "invalid_token"),
    ],
)
async def test_a_failed_sign_in_is_an_event_without_a_user(env, case, method, claims, reason):
    async with browser(env.app) as c:
        c.headers.update(FROM)
        done = await sign_in(env, c, method, **claims)
        assert done.status_code == 400, case
    [event] = auth_events(env)
    assert shape(event) == (
        "auth.sign_in_failed",
        None,
        "sign_in",
        method,
        {"reason": reason, "method": method},
    )
    assert (event.org_id, str(event.ip_address), event.user_agent) == (
        DEFAULT_ORG_ID,
        "203.0.113.9",
        "audit-test/1.0",
    )


async def test_a_callback_without_a_flow_or_with_the_idps_error_is_a_failed_sign_in(env):
    async with browser(env.app) as c:
        assert (await c.get("/api/auth/callback?state=x&code=y")).status_code == 400
        started = await start(c, "google")
        state = started.headers["location"].split("state=")[1].split("&")[0]
        cancelled = await c.get(f"/api/auth/callback?state={state}&error=access_denied")
        assert cancelled.status_code == 400 and "login_cancelled" in cancelled.text
    assert [shape(e) for e in auth_events(env)] == [
        ("auth.sign_in_failed", None, "sign_in", "unknown", {"reason": "login_expired"}),
        (
            "auth.sign_in_failed",
            None,
            "sign_in",
            "google",
            {"reason": "login_cancelled", "method": "google"},
        ),
    ]


def refusals(admin_env) -> list[Any]:
    return admin_env.events("auth.refused")


async def test_a_403_of_a_signed_in_caller_is_an_event_with_route_method_and_role(admin_env):
    """Mia is a viewer of the default workspace: she may read, not write, and is no admin."""
    async with admin_env.client(MIA, headers=FROM) as mia:
        group = uuid.uuid4()
        write = await mia.patch(f"/api/series-groups/{group}", json={"name": "x"})
        assert (write.status_code, write.json()) == (403, {"detail": "not allowed to write"})
        admin = await mia.get("/api/admin/members")
        assert (admin.status_code, admin.json()) == (403, {"detail": "forbidden"})
        owner_only = await mia.patch("/api/admin/org", json={"name": "Mine"})
        assert owner_only.status_code == 403
    assert [(e.actor_user_id, e.target_type, e.target_id, e.details) for e in refusals(admin_env)] == [
        (
            MIA,
            "route",
            "/api/series-groups/{group_id}",
            {
                "route": "/api/series-groups/{group_id}",
                "method": "PATCH",
                "reason": "not allowed to write",
                "required": "workspace editor",
            },
        ),
        (
            MIA,
            "route",
            "/api/admin/members",
            {
                "route": "/api/admin/members",
                "method": "GET",
                "reason": "forbidden",
                "required": "org admin or workspace admin",
            },
        ),
        (
            MIA,
            "route",
            "/api/admin/org",
            {"route": "/api/admin/org", "method": "PATCH", "reason": "forbidden", "required": "org owner"},
        ),
    ]
    first = refusals(admin_env)[0]
    assert (first.org_id, str(first.ip_address), first.user_agent) == (
        DEFAULT_ORG_ID,
        "203.0.113.9",
        "audit-test/1.0",
    )
    # What the route asked for goes to the log of the admins, never to the caller.
    assert "required" not in write.text and "editor" not in write.text


async def test_the_owner_rules_of_a_role_change_are_refusals_too(admin_env):
    async with admin_env.client(ADAM) as adam:
        assert (await adam.patch(f"/api/admin/members/{ALICE}", json={"role": "member"})).status_code == 403
    [event] = refusals(admin_env)
    assert (event.actor_user_id, event.details["route"], event.details["required"]) == (
        ADAM,
        "/api/admin/members/{user_id}",
        "org owner",
    )


async def test_refusals_are_limited_to_one_per_user_route_method_and_minute(admin_env):
    minute = datetime(2026, 12, 18, 10, 30, 5, tzinfo=UTC)
    async with admin_env.client(MIA) as mia, admin_env.client(NED) as ned:
        mia_app, ned_app = admin_env.apps[-2:]
        mia_app.state.clock = ned_app.state.clock = lambda: minute
        ids = [uuid.uuid4() for _ in range(5)]
        with structlog.testing.capture_logs() as lines:
            for group in ids:
                assert (await mia.patch(f"/api/series-groups/{group}", json={"name": "x"})).status_code == 403
        # One event for the route, whatever ids its path named; every refusal is a log line.
        assert len(refusals(admin_env)) == 1
        logged = [line for line in lines if line["event"] == "auth.refused"]
        assert [line["audited"] for line in logged] == [True, False, False, False, False]
        assert {line["user_id"] for line in logged} == {str(MIA)}
        # Another method, another route and another user are events of their own.
        assert (await mia.delete(f"/api/series-groups/{ids[0]}")).status_code == 403
        assert (await mia.post("/api/series-groups", json={"name": "x", "series_ids": []})).status_code == 403
        admin_env.sql(
            "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
            "SELECT org_id, workspace_id, :u, 'viewer' FROM workspace_memberships LIMIT 1",
            u=NED,
        )
        assert (await ned.patch(f"/api/series-groups/{ids[0]}", json={"name": "x"})).status_code == 403
        assert [(e.actor_user_id, e.details["method"], e.details["route"]) for e in refusals(admin_env)] == [
            (MIA, "PATCH", "/api/series-groups/{group_id}"),
            (MIA, "DELETE", "/api/series-groups/{group_id}"),
            (MIA, "POST", "/api/series-groups"),
            (NED, "PATCH", "/api/series-groups/{group_id}"),
        ]
        # Still the same minute, 54 seconds on: nothing new. The next minute: one more.
        mia_app.state.clock = ned_app.state.clock = lambda: minute + timedelta(seconds=54)
        assert (await mia.patch(f"/api/series-groups/{ids[1]}", json={"name": "x"})).status_code == 403
        assert len(refusals(admin_env)) == 4
        mia_app.state.clock = lambda: minute + timedelta(seconds=55)
        assert (await mia.patch(f"/api/series-groups/{ids[1]}", json={"name": "x"})).status_code == 403
        assert (await mia.patch(f"/api/series-groups/{ids[2]}", json={"name": "x"})).status_code == 403
    assert len(refusals(admin_env)) == 5


async def test_the_limit_holds_for_refusals_that_arrive_together(admin_env):
    """A client in a loop, on several connections and several api replicas at once: the
    window's row in `rate_limits` lets exactly one of them write."""
    async with admin_env.client(MIA) as one, admin_env.client(MIA) as two:
        group = uuid.uuid4()
        answers = await asyncio.gather(
            *(
                client.patch(f"/api/series-groups/{group}", json={"name": "x"})
                for _ in range(20)
                for client in (one, two)
            )
        )
    assert [r.status_code for r in answers] == [403] * 40
    events = refusals(admin_env)
    # 40 requests may straddle the turn of a minute: one event per window they fell in.
    windows = admin_env.sql("SELECT window_start, hits FROM rate_limits WHERE bucket = 'audit.refused'")
    assert len(events) == len(windows) <= 2 and sum(hits for _, hits in windows) == 40


async def test_an_event_that_cannot_be_written_does_not_use_the_window_up(admin_env, monkeypatch):
    """The count and the event are one transaction: when the write fails, the count is taken
    back, and the next refusal of the same minute is the one that is recorded."""
    write = auth_events_module.write
    calls = 0

    async def failing_once(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("audit write failed")
        await write(*args, **kwargs)

    monkeypatch.setattr(auth_events_module, "write", failing_once)
    async with admin_env.client(MIA) as mia:
        group = uuid.uuid4()
        with pytest.raises(RuntimeError, match="audit write failed"):
            await mia.patch(f"/api/series-groups/{group}", json={"name": "x"})
        assert admin_env.sql("SELECT hits FROM rate_limits WHERE bucket = 'audit.refused'") == []
        assert refusals(admin_env) == []
        assert (await mia.patch(f"/api/series-groups/{group}", json={"name": "x"})).status_code == 403
    assert len(refusals(admin_env)) == 1


async def test_a_404_and_a_refusal_of_nobody_are_no_events(admin_env):
    """A 404 is also the answer for another tenant's rows and for a workspace the caller has
    no role in: recording it would record every mistyped id."""
    async with admin_env.client(NED) as ned, admin_env.client(MIA) as mia:
        assert (await ned.get("/api/series-groups")).status_code == 404  # no role in the workspace
        assert (await ned.patch(f"/api/series-groups/{uuid.uuid4()}", json={"name": "x"})).status_code == 404
        assert (await mia.get(f"/api/series-groups/{uuid.uuid4()}")).status_code == 404  # no such row
        other_tenant = await mia.get("/api/series-groups", headers={"X-Tabayyun-Workspace": str(WORKSPACE_B)})
        assert other_tenant.status_code == 404
        assert (await mia.get(f"/api/admin/workspaces/{WORKSPACE_B}/access")).status_code in (403, 404)
        assert (await mia.get("/api/nothing-here")).status_code == 404
        mia.headers.pop("X-Tabayyun-Request")
        assert (await mia.post("/api/series-groups", json={})).json() == {"detail": "csrf"}
    events = refusals(admin_env)
    # The admin route above answers 403 to a member before it looks at the workspace: that
    # one is a refusal. Nothing else is.
    assert [e.details["route"] for e in events] in ([], ["/api/admin/workspaces/{workspace_id}/access"])
    assert admin_env.scalar("SELECT count(*) FROM audit_events WHERE action <> 'auth.refused'") == 0


async def test_the_passkey_gate_and_requests_without_a_session(env):
    async with browser(env.app) as google, browser(env.app) as nobody:
        await sign_in(env, google, "google")
        refused = await google.get("/api/admin/org")
        assert (refused.status_code, refused.json()) == (403, {"detail": "second-factor-required"})
        assert (await nobody.get("/api/admin/org")).status_code == 401
        assert (await nobody.get("/api/sources")).status_code == 401
        nobody.cookies.set(SESSION_COOKIE, "not-a-session", domain="tabayyun.test")
        assert (await nobody.patch("/api/admin/org", json={"name": "x"})).status_code == 401
    admin = user_id(env, ADMIN)
    [event] = [e for e in auth_events(env) if e.action == "auth.refused"]
    assert (event.actor_user_id, event.details) == (
        admin,
        {
            "route": "/api/admin/org",
            "method": "GET",
            "reason": "second-factor-required",
            "required": "passkey sign-in within the freshness window",
        },
    )


async def test_the_audit_route_lists_the_sign_in_events(admin_env):
    async with admin_env.client(MIA) as mia, admin_env.client(ALICE) as alice:
        await mia.patch(f"/api/series-groups/{uuid.uuid4()}", json={"name": "x"})
        await alice.post("/api/admin/teams", json={"name": "ops"})
        listed = (await alice.get("/api/admin/audit", params={"action": "auth."})).json()["items"]
        refused_only = (await alice.get("/api/admin/audit", params={"action": "auth.refused"})).json()
    assert [(e["action"], e["actor"]["user_id"], e["target_type"]) for e in listed] == [
        ("auth.refused", str(MIA), "route")
    ]
    assert refused_only["items"] == listed and listed[0]["details"]["required"] == "workspace editor"


async def test_the_access_line_names_the_signed_in_user(env):
    async with browser(env.app) as c:
        await sign_in(env, c)
        with structlog.testing.capture_logs(processors=[structlog.contextvars.merge_contextvars]) as lines:
            me = await c.get("/api/auth/me")
            await c.get("/api/auth/sign-in-options")
    admin = str(user_id(env, ADMIN))
    signed_in, anonymous = [line for line in lines if line["event"] == "http.request"]
    assert (signed_in["path"], signed_in["user_id"], signed_in["request_id"]) == (
        "/api/auth/me",
        admin,
        me.headers["x-request-id"],
    )
    # A route that looks at no session names no user, and the one before left nothing behind.
    assert "user_id" not in anonymous and anonymous["request_id"] != signed_in["request_id"]


GIVEN = "run-request-0001"


async def test_a_job_deferred_in_a_request_logs_the_requests_id(db_url, fresh_schema, capsys):
    """The run's job carries the id of the request that queued it; a worker of the job app
    binds it, with the job's id and task, to every line of the job, its own and the job
    library's. A job deferred outside any request has none."""
    fresh_schema("auto")
    settings = app_settings(db_url, inline_jobs=False, log_format="json", commit="c0ffee1")
    owner = create_engine(db_url, isolation_level="AUTOCOMMIT")
    log = structlog.get_logger("tabayyun.tests.jobs")
    with configured("json", service="worker", commit="c0ffee1"):
        api = create_app(settings)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=api),
                base_url="http://test",
                headers={"X-Tabayyun-Request": "1", "X-Request-ID": GIVEN},
            ) as c:
                data = {"series_id": "demo", "unit": "m3/h", "quality_col": "quality"}
                queued = await c.post(
                    "/api/runs", files={"file": ("f.csv", faulty_csv([]), "text/csv")}, data=data
                )
                assert queued.status_code == 202 and queued.headers["x-request-id"] == GIVEN
            # As a periodic job or a script defers: no request is bound.
            async with org_session(api) as session, session.begin():
                args = json.dumps({"run_id": "periodic", "org_id": str(DEFAULT_ORG_ID)})
                await session.execute(
                    DEFER_JOB_SQL, {"queue": RUNS_QUEUE, "task": RUN_CHECKS_TASK, "args": args}
                )
        finally:
            await api.state.engine.dispose()
        with owner.connect() as conn:
            jobs = conn.execute(
                text("SELECT id, queueing_lock, args FROM procrastinate_jobs ORDER BY id")
            ).all()
        assert [logs.request_id_of_job(lock) for _, lock, _ in jobs] == [GIVEN, None]
        assert jobs[1].queueing_lock is None
        # The job's arguments are as before: a worker of an earlier release runs it unchanged.
        assert set(jobs[0].args) == {"run_id", "org_id"}
        by_run = {row.args["run_id"]: row.id for row in jobs}

        # A worker of the job app, with a stand-in for the task: what it writes, not what a
        # run does, is under test here.
        worker = make_app(settings)

        @worker.task(queue=RUNS_QUEUE, name=RUN_CHECKS_TASK)
        async def run_checks_job(run_id: str, org_id: str) -> None:
            log.info("run.started", run_id=run_id)

        # The process under test from here on is the worker: `create_app` set the api's name.
        logs.configure(service="worker", fmt="json", commit="c0ffee1")
        capsys.readouterr()
        async with worker.open_async():
            await worker.run_worker_async(queues=[RUNS_QUEUE], wait=False, install_signal_handlers=False)
        lines = json_lines(capsys)
    owner.dispose()
    assert all(STAMP.fullmatch(line["timestamp"]) and line["service"] == "worker" for line in lines)
    ours = {line["run_id"]: line for line in lines if line["event"] == "run.started"}
    requested, periodic = ours[queued.json()["id"]], ours["periodic"]
    assert (requested["request_id"], requested["job_id"], requested["task"]) == (
        GIVEN,
        by_run[queued.json()["id"]],
        RUN_CHECKS_TASK,
    )
    assert "request_id" not in periodic and periodic["job_id"] == by_run["periodic"]
    # Procrastinate's own lines about the two jobs: the same ids, read from the record.
    library = [line for line in lines if line["logger"].startswith("procrastinate") and "job_id" in line]
    of_request = [line for line in library if line["job_id"] == requested["job_id"]]
    of_periodic = [line for line in library if line["job_id"] == periodic["job_id"]]
    assert {line["action"] for line in of_request} >= {"start_job", "job_success"}
    assert {line.get("request_id") for line in of_request} == {GIVEN}
    assert of_periodic and all("request_id" not in line for line in of_periodic)
    assert all(line["task"] == RUN_CHECKS_TASK for line in library)

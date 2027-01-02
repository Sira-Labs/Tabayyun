"""The two licence routes (spec 095): what each answers in each state, who may call them,
the usage counts of the whole install, the record of a change (`licence_state`, the audit
event `licence.changed` in every org, the log line `licence.state`), and that no answer, no
event and no log line holds the licence's text or its signature. Keys are made in the test."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from structlog.testing import capture_logs

from admin_support import ADAM, ALICE, BOB, CSRF, MIA, NED, ORG_B, WORKSPACE_B
from db.test_api_tokens import NOT_ALLOWED, bearer, issued
from db.test_auth_flow import browser
from licence_support import T0, Clock, Issuer, licensing
from logs_support import configured
from tabayyun.authz import Principal, get_principal
from tabayyun.db.models import BOOTSTRAP_USER_ID, DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID
from tabayyun.licence import Licensing
from tabayyun.main import create_app
from tenancy import app_settings

OFF = {"state": "off", "expires_at": None, "days_left": None, "warning": None, "unlicensed_features": []}
ADMIN_OFF = OFF | {
    "id": None,
    "customer": None,
    "issued_at": None,
    "not_before": None,
    "key_id": None,
    "grace_days": None,
    "reason": None,
    "entitlements": None,
    "usage": None,
}
LICENCE_SQL = (
    "tabayyun_licence_usage",
    "tabayyun_record_licence_state",
    "tabayyun.max_seats",
    "licence_state",
)


@contextmanager
def statements(app: Any):
    """Every SQL statement the app's engine sends while the block runs."""
    seen: list[str] = []

    def note(conn, cursor, statement, parameters, context, executemany) -> None:
        seen.append(str(statement))

    engine = app.state.engine.sync_engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", note)


def licence_statements(seen: list[str]) -> list[str]:
    """Those of the statements that have to do with a licence."""
    return [s for s in seen if any(mark in s for mark in LICENCE_SQL)]


def acting(
    env: Any, db_url: str, licensed: Licensing, user: uuid.UUID = ALICE, **settings: Any
) -> AsyncClient:
    """A client acting as `user` on an app whose licence is `licensed` (a clock of the test's)."""
    app = create_app(app_settings(db_url, inline_jobs=True, **settings), licensing=licensed)
    app.dependency_overrides[get_principal] = lambda: Principal(user_id=user, org_id=DEFAULT_ORG_ID)
    env.apps.append(app)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=CSRF)


def changes(env: Any) -> list[tuple[str, dict[str, Any]]]:
    """The `licence.changed` events, oldest first: `(org, details)`."""
    return [(str(e.org_id), e.details) for e in env.events("licence.changed")]


async def test_with_licensing_off_both_routes_say_off_and_nothing_is_asked_or_recorded(admin_env):
    """No public key is the default: the state `off`, no field of a licence, no count, no
    row and no event; a licence that is configured without a key changes nothing."""
    issuer = Issuer()
    for settings in ({}, {"licence": issuer.issue()}, {"licence_file": "/nonexistent/licence"}):
        async with admin_env.client(ALICE, **settings) as alice:
            app = admin_env.apps[-1]
            assert not app.state.licence.on
            with statements(app) as seen:
                async with LifespanManager(app):
                    public = await alice.get("/api/licence")
                    admin = await alice.get("/api/admin/licence")
            assert (public.status_code, public.json()) == (200, OFF)
            assert (admin.status_code, admin.json()) == (200, ADMIN_OFF)
            assert licence_statements(seen) == []
    assert admin_env.scalar("SELECT count(*) FROM licence_state") == 0
    assert changes(admin_env) == []


async def test_a_valid_licence_as_everyone_and_as_an_admin_see_it(admin_env, db_url):
    issuer = Issuer()
    text = issuer.issue(
        max_series=100, max_seats=10, check_packs=["energy"], features=["reports", "explorer"]
    )
    clock = Clock()
    licensed = licensing(issuer, clock, text=text)
    async with acting(admin_env, db_url, licensed, MIA) as mia, acting(admin_env, db_url, licensed) as alice:
        public = await mia.get("/api/licence")
        assert (public.status_code, public.json()) == (
            200,
            {
                "state": "valid",
                "expires_at": "2028-01-01T12:00:00Z",
                "days_left": 365,
                "warning": None,
                # What the licence does not name, so that a page need not ask to be refused.
                "unlicensed_features": ["embeds", "flight", "plugins", "api_tokens", "repair_flows"],
            },
        )
        # No customer, no limit: those are the admin's.
        assert set(public.json()) == {"state", "expires_at", "days_left", "warning", "unlicensed_features"}
        admin = await alice.get("/api/admin/licence")
        assert admin.status_code == 200, admin.text
        assert admin.json() == public.json() | {
            "id": "L-0001",
            "customer": "Example Plant GmbH",
            "issued_at": "2027-01-01T12:00:00Z",
            "not_before": None,
            "key_id": issuer.key_id,
            "grace_days": 14,
            "reason": None,
            "entitlements": {
                "max_series": 100,
                "max_seats": 10,
                "check_packs": ["energy"],
                "features": ["explorer", "reports"],
            },
            # Alice, Adam, Mia, Ned and, in the other org, Bob; not the bootstrap user.
            "usage": {"series": 0, "seats": 5, "invited": 0},
        }
        # Neither answer holds the licence's text, its payload or its signature.
        _, payload, signature = text.split(".")
        for answer in (public.text, admin.text):
            assert text not in answer and payload not in answer and signature not in answer


async def test_who_may_call_the_two_routes(admin_env, db_url):
    """Any signed-in person reads the state; the licence itself is for org admins, behind
    the admin gate."""
    issuer = Issuer()
    licensed = licensing(issuer, Clock(), text=issuer.issue())
    for user, admin_status in ((ALICE, 200), (ADAM, 200), (MIA, 403), (NED, 403)):
        async with acting(admin_env, db_url, licensed, user) as client:
            assert (await client.get("/api/licence")).status_code == 200, user
            r = await client.get("/api/admin/licence")
            assert r.status_code == admin_status, (user, r.text)
            if admin_status == 403:
                assert r.json() == {"detail": "forbidden"}
    # A workspace admin who is no org admin sees no licence either.
    admin_env.sql(
        "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
        "VALUES (:o, :w, :u, 'admin')",
        o=DEFAULT_ORG_ID,
        w=DEFAULT_WORKSPACE_ID,
        u=NED,
    )
    async with acting(admin_env, db_url, licensed, NED) as ned:
        assert (await ned.get("/api/admin/licence")).status_code == 403
        assert (await ned.get("/api/licence")).status_code == 200


async def test_nobody_and_an_api_token_get_neither_route(env):
    """Without a session both routes answer 401; neither is open to an API token, with
    licensing off and with a licence that names `api_tokens`."""
    issuer = Issuer()
    entitled = issuer.settings(features=["api_tokens"])
    admin, _, made = await issued(env)
    await admin.aclose()
    for settings in ({}, entitled):
        app = env.make(**settings)
        async with browser(app) as nobody:
            for path in ("/api/licence", "/api/admin/licence"):
                r = await nobody.get(path)
                assert (r.status_code, r.json()) == (401, {"detail": "not_authenticated"}), path
        async with bearer(app, made["token"]) as token:
            assert (await token.get("/api/datasets")).status_code == 200
            for path in ("/api/licence", "/api/admin/licence"):
                r = await token.get(path)
                assert (r.status_code, r.json()) == (403, NOT_ALLOWED), path


async def test_the_admin_gate_is_in_front_of_the_licence(env):
    """In oidc mode the admin route asks for a fresh passkey before the role, as every admin
    route does; the public one asks for a session only."""
    from db.test_auth_flow import sign_in

    issuer = Issuer()
    app = env.make(**issuer.settings())
    async with browser(app) as c:
        assert (await sign_in(env, c, "google")).status_code == 302
        assert (await c.get("/api/licence")).json()["state"] == "valid"
        r = await c.get("/api/admin/licence")
        assert (r.status_code, r.json()) == (403, {"detail": "second-factor-required"})
    async with browser(app) as c:
        assert (await sign_in(env, c, "passkey")).status_code == 302
        r = await c.get("/api/admin/licence")
        assert r.status_code == 200 and r.json()["customer"] == "Example Plant GmbH"
        assert r.json()["usage"] == {"series": 0, "seats": 1, "invited": 0}


async def test_usage_counts_the_whole_install(admin_env, db_url):
    """Series of every org; people who are a member of any org and not disabled, each once,
    without service accounts and the bootstrap user; invited emails that hold no seat yet."""
    issuer = Issuer()
    text = issuer.issue(max_series=10, max_seats=10, features=["api_tokens"])
    licensed = licensing(issuer, Clock(), text=text)
    sql = admin_env.sql

    def series(org: uuid.UUID, workspace: uuid.UUID, name: str) -> None:
        sid = uuid.uuid4()
        sql(
            "INSERT INTO sources (org_id, workspace_id, id, type, name) VALUES (:o, :w, :i, 'upload', :n)",
            o=org,
            w=workspace,
            i=sid,
            n=f"src-{name}",
        )
        sql(
            "INSERT INTO series (org_id, workspace_id, id, source_id, external_id, name) "
            "VALUES (:o, :w, :i, :i, :n, :n)",
            o=org,
            w=workspace,
            i=sid,
            n=name,
        )

    def invite(email: str, org: uuid.UUID = DEFAULT_ORG_ID, **fields: Any) -> None:
        row = {"expires": "1 day", "accepted_at": None, "revoked_at": None} | fields
        sql(
            "INSERT INTO invitations (id, org_id, email, org_role, invited_by, expires_at, accepted_at, "
            "revoked_at) VALUES (gen_random_uuid(), :org, :email, 'member', :by, "
            "now() + CAST(:expires AS interval), :accepted_at, :revoked_at)",
            org=org,
            email=email,
            by=BOOTSTRAP_USER_ID,
            **row,
        )

    async def usage(client: AsyncClient) -> dict[str, int]:
        # The admin page's counts may be 30 seconds old; these tests want them fresh.
        licensed.usage_cache = None
        return dict((await client.get("/api/admin/licence")).json()["usage"])

    async with acting(admin_env, db_url, licensed) as alice:
        assert await usage(alice) == {"series": 0, "seats": 5, "invited": 0}
        # Series in the caller's org and in another: the count is the install's.
        series(DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID, "a")
        series(DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID, "b")
        series(ORG_B, WORKSPACE_B, "c")
        assert await usage(alice) == {"series": 3, "seats": 5, "invited": 0}
        # A member of two orgs holds one seat.
        sql("INSERT INTO org_memberships (org_id, user_id, role) VALUES (:o, :u, 'member')", o=ORG_B, u=MIA)
        assert (await usage(alice))["seats"] == 5
        # A disabled person holds none; a person without a membership neither.
        sql("UPDATE users SET disabled_at = now() WHERE id = :u", u=NED)
        sql(
            "INSERT INTO users (id, email, display_name) VALUES (:i, 'loose@example.test', 'Loose')",
            i=uuid.uuid4(),
        )
        assert (await usage(alice))["seats"] == 4
        sql("UPDATE users SET disabled_at = NULL WHERE id = :u", u=NED)
        # A service account is a member of its org and holds no seat.
        created = await alice.post("/api/service-accounts", json={"name": "exporter", "role": "viewer"})
        assert created.status_code == 201, created.text
        assert admin_env.scalar("SELECT count(*) FROM users WHERE kind = 'service'") == 1
        assert (await usage(alice))["seats"] == 5
        # Invitations: an open one to a new email counts once however many orgs invite it;
        # one to a person who holds a seat, an expired, a revoked and an accepted one do not.
        invite("new@example.test")
        invite("new@example.test", ORG_B)
        invite("other@example.test")
        invite("bob@example.test")  # Bob is a member of org B
        invite("late@example.test", expires="-1 day")
        invite("gone@example.test", revoked_at=datetime.now(T0.tzinfo))
        invite("done@example.test", accepted_at=datetime.now(T0.tzinfo))
        assert await usage(alice) == {"series": 3, "seats": 5, "invited": 2}
        assert BOB != ALICE  # Bob acts in org B only; his seat is in the count above

        # The page's counts are cached for 30 seconds: a second read asks nothing.
        with statements(admin_env.apps[-1]) as seen:
            assert (await alice.get("/api/admin/licence")).json()["usage"]["series"] == 3
        assert [s for s in seen if "tabayyun_licence_usage" in s] == []
        series(DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID, "d")
        assert (await alice.get("/api/admin/licence")).json()["usage"]["series"] == 3
        stamped, counted = licensed.usage_cache
        licensed.usage_cache = (stamped - 31, counted)
        assert (await alice.get("/api/admin/licence")).json()["usage"]["series"] == 4


async def test_the_states_over_time_and_the_record_of_each_change(admin_env, db_url):
    """valid, expiring, grace, expired as the clock moves: the answers, and one
    `licence.changed` event in every org per change, none for a state already recorded,
    also not by another process or at another start."""
    issuer = Issuer()
    clock = Clock()
    text = issuer.issue(max_series=7)
    licensed = licensing(issuer, clock, text=text)
    orgs = sorted([str(DEFAULT_ORG_ID), str(ORG_B)])

    async with acting(admin_env, db_url, licensed, MIA) as mia:
        app = admin_env.apps[-1]
        with capture_logs() as logs:
            async with LifespanManager(app):  # the start records what it sees
                pass
        assert [line for line in logs if line["event"] == "licence.state"] == [
            {
                "event": "licence.state",
                "log_level": "info",
                "state": "valid",
                "id": "L-0001",
                "expires_at": "2028-01-01T12:00:00Z",
                "key_id": issuer.key_id,
            }
        ]
        first = changes(admin_env)
        assert sorted(org for org, _ in first) == orgs
        assert first[0][1] == {
            "state": "valid",
            "licence_id": "L-0001",
            "key_id": issuer.key_id,
            "expires_at": "2028-01-01T12:00:00Z",
            "previous_state": None,
            "previous_licence_id": None,
        }
        row = admin_env.sql("SELECT state, licence_id, key_id, expires_at FROM licence_state")
        assert [(r.state, r.licence_id, r.key_id) for r in row] == [("valid", "L-0001", issuer.key_id)]
        assert row[0].expires_at == T0 + timedelta(days=365)
        # The event has no actor (the system) and names the licence.
        event_row = admin_env.events("licence.changed")[0]
        assert (event_row.actor_user_id, event_row.target_type, event_row.target_id) == (
            None,
            "licence",
            "L-0001",
        )

        # The same state again: a request, another start, another process. Nothing is written,
        # and a request of a process that recorded its state asks the database nothing.
        with statements(app) as seen:
            assert (await mia.get("/api/licence")).json()["state"] == "valid"
        assert licence_statements(seen) == []
        async with LifespanManager(app):
            pass
        async with acting(admin_env, db_url, licensing(issuer, clock, text=text), MIA) as again:
            with capture_logs() as logs:
                assert (await again.get("/api/licence")).json()["state"] == "valid"
            assert [line for line in logs if line["event"] == "licence.state"] == []
        assert len(changes(admin_env)) == 2

        clock.advance(days=340)
        body = (await mia.get("/api/licence")).json()
        assert (body["state"], body["days_left"]) == ("expiring", 25)
        assert body["warning"] == "The licence of this installation ends in 25 days, on 2028-01-01."
        assert len(changes(admin_env)) == 4
        assert changes(admin_env)[-1][1]["state"] == "expiring"
        assert changes(admin_env)[-1][1]["previous_state"] == "valid"
        # Every day of the last 30 is the same state: no event a day.
        clock.advance(days=10)
        assert (await mia.get("/api/licence")).json()["days_left"] == 15
        assert len(changes(admin_env)) == 4

        clock.advance(days=16)
        body = (await mia.get("/api/licence")).json()
        assert (body["state"], body["days_left"]) == ("grace", -1)
        assert "stops on 2028-01-15" in body["warning"]
        clock.advance(days=14)
        body = (await mia.get("/api/licence")).json()
        assert body["state"] == "expired" and "ended on 2028-01-01" in body["warning"]
        assert [d["state"] for _, d in changes(admin_env)] == [
            "valid",
            "valid",
            "expiring",
            "expiring",
            "grace",
            "grace",
            "expired",
            "expired",
        ]
    # The admin still sees whom the ended licence was for and what it named.
    async with acting(admin_env, db_url, licensed) as alice:
        admin = (await alice.get("/api/admin/licence")).json()
        assert (admin["state"], admin["customer"], admin["id"]) == ("expired", "Example Plant GmbH", "L-0001")
        assert admin["entitlements"]["max_series"] == 7 and admin["usage"]["seats"] == 5
    # A renewal is a change of the licence id.
    renewed = licensing(
        issuer, clock, text=issuer.issue(licence_id="L-0002", expires_at=clock.at + timedelta(days=400))
    )
    async with acting(admin_env, db_url, renewed, MIA) as mia:
        assert (await mia.get("/api/licence")).json() == {
            "state": "valid",
            "expires_at": "2029-02-19T12:00:00Z",
            "days_left": 400,
            "warning": None,
            "unlicensed_features": [
                "explorer",
                "embeds",
                "flight",
                "plugins",
                "api_tokens",
                "reports",
                "repair_flows",
            ],
        }
    last = changes(admin_env)[-1][1]
    assert (last["licence_id"], last["previous_licence_id"], last["previous_state"]) == (
        "L-0002",
        "L-0001",
        "expired",
    )
    assert len(changes(admin_env)) == 10


async def test_a_missing_and_an_invalid_licence_say_why_to_the_admin_only(admin_env, db_url, tmp_path):
    issuer = Issuer()
    clock = Clock()
    path = tmp_path / "licence.txt"
    licensed = licensing(issuer, clock, file=path)
    async with acting(admin_env, db_url, licensed, MIA) as mia, acting(admin_env, db_url, licensed) as alice:
        public = (await mia.get("/api/licence")).json()
        assert (public["state"], public["expires_at"], public["days_left"]) == ("missing", None, None)
        assert public["warning"].startswith("This installation has no licence.")
        admin = (await alice.get("/api/admin/licence")).json()
        assert (admin["state"], admin["reason"]) == ("missing", "the licence file does not exist")
        assert (admin["id"], admin["customer"], admin["entitlements"]) == (None, None, None)
        assert admin["usage"] == {"series": 0, "seats": 5, "invited": 0} and admin["grace_days"] == 14
        assert changes(admin_env)[-1][1]["state"] == "missing"
        assert admin_env.events("licence.changed")[-1].target_id == "none"

        # A licence signed by someone else is dropped in: invalid, and the reason is in words.
        forged = Issuer().issue(customer="Mallory Ltd")
        path.write_text(forged + "\n")
        clock.advance(seconds=60)
        public = await mia.get("/api/licence")
        assert public.json()["state"] == "invalid" and "signature" not in public.json()["warning"]
        admin = await alice.get("/api/admin/licence")
        assert admin.json()["reason"] == f"the signature does not match the key '{issuer.key_id}'"
        # Nothing of a file that was not accepted is shown: not its customer, not its text.
        assert admin.json()["customer"] is None and "Mallory" not in admin.text
        _, payload, signature = forged.split(".")
        assert payload not in admin.text and signature not in admin.text and payload not in public.text

        # The right file, mounted in place: valid without a restart.
        path.write_text(issuer.issue(licence_id="L-7") + "\n")
        clock.advance(seconds=60)
        assert (await mia.get("/api/licence")).json()["state"] == "valid"
        assert [d["state"] for _, d in changes(admin_env)][0::2] == ["missing", "invalid", "valid"]
        assert changes(admin_env)[-1][1]["licence_id"] == "L-7"


async def test_no_log_line_and_no_event_holds_the_licence(admin_env, db_url, capsys):
    issuer = Issuer()
    text = issuer.issue(max_series=1)
    _, payload, signature = text.split(".")
    clock = Clock()
    with configured("json"):
        licensed = licensing(issuer, clock, text=text)
        async with acting(admin_env, db_url, licensed) as alice:
            async with LifespanManager(admin_env.apps[-1]):
                await alice.get("/api/licence")
                await alice.get("/api/admin/licence")
                clock.advance(days=400)
                await alice.get("/api/licence")
                refused = await alice.post("/api/runs", files={"file": ("f.csv", b"ts,value\n", "text/csv")})
                assert refused.status_code in (403, 422)
        written = capsys.readouterr().out
    assert "licence.state" in written and "licence.read" in written
    for needle in (text, payload, signature):
        assert needle not in written
    for table in ("audit_events", "licence_state"):
        for needle in (text, payload, signature):
            found = admin_env.scalar(
                f'SELECT count(*) FROM "{table}" t WHERE position(:needle in t::text) > 0', needle=needle
            )
            assert found == 0, table
    assert admin_env.scalar("SELECT count(*) FROM audit_events WHERE action = 'licence.changed'") == 4


async def test_a_database_that_cannot_record_the_state_does_not_hide_it(admin_env, db_url):
    """The state is served from the process's own reading; the record is tried again."""
    issuer = Issuer()
    licensed = licensing(issuer, Clock(), text=issuer.issue())
    async with acting(admin_env, db_url, licensed, MIA) as mia:
        admin_env.sql(
            "ALTER FUNCTION tabayyun_record_licence_state(text, text, text, timestamptz) RENAME TO gone"
        )
        try:
            with capture_logs() as logs:
                assert (await mia.get("/api/licence")).json()["state"] == "valid"
            assert [line["event"] for line in logs if line["event"].startswith("licence.")] == [
                "licence.state_unrecorded"
            ]
            assert changes(admin_env) == []
        finally:
            admin_env.sql(
                "ALTER FUNCTION gone(text, text, text, timestamptz) RENAME TO tabayyun_record_licence_state"
            )
        assert (await mia.get("/api/licence")).json()["state"] == "valid"
        assert len(changes(admin_env)) == 2

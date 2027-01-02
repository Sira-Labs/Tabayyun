"""API tokens and service accounts end to end (spec 087, ADR-0034): the api in oidc mode
against the fake IdP and the test database, as the app login, so row-level security, the
grants and the triggers of migration 0041 apply. A person signs in with a passkey and manages
accounts and tokens; plain clients then call the api with `Authorization: Bearer`.

No assertion message here holds a token: where a response could (the one that issues it),
the message names the status only, and tokens are compared by hash or by length.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import pytest
from fastapi import Depends
from fastapi.routing import APIRoute, iter_route_contexts
from httpx import ASGITransport, AsyncClient
from structlog.testing import capture_logs

from db.test_auth_flow import ADMIN, CSRF, OTHER, PUBLIC, browser, sign_in, sql
from db.test_rate_limits import T0, Clock, clocked
from logs_support import configured
from tabayyun.auth import SESSION_COOKIE, api_tokens
from tabayyun.authz import Principal, get_principal, route_open_to_tokens
from tabayyun.db.models import BOOTSTRAP_USER_ID, DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID
from tabayyun.main import create_app
from tenancy import app_settings

SECRET = "test-session-secret-0123456789abcdef"
INVALID = {"detail": "invalid_token"}
NOT_ALLOWED = {"detail": "token_not_allowed"}
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
HOUR0 = datetime(2026, 1, 1, tzinfo=UTC)
CSV = (
    "ts,value\n" + "".join(f"{(HOUR0 + timedelta(hours=h)).isoformat()},{h % 7}\n" for h in range(24))
).encode()


def digest(token: str) -> str:
    """What a failing assertion may show of a token."""
    return hashlib.sha256(token.encode()).hexdigest()[:12]


def bearer(app: Any, token: str, **headers: str) -> AsyncClient:
    """A client that is no browser: no cookies, the token on every request."""
    sent = CSRF | {"Authorization": f"Bearer {token}"} | headers
    return AsyncClient(transport=ASGITransport(app=app), base_url=PUBLIC, headers=sent)


async def person(env: Any, method: str = "passkey", email: str = ADMIN) -> AsyncClient:
    """A signed-in browser; the admin with a fresh passkey unless told otherwise."""
    client = browser(env.app)
    done = await sign_in(env, client, method, email=email)
    assert done.status_code == 302, done.text
    return client


async def account(c: AsyncClient, name: str = "nightly export", role: str = "editor") -> str:
    r = await c.post("/api/service-accounts", json={"name": name, "role": role})
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def issue(c: AsyncClient, account_id: str, **body: Any) -> dict[str, Any]:
    """Issue a token; the returned object holds it under `token`."""
    r = await c.post(f"/api/service-accounts/{account_id}/tokens", json={"name": "job"} | body)
    assert r.status_code == 201, r.status_code
    return dict(r.json())


async def issued(
    env: Any, role: str = "editor", token_role: str | None = None
) -> tuple[AsyncClient, str, dict]:
    """The admin's browser, a new account's id and a token of it."""
    admin = await person(env)
    account_id = await account(admin, role=role)
    body = {} if token_role is None else {"role": token_role}
    return admin, account_id, await issue(admin, account_id, **body)


async def upload(c: AsyncClient, series: str = "meter", **headers: str) -> Any:
    """The write of these tests: an upload, which an editor may make and a viewer may not."""
    return await c.post(
        "/api/runs", files={"file": ("f.csv", CSV, "text/csv")}, data={"series_id": series}, headers=headers
    )


async def run_ids(c: AsyncClient, **headers: str) -> list[str]:
    r = await c.get("/api/runs", headers=headers)
    assert r.status_code == 200, r.text
    return sorted(item["id"] for item in r.json()["items"])


def test_the_helpers_never_show_a_token():
    assert len(digest("tby_x")) == 12 and "tby" not in digest("tby_x")


# Behaviour 1, 4: authentication and the role


async def test_a_viewer_token_reads_and_an_editor_token_writes(env):
    admin = await person(env)
    viewer = await issue(admin, await account(admin, "reader", "viewer"))
    editor = await issue(admin, await account(admin, "writer", "editor"))
    assert api_tokens.well_formed(viewer["token"]) and viewer["token"][4:12] == viewer["prefix"]
    assert (viewer["role"], viewer["state"], editor["role"]) == ("viewer", "active", "editor")
    async with bearer(env.app, viewer["token"]) as v, bearer(env.app, editor["token"]) as e:
        for client in (v, e):
            listed = await client.get("/api/datasets")
            assert listed.status_code == 200, listed.text
        refused = await upload(v)
        assert (refused.status_code, refused.json()) == (403, {"detail": "not allowed to write"})
        made = await upload(e)
        assert made.status_code == 202, made.text
        assert await run_ids(v) == [made.json()["id"]]
        # Managing is never a token's, whatever its role.
        for client in (v, e):
            r = await client.post("/api/alerts", json={})
            assert (r.status_code, r.json()) == (403, NOT_ALLOWED)
    await admin.aclose()


async def test_every_unusable_token_gets_the_same_401(env):
    """Malformed, unknown, expired, revoked, of a disabled and of a deleted account: one
    answer, with `WWW-Authenticate: Bearer`; the log says which. A disabled account's token
    works again when the account is enabled."""
    admin = await person(env)
    ids = {name: await account(admin, name) for name in ("expired", "revoked", "disabled", "deleted")}
    tokens = {name: await issue(admin, account_id) for name, account_id in ids.items()}
    for name in tokens:
        async with bearer(env.app, tokens[name]["token"]) as c:
            assert (await c.get("/api/datasets")).status_code == 200, name
    sql(
        env,
        "UPDATE api_tokens SET expires_at = now() - interval '1 second' WHERE id = :id",
        id=tokens["expired"]["id"],
    )
    assert (await admin.delete(f"/api/api-tokens/{tokens['revoked']['id']}")).status_code == 204
    r = await admin.patch(f"/api/service-accounts/{ids['disabled']}", json={"disabled": True})
    assert r.status_code == 200 and r.json()["disabled"] is True
    assert (await admin.delete(f"/api/service-accounts/{ids['deleted']}")).status_code == 204
    real = tokens["expired"]["token"]
    presented = {
        **{name: token["token"] for name, token in tokens.items()},
        "unknown": api_tokens.new_api_token(SECRET).token,
        "other_key": api_tokens.new_api_token("another-installs-secret").token,
        "malformed": "tby_not-a-token",
        "truncated": real[:-1],
        "session_shaped": "A" * 43,
        "empty": "",
    }
    answers = set()
    reasons = {}
    for name, token in presented.items():
        async with bearer(env.app, token) as c:
            with capture_logs() as logs:
                r = await c.get("/api/datasets")
            assert r.status_code == 401, name
            answers.add((r.status_code, r.text, r.headers["www-authenticate"]))
            [line] = [e for e in logs if e["event"] == "auth.rejected"]
            reasons[name] = line["reason"]
            # A mutation and a route closed to tokens answer the same: nothing is told apart.
            assert (await upload(c)).json() == INVALID, name
            assert (await c.get("/api/auth/me")).json() == INVALID, name
    assert answers == {(401, json.dumps(INVALID, separators=(",", ":")), "Bearer")}
    assert reasons == {
        "expired": "token_expired",
        "revoked": "token_revoked",
        "disabled": "token_disabled",
        "deleted": "token_unknown",
        "unknown": "token_unknown",
        "other_key": "token_unknown",
        "malformed": "token_malformed",
        "truncated": "token_malformed",
        "session_shaped": "token_malformed",
        "empty": "token_malformed",
    }
    # Enabled again, the account's token works on its next request.
    r = await admin.patch(f"/api/service-accounts/{ids['disabled']}", json={"disabled": False})
    assert r.status_code == 200
    async with bearer(env.app, tokens["disabled"]["token"]) as c:
        assert (await c.get("/api/datasets")).status_code == 200
    states = {
        t["id"]: t["state"]
        for name in ("expired", "revoked")
        for t in (await admin.get(f"/api/service-accounts/{ids[name]}/tokens")).json()["items"]
    }
    assert states == {tokens["expired"]["id"]: "expired", tokens["revoked"]["id"]: "revoked"}
    await admin.aclose()


async def test_only_the_hash_is_in_the_database(env):
    """After a token was issued and used, no column of any table holds it: every row of the
    schema is searched as text, for the token, its secret part and their bytes."""
    admin, account_id, made = await issued(env)
    token = made["token"]
    async with bearer(env.app, token) as c:
        assert (await c.get("/api/datasets")).status_code == 200
        assert (await upload(c)).status_code == 202
        assert (await c.post("/api/alerts", json={})).status_code == 403
    assert (await admin.delete(f"/api/api-tokens/{made['id']}")).status_code == 204
    secret_part = token[13:]
    needles = [token, secret_part, token.encode().hex(), secret_part.encode().hex()]
    tables = [row[0] for row in sql(env, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
    assert {"api_tokens", "service_accounts", "audit_events", "users", "rate_limits", "sessions"} <= set(
        tables
    )
    for table in tables:
        for needle in needles:
            found = sql(
                env,
                f'SELECT count(*) FROM "{table}" t WHERE position(:needle in t::text) > 0',
                needle=needle,
            )[0][0]
            assert found == 0, (table, needles.index(needle))
    # The search finds what is there: the prefix is, and so is the hash, in its one column.
    row = sql(env, "SELECT prefix, token_hash FROM api_tokens")[0]
    assert row[0] == made["prefix"] and bytes(row[1]) == api_tokens.api_token_hash(SECRET, token)
    assert (
        sql(env, "SELECT count(*) FROM api_tokens t WHERE position(:p in t::text) > 0", p=made["prefix"])[0][
            0
        ]
        == 1
    )
    await admin.aclose()


async def test_the_lower_of_account_role_and_token_role_decides(env):
    admin = await person(env)
    account_id = await account(admin, role="editor")
    full = await issue(admin, account_id)
    read_only = await issue(admin, account_id, role="viewer")
    assert (full["role"], read_only["role"]) == ("editor", "viewer")
    async with bearer(env.app, full["token"]) as e, bearer(env.app, read_only["token"]) as v:
        # A viewer token cannot mutate even while the account is an editor.
        assert (await upload(v)).status_code == 403
        assert (await upload(e)).status_code == 202
        # Lowering the account lowers its live editor token, on the next request.
        r = await admin.patch(f"/api/service-accounts/{account_id}", json={"role": "viewer"})
        assert r.status_code == 200 and r.json()["role"] == "viewer"
        again = await upload(e, "second")
        assert (again.status_code, again.json()) == (403, {"detail": "not allowed to write"})
        assert (await e.get("/api/datasets")).status_code == 200
        # Raised again, the editor token writes, and the viewer token still does not.
        await admin.patch(f"/api/service-accounts/{account_id}", json={"role": "editor"})
        assert (await upload(e, "second")).status_code == 202
        assert (await upload(v, "third")).status_code == 403
        # Without its membership row the account has no role, and so has its token.
        sql(env, "DELETE FROM workspace_memberships WHERE user_id = :u", u=account_id)
        assert (await e.get("/api/datasets")).status_code == 404
    await admin.aclose()


async def test_bearer_never_falls_back_to_the_cookie(env):
    admin, _, made = await issued(env, role="viewer")
    cookie = admin.cookies.get(SESSION_COOKIE)
    assert cookie
    # The session alone manages; with an unusable token beside it, the request is nobody's.
    assert (await admin.get("/api/service-accounts")).status_code == 200
    for bad in (api_tokens.new_api_token(SECRET).token, "nonsense", ""):
        r = await admin.get("/api/service-accounts", headers={"Authorization": f"Bearer {bad}"})
        assert (r.status_code, r.json()) == (401, INVALID)
        r = await admin.get("/api/auth/me", headers={"Authorization": f"Bearer {bad}"})
        assert (r.status_code, r.json()) == (401, INVALID)
    # With a usable token beside it, the request is the service account's, not the admin's.
    sent = {"Authorization": f"Bearer {made['token']}"}
    assert (await admin.get("/api/datasets", headers=sent)).status_code == 200
    for path in ("/api/service-accounts", "/api/auth/me", "/api/admin/members", "/api/workspaces"):
        r = await admin.get(path, headers=sent)
        assert (r.status_code, r.json()) == (403, NOT_ALLOWED), path
    r = await upload(admin, **sent)
    assert r.status_code == 403 and r.json() == {"detail": "not allowed to write"}
    # Another scheme is no token request: the cookie decides as before.
    r = await admin.get("/api/service-accounts", headers={"Authorization": "Basic dXNlcjpwYXNz"})
    assert r.status_code == 200
    # The session was neither touched nor ended by any of it.
    assert (await admin.get("/api/auth/me")).json()["user"]["email"] == ADMIN
    await admin.aclose()


# Behaviour 3: the workspace


async def test_a_token_reaches_its_workspace_only(env):
    admin = await person(env)
    sql(env, "INSERT INTO workspaces (id, org_id, name) VALUES (:id, :o, 'second')", id=WS2, o=DEFAULT_ORG_ID)
    theirs = await upload(admin, "theirs", **{"X-Tabayyun-Workspace": str(WS2)})
    assert theirs.status_code == 202, theirs.text
    token = (await issue(admin, await account(admin)))["token"]
    async with bearer(env.app, token) as c:
        mine = await upload(c, "mine")
        assert mine.status_code == 202, mine.text
        own = {"X-Tabayyun-Workspace": str(DEFAULT_WORKSPACE_ID)}
        assert await run_ids(c) == await run_ids(c, **own) == [mine.json()["id"]]
        for other in (str(WS2), str(uuid.uuid4())):
            there = {"X-Tabayyun-Workspace": other}
            for r in (await c.get("/api/runs", headers=there), await upload(c, "x", **there)):
                assert (r.status_code, r.json()) == (404, {"detail": "not found"}), other
        r = await c.get("/api/runs", headers={"X-Tabayyun-Workspace": "not-a-uuid"})
        assert (r.status_code, r.json()) == (400, {"detail": "invalid_workspace"})
        # An id of the other workspace is not found without the header either.
        assert (await c.get(f"/api/runs/{theirs.json()['id']}")).status_code == 404
        assert (await c.get(f"/api/runs/{mine.json()['id']}")).status_code == 200
        assert sql(env, "SELECT count(*) FROM runs WHERE workspace_id = :w", w=WS2)[0][0] == 1
    # The account is listed, and manageable, in its own workspace only.
    there = {"X-Tabayyun-Workspace": str(WS2)}
    assert (await admin.get("/api/service-accounts", headers=there)).json() == {"items": []}
    [listed] = (await admin.get("/api/service-accounts")).json()["items"]
    for method, path in (
        ("PATCH", f"/api/service-accounts/{listed['id']}"),
        ("GET", f"/api/service-accounts/{listed['id']}/tokens"),
        ("POST", f"/api/service-accounts/{listed['id']}/tokens"),
        ("DELETE", f"/api/service-accounts/{listed['id']}"),
    ):
        r = await admin.request(method, path, json={"name": "x"} if method != "GET" else None, headers=there)
        assert r.status_code == 404, (method, path)
    token_id = sql(env, "SELECT id FROM api_tokens")[0][0]
    assert (await admin.delete(f"/api/api-tokens/{token_id}", headers=there)).status_code == 404
    assert sql(env, "SELECT revoked_at FROM api_tokens")[0][0] is None
    await admin.aclose()


# Behaviour 5: what a token never opens

# The routes a token may reach, each within its role: every route authorised through
# `require()` with `read` (a viewer token and an editor token) or `write` (an editor token)
# that is not closed to tokens. A route that is not here answers a token 403
# `token_not_allowed`; adding a route to the app without adding it here, or here without
# `require()`, fails `test_the_walk_over_every_route`.
VIEWER_ROUTES = {
    # Spec 089: asset types are read like suites.
    ("GET", "/api/asset-types"),
    ("GET", "/api/asset-types/{type_id}"),
    ("GET", "/api/suites/{suite_id}/thresholds"),
    ("GET", "/api/alerts"),
    ("GET", "/api/alerts/channels"),
    ("GET", "/api/alerts/{rule_id}"),
    ("GET", "/api/alerts/{rule_id}/notifications"),
    ("GET", "/api/compare/chart"),
    ("GET", "/api/compare/scatter"),
    ("GET", "/api/corrections/presets"),
    ("GET", "/api/corrections/{correction_id}"),
    ("GET", "/api/datasets"),
    ("GET", "/api/datasets/{dataset_id}"),
    ("GET", "/api/findings"),
    ("GET", "/api/findings/assignees"),
    ("GET", "/api/findings/export"),
    ("GET", "/api/findings/groups"),
    ("GET", "/api/findings/{finding_id}"),
    ("GET", "/api/overview"),
    ("GET", "/api/publish-targets"),
    ("GET", "/api/publish-targets/{target_id}"),
    ("GET", "/api/repair-flows"),
    ("GET", "/api/repair-flows/{flow_id}"),
    ("GET", "/api/repair-flows/{flow_id}/runs"),
    ("GET", "/api/repair-flows/{flow_id}/runs/{run_id}"),
    ("GET", "/api/reports"),
    ("GET", "/api/reports/{report_id}"),
    ("GET", "/api/reports/{report_id}/issues"),
    ("GET", "/api/reports/{report_id}/issues/{issue_id}"),
    ("GET", "/api/reports/{report_id}/issues/{issue_id}/report.pdf"),
    ("GET", "/api/reports/{report_id}/issues/{issue_id}/series.csv"),
    ("GET", "/api/runs"),
    ("GET", "/api/runs/{run_id}"),
    ("GET", "/api/series"),
    ("GET", "/api/series-groups"),
    ("GET", "/api/series-groups/{group_id}"),
    ("GET", "/api/series-groups/{group_id}/estimated-share"),
    ("GET", "/api/series-groups/{group_id}/residual"),
    ("GET", "/api/series/units"),
    ("GET", "/api/series/{series_id}"),
    ("GET", "/api/series/{series_id}/baselines"),
    ("GET", "/api/series/{series_id}/chart"),
    ("GET", "/api/series/{series_id}/corrections"),
    ("GET", "/api/series/{series_id}/export"),
    ("GET", "/api/series/{series_id}/metrics"),
    # Spec 090: the operating modes of a window, read like the chart.
    ("GET", "/api/series/{series_id}/modes"),
    ("GET", "/api/series/{series_id}/profile"),
    ("GET", "/api/series/{series_id}/publications"),
    ("GET", "/api/series/{series_id}/scores"),
    ("GET", "/api/series/{series_id}/threshold-suggestions"),
    ("GET", "/api/sources"),
    ("GET", "/api/sources/{source_id}"),
    ("GET", "/api/sources/{source_id}/client-certificate"),
    ("GET", "/api/sources/{source_id}/fetches"),
    ("GET", "/api/sources/{source_id}/fetches/{fetch_id}"),
    ("GET", "/api/sources/{source_id}/files"),
    ("GET", "/api/suites"),
    ("GET", "/api/suites/presets"),
    ("GET", "/api/suites/{suite_id}"),
    ("GET", "/api/suites/{suite_id}/yaml"),
    ("GET", "/api/threshold-suggestions"),
}
EDITOR_ROUTES = {
    ("POST", "/api/datasets"),
    ("PATCH", "/api/datasets/{dataset_id}"),
    ("DELETE", "/api/datasets/{dataset_id}"),
    ("POST", "/api/findings/bulk"),
    ("PATCH", "/api/findings/{finding_id}"),
    ("POST", "/api/runs"),
    ("POST", "/api/series-groups"),
    ("PATCH", "/api/series-groups/{group_id}"),
    ("DELETE", "/api/series-groups/{group_id}"),
    ("PATCH", "/api/series/{series_id}"),
    ("POST", "/api/series/{series_id}/baselines"),
    ("POST", "/api/series/{series_id}/corrections"),
    ("POST", "/api/series/{series_id}/corrections/preview"),
    ("POST", "/api/sources/{source_id}/fetches"),
    ("POST", "/api/sources/{source_id}/ingest"),
    # Spec 089: asset types are changed like suites.
    ("POST", "/api/asset-types"),
    ("PATCH", "/api/asset-types/{type_id}"),
    ("DELETE", "/api/asset-types/{type_id}"),
    ("PUT", "/api/asset-types/{type_id}/series"),
    ("DELETE", "/api/asset-types/{type_id}/series"),
    ("POST", "/api/suites"),
    ("POST", "/api/suites/yaml"),
    ("PATCH", "/api/suites/{suite_id}"),
    ("DELETE", "/api/suites/{suite_id}"),
    ("POST", "/api/suites/{suite_id}/runs"),
    ("PUT", "/api/suites/{suite_id}/yaml"),
    ("POST", "/api/threshold-suggestions/{suggestion_id}/accept"),
    ("POST", "/api/threshold-suggestions/{suggestion_id}/dismiss"),
}
# Reads that are a POST because they carry a body: open to a viewer token like the GETs.
# Spec 093: the Explorer's query, which reads the cache and changes nothing.
VIEWER_QUERIES = {
    ("POST", "/api/explorer/query"),
}
ALLOWED = VIEWER_ROUTES | VIEWER_QUERIES | EDITOR_ROUTES
# Not routes of the api's own: the interactive docs (never in prod, spec 051), which hold no
# caller and no data. They answer anyone, with or without a token.
DOCS = {("GET", "/api/docs"), ("GET", "/api/openapi.json"), ("GET", "/docs/oauth2-redirect")}
# Routes authorised through `require()` that a token may still never pass, with the reason.
CLOSED_IN_REQUIRE = {
    # `manage`: administration is a person's (ADR-0034).
    **{
        route: "manage"
        for route in (
            ("POST", "/api/sources"),
            ("PATCH", "/api/sources/{source_id}"),
            ("PUT", "/api/sources/{source_id}/credentials"),
            ("DELETE", "/api/sources/{source_id}/credentials"),
            ("POST", "/api/alerts"),
            ("PATCH", "/api/alerts/{rule_id}"),
            ("DELETE", "/api/alerts/{rule_id}"),
            ("POST", "/api/alerts/{rule_id}/test"),
            ("POST", "/api/publish-targets"),
            ("PATCH", "/api/publish-targets/{target_id}"),
            ("DELETE", "/api/publish-targets/{target_id}"),
            ("GET", "/api/shares"),
            ("POST", "/api/shares"),
            ("GET", "/api/shares/subjects"),
            ("GET", "/api/shares/{share_id}"),
            ("PATCH", "/api/shares/{share_id}"),
            ("DELETE", "/api/shares/{share_id}"),
            ("POST", "/api/reports"),
            ("PATCH", "/api/reports/{report_id}"),
            ("DELETE", "/api/reports/{report_id}"),
            ("POST", "/api/reports/{report_id}/issues"),
            ("POST", "/api/repair-flows"),
            ("PATCH", "/api/repair-flows/{flow_id}"),
            ("DELETE", "/api/repair-flows/{flow_id}"),
            ("POST", "/api/repair-flows/{flow_id}/run"),
            ("GET", "/api/service-accounts"),
            ("POST", "/api/service-accounts"),
            ("PATCH", "/api/service-accounts/{account_id}"),
            ("DELETE", "/api/service-accounts/{account_id}"),
            ("GET", "/api/service-accounts/{account_id}/tokens"),
            ("POST", "/api/service-accounts/{account_id}/tokens"),
            ("DELETE", "/api/api-tokens/{token_id}"),
            # Spec 088: the keys of embedded charts.
            ("GET", "/api/embed-keys"),
            ("POST", "/api/embed-keys"),
            ("PATCH", "/api/embed-keys/{key_id}"),
            ("DELETE", "/api/embed-keys/{key_id}"),
        )
    },
    # Editor and viewer routes closed by the route itself.
    ("POST", "/api/sources/{source_id}/series"): "widens what is read from the source's system",
    ("POST", "/api/sources/{source_id}/check"): "probes the source's connection",
    ("POST", "/api/sources/{source_id}/search"): "browses the source's system",
    ("POST", "/api/sources/{source_id}/metadata"): "imports from the source's system",
    ("POST", "/api/series/{series_id}/publish"): "writes to a target outside the workspace",
    ("POST", "/api/corrections/{correction_id}/approve"): "a person's decision; publishes to targets",
    ("POST", "/api/corrections/{correction_id}/reject"): "a person's decision",
    ("GET", "/api/finding-filters"): "the caller's own saved filters",
    ("POST", "/api/finding-filters"): "the caller's own saved filters",
    ("DELETE", "/api/finding-filters/{filter_id}"): "the caller's own saved filters",
}


def _routes(app: Any) -> list[tuple[str, str, Any]]:
    """Every route of the app as `(method, path, route)`; HEAD comes with GET."""
    found = []
    for context in iter_route_contexts(app.routes):
        for method in sorted((context.methods or set()) - {"HEAD"}):
            found.append((method, str(context.path), context.original_route))
    return found


def _fill(path: str) -> str:
    """Every `{id}` placeholder replaced by a random id."""
    while "{" in path:
        path = path[: path.index("{")] + str(uuid.uuid4()) + path[path.index("}") + 1 :]
    return path


def test_the_allow_list_is_the_routes_open_to_tokens():
    """The list above against the app, without a database: the routes a token may reach are
    exactly those whose dependencies hold a `require()` it may pass; every other route of
    the api either has a `require()` that refuses tokens, listed with its reason, or none."""
    app = create_app(app_settings("postgresql+psycopg://u:p@localhost/x"))
    routes = _routes(app)
    assert len(routes) == len({(m, p) for m, p, _ in routes}) and len(routes) > 150
    opened = {(m, p) for m, p, route in routes if route_open_to_tokens(route)}
    assert opened == ALLOWED
    assert not VIEWER_ROUTES & EDITOR_ROUTES and not VIEWER_QUERIES & EDITOR_ROUTES
    assert {m for m, _ in VIEWER_ROUTES} == {"GET"} and "GET" not in {m for m, _ in EDITOR_ROUTES}
    not_api = {(m, p) for m, p, route in routes if not isinstance(route, APIRoute)}
    assert not_api == DOCS
    with_require = {
        (m, p)
        for m, p, route in routes
        if isinstance(route, APIRoute) and "tabayyun_open_to_tokens" in _dependency_marks(route.dependant)
    }
    assert with_require - ALLOWED == set(CLOSED_IN_REQUIRE)
    # Nothing under the admin API, the login, the two doors of a share or the caller's own
    # things is open, whatever is added there.
    for prefix in (
        "/api/admin",
        "/api/auth",
        "/api/share/",
        "/api/shared",
        "/api/workspaces",
        "/api/shares",
        "/api/embed",
    ):
        assert not [p for _, p in ALLOWED if p.startswith(prefix)], prefix
    # The frame of an embedded chart (spec 088) has no `require()` at all: its reader is the
    # token in its query, and a request with an API token never reaches it.
    assert ("GET", "/api/embed/frame") in {(m, p) for m, p, _ in routes} - with_require


def _dependency_marks(dependant: Any) -> set[str]:
    marks: set[str] = set()
    for sub in dependant.dependencies:
        marks |= (
            {name for name in vars(sub.call) if name.startswith("tabayyun_")}
            if hasattr(sub.call, "__dict__")
            else set()
        )
        marks |= _dependency_marks(sub)
    return marks


async def test_the_walk_over_every_route(env):
    """Every route of the app, called with a valid editor token: a route on the allowed list
    is let through to its own answer; every other answers 403 `token_not_allowed` (the docs
    aside, which are nobody's). The same walk with an unusable token is 401 everywhere."""
    admin, _, made = await issued(env)
    counts = {"allowed": 0, "refused": 0, "docs": 0}
    # The unusable token walks an app without the failure limit, which would stop it at 30.
    unlimited = env.make(rate_limits=False)
    async with bearer(env.app, made["token"]) as c, bearer(unlimited, "tby_unusable") as bad:
        for method, path, _ in _routes(env.app):
            body = {} if method in {"POST", "PUT", "PATCH"} else None
            r = await c.request(method, _fill(path), json=body)
            where = (method, path, r.status_code)
            if (method, path) in DOCS:
                counts["docs"] += 1
                assert r.status_code == 200, where
                continue
            unusable = await bad.request(method, _fill(path), json=body)
            assert (unusable.status_code, unusable.json()) == (401, INVALID), where
            if (method, path) in ALLOWED:
                counts["allowed"] += 1
                # Its own answer: found or not, valid or not, never a refusal of the caller.
                assert r.status_code in {200, 201, 202, 204, 400, 404, 409, 422}, where
            else:
                counts["refused"] += 1
                assert (r.status_code, r.json()) == (403, NOT_ALLOWED), where
    # Spec 088 added five: the four routes of the embed keys and the frame. Spec 094 added
    # three: the access review and its two attestation routes, none of them open to a token.
    # Spec 095 added two, closed to a token as well: the licence's state and the admin's view.
    assert counts == {"allowed": len(ALLOWED), "refused": 116, "docs": 3}
    # Nothing the walk was refused changed anything: no account, token, member or share.
    assert sql(env, "SELECT count(*) FROM service_accounts")[0][0] == 1
    assert sql(env, "SELECT count(*) FROM api_tokens WHERE revoked_at IS NULL")[0][0] == 1
    assert sql(env, "SELECT count(*) FROM shares")[0][0] == 0
    assert sql(env, "SELECT count(*) FROM embed_keys")[0][0] == 0
    await admin.aclose()


async def test_a_route_added_without_require_is_closed_to_tokens(env):
    """The default: a route that establishes its caller any other way, or not at all, refuses
    a token without anyone having listed it."""
    admin, _, made = await issued(env)
    app = env.make()

    @app.get("/api/new-thing")
    async def new_thing(principal: Annotated[Principal, Depends(get_principal)]) -> dict[str, str]:
        return {"user": str(principal.user_id)}

    @app.get("/api/new-open-thing")
    async def new_open_thing() -> dict[str, bool]:
        return {"ok": True}

    async with bearer(app, made["token"]) as c, browser(app) as anonymous:
        for path in ("/api/new-thing", "/api/new-open-thing", "/api/version", "/healthz"):
            r = await c.get(path)
            assert (r.status_code, r.json()) == (403, NOT_ALLOWED), path
        # Without a token the same routes answer as they did.
        assert (await anonymous.get("/api/new-open-thing")).json() == {"ok": True}
        assert (await anonymous.get("/api/version")).status_code == 200
        assert (await anonymous.get("/healthz")).status_code == 200
        assert (await anonymous.get("/api/new-thing")).status_code == 401
    await admin.aclose()


# Behaviour 6: CSRF


async def test_the_csrf_guard_is_unchanged_for_a_token(env):
    admin, _, made = await issued(env)
    plain = AsyncClient(
        transport=ASGITransport(app=env.app),
        base_url=PUBLIC,
        headers={"Authorization": f"Bearer {made['token']}"},
    )
    async with plain as c:
        assert (await c.get("/api/datasets")).status_code == 200
        r = await upload(c)
        assert (r.status_code, r.json()) == (403, {"detail": "csrf"})
        assert (await upload(c, **CSRF)).status_code == 202
    await admin.aclose()


# Behaviour 7: use, log and audit


async def test_last_used_is_written_at_most_once_in_five_minutes(env):
    admin, account_id, made = await issued(env)
    used = "SELECT last_used_at FROM api_tokens"
    assert sql(env, used)[0][0] is None
    async with bearer(env.app, made["token"]) as c:
        assert (await c.get("/api/datasets")).status_code == 200
        first = sql(env, used)[0][0]
        assert first is not None
        for _ in range(3):
            assert (await c.get("/api/datasets")).status_code == 200
        assert sql(env, used)[0][0] == first
        sql(env, "UPDATE api_tokens SET last_used_at = now() - interval '4 minutes 50 seconds'")
        earlier = sql(env, used)[0][0]
        assert (await c.get("/api/datasets")).status_code == 200
        assert sql(env, used)[0][0] == earlier
        sql(env, "UPDATE api_tokens SET last_used_at = now() - interval '5 minutes 1 second'")
        earlier = sql(env, used)[0][0]
        assert (await c.get("/api/datasets")).status_code == 200
        assert sql(env, used)[0][0] > earlier + timedelta(minutes=4)
        # A refused request of a valid token is a use; an unusable token is none.
        sql(env, "UPDATE api_tokens SET last_used_at = NULL")
        assert (await c.get("/api/auth/me")).status_code == 403
        assert sql(env, used)[0][0] is not None
    [listed] = (await admin.get(f"/api/service-accounts/{account_id}/tokens")).json()["items"]
    assert listed["last_used_at"] is not None and "token" not in listed
    sql(env, "UPDATE api_tokens SET last_used_at = NULL, revoked_at = now()")
    async with bearer(env.app, made["token"]) as c:
        assert (await c.get("/api/datasets")).status_code == 401
    assert sql(env, used)[0][0] is None
    await admin.aclose()


async def test_what_a_token_did_names_the_account_and_the_token(env, tmp_path):
    """An audit event of a token's request has the service account as its actor and the
    token's id in its details; a refusal is recorded the same way; the admin's own events
    name no token."""
    admin, account_id, made = await issued(env)
    # Inline jobs: the upload's series is there when the request returns.
    inline = env.make(inline_jobs=True, cache_url=str(tmp_path))
    async with bearer(inline, made["token"]) as c:
        assert (await upload(c)).status_code == 202
        series = (await c.get("/api/series")).json()["items"][0]["id"]
        dataset = await c.post(
            "/api/datasets", json={"name": "d", "series_ids": [series], "window": {"last": "7d"}}
        )
        assert dataset.status_code == 201, dataset.text
        suite = await c.post("/api/suites", json={"name": "nightly", "dataset_id": dataset.json()["id"]})
        assert suite.status_code == 201, suite.text
        assert (await c.get("/api/admin/members")).status_code == 403
    events = {
        row.action: row
        for row in sql(env, "SELECT action, actor_user_id, details FROM audit_events ORDER BY created_at")
    }
    assert {"service_account.created", "api_token.created", "suite.created", "auth.refused"} <= set(events)
    for action in ("suite.created", "auth.refused"):
        assert str(events[action].actor_user_id) == account_id, action
        assert events[action].details["token_id"] == made["id"], action
    assert events["auth.refused"].details["reason"] == "token_not_allowed"
    assert events["auth.refused"].details["required"] == "a signed-in person"
    for action in ("service_account.created", "api_token.created"):
        assert "token_id" not in events[action].details, action
    assert events["api_token.created"].details["prefix"] == made["prefix"]
    # The admin reads the log: the service account is the actor, as a service account.
    page = (await admin.get("/api/admin/audit", params={"action": "suite."})).json()
    [event] = page["items"]
    assert event["actor"] == {
        "user_id": account_id,
        "email": "",
        "display_name": "nightly export",
        "kind": "service",
    }
    # What it created keeps naming it after the account is deleted.
    assert (await admin.delete(f"/api/service-accounts/{account_id}")).status_code == 204
    page = (await admin.get("/api/admin/audit", params={"action": "suite."})).json()
    assert page["items"][0]["actor"]["display_name"] == "nightly export"
    assert sql(env, "SELECT kind, disabled_at IS NOT NULL FROM users WHERE id = :u", u=account_id) == [
        ("service", True)
    ]
    await admin.aclose()


@pytest.mark.parametrize("fmt", ["json", "console"])
async def test_no_log_line_holds_the_token(env, fmt, capsys):
    """Issuing a token, using it, being refused with it and presenting it when it is revoked:
    the lines name the token's id beside the user, and never the token (both formats)."""
    with configured(fmt):
        app = env.make(log_format=fmt)
        admin = browser(app)
        assert (await sign_in(env, admin, "passkey")).status_code == 302
        capsys.readouterr()
        made = await issue(admin, await account(admin))
        token = made["token"]
        async with bearer(app, token) as c:
            assert (await c.get("/api/datasets")).status_code == 200
            assert (await upload(c)).status_code == 202
            assert (await c.get("/api/auth/me")).status_code == 403
            assert (await c.get("/api/nothing-here")).status_code == 404
            assert (await c.delete(f"/api/api-tokens/{made['id']}")).status_code == 403
            assert (await admin.delete(f"/api/api-tokens/{made['id']}")).status_code == 204
            assert (await c.get("/api/datasets")).status_code == 401
        async with bearer(app, token[:-1]) as c:
            assert (await c.get("/api/datasets")).status_code == 401
        out = capsys.readouterr().out
        await admin.aclose()
    secret_part = token[13:]
    for needle in (token, secret_part, token[:-1], "Bearer", "authorization"):
        assert needle not in out, digest(needle)
    assert out.count("http.request") >= 9 and "auth.refused" in out and "token_revoked" in out
    assert made["id"] in out
    if fmt == "json":
        lines = [json.loads(line) for line in out.splitlines()]
        by_token = [line for line in lines if line.get("token_id") == made["id"]]
        used = [line for line in by_token if line["event"] == "http.request"]
        # Every request the token authenticated carries its id and the account's on its line.
        assert [line["status"] for line in used] == [200, 202, 403, 403]
        assert len({line["user_id"] for line in used}) == 1
        rejected = [line for line in lines if line["event"] == "auth.rejected"]
        assert [line["reason"] for line in rejected] == ["token_revoked", "token_malformed"]
        assert rejected[0]["token_id"] == made["id"] and rejected[1]["token_id"] is None
        # The admin's own requests carry no token id, also the ones after a token's.
        own = [
            line
            for line in lines
            if line["event"] == "http.request" and line["path"].startswith("/api/api-tokens")
        ]
        assert [("token_id" in line, line["status"]) for line in own] == [(True, 403), (False, 204)]
        keys = {key for line in lines for key in line}
        assert not keys & {"headers", "authorization", "token", "cookie", "body"}


async def test_an_error_behind_a_token_does_not_show_it(env):
    """A 500 on a request with a token: neither the answer nor the logged error holds it."""
    admin, _, made = await issued(env)
    app = env.make()

    @app.get("/api/datasets-broken")
    async def broken(principal: Annotated[Principal, Depends(get_principal)]) -> None:
        raise RuntimeError("boom")

    token = made["token"]
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    headers = CSRF | {"Authorization": f"Bearer {token}"}
    async with AsyncClient(transport=transport, base_url=PUBLIC, headers=headers) as c:
        with capture_logs() as logs:
            # Not on the allowed list: refused before it can fail.
            assert (await c.get("/api/datasets-broken")).status_code == 403
            # The lookup itself failing is a 500 without the token.
            original = app.state.session_factory
            app.state.session_factory = _broken_factory
            try:
                r = await c.get("/api/datasets")
            finally:
                app.state.session_factory = original
    assert r.status_code == 500 and token not in r.text and token[13:] not in r.text
    assert token not in str(logs) and token[13:] not in str(logs)
    await admin.aclose()


def _broken_factory() -> Any:
    raise RuntimeError("no database")


# Behaviour 8: guessing


async def test_failed_authentications_are_limited_per_address(env):
    admin, _, made = await issued(env)
    clock = Clock()
    app = clocked(env.make(), clock)
    guesses = [api_tokens.new_api_token(SECRET).token for _ in range(31)]
    async with bearer(app, made["token"]) as good:
        for guess in guesses[:30]:
            async with bearer(app, guess) as c:
                r = await c.get("/api/datasets")
                assert (r.status_code, r.json()) == (401, INVALID)
        # Thirty failures of the minute are answered, and a usable token still passes.
        assert (await good.get("/api/datasets")).status_code == 200
        # The next failure takes the address over the limit: it is refused, and so is every
        # request of the address after it, the usable token included.
        async with bearer(app, guesses[30]) as c:
            r = await c.get("/api/datasets")
            assert (r.status_code, r.json()) == (429, {"detail": "rate_limited"})
            assert int(r.headers["retry-after"]) == 30
        r = await good.get("/api/datasets")
        assert (r.status_code, r.json()) == (429, {"detail": "rate_limited"})
        # Another address is not held by it, and the next minute is a new window.
        r = await good.get("/api/datasets", headers={"X-Real-IP": "203.0.113.9"})
        assert r.status_code == 200
        clock.now = T0 + timedelta(seconds=30)
        assert (await good.get("/api/datasets")).status_code == 200
    assert (
        sql(env, "SELECT hits FROM rate_limits WHERE bucket = 'auth.token' ORDER BY window_start")[0][0] == 31
    )
    # Successful requests count nothing.
    assert sql(env, "SELECT count(*) FROM rate_limits WHERE bucket = 'auth.token'")[0][0] == 1
    off = clocked(env.make(rate_limits=False))
    for guess in guesses:
        async with bearer(off, guess) as c:
            assert (await c.get("/api/datasets")).status_code == 401
    await admin.aclose()


# The management API


async def test_the_management_api(env):
    """Accounts and tokens through the API: the shapes, every error code, the audit events."""
    admin = await person(env)
    assert (await admin.get("/api/service-accounts")).json() == {"items": []}
    r = await admin.post("/api/service-accounts", json={"name": "  nightly   export ", "role": "viewer"})
    assert r.status_code == 201
    created = r.json()
    assert set(created) == {"id", "name", "role", "disabled", "created_at", "tokens"}
    assert (created["name"], created["role"], created["disabled"], created["tokens"]) == (
        "nightly export",
        "viewer",
        False,
        0,
    )
    account_id = created["id"]

    async def refused(method: str, path: str, body: dict[str, Any], code: str, status: int = 422) -> None:
        r = await admin.request(method, path, json=body)
        assert (r.status_code, r.json()) == (status, {"detail": code}), (method, path, body)

    accounts, tokens = "/api/service-accounts", f"/api/service-accounts/{account_id}/tokens"
    await refused("POST", accounts, {"name": "nightly export", "role": "viewer"}, "name_taken")
    await refused("POST", accounts, {"name": "   ", "role": "viewer"}, "invalid_name")
    await refused("POST", accounts, {"name": "x" * 101, "role": "viewer"}, "invalid_name")
    for role in ("admin", "owner", ""):
        await refused("POST", accounts, {"name": "other", "role": role}, "invalid_role")
        await refused("PATCH", f"{accounts}/{account_id}", {"role": role}, "invalid_role")
        await refused("POST", tokens, {"name": "t", "role": role}, "invalid_role")
    await refused("POST", tokens, {"name": "t", "role": "editor"}, "role_above_account")
    for days in (0, -3, 367):
        await refused("POST", tokens, {"name": "t", "expires_in_days": days}, "invalid_expiry")
    await refused("POST", tokens, {"name": " "}, "invalid_name")
    for path in (f"{accounts}/{uuid.uuid4()}", f"{accounts}/not-an-id"):
        await refused("PATCH", path, {"name": "x"}, "not found", 404)
        await refused("POST", f"{path}/tokens", {"name": "x"}, "not found", 404)
        assert (await admin.get(f"{path}/tokens")).status_code == 404
        assert (await admin.delete(path)).status_code == 404
    assert (await admin.delete(f"/api/api-tokens/{uuid.uuid4()}")).status_code == 404
    assert (await admin.delete("/api/api-tokens/not-an-id")).status_code == 404

    # A token: the default life, the account's role; the object without the token is listed.
    made = await issue(admin, account_id, name="  export   job ")
    assert set(made) == {
        "id", "name", "role", "prefix", "expires_at", "created_at",
        "last_used_at", "revoked_at", "state", "token",
    }  # fmt: skip
    assert (made["name"], made["role"], made["state"], made["last_used_at"], made["revoked_at"]) == (
        "export job", "viewer", "active", None, None,
    )  # fmt: skip
    life = sql(env, "SELECT expires_at - created_at FROM api_tokens")[0][0]
    assert timedelta(days=90) - timedelta(seconds=5) <= life <= timedelta(days=90)
    longest = await issue(admin, account_id, expires_in_days=366)
    shortest = await issue(admin, account_id, expires_in_days=1)
    listed = (await admin.get(tokens)).json()["items"]
    assert [t["id"] for t in listed] == [shortest["id"], longest["id"], made["id"]]
    assert all("token" not in t and "token_hash" not in t for t in listed)
    assert listed[2] == {k: v for k, v in made.items() if k != "token"}
    assert (await admin.get(accounts)).json()["items"][0]["tokens"] == 3

    # Rename, role and disabling; a disabled account issues nothing; revoking twice is quiet.
    r = await admin.patch(
        f"{accounts}/{account_id}", json={"name": "export", "role": "editor", "disabled": True}
    )
    assert (r.json()["name"], r.json()["role"], r.json()["disabled"]) == ("export", "editor", True)
    assert sql(env, "SELECT display_name FROM users WHERE id = :u", u=account_id) == [("export",)]
    await refused("POST", tokens, {"name": "t"}, "account_disabled")
    assert (await admin.patch(f"{accounts}/{account_id}", json={"disabled": True})).status_code == 200
    assert (await admin.patch(f"{accounts}/{account_id}", json={"disabled": False})).status_code == 200
    second = await account(admin, "second", "viewer")
    await refused("PATCH", f"{accounts}/{second}", {"name": "export"}, "name_taken")
    assert (await admin.patch(f"{accounts}/{second}", json={"name": "second"})).status_code == 200
    for _ in range(2):
        assert (await admin.delete(f"/api/api-tokens/{shortest['id']}")).status_code == 204
    assert (await admin.get(accounts)).json()["items"][0]["tokens"] == 2
    assert (await admin.delete(f"{accounts}/{second}")).status_code == 204
    assert (await admin.delete(f"{accounts}/{second}")).status_code == 404

    rows = sql(
        env,
        "SELECT action, target_type, target_id, workspace_id, details FROM audit_events "
        "ORDER BY created_at, id",
    )
    mine = [row for row in rows if row.action.startswith(("service_account.", "api_token."))]
    assert [row.action for row in mine] == [
        "service_account.created",
        "api_token.created",
        "api_token.created",
        "api_token.created",
        "service_account.updated",
        "service_account.updated",
        "service_account.created",
        "api_token.revoked",
        "service_account.deleted",
    ]
    assert all(row.workspace_id == DEFAULT_WORKSPACE_ID for row in mine)
    assert mine[0].details == {"name": "nightly export", "role": "viewer"}
    assert (mine[1].target_type, mine[1].target_id) == ("api_token", made["id"])
    assert mine[1].details == {
        "account": "nightly export",
        "account_id": account_id,
        "name": "export job",
        "role": "viewer",
        "prefix": made["prefix"],
        "expires_at": mine[1].details["expires_at"],
    }
    assert mine[4].details == {
        "name": {"before": "nightly export", "after": "export"},
        "role": {"before": "viewer", "after": "editor"},
        "disabled": {"before": False, "after": True},
    }
    assert mine[5].details == {"name": "export", "disabled": {"before": True, "after": False}}
    assert mine[7].details == {
        "account": "export",
        "account_id": account_id,
        "name": "job",
        "prefix": shortest["prefix"],
    }
    assert mine[8].details == {"name": "second", "tokens": 0}
    for token in (made, longest, shortest):
        secret_part = token["token"][13:]
        assert secret_part not in str(rows) and token["token"] not in str(rows), digest(token["token"])
    await admin.aclose()


async def test_the_limits_of_accounts_and_tokens(env):
    admin = await person(env)
    account_id = await account(admin, "first")
    for _ in range(20):
        await issue(admin, account_id)
    r = await admin.post(f"/api/service-accounts/{account_id}/tokens", json={"name": "one too many"})
    assert (r.status_code, r.json()) == (422, {"detail": "too_many"})
    # A revoked token makes room; an expired one does not (it is not revoked).
    token_id = sql(env, "SELECT id FROM api_tokens LIMIT 1")[0][0]
    sql(env, "UPDATE api_tokens SET expires_at = now() - interval '1 day' WHERE id <> :id", id=token_id)
    r = await admin.post(f"/api/service-accounts/{account_id}/tokens", json={"name": "one too many"})
    assert r.status_code == 422
    assert (await admin.delete(f"/api/api-tokens/{token_id}")).status_code == 204
    await issue(admin, account_id)
    # An expired token can be revoked as well, and then makes room like any other.
    r = await admin.post(f"/api/service-accounts/{account_id}/tokens", json={"name": "one too many"})
    assert r.status_code == 422
    expired = sql(env, "SELECT id FROM api_tokens WHERE expires_at < now() AND revoked_at IS NULL LIMIT 1")
    assert (await admin.delete(f"/api/api-tokens/{expired[0][0]}")).status_code == 204
    await issue(admin, account_id)
    # Fifty accounts in a workspace; the 49 others are made by the owner, as the API would.
    for n in range(49):
        sql(
            env,
            "INSERT INTO service_accounts (user_id, org_id, workspace_id, name) "
            "VALUES (gen_random_uuid(), :o, :w, :n)",
            o=DEFAULT_ORG_ID,
            w=DEFAULT_WORKSPACE_ID,
            n=f"account {n}",
        )
    r = await admin.post("/api/service-accounts", json={"name": "fifty-first", "role": "viewer"})
    assert (r.status_code, r.json()) == (422, {"detail": "too_many"})
    assert len((await admin.get("/api/service-accounts")).json()["items"]) == 50
    await admin.aclose()


async def test_who_may_manage(env):
    """A workspace admin with a fresh passkey manages; a session without one is asked for it
    on every change; a viewer, an editor and a member without a role cannot; nobody without
    a session can; a token cannot, whatever its role."""
    admin = await person(env)
    account_id = await account(admin)
    made = await issue(admin, account_id)
    changes = [
        ("POST", "/api/service-accounts", {"name": "x", "role": "viewer"}),
        ("PATCH", f"/api/service-accounts/{account_id}", {"disabled": True}),
        ("DELETE", f"/api/service-accounts/{account_id}", None),
        ("POST", f"/api/service-accounts/{account_id}/tokens", {"name": "x"}),
        ("DELETE", f"/api/api-tokens/{made['id']}", None),
    ]
    reads = [
        ("GET", "/api/service-accounts", None),
        ("GET", f"/api/service-accounts/{account_id}/tokens", None),
    ]
    async with browser(env.app) as anonymous:
        for method, path, body in changes + reads:
            r = await anonymous.request(method, path, json=body)
            assert (r.status_code, r.json()) == (401, {"detail": "not_authenticated"}), (method, path)
    # The owner signed in with Google, or with a passkey older than the freshness window.
    google = await person(env, "google")
    stale = await person(env, "passkey")
    sql(
        env,
        "UPDATE sessions SET created_at = now() - interval '13 hours' WHERE id = "
        "(SELECT id FROM sessions WHERE sign_in_method = 'passkey' ORDER BY created_at DESC LIMIT 1)",
    )
    for client in (google, stale):
        for method, path, body in changes:
            r = await client.request(method, path, json=body)
            assert (r.status_code, r.json()) == (403, {"detail": "second-factor-required"}), (method, path)
        for method, path, _ in reads:
            assert (await client.request(method, path)).status_code == 200, path
    # A member: first without any role in the workspace (404), then viewer, then editor (403).
    member = await person(env, "passkey", OTHER)
    sql(
        env,
        "INSERT INTO org_memberships (org_id, user_id, role) "
        "SELECT :o, id, 'member' FROM users WHERE email = :e",
        o=DEFAULT_ORG_ID,
        e=OTHER,
    )
    await member.aclose()
    member = await person(env, "passkey", OTHER)
    for method, path, body in changes + reads:
        assert (await member.request(method, path, json=body)).status_code == 404, (method, path)
    for role in ("viewer", "editor"):
        sql(
            env,
            "DELETE FROM workspace_memberships WHERE user_id = (SELECT id FROM users WHERE email = :e)",
            e=OTHER,
        )
        sql(
            env,
            "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
            "SELECT :o, :w, id, :r FROM users WHERE email = :e",
            o=DEFAULT_ORG_ID, w=DEFAULT_WORKSPACE_ID, r=role, e=OTHER,
        )  # fmt: skip
        for method, path, body in changes + reads:
            r = await member.request(method, path, json=body)
            assert (r.status_code, r.json()) == (403, {"detail": "not allowed to manage"}), (
                role,
                method,
                path,
            )
    # A workspace admin who is no org admin manages.
    sql(
        env,
        "UPDATE workspace_memberships SET role = 'admin' "
        "WHERE user_id = (SELECT id FROM users WHERE email = :e)",
        e=OTHER,
    )
    assert (await member.get("/api/service-accounts")).status_code == 200
    assert (
        await member.post("/api/service-accounts", json={"name": "theirs", "role": "viewer"})
    ).status_code == 201
    # A token, of either role.
    viewer = await issue(admin, account_id, role="viewer")
    for token in (made["token"], viewer["token"]):
        async with bearer(env.app, token) as c:
            for method, path, body in changes + reads:
                r = await c.request(method, path, json=body)
                assert (r.status_code, r.json()) == (403, NOT_ALLOWED), (method, path)
    # Nothing of the refused changes happened.
    assert sql(env, "SELECT count(*) FROM service_accounts WHERE disabled_at IS NULL")[0][0] == 2
    assert sql(env, "SELECT count(*) FROM api_tokens WHERE revoked_at IS NULL")[0][0] == 2
    for client in (admin, google, stale, member):
        await client.aclose()


# Behaviour 10: a service user is no person


async def test_a_service_user_is_no_person(env):
    """It is in no list of people (org members, assignees, share recipients), is shown in the
    workspace's access list as a service account, cannot be given what is a person's, and
    its workspace role is changed only through its account."""
    admin = await person(env)
    account_id = await account(admin, "nightly export", "editor")
    made = await issue(admin, account_id)
    assert sql(env, "SELECT kind, email FROM users WHERE id = :u", u=account_id) == [("service", None)]
    assert sql(env, "SELECT role FROM org_memberships WHERE user_id = :u", u=account_id) == [("member",)]
    members = (await admin.get("/api/admin/members")).json()["items"]
    assert account_id not in {m["user_id"] for m in members} and len(members) == 1
    assert (await admin.get("/api/admin/members", params={"q": "nightly"})).json()["items"] == []
    assignees = (await admin.get("/api/findings/assignees")).json()
    assert account_id not in json.dumps(assignees)
    subjects = (await admin.get("/api/shares/subjects", params={"q": "nightly"})).json()
    assert subjects["users"] == []
    access = (await admin.get(f"/api/admin/workspaces/{DEFAULT_WORKSPACE_ID}/access")).json()
    [listed] = [m for m in access["members"] if m["user_id"] == account_id]
    assert (listed["kind"], listed["email"], listed["display_name"], listed["role"]) == (
        "service",
        "",
        "nightly export",
        "editor",
    )
    # Nothing of a person's can be given to it.
    team = (await admin.post("/api/admin/teams", json={"name": "ops"})).json()["id"]
    refusals = [
        ("PATCH", f"/api/admin/members/{account_id}", {"role": "admin"}, 404),
        ("DELETE", f"/api/admin/members/{account_id}", None, 404),
        ("PUT", f"/api/admin/teams/{team}/members/{account_id}", None, 404),
        ("PUT", f"/api/admin/workspaces/{DEFAULT_WORKSPACE_ID}/members/{account_id}", {"role": "admin"}, 422),
        ("DELETE", f"/api/admin/workspaces/{DEFAULT_WORKSPACE_ID}/members/{account_id}", None, 422),
    ]
    for method, path, body, status in refusals:
        r = await admin.request(method, path, json=body)
        assert r.status_code == status, (method, path, r.text)
    r = await admin.post(
        "/api/shares",
        json={"resource": {"type": "overview"}, "subject": {"type": "user", "id": account_id}},
    )
    assert r.status_code in {404, 422} and sql(env, "SELECT count(*) FROM shares")[0][0] == 0, r.text
    assert sql(env, "SELECT role FROM workspace_memberships WHERE user_id = :u", u=account_id) == [
        ("editor",)
    ]
    # A finding is not assigned to it, by a person or by its own token.
    body = {"ids": [str(uuid.uuid4())], "change": {"assignee_id": account_id}}
    for client in (admin, bearer(env.app, made["token"])):
        r = await client.post("/api/findings/bulk", json=body)
        assert r.status_code == 422 and "assignee_id" in r.text, r.text
        ok = await client.post("/api/findings/bulk", json={**body, "change": {"assignee_id": None}})
        assert ok.status_code == 200, ok.text
    # It cannot sign in: an identity provider that asserts an email finds no service user,
    # and the database refuses it a session and an identity.
    with pytest.raises(Exception, match="a service account cannot have this row"):
        sql(
            env,
            "INSERT INTO sessions (id, id_hash, user_id, org_id, sign_in_method, expires_at) "
            "VALUES (gen_random_uuid(), :h, :u, :o, 'passkey', now() + interval '1 hour')",
            h=b"x" * 32, u=account_id, o=DEFAULT_ORG_ID,
        )  # fmt: skip
    assert sql(env, "SELECT count(*) FROM sessions WHERE user_id = :u", u=account_id)[0][0] == 0
    assert sql(env, "SELECT count(*) FROM user_identities WHERE user_id = :u", u=account_id)[0][0] == 0
    # Its token gives it no person's routes: itself, its devices, its grants, its workspaces.
    async with bearer(env.app, made["token"]) as c:
        for path in (
            "/api/auth/me",
            "/api/auth/sessions",
            "/api/auth/passkeys",
            "/api/shared-with-me",
            "/api/workspaces",
        ):
            r = await c.get(path)
            assert (r.status_code, r.json()) == (403, NOT_ALLOWED), path
        r = await c.post("/api/auth/logout")
        assert (r.status_code, r.json()) == (403, NOT_ALLOWED)
    await admin.aclose()


async def test_a_deleted_account(env):
    """Its tokens stop, they and it are gone from the lists, and what it created stays."""
    admin, account_id, made = await issued(env)
    async with bearer(env.app, made["token"]) as c:
        assert (await upload(c)).status_code == 202
        assert (await admin.delete(f"/api/service-accounts/{account_id}")).status_code == 204
        for r in (await c.get("/api/datasets"), await upload(c), await c.get("/api/auth/me")):
            assert (r.status_code, r.json()) == (401, INVALID), r.request.url.path
    assert (await admin.get("/api/service-accounts")).json() == {"items": []}
    assert sql(env, "SELECT count(*) FROM api_tokens")[0][0] == 0
    assert sql(env, "SELECT count(*) FROM runs")[0][0] == 1
    assert sql(env, "SELECT count(*) FROM org_memberships WHERE user_id = :u", u=account_id)[0][0] == 0
    assert sql(env, "SELECT count(*) FROM workspace_memberships WHERE user_id = :u", u=account_id)[0][0] == 0
    # The name is free again, for another user row.
    again = await account(admin)
    assert again != account_id
    await admin.aclose()


# Behaviour 2: dev auth mode


async def test_a_token_acts_as_its_account_in_dev_mode(db_url, fresh_schema):
    """In dev mode every request is the bootstrap owner's, except a token's: that one is its
    service account's, with its role, and an unusable one is nobody's."""
    fresh_schema("auto")
    app = create_app(app_settings(db_url, session_secret=SECRET))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=PUBLIC, headers=CSRF) as dev:
            me = (await dev.get("/api/auth/me")).json()
            assert me["user"]["id"] == str(BOOTSTRAP_USER_ID) and me["sign_in_method"] == "dev"
            account_id = await account(dev, role="viewer")
            made = await issue(dev, account_id)
            async with bearer(app, made["token"]) as c:
                assert (await c.get("/api/datasets")).status_code == 200
                r = await upload(c)
                assert (r.status_code, r.json()) == (403, {"detail": "not allowed to write"})
                for path in ("/api/auth/me", "/api/service-accounts", "/api/admin/members"):
                    r = await c.get(path)
                    assert (r.status_code, r.json()) == (403, NOT_ALLOWED), path
            async with bearer(app, made["token"][:-1]) as c:
                for path in ("/api/datasets", "/api/auth/me", "/api/admin/members"):
                    r = await c.get(path)
                    assert (r.status_code, r.json()) == (401, INVALID), path
            assert (await upload(dev)).status_code == 202
    finally:
        await app.state.engine.dispose()


async def test_without_a_session_secret_there_are_no_tokens(db_url, fresh_schema):
    """Dev mode without a session secret has no key for token hashes: none is issued, and
    whatever is presented is unusable."""
    fresh_schema("auto")
    app = create_app(app_settings(db_url))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=PUBLIC, headers=CSRF) as dev:
            account_id = await account(dev)
            r = await dev.post(f"/api/service-accounts/{account_id}/tokens", json={"name": "x"})
            assert (r.status_code, r.json()) == (409, {"detail": "tokens_unavailable"})
        async with bearer(app, api_tokens.new_api_token("").token) as c:
            r = await c.get("/api/datasets")
            assert (r.status_code, r.json()) == (401, INVALID)
    finally:
        await app.state.engine.dispose()

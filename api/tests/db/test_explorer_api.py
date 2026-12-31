"""The Explorer route end to end (spec 093, ADR-0040): the api over the test database and a
cache folder with two series, raw and corrected; who may query; the row limits; the timeout
with a real child; an API token.

`flow` is the lab's series (hourly values `h` over two days, hours 10 to 12 missing, filled
by an approved correction); `level` has every hour with the value `100 + h`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from structlog.testing import capture_logs

from admin_support import BOB, CSRF, MIA, NED, ORG_B
from db.test_corrections_api import HOUR, HOUR0, HOURS, MISSING, Lab
from explorer_support import SLOW_SQL
from tabayyun.authz.scope import Scope
from tabayyun.db.models import BOOTSTRAP_USER_ID, DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID
from tabayyun.explorer import runner
from tabayyun.main import create_app
from tabayyun.services import api_tokens as token_service
from tabayyun.services import explorer
from tabayyun.services.admin.audit import Actor
from tabayyun.services.api_tokens import TokenPolicy
from tabayyun.services.cache import CacheError
from tenancy import app_settings, org_session

URL = "/api/explorer/query"
# Made up for these tests; nothing else is signed or hashed with it.
SECRET = "explorer-test-session-secret-" + uuid.uuid4().hex
POLICY = TokenPolicy(secret=SECRET, default_days=90, max_days=366)
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000000c2")
VERA = uuid.UUID("00000000-0000-0000-0000-0000000000d7")  # viewer of WS2 only
START = HOUR0.isoformat()
END = (HOUR0 + timedelta(hours=HOURS)).isoformat()
BY_HOUR = (
    "SELECT date_trunc('hour', a.ts) AS hour, count(*) AS n, sum(a.value + b.value) AS total, "
    "min(a.quality) AS quality FROM a JOIN b ON a.ts = b.ts GROUP BY 1 ORDER BY 1"
)


def stamp(hour: int) -> str:
    return (HOUR0 + timedelta(hours=hour)).strftime("%Y-%m-%dT%H:%M:%SZ")


class World:
    """The lab, its second series and what a request needs."""

    def __init__(self, lab: Lab, level: str, minutes: str) -> None:
        self.lab, self.flow, self.level, self.minutes = lab, lab.sid, level, minutes

    def body(self, sql: str, layer: str = "raw", **changes: Any) -> dict[str, Any]:
        tables = [
            {"name": "a", "series_id": self.flow, "layer": layer},
            {"name": "b", "series_id": self.level},
        ]
        return {"sql": sql, "tables": tables, "start": START, "end": END} | changes

    async def ask(self, client: AsyncClient, sql: str, layer: str = "raw", **changes: Any) -> Any:
        return await client.post(URL, json=self.body(sql, layer, **changes))


async def upload(client: AsyncClient, name: str, rows: list[tuple[str, float]]) -> str:
    text = "ts,value\n" + "".join(f"{ts},{value}\n" for ts, value in rows)
    r = await client.post(
        "/api/runs", files={"file": ("f.csv", text.encode(), "text/csv")}, data={"series_id": name}
    )
    assert r.status_code == 202, r.text
    run = (await client.get(f"/api/runs/{r.json()['id']}")).json()
    assert run["status"] == "succeeded", run
    return str(run["series"][0]["id"])


@pytest.fixture
async def world(admin_env, tmp_path) -> World:
    lab = Lab(admin_env, tmp_path)
    async with lab.client() as owner:
        lab.sid = await lab.upload(owner)
        hourly = [((HOUR0 + timedelta(hours=h)).isoformat(), 100.0 + h) for h in range(HOURS)]
        level = await upload(owner, "level", hourly)
        by_minute = [((HOUR0 + timedelta(minutes=m)).isoformat(), float(m)) for m in range(1500)]
        minutes = await upload(owner, "minutes", by_minute)
        made = await lab.propose(owner, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
        approved = await owner.post(f"/api/corrections/{made['id']}/approve")
        assert approved.status_code == 200, approved.text
    return World(lab, level, minutes)


async def test_a_join_of_two_series_by_hour_on_the_raw_and_the_corrected_layer(world):
    async with world.lab.client() as c:
        raw = await world.ask(c, BY_HOUR)
        assert raw.status_code == 200, raw.text
        body = raw.json()
        present = [h for h in range(HOURS) if h not in MISSING]
        assert body["columns"] == [
            {"name": "hour", "type": "timestamp[ns, tz=UTC]"},
            {"name": "n", "type": "int64"},
            {"name": "total", "type": "double"},
            {"name": "quality", "type": "string"},
        ]
        assert body["rows"] == [[stamp(h), 1, 100.0 + 2 * h, "good"] for h in present]
        assert (body["row_count"], body["truncated"]) == (len(present), False)
        assert body["tables"] == [{"name": "a", "rows": len(present)}, {"name": "b", "rows": HOURS}]
        assert isinstance(body["elapsed_ms"], int) and 0 <= body["elapsed_ms"] < 10_000

        corrected = await world.ask(c, BY_HOUR, layer="corrected")
        assert corrected.status_code == 200, corrected.text
        body = corrected.json()
        assert body["rows"] == [
            [stamp(h), 1, 100.0 + 2 * h, "estimated" if h in MISSING else "good"] for h in range(HOURS)
        ]
        assert body["tables"] == [{"name": "a", "rows": HOURS}, {"name": "b", "rows": HOURS}]

        # A series without an approved correction reads as raw on the corrected layer.
        tables = [{"name": "b", "series_id": world.level, "layer": "corrected"}]
        plain = await world.ask(c, "SELECT count(*) AS n, count(value) AS v FROM b", tables=tables)
        assert plain.json()["rows"] == [[HOURS, HOURS]]


async def test_tables_read_in_slices_are_the_same_tables(world, monkeypatch):
    """Seven rows a slice by coverage: the raw table and the one with corrections laid over
    come out as when read whole, and encoded or far-off values come back as plain JSON."""
    monkeypatch.setattr(explorer, "READ_SLICE_ROWS", 7)
    async with world.lab.client() as c:
        raw = await world.ask(c, BY_HOUR)
        assert [r[0] for r in raw.json()["rows"]] == [stamp(h) for h in range(HOURS) if h not in MISSING]
        corrected = await world.ask(c, BY_HOUR, layer="corrected")
        assert corrected.json()["rows"] == [
            [stamp(h), 1, 100.0 + 2 * h, "estimated" if h in MISSING else "good"] for h in range(HOURS)
        ]
        odd = await world.ask(
            c,
            "SELECT arrow_cast(quality, 'Dictionary(Int32, Utf8)') AS q, arrow_cast(2932897, 'Date32') AS d, "
            "make_array(arrow_cast(1000000000000000, 'Timestamp(Second, None)')) AS l FROM b LIMIT 1",
        )
        assert odd.status_code == 200, odd.text
        assert odd.json()["rows"] == [["good", "10000-01-01", "['<value out of range: 1000000000000000>']"]]
        assert odd.json()["columns"][0] == {"name": "q", "type": "string"}


async def test_the_window_is_half_open_and_missing_values_are_null(world):
    async with world.lab.client() as c:
        sql = "SELECT min(ts) AS first, max(ts) AS last, count(*) AS n FROM b"
        window = {"start": stamp(5), "end": stamp(9)}
        r = await world.ask(c, sql, **window)
        assert r.json()["rows"] == [[stamp(5), stamp(8), 4]]
        other_zone = {"start": "2026-01-01T08:00:00+03:00", "end": "2026-01-01T12:00:00+03:00"}
        assert (await world.ask(c, sql, **other_zone)).json()["rows"] == [[stamp(5), stamp(8), 4]]
        # Nothing cached in the window: empty tables, not an error.
        nothing = await world.ask(c, sql, start="2030-01-01T00:00:00Z", end="2030-01-02T00:00:00Z")
        assert nothing.status_code == 200 and nothing.json()["rows"] == [[None, None, 0]]
        assert nothing.json()["tables"] == [{"name": "a", "rows": 0}, {"name": "b", "rows": 0}]
        gaps = await world.ask(
            c, "SELECT count(*) AS n FROM b LEFT JOIN a ON a.ts = b.ts WHERE a.value IS NULL"
        )
        assert gaps.json()["rows"] == [[len(MISSING)]]


REFUSED = [
    "CREATE TABLE t AS SELECT * FROM a",
    "CREATE EXTERNAL TABLE e STORED AS CSV LOCATION '/etc/passwd'",
    "INSERT INTO a SELECT * FROM a",
    "UPDATE a SET value = 0",
    "DELETE FROM a",
    "DROP TABLE a",
    "COPY a TO '/tmp/tabayyun-explorer-api-out.csv'",
    "SET datafusion.execution.batch_size = 1",
    "SELECT 1; SELECT 2",
    "EXPLAIN SELECT * FROM a",
]
NOT_TABLES = [
    "SELECT * FROM '/etc/passwd'",
    "SELECT * FROM 's3://bucket/data.parquet'",
    "SELECT * FROM read_parquet('/data/cache/x.parquet')",
    "SELECT * FROM information_schema.tables",
]


async def test_a_statement_that_is_not_one_query_is_refused_and_changes_nothing(world):
    async with world.lab.client() as c:
        count = "SELECT count(*) AS n, sum(value) AS s FROM a"
        before = (await world.ask(c, count)).json()["rows"]
        coverage = world.lab.coverage()
        for sql in REFUSED:
            r = await world.ask(c, sql)
            assert r.status_code == 422, (sql, r.text)
            assert r.json() == {
                "detail": {
                    "code": "explorer_not_read_only",
                    "message": "only a single SELECT query is accepted",
                }
            }, sql
        for sql in NOT_TABLES:
            r = await world.ask(c, sql)
            assert r.status_code == 422, (sql, r.text)
            detail = r.json()["detail"]
            assert detail["code"] == "explorer_sql_error" and "not found" in detail["message"], sql
        assert not written("/tmp/tabayyun-explorer-api-out.csv")
        assert (await world.ask(c, count)).json()["rows"] == before
        assert world.lab.coverage() == coverage
        wrong = await world.ask(c, "SELECT nothing FROM a")
        assert wrong.status_code == 422 and wrong.json()["detail"]["code"] == "explorer_sql_error"
        assert len(wrong.json()["detail"]["message"]) <= 500


async def test_requests_that_break_a_rule_are_invalid(world):
    async with world.lab.client() as c:
        for changes, where in (
            ({"tables": [{"name": "A", "series_id": world.flow}]}, "tables.0.name"),
            ({"tables": [{"name": "public", "series_id": world.flow}]}, "tables.0.name"),
            ({"tables": [{"name": "a", "series_id": world.flow}] * 2}, "tables.1.name"),
            ({"tables": []}, "tables"),
            ({"tables": [{"name": f"s{i}", "series_id": world.flow} for i in range(9)]}, "tables"),
            ({"start": END, "end": START}, "end"),
            ({"sql": "x" * 20_001}, "sql"),
            ({"sql": " "}, "sql"),
        ):
            r = await world.ask(c, changes.pop("sql", "SELECT 1"), **changes)
            assert r.status_code == 422, r.text
            detail = r.json()["detail"]
            assert detail["code"] == "explorer_invalid" and detail["message"].startswith(where + ":")
        # Half a surrogate pair, which JSON can carry and UTF-8 cannot: refused, and logged.
        broken = json.dumps(world.body("SELECT '\ud800'")).encode()
        with capture_logs() as logs:
            r = await c.post(URL, content=broken, headers={"Content-Type": "application/json"})
        assert r.status_code == 422 and r.json()["detail"]["code"] == "explorer_invalid", r.text
        assert [e["outcome"] for e in logs if e["event"] == "explorer.query"] == ["explorer_invalid"]
        # What is not the shape of the body at all is FastAPI's own 422.
        shape = await c.post(URL, json={"sql": "SELECT 1"})
        assert shape.status_code == 422 and isinstance(shape.json()["detail"], list)
        naive = await world.ask(c, "SELECT 1", start="2026-01-01T00:00:00")
        assert naive.status_code == 422 and isinstance(naive.json()["detail"], list)


def written(path: str) -> bool:
    return os.path.exists(path)


class NoCache:
    """A cache that must not be read."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the cache was read ({name})")


class BrokenCache:
    """A cache whose store does not answer."""

    def read_series(self, **_: Any) -> Any:
        raise CacheError("connection refused: s3.internal.example:9000")


async def test_input_rows_over_the_limit_are_refused_before_the_cache_is_read(world):
    count = "SELECT count(*) AS n FROM m"
    tables = [{"name": "m", "series_id": world.minutes}]
    async with world.lab.client(explorer_max_input_rows=1000) as c:
        cache = world.lab.app.state.run_cache
        world.lab.app.state.run_cache = NoCache()
        whole = await world.ask(c, count, tables=tables, end=(HOUR0 + timedelta(days=2)).isoformat())
        assert whole.status_code == 422, whole.text
        detail = whole.json()["detail"]
        assert detail["code"] == "explorer_too_many_rows"
        assert "1500 rows" in detail["message"] and "limit is 1000" in detail["message"]
        # Two tables count together: 750 rows of each by coverage.
        twice = tables + [{"name": "n", "series_id": world.minutes}]
        half = (HOUR0 + timedelta(minutes=750)).isoformat()
        both = await world.ask(c, count, tables=twice, end=half)
        assert both.status_code == 422 and both.json()["detail"]["code"] == "explorer_too_many_rows"
        world.lab.app.state.run_cache = cache
        part = await world.ask(c, count, tables=tables, end=(HOUR0 + timedelta(minutes=900)).isoformat())
        assert part.status_code == 200 and part.json()["rows"] == [[900]]
        assert part.json()["tables"] == [{"name": "m", "rows": 900}]


async def test_result_rows_are_cut_at_the_limit(world):
    async with world.lab.client(explorer_max_result_rows=5) as c:
        r = await world.ask(c, "SELECT value FROM b ORDER BY ts")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["rows"] == [[100.0 + h] for h in range(5)]
        assert (body["row_count"], body["truncated"]) == (5, True)
        exact = await world.ask(c, "SELECT value FROM b ORDER BY ts LIMIT 5")
        assert (exact.json()["row_count"], exact.json()["truncated"]) == (5, False)


async def test_a_cache_that_cannot_be_read_is_503_without_its_message(world):
    async with world.lab.client() as c:
        world.lab.app.state.run_cache = BrokenCache()
        with capture_logs() as logs:
            r = await world.ask(c, "SELECT 1")
        assert (r.status_code, r.json()) == (503, {"detail": "cache_unavailable"})
        assert (
            "s3.internal.example"
            in [e for e in logs if e["event"] == "explorer.cache_read_failed"][0]["error"]
        )
        assert [e["outcome"] for e in logs if e["event"] == "explorer.query"] == ["http_503"]


async def test_who_may_query(world, admin_env):
    one = "SELECT count(*) AS n FROM a"
    async with world.lab.client(MIA) as viewer:
        r = await world.ask(viewer, one)
        assert r.status_code == 200 and r.json()["rows"] == [[HOURS - len(MISSING)]]
    async with world.lab.client(NED) as nobody:
        assert (await world.ask(nobody, one)).status_code == 404
    async with world.lab.client(BOB, org=ORG_B) as other_org:
        assert (await world.ask(other_org, one)).status_code == 404

    # A viewer of another workspace of the same org: the default workspace does not exist
    # for her, and from her own workspace its series do not.
    admin_env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'second')", w=WS2, o=DEFAULT_ORG_ID
    )
    admin_env.sql(
        "INSERT INTO users (id, email, display_name) VALUES (:u, 'vera@example.test', 'vera')", u=VERA
    )
    admin_env.sql(
        "INSERT INTO org_memberships (org_id, user_id, role) VALUES (:o, :u, 'member')",
        o=DEFAULT_ORG_ID,
        u=VERA,
    )
    admin_env.sql(
        "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
        "VALUES (:o, :w, :u, 'viewer')",
        o=DEFAULT_ORG_ID,
        w=WS2,
        u=VERA,
    )
    async with world.lab.client(VERA, headers={"X-Tabayyun-Workspace": str(DEFAULT_WORKSPACE_ID)}) as vera:
        r = await world.ask(vera, one)
        assert (r.status_code, r.json()) == (404, {"detail": "not found"})
    async with world.lab.client(VERA, headers={"X-Tabayyun-Workspace": str(WS2)}) as vera:
        r = await world.ask(vera, one)
        assert (r.status_code, r.json()) == (404, {"detail": "series not found"})
        # One series of hers would not open the other: every table is looked up.
        unknown = [{"name": "a", "series_id": str(uuid.uuid4())}]
        assert (await world.ask(vera, one, tables=unknown)).status_code == 404


async def issue(lab: Lab, role: str, workspace: uuid.UUID = DEFAULT_WORKSPACE_ID) -> str:
    """A service account with `role` in the workspace and a token of it."""
    scope = Scope(org_id=DEFAULT_ORG_ID, workspace_id=workspace)
    actor = Actor(user_id=BOOTSTRAP_USER_ID, org_id=DEFAULT_ORG_ID)
    async with org_session(lab.app) as session, session.begin():
        account = await token_service.create_account(session, scope, actor, f"job {role} {workspace}", role)
        made = await token_service.create_token(
            session, scope, actor, account.row.user_id, POLICY, name="job"
        )
    return str(made.token)


async def test_an_api_token_with_read_may_query_its_own_workspace(world, admin_env, db_url):
    admin_env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'second')", w=WS2, o=DEFAULT_ORG_ID
    )
    viewer = await issue(world.lab, "viewer")
    elsewhere = await issue(world.lab, "viewer", WS2)
    app = create_app(
        app_settings(db_url, inline_jobs=True, cache_url=world.lab.cache_url, session_secret=SECRET)
    )
    admin_env.apps.append(app)

    def bearer(token: str) -> AsyncClient:
        sent = CSRF | {"Authorization": f"Bearer {token}"}
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=sent)

    async with bearer(viewer) as c:
        r = await world.ask(c, "SELECT count(*) AS n FROM a JOIN b ON a.ts = b.ts", layer="corrected")
        assert r.status_code == 200, r.status_code
        assert r.json()["rows"] == [[HOURS]]
        with capture_logs() as logs:
            await world.ask(c, "SELECT 1")
        line = [e for e in logs if e["event"] == "explorer.query"][0]
        assert line["token_id"] and line["outcome"] == "ok"
    async with bearer(elsewhere) as c:
        r = await world.ask(c, "SELECT count(*) AS n FROM a")
        assert (r.status_code, r.json()) == (404, {"detail": "series not found"})
    async with bearer("tby_" + "0" * 40) as c:
        assert (await world.ask(c, "SELECT 1")).status_code == 401


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The child processes the api started."""
    seen: list[Any] = []
    real = asyncio.create_subprocess_exec

    async def recording(*args: Any, **kwargs: Any) -> Any:
        process = await real(*args, **kwargs)
        seen.append(process)
        return process

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", recording)
    return seen


async def test_a_slow_query_is_killed_at_the_timeout_and_answers_408(world, started):
    async with world.lab.client(explorer_timeout_s=1) as c:
        began = time.monotonic()
        with capture_logs() as logs:
            r = await world.ask(c, SLOW_SQL)
        took = time.monotonic() - began
        assert r.status_code == 408, r.text
        assert r.json() == {
            "detail": {
                "code": "explorer_timeout",
                "message": "the query ran longer than 1 s and was stopped",
            }
        }
        assert took < 3.0, took
        assert len(started) == 1 and started[0].returncode is not None
        with pytest.raises(ProcessLookupError):
            os.kill(started[0].pid, 0)
        line = [e for e in logs if e["event"] == "explorer.query"][0]
        assert line["outcome"] == "explorer_timeout" and line["input_rows"] == 2 * HOURS - len(MISSING)
        # The service is as it was: the next query runs.
        assert (await world.ask(c, "SELECT 1 AS one")).json()["rows"] == [[1]]
    async with world.lab.client() as c:
        assert world.lab.app.state.settings.explorer_timeout_s == 10
        assert world.lab.app.state.explorer.limits.timeout_s == 10.0


async def test_one_more_query_than_allowed_at_a_time_is_busy(world):
    async with world.lab.client(explorer_timeout_s=2, explorer_max_concurrent=1) as c:
        slow = asyncio.ensure_future(world.ask(c, SLOW_SQL))
        await asyncio.sleep(0.7)
        r = await world.ask(c, "SELECT 1")
        assert r.status_code == 429, r.text
        assert r.json()["detail"]["code"] == "explorer_busy"
        assert (await slow).status_code == 408
        assert (await world.ask(c, "SELECT 1")).status_code == 200


async def test_out_of_memory_is_an_answer_not_a_crash(world):
    hungry = "SELECT v % 50000000 AS k, count(*) AS n FROM generate_series(1, 200000000) AS t(v) GROUP BY 1"
    async with world.lab.client(explorer_memory_mb=64) as c:
        r = await world.ask(c, hungry)
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "explorer_out_of_memory"


async def test_the_log_line_names_the_query_by_its_hash(world):
    sql = "SELECT 'a-literal-that-must-not-be-logged' AS s, count(*) AS n FROM a"
    async with world.lab.client(MIA) as c:
        with capture_logs() as logs:
            r = await world.ask(c, sql)
        assert r.status_code == 200
        lines = [e for e in logs if e["event"] == "explorer.query"]
        assert lines == [
            {
                "event": "explorer.query",
                "log_level": "info",
                "workspace_id": str(DEFAULT_WORKSPACE_ID),
                "user_id": str(MIA),
                "token_id": None,
                "tables": 2,
                "input_rows": 2 * HOURS - len(MISSING),
                "result_rows": 1,
                "elapsed_ms": lines[0]["elapsed_ms"],
                "outcome": "ok",
                "sql_sha256": hashlib.sha256(sql.encode()).hexdigest(),
            }
        ]
        assert "a-literal" not in repr(logs)
        with capture_logs() as logs:
            await world.ask(c, "DROP TABLE a -- a-literal-that-must-not-be-logged")
        assert [e["outcome"] for e in logs if e["event"] == "explorer.query"] == ["explorer_not_read_only"]
        assert "a-literal" not in repr(logs)


async def test_the_route_is_gone_when_the_explorer_is_off(world):
    async with world.lab.client(explorer_enabled=False) as c:
        r = await world.ask(c, "SELECT 1")
        assert (r.status_code, r.json()) == (404, {"detail": "not found"})
        assert world.lab.app.state.explorer is None

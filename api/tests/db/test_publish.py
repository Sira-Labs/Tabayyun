"""Publish targets against the database, a cache folder and a publish root (spec 038):
targets, the publication an approval causes, publishing by hand, recorded failures, tenancy."""

from __future__ import annotations

import asyncio
import threading
import uuid
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from admin_support import ADAM, BOB, MIA, NED, ORG_B
from db.test_corrections_api import ESTIMATED, H0, HOUR, HOURS, MISSING, RAW, Lab, at, rows_of
from tabayyun.db import for_org
from tabayyun.db.models import (
    BOOTSTRAP_USER_ID,
    DEFAULT_ORG_ID,
    DEFAULT_WORKSPACE_ID,
    PublishTarget,
    Series,
)
from tabayyun.routers.publishing import deps_of
from tabayyun.services import corrections, publishing
from tabayyun.services.cache import CacheError

WS = str(DEFAULT_WORKSPACE_ID)
FILLED = sorted(RAW + [(h, float(h), ESTIMATED) for h in MISSING])


class PublishLab(Lab):
    """The corrections lab with a publish root of its own."""

    def __init__(self, env, tmp_path: Path) -> None:
        super().__init__(env, tmp_path / "cache")
        self.root = tmp_path / "published"

    def client(self, user: uuid.UUID | None = None, **settings):
        return super().client(user, **({"publish_root": str(self.root)} | settings))

    @property
    def factory(self):
        return for_org(self.app.state.session_factory, DEFAULT_ORG_ID)

    async def target(self, client, name: str, type_: str = "parquet", folder: str = "billing", **more) -> str:
        config = {"folder": folder} if type_ == "parquet" else {}
        r = await client.post(
            "/api/publish-targets", json={"name": name, "type": type_, "config": config} | more
        )
        assert r.status_code == 201, r.text
        return r.json()["id"]

    async def approve(self, client, method: str, start: int, end: int, **params) -> dict:
        made = await self.propose(client, method, start, end, **params)
        r = await client.post(f"/api/corrections/{made['id']}/approve")
        assert r.status_code == 200 and r.json()["status"] == "approved", r.text
        return r.json()

    async def publications(self, client, **params) -> list[dict]:
        r = await client.get(f"/api/series/{self.sid}/publications", params=params)
        assert r.status_code == 200, r.text
        return r.json()["items"]

    def file(self, folder: str = "billing") -> Path:
        return self.root / WS / folder / f"{self.sid}.parquet"

    def samples(self, target: str) -> list[tuple]:
        return [
            tuple(r)
            for r in self.env.sql(
                "SELECT ts_ns, ts, value, quality, version, org_id, workspace_id, series_id "
                "FROM published_samples WHERE target_id = :t ORDER BY ts_ns",
                t=target,
            )
        ]


@pytest.fixture
async def lab(admin_env, tmp_path):
    made = PublishLab(admin_env, tmp_path)
    async with made.client() as owner:
        made.sid = await made.upload(owner)
    return made


def editor(lab: PublishLab, user: uuid.UUID) -> None:
    lab.env.sql(
        "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
        "VALUES (:o, :w, :u, 'editor')",
        o=DEFAULT_ORG_ID,
        w=DEFAULT_WORKSPACE_ID,
        u=user,
    )


async def test_targets_crud_roles_validation(lab):
    """Admins create, change, disable and delete targets; everybody reads them; a wrong
    folder, type or name is 422 with its code; every change is audited."""
    url = "/api/publish-targets"
    editor(lab, NED)
    async with lab.client(ADAM) as admin:
        made = await admin.post(
            url, json={"name": " Billing export ", "type": "parquet", "config": {"folder": "billing"}}
        )
        assert made.status_code == 201, made.text
        target = made.json()
        assert {k: target[k] for k in ("name", "type", "config", "enabled")} == {
            "name": "Billing export",
            "type": "parquet",
            "config": {"folder": "billing"},
            "enabled": True,
        }
        assert target["created_at"] and target["updated_at"]
        table = await lab.target(admin, "Analytics table", "sql_table", enabled=False)
        listed = (await admin.get(url)).json()
        assert [(t["name"], t["enabled"]) for t in listed["items"]] == [
            ("Analytics table", False),
            ("Billing export", True),
        ]
        assert (await admin.get(f"{url}/{target['id']}")).json() == target

        async def refused(body: dict, path: str = url, method: str = "POST") -> str:
            r = await admin.request(method, path, json=body)
            assert r.status_code == 422, (body, r.text)
            return str(r.json()["detail"])

        for folder in ("", "../x", "a/../b", "a//b", "/abs", "a/b/c/d/e", "bad seg", "."):
            body = {"name": "x", "type": "parquet", "config": {"folder": folder}}
            assert await refused(body) == "invalid_folder", folder
        assert await refused({"name": "x", "type": "parquet", "config": {}}) == "invalid_folder"
        assert await refused({"name": "x", "type": "parquet"}) == "invalid_folder"
        assert await refused({"name": "x", "type": "s3", "config": {"folder": "a"}}) == "unknown_type"
        assert (
            await refused({"name": "x", "type": "sql_table", "config": {"folder": "a"}}) == "invalid_config"
        )
        assert await refused({"name": "Billing export", "type": "sql_table"}) == "name_taken"
        assert await refused({"name": "  ", "type": "sql_table"}) == "invalid_name"
        assert await refused({"name": "x" * 101, "type": "sql_table"}) == "invalid_name"
        assert await refused({"name": "x", "type": "sql_table", "surprise": 1})
        assert await refused({"type": "sql_table"})
        one = f"{url}/{target['id']}"
        assert await refused({"name": "Analytics table"}, one, "PATCH") == "name_taken"
        assert await refused({"config": {"folder": "../up"}}, one, "PATCH") == "invalid_folder"
        assert await refused({"config": {"folder": "a"}}, f"{url}/{table}", "PATCH") == "invalid_config"
        # A folder belongs to one target of the workspace.
        taken = {"name": "Second", "type": "parquet", "config": {"folder": "billing"}}
        assert await refused(taken) == "folder_taken"
        assert await refused(taken | {"enabled": False}) == "folder_taken"
        other = await lab.target(admin, "Second", folder="billing/second")
        assert await refused({"config": {"folder": "billing"}}, f"{url}/{other}", "PATCH") == "folder_taken"
        assert await refused({"name": "Third", "config": {"folder": "billing"}}, f"{url}/{other}", "PATCH")
        unchanged = (await admin.get(f"{url}/{other}")).json()
        assert (unchanged["name"], unchanged["config"]) == ("Second", {"folder": "billing/second"})
        # Its own folder is not taken, and a folder that differs only in case is another one.
        assert (await admin.patch(one, json={"config": {"folder": "billing"}})).status_code == 200
        assert (
            await admin.patch(f"{url}/{other}", json={"config": {"folder": "Billing"}})
        ).status_code == 200
        assert (await admin.delete(f"{url}/{other}")).status_code == 204
        assert await refused({"type": "sql_table"}, one, "PATCH")
        assert lab.env.scalar("SELECT count(*) FROM publish_targets") == 2

        changed = await admin.patch(
            one, json={"name": "Billing", "config": {"folder": "out/billing"}, "enabled": False}
        )
        assert changed.status_code == 200, changed.text
        assert (changed.json()["name"], changed.json()["config"], changed.json()["enabled"]) == (
            "Billing",
            {"folder": "out/billing"},
            False,
        )
        assert changed.json()["updated_at"] >= target["updated_at"]
        # Its own name is not taken, and one field at a time is enough.
        assert (await admin.patch(one, json={"name": "Billing", "enabled": True})).json()["enabled"] is True
        for missing in ("nope", uuid.uuid4()):
            assert (await admin.get(f"{url}/{missing}")).status_code == 404
            assert (await admin.patch(f"{url}/{missing}", json={"enabled": False})).status_code == 404
            assert (await admin.delete(f"{url}/{missing}")).status_code == 404

    for user in (MIA, NED):  # a viewer and an editor read, and manage nothing
        async with lab.client(user) as c:
            assert len((await c.get(url)).json()["items"]) == 2
            assert (await c.get(one)).status_code == 200
            assert (await c.post(url, json={"name": "y", "type": "sql_table"})).status_code == 403
            assert (await c.patch(one, json={"enabled": False})).status_code == 403
            assert (await c.delete(one)).status_code == 403
    async with lab.client(ADAM) as admin:
        assert (await admin.delete(f"{url}/{table}")).status_code == 204
        assert (await admin.get(f"{url}/{table}")).status_code == 404
        assert [t["id"] for t in (await admin.get(url)).json()["items"]] == [target["id"]]

    events = [e for e in lab.env.events() if e.action.startswith("publish_target.")]
    events = [e for e in events if e.target_id in (target["id"], table)]
    assert [(e.action, e.target_id) for e in events] == [
        ("publish_target.create", target["id"]),
        ("publish_target.create", table),
        ("publish_target.update", target["id"]),
        ("publish_target.update", target["id"]),
        ("publish_target.update", target["id"]),
        ("publish_target.delete", table),
    ]
    assert all(
        (e.actor_user_id, e.target_type, e.workspace_id) == (ADAM, "publish_target", DEFAULT_WORKSPACE_ID)
        for e in events
    )
    assert events[0].details == {
        "name": "Billing export",
        "type": "parquet",
        "config": {"folder": "billing"},
        "enabled": True,
    }
    assert events[3].details["before"]["name"] == "Billing export"
    assert events[3].details["after"] == {
        "name": "Billing",
        "type": "parquet",
        "config": {"folder": "out/billing"},
        "enabled": False,
    }
    assert events[5].details["name"] == "Analytics table"


async def test_approval_publishes_to_parquet(lab):
    """An approval leaves the whole corrected series as a Parquet file with its metadata; the
    next approval replaces it; raw and the correction's status are untouched."""
    raw_before, coverage_before = await lab.raw_cache(), lab.coverage()
    async with lab.client(ADAM) as c:
        target = await lab.target(c, "Billing export")
        await lab.target(c, "Off", folder="off", enabled=False)
        assert await lab.publications(c) == []
        first = await lab.approve(c, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
        [done] = await lab.publications(c)
        assert done["target"] == {"id": target, "name": "Billing export", "type": "parquet"}
        assert (done["status"], done["version"], done["rows"], done["error"]) == ("published", 1, HOURS, None)
        assert done["location"] == f"{WS}/billing/{lab.sid}.parquet"
        assert (done["correction_id"], done["series_id"]) == (first["id"], lab.sid)
        assert done["requested_by"] == {"id": str(ADAM), "name": "adam"} and done["finished_at"]

        read = pq.read_table(lab.file())
        assert [str(f.type) for f in read.schema] == ["timestamp[ns, tz=UTC]", "double", "uint8"]
        assert read.schema.names == ["ts", "value", "quality"]
        assert rows_of(read.to_batches()[0]) == FILLED == await lab.layer("latest")
        meta = {k.decode(): v.decode() for k, v in read.schema.metadata.items() if k.startswith(b"tabayyun.")}
        written_at = meta.pop("tabayyun.written_at")
        assert written_at.endswith("Z") and written_at.startswith("20")
        assert meta == {
            "tabayyun.series_id": lab.sid,
            "tabayyun.external_id": "flow",
            "tabayyun.name": "flow",
            "tabayyun.unit": "",
            "tabayyun.layer": "corrected@v1",
        }
        first_file = lab.file().read_bytes()

        second = await lab.approve(c, "mask", 20, 22)
        newest, older = await lab.publications(c)
        assert (newest["version"], newest["correction_id"], newest["status"]) == (
            2,
            second["id"],
            "published",
        )
        assert older["id"] == done["id"] and older["version"] == 1
        assert [p["id"] for p in await lab.publications(c, limit=1)] == [newest["id"]]
        replaced = pq.read_table(lab.file())
        assert lab.file().read_bytes() != first_file
        assert replaced.schema.metadata[b"tabayyun.layer"] == b"corrected@v2"
        values = dict((h, (v, q)) for h, v, q in rows_of(replaced.to_batches()[0]))
        assert values[20] == (None, 2) and values[21] == (None, 2) and values[11] == (11.0, ESTIMATED)
        assert rows_of(replaced.to_batches()[0]) == await lab.layer("latest")
        # One file, no temporary one, nothing of the disabled target.
        assert sorted(p.relative_to(lab.root).as_posix() for p in lab.root.rglob("*") if p.is_file()) == [
            f"{WS}/billing/{lab.sid}.parquet"
        ]
        # Publishing is no status of a correction (ADR-0019).
        listed = (await c.get(f"/api/series/{lab.sid}/corrections")).json()["items"]
        assert [x["status"] for x in listed] == ["approved", "approved"]
        for params in ({"limit": 0}, {"limit": 101}):
            assert (await c.get(f"/api/series/{lab.sid}/publications", params=params)).status_code == 422
    after = await lab.raw_cache()
    assert after.schema == raw_before.schema and after.equals(raw_before)
    assert lab.coverage() == coverage_before and await lab.layer(None) == RAW
    assert lab.env.scalar("SELECT count(*) FROM published_samples") == 0


async def test_a_renamed_series_keeps_its_file(lab):
    """The file is named by the series' id: after a rename the next publication replaces the
    same file, and a second series of the same name has a file of its own."""
    async with lab.client(ADAM) as c:
        target = await lab.target(c, "Billing export")
        await lab.approve(c, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
        [first] = await lab.publications(c)
        assert first["location"] == f"{WS}/billing/{lab.sid}.parquet"
        before = lab.file().read_bytes()

        renamed = await c.patch(f"/api/series/{lab.sid}", json={"name": "Feeder F-12 (north)"})
        assert renamed.status_code == 200 and renamed.json()["name"] == "Feeder F-12 (north)", renamed.text
        await lab.approve(c, "mask", 20, 22)
        by_hand = await c.post(f"/api/series/{lab.sid}/publish", json={"target_id": target})
        assert by_hand.status_code == 202 and by_hand.json()["status"] == "published", by_hand.text
        assert {p["location"] for p in await lab.publications(c)} == {first["location"]}
        assert [p.name for p in lab.file().parent.iterdir()] == [f"{lab.sid}.parquet"]
        read = pq.read_table(lab.file())
        assert lab.file().read_bytes() != before
        assert read.schema.metadata[b"tabayyun.name"] == b"Feeder F-12 (north)"
        assert read.schema.metadata[b"tabayyun.layer"] == b"corrected@v2"
        assert rows_of(read.to_batches()[0]) == await lab.layer("latest")

        # Another series that takes the old name writes beside it, not over it.
        mine, lab.sid = lab.sid, await lab.upload(c, "other")
        assert (await c.patch(f"/api/series/{lab.sid}", json={"name": "flow"})).status_code == 200
        await lab.approve(c, "mask", 0, 1)
        theirs = lab.file()
        lab.sid = mine
        assert sorted(p.name for p in lab.file().parent.iterdir()) == sorted([lab.file().name, theirs.name])
        assert pq.read_table(lab.file()).equals(read)


async def test_a_folder_belongs_to_one_target_in_the_database(lab):
    """Two requests at once for one folder: the unique index refuses the second as
    `folder_taken`; a table target has no folder, and another workspace has its own."""
    scope = publishing.Scope(org_id=DEFAULT_ORG_ID, workspace_id=DEFAULT_WORKSPACE_ID)

    def new(name: str, type_: str = "parquet", folder: str | None = "billing") -> PublishTarget:
        return PublishTarget(
            id=uuid.uuid4(),
            org_id=scope.org_id,
            workspace_id=scope.workspace_id,
            name=name,
            type=type_,
            config={} if folder is None else {"folder": folder},
        )

    async with lab.client() as c:
        await lab.target(c, "Billing export")
    async with lab.factory() as session, session.begin():
        # Past the service's own look, as a request that lost the race arrives.
        with pytest.raises(publishing.TargetError, match="folder_taken"):
            await publishing._flush_named(session, new("Second"))
        with pytest.raises(publishing.TargetError, match="name_taken"):
            await publishing._flush_named(session, new("Billing export", folder="elsewhere"))
        await publishing._flush_named(session, new("Table", "sql_table", None))
        await publishing._flush_named(session, new("Table 2", "sql_table", None))
        await publishing._flush_named(session, new("Third", folder="third"))
    assert lab.env.scalar("SELECT count(*) FROM publish_targets") == 4


async def test_a_target_cannot_change_while_it_is_written(lab, monkeypatch):
    """A publication holds its target shared until the file is renamed: a change of the
    folder waits for it, so the folder cannot go to another target under a write."""
    async with lab.client() as owner:
        target = uuid.UUID(await lab.target(owner, "Billing export"))
    async with lab.client(inline_jobs=False) as c:
        made = await lab.propose(c, "mask", 20, 22, expect="proposed")
        await corrections.compute(lab.factory, uuid.UUID(made["id"]), lab.app.state.run_cache, 1000)
        assert (await c.post(f"/api/corrections/{made['id']}/approve")).status_code == 200
        queued = await c.post(f"/api/series/{lab.sid}/publish", json={"target_id": str(target)})
        assert queued.status_code == 202, queued.text
    writing, go_on = threading.Event(), threading.Event()
    write = publishing.publish_files.write_parquet

    def slow(path, table):
        writing.set()
        assert go_on.wait(30)
        write(path, table)

    monkeypatch.setattr(publishing.publish_files, "write_parquet", slow)
    scope = publishing.Scope(org_id=DEFAULT_ORG_ID, workspace_id=DEFAULT_WORKSPACE_ID)

    async def move(folder: str) -> None:
        async with lab.factory() as session, session.begin():
            await session.execute(text("SET LOCAL lock_timeout = '300ms'"))
            row = await session.get(PublishTarget, target)
            await publishing.change_target(session, scope, row, {"config": {"folder": folder}})

    job = asyncio.create_task(
        publishing.publish(lab.factory, uuid.UUID(queued.json()["id"]), deps_of(lab.app.state))
    )
    try:
        assert await asyncio.to_thread(writing.wait, 30)
        with pytest.raises(DBAPIError, match="lock timeout"):
            await move("elsewhere")
        assert not lab.file().exists()
    finally:
        go_on.set()
    assert await job == "published"
    assert lab.file().exists() and not lab.file("elsewhere").exists()
    await move("elsewhere")
    assert lab.env.scalar("SELECT config ->> 'folder' FROM publish_targets") == "elsewhere"


async def queued_publication(lab, target: uuid.UUID) -> uuid.UUID:
    """A queued publication of the lab's series to `target`, after an approved correction."""
    async with lab.client(inline_jobs=False) as c:
        made = await lab.propose(c, "mask", 20, 22, expect="proposed")
        await corrections.compute(lab.factory, uuid.UUID(made["id"]), lab.app.state.run_cache, 1000)
        assert (await c.post(f"/api/corrections/{made['id']}/approve")).status_code == 200
        queued = await c.post(f"/api/series/{lab.sid}/publish", json={"target_id": str(target)})
        assert queued.status_code == 202, queued.text
        return uuid.UUID(queued.json()["id"])


WAITERS_SQL = (
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND objsubid = 1 "
    "AND ((classid::bigint << 32) | objid::bigint) = hashtextextended(:key, 0)"
)


def file_key(lab, folder: str) -> str:
    """The key of the lock a publication takes for the file in that folder, as resolved."""
    return f"publish-file:{lab.file(folder).resolve()}"


async def lock_waiters(lab, key: str, seconds: float = 20.0) -> int:
    """Wait (bounded) until a session waits for the advisory lock of that key; how many do."""
    count = 0
    for _ in range(int(seconds / 0.05)):
        count = lab.env.scalar(WAITERS_SQL, key=key)
        if count:
            break
        await asyncio.sleep(0.05)
    return count


async def test_a_publication_cancelled_while_it_waits_for_its_lock_still_ends(lab):
    """Cancelled before its write, while another publication of the same series and target
    holds the lock: it is not left `queued`. It runs once the lock is free, its outcome is
    stored, and then the caller is cancelled."""
    async with lab.client() as owner:
        target = uuid.UUID(await lab.target(owner, "Billing export"))
    pid = await queued_publication(lab, target)
    series = uuid.UUID(lab.sid)
    async with lab.factory() as holder, holder.begin():
        await holder.execute(publishing.LOCK_SQL, {"key": f"publish:{target}:{series}"})
        job = asyncio.create_task(publishing.publish(lab.factory, pid, deps_of(lab.app.state)))
        try:
            assert await lock_waiters(lab, f"publish:{target}:{series}") == 1
            job.cancel()
            await asyncio.sleep(0.1)
            job.cancel()
            await asyncio.sleep(0.1)
            assert not job.done()
            assert lab.env.scalar("SELECT status FROM publications WHERE id = :i", i=pid) == "queued"
        except BaseException:
            job.cancel()
            raise
    with pytest.raises(asyncio.CancelledError):
        await job
    assert lab.env.scalar("SELECT status FROM publications WHERE id = :i", i=pid) == "published"
    assert lab.file().exists()


async def test_a_publication_cancelled_in_its_write_is_still_stored(lab, monkeypatch):
    """Cancelled while the file is written, and again after the file was replaced and before
    the outcome is stored: the publication is `published` (not left `queued` beside a replaced
    file), and only then the cancellation is raised."""
    async with lab.client() as owner:
        target = uuid.UUID(await lab.target(owner, "Billing export"))
    pid = await queued_publication(lab, target)
    writing, go_on = threading.Event(), threading.Event()
    written, store = asyncio.Event(), asyncio.Event()
    write_file, write = publishing.publish_files.write_parquet, publishing._write

    def slow(path, table):
        writing.set()
        assert go_on.wait(30)
        write_file(path, table)

    async def held_after(*args):
        # The file is replaced and nothing is stored yet: the attempt stops here until told.
        done = await write(*args)
        written.set()
        await store.wait()
        return done

    def status():
        return lab.env.sql("SELECT status FROM publications WHERE id = :i", i=pid)[0].status

    monkeypatch.setattr(publishing.publish_files, "write_parquet", slow)
    monkeypatch.setattr(publishing, "_write", held_after)
    job = asyncio.create_task(publishing.publish(lab.factory, pid, deps_of(lab.app.state)))
    try:
        assert await asyncio.to_thread(writing.wait, 30)
        job.cancel()
        await asyncio.sleep(0.05)
        assert not job.done()
        go_on.set()
        await asyncio.wait_for(written.wait(), 30)
        assert lab.file().exists() and status() == "queued"
        job.cancel()
        await asyncio.sleep(0.05)
        assert not job.done() and status() == "queued"
    finally:
        go_on.set()
        store.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    row = lab.env.sql("SELECT status, version, rows FROM publications WHERE id = :i", i=pid)[0]
    assert (row.status, row.version) == ("published", 1) and row.rows == pq.read_table(lab.file()).num_rows


async def test_two_folders_that_are_one_place_write_one_after_the_other(lab, monkeypatch):
    """A link inside the workspace's folder makes two targets' folders one directory: their
    publications of a series take the lock of the resolved file, so the second waits."""
    async with lab.client() as owner:
        real = uuid.UUID(await lab.target(owner, "Real", folder="real"))
        alias = uuid.UUID(await lab.target(owner, "Alias", folder="alias"))
    home = lab.root / WS
    (home / "real").mkdir(parents=True)
    (home / "alias").symlink_to(home / "real", target_is_directory=True)
    first = await queued_publication(lab, real)
    async with lab.client(inline_jobs=False) as c:
        queued = await c.post(f"/api/series/{lab.sid}/publish", json={"target_id": str(alias)})
        assert queued.status_code == 202, queued.text
        second = uuid.UUID(queued.json()["id"])
    writing, go_on = threading.Event(), threading.Event()
    write = publishing.publish_files.write_parquet
    order: list[str] = []

    def slow(path, table):
        order.append("start")
        writing.set()
        assert go_on.wait(30)
        write(path, table)
        order.append("end")

    monkeypatch.setattr(publishing.publish_files, "write_parquet", slow)
    deps = deps_of(lab.app.state)
    a = asyncio.create_task(publishing.publish(lab.factory, first, deps))
    b: asyncio.Task | None = None
    try:
        assert await asyncio.to_thread(writing.wait, 30)
        b = asyncio.create_task(publishing.publish(lab.factory, second, deps))
        # The second publication is seen waiting for the lock of the resolved file, and for
        # no other, before the first writer may go on.
        assert await lock_waiters(lab, file_key(lab, "real")) == 1
        assert order == ["start"] and not b.done()
    finally:
        go_on.set()
    assert await a == "published" and b is not None and await b == "published"
    assert order == ["start", "end", "start", "end"]
    assert lab.file("real").exists()


async def test_approval_publishes_to_sql_table(lab):
    """A table target holds the series' corrected rows with both forms of the time; the next
    publication replaces them; deleting the target takes rows and publications with it."""
    async with lab.client() as c:
        target = await lab.target(c, "Analytics", "sql_table")
        await lab.approve(c, "impute.linear", 8, 16, max_gap_ns=str(6 * HOUR))
        [done] = await lab.publications(c)
        assert (done["status"], done["version"], done["rows"], done["location"]) == (
            "published",
            1,
            HOURS,
            "published_samples",
        )
        rows = lab.samples(target)
        assert [((ts_ns - H0) // HOUR, value, quality) for ts_ns, _, value, quality, *_ in rows] == FILLED
        assert all(int(ts.timestamp()) * 10**9 == ts_ns for ts_ns, ts, *_ in rows)
        assert {r[4:] for r in rows} == {(1, DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID, uuid.UUID(lab.sid))}

        await lab.approve(c, "mask", 20, 22)
        await lab.approve(c, "transform.affine", 0, 3, scale=10)
        again = lab.samples(target)
        assert len(again) == HOURS and {r[4] for r in again} == {3}
        assert [(v, q) for _, _, v, q, *_ in again[:3]] == [(0.0, 0), (10.0, 0), (20.0, 0)]
        assert [(v, q) for _, _, v, q, *_ in again[20:22]] == [(None, 2), (None, 2)]
        assert [((ts_ns - H0) // HOUR, v, q) for ts_ns, _, v, q, *_ in again] == await lab.layer("latest")
        assert [p["version"] for p in await lab.publications(c)] == [3, 2, 1]
        assert not lab.root.exists()

        # A second series of the workspace has its own rows in the same table.
        mine, lab.sid = lab.sid, await lab.upload(c, "other")
        await lab.approve(c, "mask", 0, 1)
        assert len(lab.samples(target)) == HOURS + len(RAW)
        lab.sid = mine
        assert (await c.delete(f"/api/publish-targets/{target}")).status_code == 204
        assert lab.env.scalar("SELECT count(*) FROM published_samples") == 0
        assert lab.env.scalar("SELECT count(*) FROM publications") == 0
        assert await lab.publications(c) == []
        assert (await c.get(f"/api/series/{lab.sid}/corrections")).json()["items"][0]["status"] == "approved"


async def test_instants_keep_their_nanoseconds_and_their_last_sample(lab):
    """The table's `ts` is the instant rounded down to the microsecond, also before 1970, and
    of samples that share an instant the last one stands."""
    stamps = [-1_000_000_001, -1, 0, 1_500, 1_500, H0 + 999, 2**62]
    table = pa.table(
        {
            "ts": pa.array(stamps, pa.int64()).cast(pa.timestamp("ns", tz="UTC")),
            "value": pa.array([1.0, 2.0, None, 4.0, 5.0, 6.0, 7.0]),
            "quality": pa.array([0, 1, 2, 3, 0, 0, 0], pa.uint8()),
        }
    )
    async with lab.client() as c:
        target = await lab.target(c, "Analytics", "sql_table")
    async with lab.factory() as session, session.begin():
        series = await session.get(Series, uuid.UUID(lab.sid))
        found = await session.get(PublishTarget, uuid.UUID(target))
        assert await publishing._replace_samples(session, found, series, table, 7) == 6
    rows = lab.samples(target)
    assert [(r[0], r[2], r[3], r[4]) for r in rows] == [
        (-1_000_000_001, 1.0, 0, 7),
        (-1, 2.0, 1, 7),
        (0, None, 2, 7),
        (1_500, 5.0, 0, 7),
        (H0 + 999, 6.0, 0, 7),
        (2**62, 7.0, 0, 7),
    ]
    micros = lab.env.sql(
        "SELECT (extract(epoch FROM ts) * 1000000)::numeric::bigint FROM published_samples ORDER BY ts_ns"
    )
    assert [m for (m,) in micros] == [-1_000_001, -1, 0, 1, H0 // 1000, 2**62 // 1000]


async def test_publish_by_hand_and_queue(lab):
    """Queued mode: the approval defers the job and the worker's call publishes; a
    publication by hand is queued with its job and done by the service, once. Inline mode
    answers with the finished publication. Two at once both end published."""
    editor(lab, NED)
    async with lab.client() as owner:
        target = await lab.target(owner, "Billing export")
        table = await lab.target(owner, "Analytics", "sql_table")
    url = f"/api/series/{lab.sid}/publish"
    async with lab.client(NED, inline_jobs=False) as c:
        made = await lab.propose(c, "mask", 20, 22, expect="proposed")
        await corrections.compute(lab.factory, uuid.UUID(made["id"]), lab.app.state.run_cache, 1000)
        deps = deps_of(lab.app.state)
        # Nothing approved yet: the job of an unapproved correction publishes nothing.
        assert await publishing.publish_correction(lab.factory, uuid.UUID(made["id"]), deps) == []
        assert (await c.post(f"/api/corrections/{made['id']}/approve")).status_code == 200
        jobs = lab.env.sql("SELECT queue_name, task_name, args FROM procrastinate_jobs ORDER BY id")
        assert [(j.queue_name, j.task_name) for j in jobs] == [
            ("runs", "tabayyun.apply_repair"),
            ("runs", "tabayyun.rescore_corrected"),
            ("runs", "tabayyun.publish_correction"),
        ]
        assert jobs[2].args == {"correction_id": made["id"], "org_id": str(DEFAULT_ORG_ID)}
        assert await lab.publications(c) == [] and not lab.root.exists()

        ids = await publishing.publish_correction(lab.factory, uuid.UUID(made["id"]), deps)
        done = await lab.publications(c)
        assert sorted(p["id"] for p in done) == sorted(str(i) for i in ids) and len(ids) == 2
        assert {(p["target"]["name"], p["status"], p["version"]) for p in done} == {
            ("Billing export", "published", 1),
            ("Analytics", "published", 1),
        }
        assert all(p["requested_by"] == {"id": str(NED), "name": "ned"} for p in done)
        assert lab.file().exists() and len(lab.samples(table)) == len(RAW)

        queued = await c.post(url, json={"target_id": target})
        assert queued.status_code == 202, queued.text
        body = queued.json()
        assert (body["status"], body["version"], body["rows"], body["finished_at"]) == (
            "queued",
            None,
            None,
            None,
        )
        assert (body["correction_id"], body["target"]["id"]) == (None, target)
        [job] = lab.env.sql("SELECT args FROM procrastinate_jobs WHERE task_name = 'tabayyun.publish_series'")
        assert job.args == {"publication_id": body["id"], "org_id": str(DEFAULT_ORG_ID)}
        assert (await lab.publications(c))[0] == body
        lab.file().unlink()
        assert await publishing.publish(lab.factory, uuid.UUID(body["id"]), deps) == "published"
        assert await publishing.publish(lab.factory, uuid.UUID(body["id"]), deps) is None
        assert await publishing.publish(lab.factory, uuid.uuid4(), deps) is None
        newest = (await lab.publications(c))[0]
        assert (newest["id"], newest["status"], newest["version"], newest["rows"]) == (
            body["id"],
            "published",
            1,
            len(RAW),
        )
        assert lab.file().exists()

    async with lab.client(NED) as c:
        answers = await asyncio.gather(
            *(c.post(url, json={"target_id": t}) for t in (target, target, table, table))
        )
        assert [a.status_code for a in answers] == [202] * 4, [a.text for a in answers]
        assert [a.json()["status"] for a in answers] == ["published"] * 4
        assert all(
            a.json()["requested_by"]["id"] == str(NED) and a.json()["correction_id"] is None for a in answers
        )
        assert len(await lab.publications(c)) == 7 and len(lab.samples(table)) == len(RAW)
        assert rows_of(pq.read_table(lab.file()).to_batches()[0]) == await lab.layer("latest")
        assert [p.name for p in lab.file().parent.iterdir()] == [lab.file().name]
        for missing in ("nope", str(uuid.uuid4())):
            assert (await c.post(url, json={"target_id": missing})).status_code == 404
            assert (
                await c.post(f"/api/series/{missing}/publish", json={"target_id": target})
            ).status_code == 404
            assert (await c.get(f"/api/series/{missing}/publications")).status_code == 404
        assert (await c.post(url, json={})).status_code == 422
    async with lab.client(MIA) as viewer:
        assert (await viewer.post(url, json={"target_id": target})).status_code == 403
        assert len(await lab.publications(viewer)) == 7
    events = lab.env.events("series.publish")
    assert len(events) == 5 and {e.target_id for e in events} == {lab.sid}
    assert events[0].details["target"] == "Billing export" and events[0].details["target_id"] == target
    assert events[0].actor_user_id == NED and events[0].details["publication_id"] == body["id"]


async def test_failures_are_recorded(lab):
    """Too many rows, a folder that cannot be written, a store that cannot be read, a target
    disabled meanwhile and a series without a correction end as `failed` with a code; a
    request for a disabled target or an uncorrected series is refused; the approval stands."""
    url = f"/api/series/{lab.sid}/publish"
    async with lab.client() as c:
        target = await lab.target(c, "Billing export")
        off = await lab.target(c, "Off", "sql_table", enabled=False)
        other = await lab.upload(c, "other")
        refused = await c.post(url, json={"target_id": target})
        assert (refused.status_code, refused.json()) == (422, {"detail": "not_corrected"})
        assert lab.env.scalar("SELECT count(*) FROM publications") == 0
    async with lab.client(publish_max_rows=10) as c:
        approved = await lab.approve(c, "mask", 20, 22)
        [failed] = await lab.publications(c)
        assert (failed["status"], failed["error"], failed["version"], failed["rows"]) == (
            "failed",
            "too_large",
            1,
            None,
        )
        assert (
            failed["location"] is None and failed["finished_at"] and failed["correction_id"] == approved["id"]
        )
        by_hand = await c.post(url, json={"target_id": target})
        assert (by_hand.status_code, by_hand.json()["status"], by_hand.json()["error"]) == (
            202,
            "failed",
            "too_large",
        )
        disabled = await c.post(url, json={"target_id": off})
        assert (disabled.status_code, disabled.json()) == (422, {"detail": "target_disabled"})
        assert not lab.root.exists()
    # The row limit is on what is read too, whatever coverage says.
    async with lab.client(publish_max_rows=len(RAW) - 1) as c:
        lab.env.sql("UPDATE coverage SET rows = 1")
        assert (await c.post(url, json={"target_id": target})).json()["error"] == "too_large"
    # A file where the publish root should be: the folder cannot be made.
    blocked = lab.root.parent / "blocked"
    blocked.write_text("not a folder")
    async with lab.client(publish_root=str(blocked)) as c:
        answer = await c.post(url, json={"target_id": target})
        assert (answer.status_code, answer.json()["status"], answer.json()["error"]) == (
            202,
            "failed",
            "write_failed",
        )
        assert answer.json()["version"] == 1 and blocked.read_text() == "not a folder"
        second = await lab.approve(c, "mask", 30, 31)
        assert second["status"] == "approved"
        assert [(p["status"], p["error"]) for p in await lab.publications(c)][0] == ("failed", "write_failed")

    async with lab.client(inline_jobs=False) as c:
        deps = deps_of(lab.app.state)

        class Broken:
            def read_layer(self, **_: object) -> None:
                raise CacheError("s3://secret-bucket is unreachable")

        queued = (await c.post(url, json={"target_id": target})).json()
        broken = publishing.Deps(cache=Broken(), root=deps.root, max_rows=deps.max_rows)
        assert await publishing.publish(lab.factory, uuid.UUID(queued["id"]), broken) == "cache_unavailable"
        assert (await lab.publications(c))[0]["error"] == "cache_unavailable"

        queued = (await c.post(url, json={"target_id": target})).json()
        assert (await c.patch(f"/api/publish-targets/{target}", json={"enabled": False})).status_code == 200
        assert await publishing.publish(lab.factory, uuid.UUID(queued["id"]), deps) == "target_disabled"
        assert (await c.patch(f"/api/publish-targets/{target}", json={"enabled": True})).status_code == 200

        # A queued publication of a series that has no approved correction (any more).
        pid = uuid.uuid4()
        lab.env.sql(
            "INSERT INTO publications (org_id, workspace_id, id, target_id, series_id) "
            "VALUES (:o, :w, :id, :t, :s)",
            o=DEFAULT_ORG_ID,
            w=DEFAULT_WORKSPACE_ID,
            id=pid,
            t=target,
            s=other,
        )
        assert await publishing.publish(lab.factory, pid, deps) == "not_corrected"
        # Coverage gone: there is nothing to write.
        queued = (await c.post(url, json={"target_id": target})).json()
        lab.env.sql("DELETE FROM coverage WHERE series_id = :s", s=lab.sid)
        assert await publishing.publish(lab.factory, uuid.UUID(queued["id"]), deps) == "no_data"
        states = lab.env.sql("SELECT status, error, finished_at FROM publications")
        assert all(s.status == "failed" and s.error and s.finished_at for s in states) and len(states) == 9
    assert not lab.root.exists()
    assert lab.env.scalar("SELECT count(*) FROM corrections WHERE status = 'approved'") == 2
    assert "secret-bucket" not in str(lab.env.sql("SELECT error FROM publications"))


async def test_one_target_failing_does_not_stop_the_others(lab):
    """A folder that cannot be written fails its target's publication; the table target of
    the same approval is published, and the approval answers as ever."""
    async with lab.client() as c:
        first = await lab.target(c, "A folder")
        table = await lab.target(c, "B table", "sql_table")
        last = await lab.target(c, "C folder", folder="c")
    # The first target's folder is a file; the root itself is fine.
    (lab.root / WS).mkdir(parents=True)
    (lab.root / WS / "billing").write_text("in the way")
    async with lab.client() as c:
        approved = await lab.approve(c, "mask", 20, 22)
        assert approved["status"] == "approved"
        found = {p["target"]["id"]: p for p in await lab.publications(c)}
        assert (found[first]["status"], found[first]["error"]) == ("failed", "write_failed")
        assert (found[table]["status"], found[table]["rows"]) == ("published", len(RAW))
        assert (found[last]["status"], found[last]["location"]) == (
            "published",
            f"{WS}/c/{lab.sid}.parquet",
        )
        assert len(lab.samples(table)) == len(RAW) and lab.file("c").exists()
        assert (lab.root / WS / "billing").read_text() == "in the way"


async def test_tenancy(lab):
    """Files lie under the workspace's folder and rows carry its ids; a target of another
    workspace or org is 404, and an approval publishes to its own workspace's targets only."""
    second = uuid.uuid4()
    lab.env.sql(
        "INSERT INTO workspaces (id, org_id, name) VALUES (:id, :o, 'second')", id=second, o=DEFAULT_ORG_ID
    )
    elsewhere = {"X-Tabayyun-Workspace": str(second)}
    async with lab.client() as c:
        target = await lab.target(c, "Billing export")
        table = await lab.target(c, "Analytics", "sql_table")
    async with lab.client(headers=elsewhere) as other:
        # The same name and folder in another workspace are its own (and so is the folder's lock).
        foreign = await lab.target(other, "Billing export")
        assert [t["id"] for t in (await other.get("/api/publish-targets")).json()["items"]] == [foreign]
        for method, path, body in (
            ("GET", f"/api/publish-targets/{target}", None),
            ("PATCH", f"/api/publish-targets/{target}", {"enabled": False}),
            ("DELETE", f"/api/publish-targets/{target}", None),
            ("POST", f"/api/series/{lab.sid}/publish", {"target_id": foreign}),
            ("GET", f"/api/series/{lab.sid}/publications", None),
            ("GET", f"/api/series/{lab.sid}/export", None),
        ):
            assert (await other.request(method, path, json=body)).status_code == 404, (method, path)
    async with lab.client() as c:
        await lab.approve(c, "mask", 20, 22)
        assert {p["target"]["id"] for p in await lab.publications(c)} == {target, table}
        answer = await c.post(f"/api/series/{lab.sid}/publish", json={"target_id": foreign})
        assert answer.status_code == 404
        assert sorted(p.relative_to(lab.root).as_posix() for p in lab.root.rglob("*.parquet")) == [
            f"{WS}/billing/{lab.sid}.parquet"
        ]
        assert {(r[5], r[6]) for r in lab.samples(table)} == {(DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID)}
        assert lab.env.sql("SELECT DISTINCT org_id, workspace_id FROM publications") == [
            (DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID)
        ]
        assert lab.env.scalar("SELECT requested_by FROM publications LIMIT 1") == BOOTSTRAP_USER_ID
    async with lab.client(BOB, org=ORG_B) as bob:
        assert (await bob.get("/api/publish-targets")).json() == {"items": []}
        for method, path, body in (
            ("GET", f"/api/publish-targets/{target}", None),
            ("PATCH", f"/api/publish-targets/{target}", {"enabled": False}),
            ("DELETE", f"/api/publish-targets/{target}", None),
            ("POST", f"/api/series/{lab.sid}/publish", {"target_id": target}),
            ("GET", f"/api/series/{lab.sid}/publications", None),
            ("GET", f"/api/series/{lab.sid}/export", None),
        ):
            assert (await bob.request(method, path, json=body)).status_code == 404, (method, path)
    async with lab.client(NED) as stranger:
        assert (await stranger.get("/api/publish-targets")).status_code == 404
    assert lab.env.scalar("SELECT enabled FROM publish_targets WHERE id = :t", t=target) is True
    assert at(0)  # the lab's hours are those of the corrections tests

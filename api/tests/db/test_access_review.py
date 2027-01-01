"""The access review (spec 094) against PostgreSQL as the app login: every section of a
seeded org, one hash for both formats, no secret in either, the formula guard, who may call
it, and the sign-off with its rules.

The gate in order (401 without a session, 403 without a fresh passkey) is walked for every
`/api/admin` route by `test_admin_gate.py`, and the refusal of an API token by the walk in
`test_api_tokens.py`; both read the route list from the app, so the three routes of this
spec are in them.

No assertion message here holds a token or a secret.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from admin_support import ADAM, ALICE, BOB, MIA, NED, ORG_B
from tabayyun.db.models import DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID
from tabayyun.services.admin import access_review

SECRET = "test-session-secret-0123456789abcdef"
PASSWORD = "link-password-for-tests-only"
ISSUER = "https://keycloak.test/realms/tabayyun"
URL = "/api/admin/access-review"
ATTESTATIONS = URL + "/attestations"
SHA_HEADER = "X-Tabayyun-Content-SHA256"
SECTIONS = list(access_review.SECTIONS)


class Seeded:
    """What `seeded` made, and every secret value that must never show in an export."""

    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}
        self.ids: dict[str, str] = {}

    def keep(self, label: str, value: str | bytes | None) -> None:
        """Remember a secret; bytes (a stored hash) in the encodings an export could use."""
        assert value, label
        if isinstance(value, bytes):
            self.secrets[label + " hex"] = value.hex()
            self.secrets[label + " base64"] = base64.b64encode(value).decode()
            self.secrets[label + " base64url"] = base64.urlsafe_b64encode(value).decode()
        else:
            self.secrets[label] = value


async def post(client, path: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await client.post(path, json=body)
    assert r.status_code == 201, (path, r.status_code)
    return dict(r.json())


@pytest.fixture
async def seeded(admin_env):
    """The default org with a team, a team role, a service account with two tokens (one
    revoked), an embed key, an open invitation, a link share with a password, a grant to a
    user and one to a team; logins of Alice; and org B with an account of its own."""
    made = Seeded()
    made.keep("session secret", SECRET)
    made.keep("link password", PASSWORD)
    async with admin_env.client(ALICE, session_secret=SECRET) as alice:
        ops = await post(alice, "/api/admin/teams", {"name": "ops"})
        await post(alice, "/api/admin/teams", {"name": "=empty()"})
        assert (await alice.put(f"/api/admin/teams/{ops['id']}/members/{MIA}")).status_code == 204
        assert (
            await alice.put(
                f"/api/admin/workspaces/{DEFAULT_WORKSPACE_ID}/teams/{ops['id']}", json={"role": "editor"}
            )
        ).status_code == 204
        account = await post(alice, "/api/service-accounts", {"name": "nightly export", "role": "editor"})
        tokens = f"/api/service-accounts/{account['id']}/tokens"
        live = await post(alice, tokens, {"name": "job"})
        ended = await post(alice, tokens, {"name": "old job", "role": "viewer"})
        assert (await alice.delete(f"/api/api-tokens/{ended['id']}")).status_code == 204
        for label, token in (("live token", live), ("revoked token", ended)):
            made.keep(label, token["token"])
            made.keep(label + " prefix", token["prefix"])
        key = await post(
            alice, "/api/embed-keys", {"name": "portal", "origins": ["https://portal.example.com"]}
        )
        made.keep("embed secret", key["secret"])
        await post(alice, "/api/admin/invitations", {"email": "+new@example.test", "org_role": "member"})
        link = await post(
            alice,
            "/api/shares",
            {
                "resource_type": "overview",
                "subject": {"type": "link"},
                "label": "for the board",
                "password": PASSWORD,
            },
        )
        made.keep("link token", link["token"])
        await post(
            alice, "/api/shares", {"resource_type": "findings", "subject": {"type": "user", "id": str(NED)}}
        )
        await post(
            alice, "/api/shares", {"resource_type": "overview", "subject": {"type": "team", "id": ops["id"]}}
        )
        made.ids = {"team": ops["id"], "account": account["id"], "token": live["id"], "key": key["id"]}
    for n, row in enumerate(admin_env.sql("SELECT token_hash FROM api_tokens ORDER BY id")):
        made.keep(f"token hash {n}", bytes(row.token_hash))
    [share] = admin_env.sql("SELECT token_hash, password_hash FROM shares WHERE subject_type = 'link'")
    made.keep("link token hash", bytes(share.token_hash))
    made.keep("link password hash", share.password_hash)
    admin_env.sql(
        "INSERT INTO user_identities (issuer, subject, user_id, email_at_login, last_login_at) "
        "VALUES (:iss, 'sub-alice', :u, 'alice@example.test', '2026-12-01T10:00:00Z')",
        iss=ISSUER,
        u=ALICE,
    )
    # A name that a spreadsheet would run, and a disabled member.
    admin_env.sql("UPDATE users SET display_name = '@SUM(1+1)' WHERE id = :u", u=MIA)
    admin_env.sql("UPDATE users SET disabled_at = now() WHERE id = :u", u=NED)
    # Org B has access of its own, which must not show in the default org's export.
    async with admin_env.client(BOB, org=ORG_B, session_secret=SECRET) as bob:
        await post(bob, "/api/admin/teams", {"name": "b-team"})
        await post(bob, "/api/admin/invitations", {"email": "b-guest@example.test", "org_role": "member"})
    made.env = admin_env
    return made


def parse(body: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(body, newline="")))


async def test_every_section_in_json(seeded):
    """Each section lists what the org holds, by its own keys, and nothing of org B."""
    async with seeded.env.client(ADAM, session_secret=SECRET) as adam:
        r = await adam.get(URL)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert set(body) == {"generated_at", "org", "sha256", *SECTIONS}
    assert body["org"]["id"] == str(DEFAULT_ORG_ID)
    members = {m["email"]: m for m in body["members"]}
    assert list(members) == sorted(members) and set(members) == {
        "adam@example.test",
        "alice@example.test",
        "mia@example.test",
        "ned@example.test",
    }
    alice = members["alice@example.test"]
    assert (alice["org_role"], alice["identities"], alice["disabled"]) == ("owner", [ISSUER], False)
    assert alice["last_sign_in_at"] == "2026-12-01T10:00:00.000000Z"
    assert members["ned@example.test"]["disabled"] is True
    assert members["adam@example.test"]["last_sign_in_at"] is None
    ways = {(w["email"], w["role"], w["via"], w["team"]) for w in body["workspace_access"]}
    assert ways == {
        ("adam@example.test", "admin", "org_role", None),
        ("alice@example.test", "admin", "org_role", None),
        ("mia@example.test", "viewer", "direct", None),
        ("mia@example.test", "editor", "team", "ops"),
    }
    assert [(t["team"], t["email"]) for t in body["teams"]] == [
        ("=empty()", None),
        ("ops", "mia@example.test"),
    ]
    [account] = body["service_accounts"]
    assert (account["user_id"], account["name"], account["role"], account["created_by"]) == (
        seeded.ids["account"],
        "nightly export",
        "editor",
        "alice@example.test",
    )
    assert [(t["name"], t["role"], t["revoked"]) for t in body["api_tokens"]] == [
        ("job", "editor", False),
        ("old job", "viewer", True),
    ]
    assert body["api_tokens"][0]["id"] == seeded.ids["token"]
    assert set(body["api_tokens"][0]) == set(access_review.SECTIONS["api_tokens"])
    assert [(k["id"], k["name"]) for k in body["embed_keys"]] == [(seeded.ids["key"], "portal")]
    [invitation] = body["invitations"]
    assert (invitation["email"], invitation["org_role"], invitation["invited_by"]) == (
        "+new@example.test",
        "member",
        "alice@example.test",
    )
    shares = sorted((s["resource_type"], s["subject_type"], s["subject"]) for s in body["shares"])
    assert shares == [
        ("findings", "user", "ned@example.test"),
        ("overview", "link", "for the board"),
        ("overview", "team", "ops"),
    ]
    assert "b-team" not in r.text and "b-guest" not in r.text and "bob@" not in r.text
    # No service account among the people, and the bootstrap user nowhere.
    assert "bootstrap@" not in r.text and "nightly export" not in str(body["members"])


async def test_both_formats_carry_one_hash_and_the_same_rows(seeded):
    """The CSV's hash is of its bytes; the JSON of the same state names the same hash and
    holds the same rows; a second export of an unchanged org gives the same bytes."""
    async with seeded.env.client(ALICE, session_secret=SECRET) as alice:
        as_csv = await alice.get(URL, params={"format": "csv"})
        as_json = await alice.get(URL, params={"format": "json"})
        again = await alice.get(URL, params={"format": "csv"})
        assert (await alice.get(URL, params={"format": "xml"})).status_code == 422
    assert as_csv.status_code == 200 and as_csv.headers["content-type"] == "text/csv; charset=utf-8"
    assert as_csv.headers["content-disposition"].startswith('attachment; filename="tabayyun-access-review-')
    sha = hashlib.sha256(as_csv.content).hexdigest()
    assert as_csv.headers[SHA_HEADER] == sha == as_json.json()["sha256"]
    assert again.content == as_csv.content
    rows = parse(as_csv.text)
    assert list(rows[0]) == list(access_review.CSV_COLUMNS) and list(rows[0])[0] == "section"
    body = as_json.json()
    assert [r["section"] for r in rows] == [name for name in SECTIONS for _ in body[name]]
    assert access_review.digest(access_review.to_csv({name: body[name] for name in SECTIONS})) == sha
    # A change of the state is a change of the hash.
    async with seeded.env.client(ALICE, session_secret=SECRET) as alice:
        await post(alice, "/api/admin/teams", {"name": "later"})
        changed = await alice.get(URL, params={"format": "csv"})
    assert changed.headers[SHA_HEADER] != sha


async def test_no_secret_in_either_format(seeded):
    """Neither a token, a prefix, a key, a password nor any stored hash is in the bytes of
    an export, whichever encoding a hash could take."""
    kept = len(seeded.secrets)
    assert kept == 18
    async with seeded.env.client(ALICE, session_secret=SECRET) as alice:
        for fmt in ("json", "csv"):
            r = await alice.get(URL, params={"format": fmt})
            assert r.status_code == 200
            found = [label for label, value in seeded.secrets.items() if value.encode() in r.content]
            assert found == [], fmt
            lowered = r.content.lower()
            for word in (b"token_hash", b"password_hash", b"prefix", b"secret", b"tby_"):
                assert word not in lowered, (fmt, word)


async def test_csv_cells_that_start_a_formula_get_an_apostrophe(seeded):
    """Names and emails a person chose cannot become a formula in a spreadsheet."""
    async with seeded.env.client(ALICE, session_secret=SECRET) as alice:
        text = (await alice.get(URL, params={"format": "csv"})).text
    rows = parse(text)
    cells = {cell for row in rows for cell in row.values()}
    assert {"'@SUM(1+1)", "'=empty()", "'+new@example.test"} <= cells
    assert not [c for c in cells if c.startswith(("=", "+", "-", "@", "\t", "\r"))]
    assert text.endswith("\r\n") and "\r\n" in text


async def test_each_export_is_an_audit_event(seeded):
    """`access_review.exported` with the format, the hash and the rows per section."""
    async with seeded.env.client(ADAM, session_secret=SECRET) as adam:
        body = (await adam.get(URL)).json()
        sha = (await adam.get(URL, params={"format": "csv"})).headers[SHA_HEADER]
    first, second = seeded.env.events(access_review.EXPORTED)
    assert (first.actor_user_id, first.target_type, first.target_id) == (ADAM, "org", str(DEFAULT_ORG_ID))
    assert first.details == {
        "format": "json",
        "sha256": body["sha256"],
        "rows": {name: len(body[name]) for name in SECTIONS},
    }
    assert (second.details["format"], second.details["sha256"]) == ("csv", sha)


async def test_only_org_admins_reach_the_routes(seeded):
    """A member, with or without a workspace role, is refused on all three; nothing is
    written but the refusals."""
    async with seeded.env.client(MIA) as mia:
        for method, path, body in (
            ("GET", URL, None),
            ("GET", ATTESTATIONS, None),
            ("POST", ATTESTATIONS, {"sha256": "0" * 64, "note": ""}),
        ):
            r = await mia.request(method, path, json=body)
            assert (r.status_code, r.json()) == (403, {"detail": "forbidden"}), (method, path)
    assert not seeded.env.events(access_review.EXPORTED)
    assert not seeded.env.events(access_review.ATTESTED)


async def test_an_attestation_needs_a_known_export_and_is_listed(seeded):
    """A sign-off names the hash of an export of this org from the last 30 days; it is an
    audit event and is listed newest first with who made it."""
    env = seeded.env
    async with env.client(ALICE, session_secret=SECRET) as alice, env.client(ADAM) as adam:
        assert (await alice.get(ATTESTATIONS)).json() == []
        unknown = await alice.post(ATTESTATIONS, json={"sha256": "a" * 64, "note": "reviewed"})
        assert (unknown.status_code, unknown.json()) == (422, {"detail": "unknown_export"})
        for bad in (
            {"sha256": "xyz"},
            {"sha256": "A" * 64},
            {"note": "no hash"},
            {"sha256": "a" * 64, "note": "n" * 2001},
        ):
            assert (await alice.post(ATTESTATIONS, json=bad)).status_code == 422
        sha = (await alice.get(URL, params={"format": "csv"})).headers[SHA_HEADER]
        done = await alice.post(ATTESTATIONS, json={"sha256": sha, "note": "Q4: Ned removed from ops"})
        assert done.status_code == 201
        assert done.json()["actor"]["email"] == "alice@example.test"
        assert (done.json()["sha256"], done.json()["note"]) == (sha, "Q4: Ned removed from ops")
        # Another admin signs the same export off, without a note.
        second = await adam.post(ATTESTATIONS, json={"sha256": sha})
        assert second.status_code == 201 and second.json()["note"] == ""
        listed = (await adam.get(ATTESTATIONS)).json()
    assert [(a["id"], a["actor"]["email"]) for a in listed] == [
        (second.json()["id"], "adam@example.test"),
        (done.json()["id"], "alice@example.test"),
    ]
    events = env.events(access_review.ATTESTED)
    assert [str(e.id) for e in events] == [done.json()["id"], second.json()["id"]]
    assert events[0].details == {"sha256": sha, "note": "Q4: Ned removed from ops"}
    assert (events[0].actor_user_id, events[0].target_type) == (ALICE, "org")


async def test_an_export_older_than_thirty_days_or_of_another_org_cannot_be_attested(seeded):
    env = seeded.env
    async with env.client(ALICE, session_secret=SECRET) as alice:
        sha = (await alice.get(URL, params={"format": "csv"})).headers[SHA_HEADER]
    # The owner's connection moves the export back in time: the app role could not.
    env.sql(
        "UPDATE audit_events SET created_at = now() - interval '31 days' WHERE action = :a",
        a=access_review.EXPORTED,
    )
    async with env.client(ALICE) as alice, env.client(BOB, org=ORG_B) as bob:
        old = await alice.post(ATTESTATIONS, json={"sha256": sha, "note": ""})
        assert (old.status_code, old.json()) == (422, {"detail": "unknown_export"})
        env.sql("UPDATE audit_events SET created_at = now() WHERE action = :a", a=access_review.EXPORTED)
        other = await bob.post(ATTESTATIONS, json={"sha256": sha, "note": ""})
        assert (other.status_code, other.json()) == (422, {"detail": "unknown_export"})
        assert (await bob.get(ATTESTATIONS)).json() == []
        assert (await alice.post(ATTESTATIONS, json={"sha256": sha, "note": ""})).status_code == 201
    assert len(env.events(access_review.ATTESTED)) == 1


async def test_the_export_reads_one_snapshot(seeded, monkeypatch):
    """A change committed while the export runs is in none of its sections: the read is one
    `REPEATABLE READ` transaction."""
    env = seeded.env
    team = uuid.uuid4()
    teams = access_review._teams

    async def teams_after_a_commit(session, org_id):
        level = (await session.execute(text("SHOW transaction_isolation"))).scalar_one()
        read_only = (await session.execute(text("SHOW transaction_read_only"))).scalar_one()
        assert (level, read_only) == ("repeatable read", "on")
        # Committed by another connection after the snapshot was taken by `_members`.
        env.sql(
            "INSERT INTO teams (id, org_id, name) VALUES (:id, :o, 'mid-export')", id=team, o=DEFAULT_ORG_ID
        )
        env.sql(
            "INSERT INTO workspace_team_roles (org_id, workspace_id, team_id, role) "
            "VALUES (:o, :w, :t, 'viewer')",
            o=DEFAULT_ORG_ID,
            w=DEFAULT_WORKSPACE_ID,
            t=team,
        )
        return await teams(session, org_id)

    monkeypatch.setattr(access_review, "_teams", teams_after_a_commit)
    async with env.client(ALICE, session_secret=SECRET) as alice:
        during = await alice.get(URL)
        monkeypatch.undo()
        after = await alice.get(URL)
    assert "mid-export" not in during.text and "mid-export" in after.text
    assert during.json()["sha256"] != after.json()["sha256"]


async def test_an_export_needs_no_second_connection_while_it_holds_one(admin_env):
    """With a pool of one connection the export still answers and its event is written:
    the request gives its connection back before the snapshot takes one."""
    async with admin_env.client(ALICE, db_pool_size=1, db_pool_max_overflow=0) as alice:
        r = await alice.get(URL, params={"format": "csv"})
        assert r.status_code == 200, r.status_code
    events = admin_env.events(access_review.EXPORTED)
    assert [e.details["sha256"] for e in events] == [r.headers[SHA_HEADER]]

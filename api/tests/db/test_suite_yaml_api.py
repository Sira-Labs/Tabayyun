"""A suite's YAML form over the API (spec 047): the three routes with roles, 409 and 422s
with the place in the document, round trips, the audit log, and rules through the JSON API."""

from __future__ import annotations

import uuid

import yaml

from admin_support import ALICE, MIA
from db.test_suites_api import _dataset, _set_timezone, _suite

SPIKES = "tby.spikes"
EXAMPLE = """\
suite: Plant A, hourly
dataset: Plant A            # the dataset's name in the workspace
schedule: "5 * * * *"       # optional
enabled: true               # optional, default true
checks:
  - check: tby.completeness
  - check: tby.spikes
    params: {t: 6}
    for_each:
      - where: {name: "feeder-*", unit: [kW, MW]}
        params: {t: 8}
      - where: {kind: status}
        skip: true
  - check: tby.flatline
    enabled: false
"""
RULES = [
    {"where": {"name": "feeder-*", "unit": ["kW", "MW"]}, "params": {"t": 8}},
    {"where": {"kind": ["status"]}, "skip": True},
]
# What changes on its own between two reads of an unchanged suite: nothing.
FIELDS = ("name", "dataset_id", "dataset_name", "schedule", "enabled", "checks", "next_run_at", "updated_at")


def _message(response) -> str:
    """The message of a YAML route's 422; it starts with the place or carries the line."""
    assert response.status_code == 422, response.text
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", "yaml"], error
    return error["msg"]


def _rule_message(response) -> str:
    """The message of the JSON API's 422 for a rule: on `checks`, naming check and rule."""
    assert response.status_code == 422, response.text
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", "checks"], error
    return error["msg"]


async def test_create_read_and_replace_a_suite_as_yaml(admin_env, tmp_path):
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as alice:
        dataset = await _dataset(alice, "Plant A")
        r = await alice.post("/api/suites/yaml", json={"yaml": EXAMPLE})
        assert r.status_code == 201, r.text
        suite = r.json()
        sid = suite["id"]
        assert (suite["name"], suite["dataset_id"], suite["dataset_name"]) == (
            "Plant A, hourly",
            dataset,
            "Plant A",
        )
        assert (suite["schedule"], suite["enabled"]) == ("5 * * * *", True) and suite["next_run_at"]
        assert [(c["id"], c["enabled"], c["params"], c["rules"]) for c in suite["checks"]] == [
            ("tby.completeness", True, {}, []),
            (SPIKES, True, {"t": 6}, RULES),
            ("tby.flatline", False, {}, []),
        ]
        assert (await alice.get(f"/api/suites/{sid}")).json() == suite
        # Stored like a suite of the JSON API: a check without rules has no `rules` key.
        [stored] = admin_env.sql("SELECT checks FROM check_suites")
        assert stored.checks == [
            {"id": "tby.completeness", "enabled": True, "params": {}},
            {"id": SPIKES, "enabled": True, "params": {"t": 6}, "rules": RULES},
            {"id": "tby.flatline", "enabled": False, "params": {}},
        ]

        r = await alice.get(f"/api/suites/{sid}/yaml")
        assert r.status_code == 200 and set(r.json()) == {"yaml"}, r.text
        text = r.json()["yaml"]
        assert text == (
            "suite: Plant A, hourly\ndataset: Plant A\nschedule: 5 * * * *\nchecks:\n"
            "- check: tby.completeness\n- check: tby.spikes\n  params:\n    t: 6\n  for_each:\n"
            "  - where:\n      name: feeder-*\n      unit:\n      - kW\n      - MW\n    params:\n      t: 8\n"
            "  - where:\n      kind: status\n    skip: true\n- check: tby.flatline\n  enabled: false\n"
        )

        # Saving what was read changes nothing, field by field, and writes no audit event.
        r = await alice.put(f"/api/suites/{sid}/yaml", json={"yaml": text})
        assert r.status_code == 200, r.text
        assert r.json() == suite
        after = (await alice.get(f"/api/suites/{sid}")).json()
        assert {f: after[f] for f in FIELDS} == {f: suite[f] for f in FIELDS}
        assert (await alice.get(f"/api/suites/{sid}/yaml")).json()["yaml"] == text
        # The hand-written text is the same suite too.
        assert (await alice.put(f"/api/suites/{sid}/yaml", json={"yaml": EXAMPLE})).json() == suite
        assert admin_env.events("suite.updated") == []

        # A document replaces name, schedule, switch and checks in one go.
        other = await _dataset(alice, "Plant B")
        changed = (
            "suite: Plant B, daily\ndataset: Plant B\nenabled: false\n"
            "checks:\n  - check: tby.spikes\n    params: {t: 5}\n"
        )
        r = await alice.put(f"/api/suites/{sid}/yaml", json={"yaml": changed})
        assert r.status_code == 200, r.text
        now = r.json()
        assert (now["name"], now["dataset_id"], now["schedule"], now["enabled"]) == (
            "Plant B, daily",
            other,
            None,
            False,
        )
        assert now["next_run_at"] is None and now["updated_at"] > suite["updated_at"]
        assert [(c["id"], c["params"], c["rules"]) for c in now["checks"]] == [(SPIKES, {"t": 5}, [])]
        assert (await alice.get(f"/api/suites/{sid}/yaml")).json()["yaml"] == (
            "suite: Plant B, daily\ndataset: Plant B\nenabled: false\nchecks:\n"
            "- check: tby.spikes\n  params:\n    t: 5\n"
        )

    [created] = admin_env.events("suite.created")
    assert str(created.target_id) == sid
    assert created.details == {"name": "Plant A, hourly", "schedule": "5 * * * *", "from": "yaml"}
    [updated] = admin_env.events("suite.updated")
    assert str(updated.target_id) == sid
    assert updated.details == {
        "name": ["Plant A, hourly", "Plant B, daily"],
        "dataset_id": [dataset, other],
        "schedule": ["5 * * * *", None],
        "enabled": [True, False],
        "checks": ["changed", "changed"],
        "from": "yaml",
    }


async def test_roles_and_unknown_suites(admin_env, tmp_path):
    settings = {"cache_url": str(tmp_path)}
    async with admin_env.client(ALICE, **settings) as alice:
        await _dataset(alice, "Plant A")
        sid = (await alice.post("/api/suites/yaml", json={"yaml": EXAMPLE})).json()["id"]
        text = (await alice.get(f"/api/suites/{sid}/yaml")).json()["yaml"]
        for bad in (str(uuid.uuid4()), "not-an-id"):
            assert (await alice.get(f"/api/suites/{bad}/yaml")).status_code == 404
            assert (await alice.put(f"/api/suites/{bad}/yaml", json={"yaml": text})).status_code == 404
        # The body is `{yaml}` and nothing else.
        assert (await alice.put(f"/api/suites/{sid}/yaml", json={"yaml": text, "x": 1})).status_code == 422
        assert (await alice.put(f"/api/suites/{sid}/yaml", json={"text": text})).status_code == 422
        assert (await alice.post("/api/suites/yaml", json={"yaml": 5})).status_code == 422
    async with admin_env.client(MIA, **settings) as mia:
        # A viewer reads the YAML and writes none.
        assert (await mia.get(f"/api/suites/{sid}/yaml")).json() == {"yaml": text}
        assert (await mia.put(f"/api/suites/{sid}/yaml", json={"yaml": text})).status_code == 403
        renamed = text.replace("Plant A, hourly", "mine")
        assert (await mia.post("/api/suites/yaml", json={"yaml": renamed})).status_code == 403
    assert admin_env.scalar("SELECT count(*) FROM check_suites") == 1
    assert len(admin_env.events("suite.created")) == 1 and admin_env.events("suite.updated") == []


async def test_a_refused_document_stores_nothing(admin_env, tmp_path):
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as alice:
        await _dataset(alice, "Plant A")
        suite = (await alice.post("/api/suites/yaml", json={"yaml": EXAMPLE})).json()
        sid = suite["id"]
        new = EXAMPLE.replace("Plant A, hourly", "another")
        cases = [
            # The acceptance criterion: an anchor, a duplicate key, an unknown key, an unknown
            # check, an unknown dataset.
            (
                new.replace("params: {t: 6}", "params: &p {t: 6}"),
                "line 8: anchors and aliases are not allowed",
            ),
            (new.replace("enabled: true ", "suite: twice "), "line 4: key `suite` is given twice"),
            (new.replace("    enabled: false", "    disabled: true"), "checks[2].disabled: unknown key"),
            (new.replace("schedule:", "cron:"), "cron: unknown key (allowed: suite, dataset"),
            (new.replace("tby.flatline", "tby.flat"), "checks[2].check: unknown check `tby.flat`"),
            (new.replace("dataset: Plant A ", "dataset: Plant Z "), "dataset: no dataset named `Plant Z`"),
            # Other things the document can get wrong.
            (
                new.replace("{t: 8}", "{treshold: 8}"),
                "checks[1].for_each[0].params.treshold: `tby.spikes` has",
            ),
            (new.replace("[kW, MW]", "[]"), "checks[1].for_each[0].where.unit: must name at least one"),
            (new.replace("{kind: status}", "{kind: on}"), "checks[1].for_each[1].where.kind: must be text"),
            (new.replace("another", "2026"), "suite: must be text (quote it"),
            (new.replace("another", '"a\\0b"'), "suite: must not contain a NUL character"),
            (new.replace("another", "x" * 257), "suite: must be 1 to 256 characters"),
            (new.replace('"5 * * * *"', '"* * * * *"'), "schedule: must not fire more often"),
            (new.replace("dataset: Plant A ", "# no dataset "), "dataset: is required"),
            (new.replace("{t: 6}", "{t: .nan}"), "checks[1].params.t: must be a finite number"),
            ("- a\n- b\n", "the document must be a mapping"),
            ("suite: [\n", "not YAML: line 2:"),
            ("#" * (256 * 1024 + 1), "the YAML is larger than 256 KiB"),
        ]
        for text, message in cases:
            for response in (
                await alice.post("/api/suites/yaml", json={"yaml": text}),
                await alice.put(f"/api/suites/{sid}/yaml", json={"yaml": text}),
            ):
                # A document without `dataset` keeps the dataset of the suite it replaces.
                if message.startswith("dataset: is required") and response.request.method == "PUT":
                    assert response.status_code == 200, response.text
                    undo = await alice.put(f"/api/suites/{sid}/yaml", json={"yaml": EXAMPLE})
                    assert undo.status_code == 200, undo.text
                    continue
                assert _message(response).startswith(message), (message, response.text)
        assert admin_env.scalar("SELECT count(*) FROM check_suites") == 1
        after = (await alice.get(f"/api/suites/{sid}")).json()
        assert {f: after[f] for f in FIELDS if f != "updated_at"} == {
            f: suite[f] for f in FIELDS if f != "updated_at"
        }

        # A taken name is a 409, as in the JSON API.
        assert (await alice.post("/api/suites/yaml", json={"yaml": EXAMPLE})).status_code == 409
        second = (await alice.post("/api/suites/yaml", json={"yaml": new})).json()
        r = await alice.put(f"/api/suites/{second['id']}/yaml", json={"yaml": EXAMPLE})
        assert (r.status_code, r.json()["detail"]) == (409, "a suite with this name already exists")
        assert (await alice.get(f"/api/suites/{second['id']}")).json()["name"] == "another"


async def test_a_json_suite_with_rules_exports_and_imports_to_the_same_checks(admin_env, tmp_path):
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as alice:
        dataset = await _dataset(alice, "1e3")
        checks = [
            {"id": "tby.completeness"},
            {
                "id": SPIKES,
                "params": {"window": 11, "t": 6, "cluster_gap": "2h"},
                "rules": [
                    {
                        "where": {"name": "*", "unit": "1e3", "kind": ["status", "counter"]},
                        "params": {"t": 8.5},
                    },
                    {"where": {"metadata": {"site": "yes", "line": 3, "spare": True}}, "skip": True},
                    {"where": {"unit": ["kW", "MW"]}, "params": {"max_width": 2, "cluster_gap": "auto"}},
                ],
            },
            {"id": "tby.flatline", "enabled": False, "params": {"min_duration": "1h"}},
            {"id": "tby.balance_residual", "params": {"k": 4}},
        ]
        # A suite named like a YAML boolean, a dataset and a unit like a number, a glob `*`.
        suite = await _suite(alice, dataset, name="yes", checks=checks)
        assert suite["checks"][1]["rules"][0]["where"] == {
            "name": "*",
            "unit": ["1e3"],
            "kind": ["status", "counter"],
        }
        text = (await alice.get(f"/api/suites/{suite['id']}/yaml")).json()["yaml"]
        assert text.startswith("suite: 'yes'\ndataset: \"1e3\"\n")
        assert yaml.safe_load(text)["checks"][1]["for_each"][0]["where"] == {
            "name": "*",
            "unit": "1e3",
            "kind": ["status", "counter"],
        }

        r = await alice.put(f"/api/suites/{suite['id']}/yaml", json={"yaml": text})
        assert r.status_code == 200, r.text
        assert r.json() == suite
        copy = await alice.post("/api/suites/yaml", json={"yaml": text.replace("'yes'", "copy", 1)})
        assert copy.status_code == 201, copy.text
        assert copy.json()["checks"] == suite["checks"]
        rows = admin_env.sql("SELECT checks FROM check_suites")
        assert rows[0].checks == rows[1].checks
        assert admin_env.events("suite.updated") == []


async def test_datasets_are_named_and_a_deleted_one_is_left_out(admin_env, tmp_path):
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as alice:
        first = await _dataset(alice, "Plant A")
        suite = (await alice.post("/api/suites/yaml", json={"yaml": EXAMPLE})).json()
        sid = suite["id"]
        text = (await alice.get(f"/api/suites/{sid}/yaml")).json()["yaml"]

        # Dataset names are not unique. The suite's own dataset is kept; a new suite must say.
        twin = await _dataset(alice, "Plant A")
        assert twin != first
        assert (await alice.put(f"/api/suites/{sid}/yaml", json={"yaml": text})).json() == suite
        again = text.replace("Plant A, hourly", "second")
        message = _message(await alice.post("/api/suites/yaml", json={"yaml": again}))
        assert message.startswith("dataset: several datasets are named `Plant A`")
        assert (await alice.delete(f"/api/datasets/{twin}")).status_code == 204

        # A suite whose dataset was deleted has no `dataset` key, and saving that keeps it so.
        assert (await alice.delete(f"/api/datasets/{first}")).status_code == 204
        gone = (await alice.get(f"/api/suites/{sid}")).json()
        assert gone["dataset_id"] is None
        orphan = (await alice.get(f"/api/suites/{sid}/yaml")).json()["yaml"]
        assert orphan == text.replace("dataset: Plant A\n", "") and "dataset" not in yaml.safe_load(orphan)
        r = await alice.put(f"/api/suites/{sid}/yaml", json={"yaml": orphan})
        assert r.status_code == 200 and r.json() == gone, r.text
        # The old text names a dataset that is gone.
        assert _message(await alice.put(f"/api/suites/{sid}/yaml", json={"yaml": text})).startswith(
            "dataset: no dataset named `Plant A`"
        )
        # A document gives the suite a dataset again.
        await _dataset(alice, "Plant C")
        r = await alice.put(
            f"/api/suites/{sid}/yaml",
            json={"yaml": orphan.replace("schedule:", "dataset: Plant C\nschedule:")},
        )
        assert r.status_code == 200 and r.json()["dataset_name"] == "Plant C", r.text


async def test_rules_through_the_json_api(admin_env, tmp_path):
    """Each validation rule of the Interface: 422 on `checks`, naming the check and the rule."""
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as alice:
        dataset = await _dataset(alice)
        skip = {"where": {"unit": "kW"}, "skip": True}

        def spikes(*rules: object) -> dict:
            return {
                "checks": [{"id": "tby.completeness"}, {"id": SPIKES, "params": {"t": 6}, "rules": rules}]
            }

        cases = [
            # `where`: at least one condition, of the keys there are.
            (spikes({"where": {}, "skip": True}), "rules[0].where: needs at least one of name, unit, kind"),
            (spikes({"skip": True}), "rules[0]: needs `where`"),
            (spikes({"where": {"tag": "a"}, "skip": True}), "rules[0].where.tag: unknown key"),
            # `name`: a glob of at most 200 characters.
            (
                spikes({"where": {"name": "a" * 201}, "skip": True}),
                "rules[0].where.name: must be at most 200",
            ),
            (spikes({"where": {"name": 7}, "skip": True}), "rules[0].where.name: must be text"),
            # `unit` and `kind`: one value or a list of at most 20.
            (spikes({"where": {"unit": []}, "skip": True}), "rules[0].where.unit: must name at least one"),
            (
                spikes({"where": {"unit": ["kW"] * 21}, "skip": True}),
                "rules[0].where.unit: must name at most 20",
            ),
            (spikes({"where": {"kind": "valve"}, "skip": True}), "rules[0].where.kind: must be one of"),
            (
                spikes(skip, {"where": {"kind": ["status", 1]}, "skip": True}),
                "rules[1].where.kind[1]: must be",
            ),
            # `metadata`: keys with scalar values.
            (
                spikes({"where": {"metadata": {"a": [1]}}, "skip": True}),
                "rules[0].where.metadata.a: must be text",
            ),
            (
                spikes({"where": {"metadata": {}}, "skip": True}),
                "rules[0].where.metadata: needs at least one",
            ),
            # Exactly one of `params` (not empty) and `skip: true`.
            (spikes({"where": {"unit": "kW"}}), "rules[0]: needs exactly one of `params` and `skip: true`"),
            (spikes(skip | {"params": {"t": 8}}), "rules[0]: needs exactly one of"),
            (spikes({"where": {"unit": "kW"}, "params": {}}), "rules[0].params: must name at least one"),
            (spikes({"where": {"unit": "kW"}, "skip": False}), "rules[0].skip: must be `true`"),
            # Parameters the check has, and merged parameters the core accepts.
            (
                spikes({"where": {"unit": "kW"}, "params": {"treshold": 8}}),
                "rules[0].params.treshold: `tby.spi",
            ),
            (spikes(skip, {"where": {"unit": "MW"}, "params": {"t": "high"}}), "rules[1].params: "),
            (spikes({"where": {"unit": "kW"}, "params": {"window": -1}}), "rules[0].params: "),
            # At most 50 rules.
            (spikes(*[skip] * 51), "rules: must hold at most 50 rules"),
        ]
        for body, message in cases:
            r = await alice.post("/api/suites", json={"name": "s", "dataset_id": dataset} | body)
            assert _rule_message(r).startswith(f"`{SPIKES}` {message}"), (message, r.text)
        # Not on a check across the series of a group.
        body = {"checks": [{"id": "tby.balance_residual", "rules": [skip]}]}
        r = await alice.post("/api/suites", json={"name": "s", "dataset_id": dataset} | body)
        assert _rule_message(r) == (
            "`tby.balance_residual` rules: rules are not allowed on a check across the series of a group"
        )
        # A rule that is not an object is the schema's 422.
        r = await alice.post("/api/suites", json={"name": "s", "dataset_id": dataset} | spikes("skip"))
        assert r.status_code == 422 and r.json()["detail"][0]["loc"][:5] == ["body", "checks", 1, "rules", 0]
        # A name with a NUL character cannot be stored: 422, not a database error.
        r = await alice.post("/api/suites", json={"name": "a\x00b", "dataset_id": dataset})
        assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "name"], r.text
        assert admin_env.scalar("SELECT count(*) FROM check_suites") == 0

        # Fifty rules are stored; a PATCH validates rules the same way and can remove them.
        suite = await _suite(alice, dataset, **spikes(*[skip] * 50))
        assert len(suite["checks"][1]["rules"]) == 50 and suite["checks"][0]["rules"] == []
        r = await alice.patch(
            f"/api/suites/{suite['id']}", json=spikes({"where": {"unit": []}, "skip": True})
        )
        assert _rule_message(r).startswith(f"`{SPIKES}` rules[0].where.unit: ")
        r = await alice.patch(f"/api/suites/{suite['id']}", json={"checks": [{"id": SPIKES}]})
        assert r.status_code == 200 and r.json()["checks"][0]["rules"] == [], r.text
        assert admin_env.sql("SELECT checks FROM check_suites")[0].checks == [
            {"id": SPIKES, "enabled": True, "params": {}}
        ]


async def test_a_yaml_suite_takes_the_workspace_timezone_for_check_5(admin_env, db_url, tmp_path):
    """Spec 060: the YAML import goes through `create_suite`, so an imported suite takes the
    workspace's zone for check 5; the export carries it and reads back unchanged."""
    sampling = "tby.sampling_regularity"
    doc = (
        "suite: Berlin, hourly\n"
        "dataset: Plant A\n"
        "checks:\n"
        "  - check: tby.sampling_regularity\n"
        "  - check: tby.spikes\n"
    )
    async with admin_env.client(ALICE, cache_url=str(tmp_path)) as alice:
        await _dataset(alice, "Plant A")
        _set_timezone(db_url, "Europe/Berlin")
        try:
            r = await alice.post("/api/suites/yaml", json={"yaml": doc})
            assert r.status_code == 201, r.text
            suite = r.json()
            assert {c["id"]: c["params"] for c in suite["checks"]} == {
                sampling: {"timezone": "Europe/Berlin"},
                SPIKES: {},
            }
            exported = (await alice.get(f"/api/suites/{suite['id']}/yaml")).json()["yaml"]
            assert "timezone: Europe/Berlin" in exported
            saved = await alice.put(f"/api/suites/{suite['id']}/yaml", json={"yaml": exported})
            assert saved.status_code == 200 and saved.json() == suite, saved.text

            # A document naming its own zone keeps it.
            own_doc = doc.replace("suite: Berlin, hourly", "suite: UTC, hourly").replace(
                "  - check: tby.sampling_regularity\n",
                "  - check: tby.sampling_regularity\n    params: {timezone: UTC}\n",
            )
            r = await alice.post("/api/suites/yaml", json={"yaml": own_doc})
            assert r.status_code == 201, r.text
            assert {c["id"]: c["params"] for c in r.json()["checks"]}[sampling] == {"timezone": "UTC"}
        finally:
            _set_timezone(db_url, "UTC")

"""The licence's questions that need no database (spec 095): which checks a run may run,
the catalogue's marks, the feature dependency, and that the core's default set written out
is the core's default set."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pyarrow as pa
import pytest

from licence_support import Clock, Issuer, licensing
from tabayyun import core
from tabayyun.licence import OFF
from tabayyun.licence import enforce as licence_enforce
from tabayyun.licence.enforce import LicenceRefusedError, builtin_checks, default_checks, mark_catalogue

MINUTE = 60_000_000_000
START = 1_767_225_600_000_000_000  # 2026-01-01T00:00:00Z


def table(n: int = 600) -> pa.Table:
    """Ten hours of minute values with a flat stretch and a spike: something for the checks."""
    values = [math.sin(i / 40.0) * 10 + 50 for i in range(n)]
    values[200:260] = [values[200]] * 60
    values[400] = 500.0
    return pa.table(
        {
            "ts": pa.array([START + i * MINUTE for i in range(n)], pa.int64()),
            "value": values,
            "quality": pa.array([192] * n, pa.int32()),
        }
    )


def status(**entitlements):
    issuer = Issuer()
    return licensing(issuer, Clock(), text=issuer.issue(**entitlements)).status()


def test_the_default_set_written_out_is_the_cores_default_set_for_one_series():
    """With a licence an upload names its checks instead of leaving them to the core: naming
    all of them must give the report the core gives by itself."""
    data = table()
    meta = core.SeriesMetaIn(id="a", unit="kW")
    now = START + 600 * MINUTE
    plain = core.run_checks(data, meta, now_ns=now, quality_col="quality")
    named = core.run_checks(
        data,
        meta,
        [core.CheckConfigIn(id=c["id"]) for c in default_checks(groups=False)],
        now_ns=now,
        quality_col="quality",
    )
    assert named.model_dump() == plain.model_dump()
    assert len(plain.findings) > 0
    assert [c["id"] for c in default_checks(groups=False)] == core.builtin_checks()


def test_the_default_set_written_out_is_the_cores_default_set_for_a_dataset():
    data = {"a": table(), "b": table(480)}
    metas = {"a": core.SeriesMetaIn(id="a", unit="kW"), "b": core.SeriesMetaIn(id="b")}
    groups = [
        {
            "id": "g",
            "name": "pair",
            "kind": "redundant",
            "members": [{"series_id": "a", "role": "member"}, {"series_id": "b", "role": "member"}],
            "params": {},
        }
    ]
    window = (START, START + 600 * MINUTE)
    common = {"window": window, "now_ns": window[1], "quality_col": "quality"}
    plain = core.run_checks_multi(data, metas, groups, **common)
    named = core.run_checks_multi(data, metas, groups, configs=default_checks(groups=True), **common)
    assert named.model_dump() == plain.model_dump()
    assert {c["id"] for c in default_checks(groups=True)} == {c["id"] for c in core.check_catalogue()}


def test_off_and_a_licence_that_allows_everything_leave_the_checks_as_they_are():
    configs = [{"id": "tby.flatline", "params": None}, {"id": "energy.pv.clipping", "params": {"x": 1}}]
    for allowing in (OFF, status(check_packs=["*"]), status(check_packs=["energy"])):
        assert builtin_checks(allowing, None).configs is None
        found = builtin_checks(allowing, configs)
        assert found.configs is configs and found.denied == () and found.skipped == []
        assert [c for c in mark_catalogue(allowing, [{"id": "energy.pv.clipping"}])] == [
            {"id": "energy.pv.clipping"}
        ]
    assert licence_enforce.denied_ids(OFF, ["energy.pv.clipping", "plugin.x.y"]) == []


def test_checks_of_a_pack_that_is_not_allowed_are_left_out_and_named():
    plain = status()
    configs = [
        {"id": "energy.wind.icing", "params": None},
        {"id": "tby.flatline", "params": {"min_duration": "1h"}},
        {"id": "energy.pv.clipping", "params": None},
    ]
    found = builtin_checks(plain, configs)
    assert found.configs == [{"id": "tby.flatline", "params": {"min_duration": "1h"}}]
    assert found.denied == ("energy.wind.icing", "energy.pv.clipping")
    assert found.skipped == [
        {"check": "energy.wind.icing", "reason": "licence"},
        {"check": "energy.pv.clipping", "reason": "licence"},
    ]
    # The default set: every generic check stays, in the core's order, none of the pack.
    default = builtin_checks(plain, None, groups=False)
    assert [c["id"] for c in default.configs or []] == [
        i for i in core.builtin_checks() if i.startswith("tby.")
    ]
    assert set(default.denied) == {i for i in core.builtin_checks() if i.startswith("energy.")}
    whole = builtin_checks(plain, None)
    assert {c["id"] for c in whole.configs or []} == {
        c["id"] for c in core.check_catalogue() if c["id"].startswith("tby.")
    }
    # Without entitlements the generic checks still run.
    missing = licensing(Issuer(), Clock()).status()
    assert builtin_checks(missing, configs).configs == [
        {"id": "tby.flatline", "params": {"min_duration": "1h"}}
    ]
    assert licence_enforce.denied_ids(
        plain, ["plugin.a.b", "tby.spikes", "plugin.a.b", "energy.pv.clipping"]
    ) == [
        "plugin.a.b",
        "energy.pv.clipping",
    ]
    assert licence_enforce.denied_ids(status(features=["plugins"]), ["plugin.a.b", "tby.spikes"]) == []


def test_the_catalogue_marks_only_what_is_not_allowed():
    catalogue = [{"id": "tby.spikes"}, {"id": "energy.pv.clipping", "scope": "series"}, {"id": "plugin.a.b"}]
    assert mark_catalogue(status(), catalogue) == [
        {"id": "tby.spikes"},
        {"id": "energy.pv.clipping", "scope": "series", "licensed": False},
        {"id": "plugin.a.b", "licensed": False},
    ]
    assert mark_catalogue(status(check_packs=["energy"], features=["plugins"]), catalogue) == catalogue
    assert "licensed" not in catalogue[1]  # the catalogue's own entries are not changed


def request_of(method: str, licensed) -> SimpleNamespace:
    return SimpleNamespace(method=method, app=SimpleNamespace(state=SimpleNamespace(licence=licensed)))


async def test_the_feature_dependency_refuses_by_name_and_lets_delete_pass():
    issuer = Issuer()
    clock = Clock()
    licensed = licensing(issuer, clock, text=issuer.issue(features=["reports"]))
    reports, explorer = licence_enforce.feature_gate("reports"), licence_enforce.feature_gate("explorer")
    for method in ("GET", "POST", "PATCH", "DELETE"):
        await reports(request_of(method, licensed))  # type: ignore[arg-type]
    for method in ("GET", "POST", "PATCH"):
        with pytest.raises(LicenceRefusedError) as refused:
            await explorer(request_of(method, licensed))  # type: ignore[arg-type]
        assert refused.value.status == 403
        assert refused.value.detail == {"code": "licence_required", "feature": "explorer"}
    await explorer(request_of("DELETE", licensed))  # type: ignore[arg-type]
    # Past the grace days the licence names nothing any more; deleting still passes.
    clock.advance(days=400)
    with pytest.raises(LicenceRefusedError):
        await reports(request_of("GET", licensed))  # type: ignore[arg-type]
    await reports(request_of("DELETE", licensed))  # type: ignore[arg-type]
    # An app without licensing at all (a test app, an older caller) is off.
    bare = SimpleNamespace(method="GET", app=SimpleNamespace(state=SimpleNamespace()))
    await explorer(bare)  # type: ignore[arg-type]
    assert licence_enforce.status_of(bare) is OFF  # type: ignore[arg-type]


def test_the_refusals_have_the_shape_the_api_answers():
    assert LicenceRefusedError.required("flight").detail == {"code": "licence_required", "feature": "flight"}
    assert LicenceRefusedError.limit("max_seats", 10, 10).detail == {
        "code": "licence_limit",
        "limit": "max_seats",
        "allowed": 10,
        "used": 10,
    }

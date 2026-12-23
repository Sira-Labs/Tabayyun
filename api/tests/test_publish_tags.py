"""The tags of a historian publish target (spec 085): the config's shape, which tag a series
is written to, and the comparison that keeps a tag a series is read from out of a write."""

from __future__ import annotations

import uuid

import pytest

from tabayyun.services import publish_tags
from tabayyun.services.publish_tags import ConfigError, normal_form, reads_from, resolve, validate_shape

PI = {"base_url": "https://pi.example.com/piwebapi", "data_server": "\\\\PISRV01"}
UA: dict[str, str] = {}
SOURCE = "0b0e1f6e-5f0c-4c57-9a0e-3f3b8f4f0a11"
SERIES = uuid.UUID("4c6a2f4e-7c1d-4a52-8e52-0d1c5b6a7e21")
FLOW = "\\\\PISRV01\\FIC101.PV"


def code(config: object) -> str:
    with pytest.raises(ConfigError) as exc:
        validate_shape(config)
    return exc.value.code


# The config's shape


def test_a_config_is_stored_with_canonical_ids_and_trimmed_tags():
    given = {"source_id": SOURCE.upper(), "suffix": ".CORR", "tags": {str(SERIES).upper(): "  FIC101.CORR "}}
    assert validate_shape(given) == {
        "source_id": SOURCE,
        "suffix": ".CORR",
        "tags": {str(SERIES): "FIC101.CORR"},
    }
    assert validate_shape({"source_id": SOURCE, "suffix": "_c"}) == {"source_id": SOURCE, "suffix": "_c"}
    # An empty map is no mapping of its own.
    assert validate_shape({"source_id": SOURCE, "suffix": "_c", "tags": {}}) == {
        "source_id": SOURCE,
        "suffix": "_c",
    }


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (None, "invalid_config"),
        ([], "invalid_config"),
        ({"source_id": SOURCE, "suffix": ".C", "folder": "x"}, "invalid_config"),
        ({"suffix": ".C"}, "unknown_source"),
        ({"source_id": "nope", "suffix": ".C"}, "unknown_source"),
        ({"source_id": 7, "suffix": ".C"}, "unknown_source"),
        ({"source_id": SOURCE}, "no_mapping"),
        ({"source_id": SOURCE, "tags": {}}, "no_mapping"),
        ({"source_id": SOURCE, "suffix": ""}, "invalid_suffix"),
        ({"source_id": SOURCE, "suffix": "x" * 65}, "invalid_suffix"),
        ({"source_id": SOURCE, "suffix": ".C\n"}, "invalid_suffix"),
        ({"source_id": SOURCE, "suffix": ".C\x00"}, "invalid_suffix"),
        ({"source_id": SOURCE, "suffix": 5}, "invalid_suffix"),
        ({"source_id": SOURCE, "tags": []}, "invalid_tags"),
        ({"source_id": SOURCE, "tags": {"not-a-series": "T"}}, "invalid_tags"),
        ({"source_id": SOURCE, "tags": {str(SERIES): ""}}, "invalid_tags"),
        ({"source_id": SOURCE, "tags": {str(SERIES): "   "}}, "invalid_tags"),
        ({"source_id": SOURCE, "tags": {str(SERIES): 5}}, "invalid_tags"),
        ({"source_id": SOURCE, "tags": {str(SERIES): "T\r\nX"}}, "invalid_tags"),
        ({"source_id": SOURCE, "tags": {str(SERIES): "x" * 1001}}, "invalid_tags"),
        ({"source_id": SOURCE, "tags": {str(SERIES): "A", str(SERIES).upper(): "B"}}, "invalid_tags"),
    ],
)
def test_a_wrong_config_has_its_code(config, expected):
    assert code(config) == expected


def test_at_most_5000_tags():
    tags = {str(uuid.UUID(int=i)): f"T{i}" for i in range(5001)}
    assert code({"source_id": SOURCE, "tags": tags}) == "invalid_tags"
    tags.popitem()
    assert len(validate_shape({"source_id": SOURCE, "tags": tags})["tags"]) == 5000


# Which tag


def test_the_map_wins_over_the_suffix_and_neither_is_no_tag():
    both = {"suffix": ".CORR", "tags": {str(SERIES): "FIC101.MAPPED"}}
    assert resolve("pi_web_api", PI, both, SERIES, FLOW) == "FIC101.MAPPED"
    assert resolve("pi_web_api", PI, {"suffix": ".CORR"}, SERIES, FLOW) == "\\\\PISRV01\\FIC101.PV.CORR"
    other = {"tags": {str(uuid.uuid4()): "X"}}
    assert resolve("pi_web_api", PI, other, SERIES, FLOW) is None
    assert resolve("pi_web_api", PI, {}, SERIES, FLOW) is None


def test_an_af_attribute_has_no_suffix_form_and_is_no_tag():
    attribute = "\\\\AFSRV01\\Plant\\Area1\\FIC101|Flow"
    assert resolve("pi_web_api", PI, {"suffix": ".CORR"}, SERIES, attribute) is None
    assert resolve("pi_web_api", PI, {"tags": {str(SERIES): attribute}}, SERIES, FLOW) is None
    assert not publish_tags.well_formed("pi_web_api", PI, attribute)
    assert not publish_tags.well_formed("pi_web_api", PI, "\\\\PISRV01\\a\\b")
    assert not publish_tags.well_formed("pi_web_api", PI, "\\\\PISRV01")


def test_the_suffix_goes_to_the_identifier_of_a_string_node_id_only():
    suffix = {"suffix": ".CORR"}
    assert resolve("opc_ua", UA, suffix, SERIES, "ns=2;s=FI101") == "ns=2;s=FI101.CORR"
    assert resolve("opc_ua", UA, suffix, SERIES, "s=FI101") == "ns=0;s=FI101.CORR"
    for node in ("ns=2;i=1001", "ns=2;g=09087e75-8e5e-499b-954f-f2a9603db28a", "ns=2;b=YWJj", "nope"):
        assert resolve("opc_ua", UA, suffix, SERIES, node) is None, node
    # A map names any node id of the server's own namespaces, and nothing else.
    assert resolve("opc_ua", UA, {"tags": {str(SERIES): "ns=3;i=7"}}, SERIES, "ns=2;i=1001") == "ns=3;i=7"
    for tag in ("nsu=urn:plant;s=FI101.CORR", "srv=1;ns=2;s=FI101.CORR", "FI101.CORR"):
        assert resolve("opc_ua", UA, {"tags": {str(SERIES): tag}}, SERIES, "ns=2;s=FI101") is None, tag


# Never the source


@pytest.mark.parametrize(
    "tag",
    [
        FLOW,
        "\\\\pisrv01\\fic101.pv",
        "FIC101.PV",
        "fic101.pv",
        "  FIC101.PV  ",
        "\\\\PISRV01\\FIC101.pv",
    ],
)
def test_a_pi_tag_that_is_a_source_point_in_any_spelling_is_read_from(tag):
    assert reads_from("pi_web_api", PI, tag, [FLOW])
    assert reads_from("pi_web_api", PI, tag, ["\\\\PISRV01\\LIC201.PV", "fic101.PV"])


def test_a_pi_tag_of_its_own_is_not_read_from():
    read = [FLOW, "\\\\PISRV01\\LIC201.PV", "\\\\AFSRV01\\Plant\\Area1\\FIC101|Flow"]
    assert not reads_from("pi_web_api", PI, "\\\\PISRV01\\FIC101.PV.CORR", read)
    assert not reads_from("pi_web_api", PI, "FIC101.PV.CORR", read)
    # The same name on another data server is another point.
    assert not reads_from("pi_web_api", PI, "\\\\OTHER\\FIC101.PV", read)
    assert reads_from("pi_web_api", PI, "\\\\OTHER\\FIC101.PV", ["\\\\other\\fic101.pv"])
    assert normal_form("pi_web_api", PI, "\\\\OTHER\\X") == "\\\\other\\x"
    assert normal_form("pi_web_api", PI, "\\\\PISRV01\\X") == normal_form("pi_web_api", PI, "x") == "x"


def test_a_tag_without_a_normal_form_counts_as_read_from():
    assert reads_from("pi_web_api", PI, "\\\\AFSRV01\\Plant\\Area1\\FIC101|Flow", [])
    assert reads_from("opc_ua", UA, "nsu=urn:plant;s=X", [])
    assert reads_from("opc_ua", UA, "not a node id", [])


@pytest.mark.parametrize(
    ("tag", "external_id"),
    [
        ("ns=2;s=FI101", "ns=2;s=FI101"),
        ("s=FI101", "ns=0;s=FI101"),
        ("ns=0;i=85", "i=85"),
        ("ns=2;i=1001", " ns=2;i=1001 "),
        ("ns=2;g=09087E75-8E5E-499B-954F-F2A9603DB28A", "ns=2;g=09087e75-8e5e-499b-954f-f2a9603db28a"),
        ("ns=2;b=YWJj", "ns=2;b=YWJj"),
        # A series read through a namespace URI is compared by its identifier, in every namespace.
        ("ns=2;s=FI101", "nsu=urn:plant;s=FI101"),
        ("ns=7;s=FI101", "nsu=urn:plant;s=FI101"),
    ],
)
def test_an_opc_ua_tag_that_is_a_source_node_is_read_from(tag, external_id):
    assert reads_from("opc_ua", UA, tag, ["ns=9;s=other", external_id])


def test_an_opc_ua_tag_of_its_own_is_not_read_from():
    read = ["ns=2;s=FI101", "ns=2;i=1001", "nsu=urn:plant;s=LI201"]
    for tag in ("ns=2;s=FI101.CORR", "ns=3;s=FI101", "ns=2;s=fi101", "ns=2;i=1002", "ns=2;s=1001"):
        assert not reads_from("opc_ua", UA, tag, read), tag
    assert normal_form("opc_ua", UA, "s=FI101") == "ns=0;s=FI101"
    assert normal_form("opc_ua", UA, "ns=2;i=5") == "ns=2;i=5"


@pytest.mark.parametrize(
    "tag",
    ["ns=65536;s=FI101.CORR", "ns=-1;s=FI101.CORR", "ns=2;i=4294967296", "ns=2;i=-1", "ns=70000;i=5"],
)
def test_a_node_id_that_cannot_be_encoded_is_no_tag(tag):
    """asyncua parses a namespace index beyond UInt16 and a numeric identifier beyond UInt32;
    neither can be sent, so neither is a tag: `invalid_tags` in a map, `no_tag` by the suffix."""
    assert normal_form("opc_ua", UA, tag) is None
    assert not publish_tags.well_formed("opc_ua", UA, tag)
    assert resolve("opc_ua", UA, {"tags": {str(SERIES): tag}}, SERIES, "ns=2;s=FI101") is None
    assert reads_from("opc_ua", UA, tag, [])


def test_node_ids_at_the_edges_of_their_ranges_are_tags():
    for tag in (
        "ns=65535;s=FI101.CORR",
        "ns=0;s=FI101.CORR",
        "ns=2;i=4294967295",
        "ns=2;i=0",
        "ns=65535;i=4294967295",
    ):
        assert normal_form("opc_ua", UA, tag) == tag, tag
    suffix = {"suffix": ".CORR"}
    assert resolve("opc_ua", UA, suffix, SERIES, "ns=65535;s=FI101") == "ns=65535;s=FI101.CORR"
    assert resolve("opc_ua", UA, suffix, SERIES, "ns=65536;s=FI101") is None
    assert resolve("opc_ua", UA, suffix, SERIES, "ns=-1;s=FI101") is None


# Another source of the type in the workspace


@pytest.mark.parametrize(
    ("tag", "elsewhere"),
    [
        ("\\\\PISRV01\\FI-101", "FI-101"),
        ("\\\\PISRV01\\FI-101", "\\\\B\\fi-101"),
        ("fi-101", "\\\\B\\FI-101"),
        ("\\\\C\\FI-101", "\\\\B\\FI-101"),
        ("FI-101", "  \\\\PISRV01\\FI-101 "),
    ],
)
def test_a_pi_tag_named_like_a_point_another_source_reads_is_read_from(tag, elsewhere):
    """Two sources may be one archive under two addresses: across sources the server part
    does not count, only the tag name, without regard to case."""
    assert not reads_from("pi_web_api", PI, tag, [FLOW])
    assert reads_from("pi_web_api", PI, tag, [FLOW], ["\\\\B\\LI-201", elsewhere])


def test_across_pi_sources_only_the_whole_tag_name_counts():
    elsewhere = ["\\\\B\\FI-101", "\\\\AFSRV01\\Plant\\Area1\\FI-101.CORR|Flow"]
    for tag in ("FI-101.CORR", "\\\\B\\FI-1010", "\\\\PISRV01\\FI-10"):
        assert not reads_from("pi_web_api", PI, tag, [], elsewhere), tag
    # Within the source the server still counts: the same name on another server is another point.
    assert not reads_from("pi_web_api", PI, "\\\\OTHER\\FIC101.PV", [FLOW])
    assert reads_from("pi_web_api", PI, "\\\\OTHER\\FIC101.PV", [], [FLOW])


@pytest.mark.parametrize(
    ("tag", "elsewhere"),
    [
        ("ns=2;s=FI101.CORR", "ns=7;s=FI101.CORR"),
        ("ns=2;s=FI101.CORR", "s=FI101.CORR"),
        ("ns=2;i=1001", "ns=3;i=1001"),
        ("ns=2;g=09087E75-8E5E-499B-954F-F2A9603DB28A", "ns=5;g=09087e75-8e5e-499b-954f-f2a9603db28a"),
    ],
)
def test_an_opc_ua_tag_with_the_identifier_of_a_node_another_source_reads_is_read_from(tag, elsewhere):
    """Namespace indexes are each server's own: across sources the identifier alone counts."""
    assert not reads_from("opc_ua", UA, tag, [elsewhere])
    assert reads_from("opc_ua", UA, tag, [], ["ns=1;s=other", elsewhere])


def test_across_opc_ua_sources_type_and_case_of_the_identifier_still_count():
    elsewhere = ["ns=7;s=FI101.CORR", "ns=7;i=1001", "not a node id"]
    for tag in ("ns=2;s=fi101.corr", "ns=2;s=1001", "ns=2;i=1002", "ns=2;s=FI101.COR"):
        assert not reads_from("opc_ua", UA, tag, [], elsewhere), tag
    assert reads_from("opc_ua", UA, "ns=2;s=FI101.CORR", [], ["nsu=urn:plant;s=FI101.CORR"])


@pytest.mark.parametrize(
    ("type_", "one", "other"),
    [
        ("pi_web_api", "\\\\PI\\FI-101.CORR", "fi-101.corr"),
        ("pi_web_api", "\\\\A\\FI-101.CORR", "\\\\B\\FI-101.Corr"),
        ("opc_ua", "ns=2;s=FI101.CORR", "ns=7;s=FI101.CORR"),
    ],
)
def test_one_point_has_one_lock_identity_whatever_source_spells_it(type_: str, one: str, other: str) -> None:
    """Two targets on two sources of the type that name one point take one lock (review of
    spec 085): the identity is the one the guard compares by across sources."""
    assert publish_tags.lock_identity(type_, one) == publish_tags.lock_identity(type_, other)


def test_different_points_have_different_lock_identities() -> None:
    assert publish_tags.lock_identity("pi_web_api", "FI-101.CORR") != publish_tags.lock_identity(
        "pi_web_api", "FI-102.CORR"
    )
    assert publish_tags.lock_identity("opc_ua", "ns=2;s=A") != publish_tags.lock_identity(
        "opc_ua", "ns=2;s=B"
    )

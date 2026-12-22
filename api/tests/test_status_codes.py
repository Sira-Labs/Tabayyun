"""`status_codes`: the vocabulary of a series' raw source codes, from its metadata (spec 084)."""

from __future__ import annotations

import pytest

from tabayyun.services.series import (
    MetadataError,
    meta_for_core,
    status_codes_of,
    validate_status_codes,
)


def test_status_codes_key_and_its_values():
    assert status_codes_of({"status_codes": "c37_118"}) == "c37_118"
    assert status_codes_of({"status_codes": "opc_ua"}) == "opc_ua"
    assert status_codes_of({}) is None
    assert status_codes_of("not a dict") is None
    # A stored value that would be refused on write is absent, as for the other metadata keys.
    assert status_codes_of({"status_codes": "modbus"}) is None
    assert status_codes_of({"status_codes": True}) is None


def test_validate_names_the_key():
    validate_status_codes({"status_codes": "c37_118"})
    validate_status_codes({})
    with pytest.raises(MetadataError) as info:
        validate_status_codes({"status_codes": "modbus"})
    assert info.value.field == "metadata.status_codes"
    assert info.value.message == "must be one of opc_ua, c37_118"


def test_meta_for_core_carries_it():
    assert meta_for_core("pmu-1", {"metadata": {"status_codes": "c37_118"}}).status_codes == "c37_118"
    assert meta_for_core("x", {}).status_codes is None
    assert meta_for_core("x", {"metadata": {"status_codes": "modbus"}}).status_codes is None

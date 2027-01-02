"""The licence file (spec 095): the format, the signature, every reason a file is refused,
the states at their boundaries with a clock the test sets, and the reload of a changed file.
Keys are made here; none is committed."""

from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from licence_support import T0, Clock, Issuer, licensing
from tabayyun.licence import FEATURES, OFF, Licensing
from tabayyun.licence import file as licence_file
from tabayyun.licence.state import RELOAD_INTERVAL_S, evaluate


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def test_a_signed_licence_is_read_with_its_fields():
    issuer = Issuer()
    text = issuer.issue(
        not_before=T0 - timedelta(days=1),
        max_series=500,
        max_seats=25,
        check_packs=["energy"],
        features=["explorer", "reports"],
    )
    assert text.startswith("TBY1.") and text.count(".") == 2 and "\n" not in text
    found = licence_file.verify(f"  {text}\n", issuer.keys)  # surrounding whitespace is ignored
    assert (found.id, found.key_id, found.customer) == ("L-0001", issuer.key_id, "Example Plant GmbH")
    assert (found.issued_at, found.not_before) == (T0, T0 - timedelta(days=1))
    assert found.expires_at == T0 + timedelta(days=365)
    held = found.entitlements
    assert (held.max_series, held.max_seats) == (500, 25)
    assert held.check_packs == {"energy"} and held.features == {"explorer", "reports"}
    assert held.allows_pack("tby") and held.allows_pack("energy") and not held.allows_pack("water")
    assert held.allows_feature("reports") and not held.allows_feature("embeds")
    # The signature is over the ASCII bytes `TBY1.<payload>`.
    prefix, payload, signature = text.split(".")
    raw = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
    issuer.private.public_key().verify(raw, f"{prefix}.{payload}".encode("ascii"))


def test_a_star_allows_every_pack_and_feature_and_null_is_no_limit():
    issuer = Issuer()
    held = licence_file.verify(issuer.issue(check_packs=["*"], features=["*"]), issuer.keys).entitlements
    assert (held.max_series, held.max_seats) == (None, None)
    assert held.allows_pack("anything") and all(held.allows_feature(f) for f in FEATURES)


def test_unknown_fields_are_ignored_and_an_unknown_feature_gates_nothing():
    """A newer licence works on an older install."""
    issuer = Issuer()
    payload = issuer.payload(features=["explorer", "teleportation"])
    payload["colour"] = "green"
    payload["entitlements"]["max_widgets"] = 3
    found = licence_file.verify(issuer.sign(payload), issuer.keys)
    assert found.entitlements.features == {"explorer"}


def _with(issuer: Issuer, **fields) -> str:
    payload = issuer.payload()
    for name, value in fields.items():
        target = payload
        *path, last = name.split("__")
        for part in path:
            target = target[part]
        if value is ...:
            del target[last]
        else:
            target[last] = value
    return issuer.sign(payload)


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"v": 2}, "format version 2 is not supported"),
        ({"v": ...}, "the field v is missing"),
        ({"v": True}, "is not supported"),
        ({"id": ...}, "the field id is missing"),
        ({"id": ""}, "the field id must be text of 1 to 64 characters"),
        ({"id": "x" * 65}, "the field id must be text of 1 to 64 characters"),
        ({"customer": ...}, "the field customer is missing"),
        ({"customer": "c" * 201}, "the field customer must be text of 1 to 200 characters"),
        ({"issued_at": ...}, "the field issued_at is missing"),
        ({"expires_at": ...}, "the field expires_at is missing"),
        ({"expires_at": "next year"}, "the field expires_at must be an RFC 3339 time in UTC"),
        ({"expires_at": "2028-01-01"}, "the field expires_at must be an RFC 3339 time in UTC"),
        ({"expires_at": "2028-01-01T00:00:00"}, "the field expires_at must be an RFC 3339 time in UTC"),
        ({"expires_at": "2028-01-01T00:00:00+02:00"}, "the field expires_at must be an RFC 3339 time in UTC"),
        ({"expires_at": 1830297600}, "the field expires_at must be an RFC 3339 time in UTC"),
        ({"not_before": "2029-01-01T00:00:00Z"}, "not_before must be earlier than expires_at"),
        ({"entitlements": ...}, "the field entitlements is missing"),
        ({"entitlements": []}, "the field entitlements must be an object"),
        ({"entitlements__max_series": ...}, "the field entitlements.max_series is missing"),
        ({"entitlements__max_series": 0}, "entitlements.max_series must be a whole number of at least 1"),
        ({"entitlements__max_series": True}, "entitlements.max_series must be a whole number of at least 1"),
        ({"entitlements__max_seats": "ten"}, "entitlements.max_seats must be a whole number of at least 1"),
        ({"entitlements__max_seats": 2.5}, "entitlements.max_seats must be a whole number of at least 1"),
        ({"entitlements__check_packs": ...}, "the field entitlements.check_packs is missing"),
        ({"entitlements__check_packs": "energy"}, "entitlements.check_packs must be a list of text"),
        ({"entitlements__check_packs": ["Energy!"]}, "entitlements.check_packs must hold pack names or *"),
        ({"entitlements__features": ...}, "the field entitlements.features is missing"),
        ({"entitlements__features": [1]}, "entitlements.features must be a list of text"),
    ],
)
def test_a_signed_licence_with_a_bad_field_is_refused_with_the_reason(fields, reason):
    issuer = Issuer()
    with pytest.raises(licence_file.LicenceError) as refused:
        licence_file.verify(_with(issuer, **fields), issuer.keys)
    assert reason in str(refused.value)


def test_a_changed_payload_a_wrong_key_and_an_unknown_key_id_are_refused():
    issuer, other = Issuer(), Issuer()
    text = issuer.issue(max_series=10)
    prefix, payload, signature = text.split(".")
    # The payload changed after it was signed: ten series became ten thousand.
    changed = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    changed["entitlements"]["max_series"] = 10_000
    forged = ".".join([prefix, _b64url(json.dumps(changed).encode()), signature])
    with pytest.raises(licence_file.LicenceError, match="the signature does not match"):
        licence_file.verify(forged, issuer.keys)
    # Signed with another key under the configured id.
    with pytest.raises(licence_file.LicenceError, match="the signature does not match"):
        licence_file.verify(other.issue(), issuer.keys)
    # A key id the install has no key for, whoever signed.
    stranger = Issuer(key_id="someone-else")
    with pytest.raises(licence_file.LicenceError, match="'someone-else', which is not configured"):
        licence_file.verify(stranger.issue(), issuer.keys)
    with pytest.raises(licence_file.LicenceError, match="which is not configured"):
        licence_file.verify(text, {})
    # A signature cut short, and one that is no base64url.
    with pytest.raises(licence_file.LicenceError, match="the signature does not match"):
        licence_file.verify(".".join([prefix, payload, signature[:-4]]), issuer.keys)
    with pytest.raises(licence_file.LicenceError, match="the signature is not base64url"):
        licence_file.verify(".".join([prefix, payload, "+/=="]), issuer.keys)
    # No reason holds the licence's text or its signature.
    for bad in (forged, other.issue()):
        with pytest.raises(licence_file.LicenceError) as refused:
            licence_file.verify(bad, issuer.keys)
        assert payload not in str(refused.value) and signature not in str(refused.value)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("", "not of the form TBY1"),
        ("hello", "not of the form TBY1"),
        ("TBY1.abc", "not of the form TBY1"),
        ("TBY1..sig", "not of the form TBY1"),
        ("TBY2.abc.def", "not of the form TBY1"),
        ("TBY1.a.b.c", "not of the form TBY1"),
        ("TBY1.a b.c", "the payload is not base64url"),
        ("TBY1." + _b64url(b"not json") + ".c2ln", "the payload is not UTF-8 JSON"),
        ("TBY1." + _b64url(b"\xff\xfe") + ".c2ln", "the payload is not UTF-8 JSON"),
        ("TBY1." + _b64url(b"[1, 2]") + ".c2ln", "the payload is not a JSON object"),
        ("TBY1." + _b64url(b'{"v": 1}') + ".c2ln", "the field key_id is missing"),
        ("TBY1." + _b64url(b'{"key_id": 7}') + ".c2ln", "the field key_id must be text"),
    ],
)
def test_a_malformed_file_is_refused_with_the_reason(text, reason):
    with pytest.raises(licence_file.LicenceError) as refused:
        licence_file.verify(text, Issuer().keys)
    assert reason in str(refused.value)


def test_a_payload_nested_too_deep_is_refused_not_raised():
    """Under 16 KiB a payload can still be nested deeper than the parser goes: that is an
    invalid licence (and the state `invalid`), never an error that stops the process."""
    issuer = Issuer()
    deep = base64.urlsafe_b64encode(b"[" * 8000).rstrip(b"=").decode("ascii")
    with pytest.raises(licence_file.LicenceError, match="not UTF-8 JSON"):
        licence_file.verify(f"TBY1.{deep}.AAAA", issuer.keys)
    status = Licensing(issuer.keys, text=f"TBY1.{deep}.AAAA").status()
    assert (status.state, status.reason) == ("invalid", "the payload is not UTF-8 JSON")


def test_a_licence_over_16_kib_is_refused():
    issuer = Issuer()
    text = issuer.issue()
    assert len(text) < licence_file.MAX_BYTES
    licence_file.verify(text + " " * (licence_file.MAX_BYTES - len(text)), issuer.keys)  # exactly 16 KiB
    with pytest.raises(licence_file.LicenceError, match="larger than 16 KiB"):
        licence_file.verify(text + " " * (licence_file.MAX_BYTES - len(text) + 1), issuer.keys)
    payload = issuer.payload()
    payload["padding"] = "x" * licence_file.MAX_BYTES
    with pytest.raises(licence_file.LicenceError, match="larger than 16 KiB"):
        licence_file.verify(issuer.sign(payload), issuer.keys)


# States


def _state(issuer: Issuer, at: datetime, *, grace_days: int = 14, **fields) -> str:
    return evaluate(licence_file.verify(issuer.issue(**fields), issuer.keys), at, grace_days).state


def test_the_states_at_their_boundaries():
    issuer = Issuer()
    end = T0 + timedelta(days=365)
    second = timedelta(seconds=1)
    assert _state(issuer, T0) == "valid"
    # More than 30 days left is valid; 30 days or fewer is expiring.
    assert _state(issuer, end - timedelta(days=30) - second) == "valid"
    assert _state(issuer, end - timedelta(days=30)) == "expiring"
    assert _state(issuer, end - second) == "expiring"
    # From the end: grace for the grace days, then expired.
    assert _state(issuer, end) == "grace"
    assert _state(issuer, end + timedelta(days=14) - second) == "grace"
    assert _state(issuer, end + timedelta(days=14)) == "expired"
    assert _state(issuer, end + timedelta(days=4000)) == "expired"
    # Without grace days the end is the end.
    assert _state(issuer, end - second, grace_days=0) == "expiring"
    assert _state(issuer, end, grace_days=0) == "expired"
    assert _state(issuer, end + timedelta(days=89), grace_days=90) == "grace"
    # Before `not_before` it is not yet valid, whatever else holds.
    start = T0 + timedelta(days=10)
    assert _state(issuer, start - second, not_before=start) == "not_yet_valid"
    assert _state(issuer, start, not_before=start) == "valid"


def test_days_left_and_the_warning_per_state():
    issuer = Issuer()
    clock = Clock()
    licensed = licensing(issuer, clock, text=issuer.issue(max_series=3, features=["explorer"]))
    status = licensed.status()
    assert (status.state, status.days_left, status.warning) == ("valid", 365, None)
    assert status.entitled and status.limit("max_series") == 3 and status.limit("max_seats") is None

    clock.advance(days=335)
    status = licensed.status()
    assert (status.state, status.days_left) == ("expiring", 30)
    assert status.warning == "The licence of this installation ends in 30 days, on 2028-01-01."
    clock.advance(days=29)
    assert licensed.status().warning == "The licence of this installation ends in 1 day, on 2028-01-01."
    clock.advance(hours=12)
    status = licensed.status()
    assert (status.state, status.days_left) == ("expiring", 0)
    assert status.warning == "The licence of this installation ends in less than a day, on 2028-01-01."

    clock.advance(days=1)
    status = licensed.status()
    assert (status.state, status.days_left, status.entitled) == ("grace", -1, True)
    assert status.warning == (
        "The licence of this installation ended on 2028-01-01. What it allows stops on 2028-01-15 "
        "unless it is renewed."
    )
    assert status.allows_feature("explorer") and status.limit("max_series") == 3

    clock.advance(days=14)
    status = licensed.status()
    assert (status.state, status.entitled, status.entitlements) == ("expired", False, None)
    assert "ended on 2028-01-01" in (status.warning or "") and "stays readable" in (status.warning or "")
    # The licence is still shown, but nothing of it holds: no feature, no growth, the generic pack only.
    assert status.licence is not None and status.licence_id == "L-0001"
    assert not status.allows_feature("explorer")
    assert (status.limit("max_series"), status.limit("max_seats")) == (0, 0)
    assert status.allows_pack("tby") and not status.allows_pack("energy")


def test_the_states_without_a_usable_licence():
    issuer = Issuer()
    clock = Clock()
    missing = licensing(issuer, clock).status()
    assert (missing.state, missing.licence, missing.days_left) == ("missing", None, None)
    assert "TABAYYUN_LICENCE_FILE" in (missing.reason or "") and "no licence" in (missing.warning or "")
    invalid = licensing(issuer, clock, text=Issuer().issue()).status()
    assert invalid.state == "invalid" and "signature does not match" in (invalid.reason or "")
    # What everyone is told names no reason; the reason is the admin's.
    assert "signature" not in (invalid.warning or "") and "not valid" in (invalid.warning or "")
    early = licensing(issuer, clock, text=issuer.issue(not_before=T0 + timedelta(days=3))).status()
    assert early.state == "not_yet_valid" and "not valid before 2027-01-04" in (early.warning or "")
    for status in (missing, invalid, early):
        assert status.enforced and not status.entitled
        assert not status.allows_feature("reports") and status.limit("max_seats") == 0
        assert status.allows_check("tby.flatline") and not status.allows_check("energy.pv.clipping")
        assert not status.allows_check("plugin.acme.drift")


def test_off_allows_everything_and_reads_nothing(tmp_path):
    """No public key: licensing is off, whatever else is configured, and the file is never read."""
    unreadable = tmp_path / "licence.txt"
    unreadable.mkdir()  # reading it would fail
    off = Licensing({}, file=unreadable)
    assert not off.on and off.status() is OFF
    status = off.status()
    assert (status.state, status.enforced, status.warning) == ("off", False, None)
    assert status.limit("max_series") is None and status.limit("max_seats") is None
    assert all(status.allows_feature(f) for f in FEATURES)
    assert status.allows_check("energy.pv.clipping") and status.allows_check("plugin.acme.drift")
    assert Licensing().status() is OFF


def test_checks_by_pack_and_plugin_checks_by_feature():
    issuer = Issuer()
    clock = Clock()
    plain = licensing(issuer, clock, text=issuer.issue()).status()
    assert plain.allows_check("tby.flatline") and not plain.allows_check("energy.wind.icing")
    assert not plain.allows_check("plugin.acme.drift")
    energy = licensing(issuer, clock, text=issuer.issue(check_packs=["energy"])).status()
    assert energy.allows_check("energy.wind.icing") and not energy.allows_check("plugin.acme.drift")
    # A plugin check has no pack: the feature `plugins` allows it, a pack named `plugin` does not.
    packed = licensing(issuer, clock, text=issuer.issue(check_packs=["plugin"])).status()
    assert not packed.allows_check("plugin.acme.drift")
    plugins = licensing(issuer, clock, text=issuer.issue(features=["plugins"])).status()
    assert plugins.allows_check("plugin.acme.drift") and not plugins.allows_check("energy.wind.icing")


# The file on disk


def test_a_licence_file_is_read_again_when_it_changes_at_most_once_a_minute(tmp_path):
    issuer = Issuer()
    clock = Clock()
    path = tmp_path / "licence.txt"
    licensed = licensing(issuer, clock, file=path)
    assert licensed.status().state == "missing" and "does not exist" in (licensed.status().reason or "")

    path.write_text(issuer.issue(licence_id="L-1") + "\n")
    # Looked at no more than once a minute: the file is there, the state is the last look's.
    clock.advance(seconds=RELOAD_INTERVAL_S - 1)
    assert licensed.status().state == "missing"
    clock.advance(seconds=1)
    assert (licensed.status().state, licensed.status().licence_id) == ("valid", "L-1")

    # A renewal: another file of another size. No restart.
    path.write_text(issuer.issue(licence_id="L-2", max_series=10) + "\n")
    clock.advance(seconds=RELOAD_INTERVAL_S)
    status = licensed.status()
    assert (status.licence_id, status.limit("max_series")) == ("L-2", 10)

    # The same size, a later modification time: read again too.
    path.write_text(issuer.issue(licence_id="L-3", max_series=20) + "\n")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    clock.advance(seconds=RELOAD_INTERVAL_S)
    assert licensed.status().licence_id == "L-3"

    # A file that did not change is not read again: its content is swapped behind the
    # same size and time, and the state stays.
    seen = path.stat()
    replaced = issuer.issue(licence_id="L-4", max_series=20)
    assert len(replaced) + 1 == seen.st_size
    path.write_text(replaced + "\n")
    os.utime(path, ns=(seen.st_atime_ns, seen.st_mtime_ns))
    clock.advance(seconds=RELOAD_INTERVAL_S)
    assert licensed.status().licence_id == "L-3"

    # Broken, then gone: the state follows, nothing raises.
    path.write_text("TBY1.not.a-licence\n")
    clock.advance(seconds=RELOAD_INTERVAL_S)
    assert licensed.status().state == "invalid"
    path.unlink()
    clock.advance(seconds=RELOAD_INTERVAL_S)
    assert licensed.status().state == "missing"
    path.write_text(issuer.issue(licence_id="L-5"))
    clock.advance(seconds=RELOAD_INTERVAL_S)
    assert licensed.status().licence_id == "L-5"


def test_a_file_that_is_empty_too_large_or_no_text(tmp_path):
    issuer = Issuer()
    clock = Clock()
    path = tmp_path / "licence.txt"
    path.write_text("  \n")
    empty = licensing(issuer, clock, file=path).status()
    assert (empty.state, empty.reason) == ("missing", "the licence file is empty")
    path.write_bytes(b"x" * (licence_file.MAX_BYTES + 1))
    large = licensing(issuer, clock, file=path).status()
    assert (large.state, large.reason) == ("invalid", "the licence is larger than 16 KiB")
    path.write_bytes(b"\xff\xfe\x00")
    binary = licensing(issuer, clock, file=path).status()
    assert (binary.state, binary.reason) == ("invalid", "the licence file is not text")
    folder = tmp_path / "folder"
    folder.mkdir()
    unreadable = licensing(issuer, clock, file=folder).status()
    assert unreadable.state == "missing" and "cannot be read" in (unreadable.reason or "")


def test_a_licence_is_never_taken_from_a_file_and_from_text():
    issuer = Issuer()
    with pytest.raises(ValueError, match="not both"):
        Licensing(issuer.keys, file="/etc/tabayyun/licence", text=issuer.issue())


def test_the_log_of_a_read_licence_holds_neither_its_text_nor_its_signature(capsys):
    from logs_support import configured, json_lines

    issuer = Issuer()
    text = issuer.issue()
    with configured("json"):
        licensing(issuer, Clock(), text=text)
        licensing(issuer, Clock(), text=text[:-6])
        captured = capsys.readouterr()
        assert captured.err == ""
        print(captured.out, end="")  # back for `json_lines`
        events = [e for e in json_lines(capsys) if e.get("event") == "licence.read"]
    assert [(e["licence_id"], e["problem"]) for e in events] == [("L-0001", None), (None, "invalid")]
    _, payload, signature = text.split(".")
    assert payload not in captured.out and signature[:-6] not in captured.out


def test_rfc3339_and_the_payload_written_by_build_payload():
    payload = Issuer().payload(not_before=datetime(2027, 2, 1, 0, 0, 0, 999, tzinfo=UTC))
    assert payload["v"] == 1 and payload["issued_at"] == "2027-01-01T12:00:00Z"
    assert payload["not_before"] == "2027-02-01T00:00:00Z"
    assert payload["entitlements"] == {
        "max_series": None,
        "max_seats": None,
        "check_packs": [],
        "features": [],
    }

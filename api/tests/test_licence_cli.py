"""`python -m tabayyun.licence` (spec 095): keygen, issue, show, verify; the private key
file's mode; and the round trip of an issued licence into the verifier an install uses.
Every key is made in the test's temporary folder."""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime, timedelta

import pytest

from tabayyun.licence import Licensing
from tabayyun.licence import file as licence_file
from tabayyun.licence.__main__ import main
from tabayyun.settings import parse_licence_keys


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.fixture
def vendor(tmp_path, capsys):
    """A key pair made by `keygen`: the private key's path and the public key's line."""
    private = tmp_path / "vendor.pem"
    code, out, err = run(capsys, "keygen", "--key-id", "acme-2027", "--out-private", str(private))
    assert (code, err) == (0, "")
    return private, out.strip()


def test_keygen_writes_a_private_key_only_its_owner_reads_and_prints_the_public_line(vendor, capsys):
    private, line = vendor
    assert stat.S_IMODE(private.stat().st_mode) == 0o600
    pem = private.read_text()
    assert pem.startswith("-----BEGIN PRIVATE KEY-----")
    # What is printed is the setting's line and nothing of the private key.
    keys = parse_licence_keys(line)
    assert list(keys) == ["acme-2027"] and len(keys["acme-2027"]) == 32
    assert pem.splitlines()[1] not in line
    # A private key is never overwritten: the file and its key stay.
    code, out, err = run(capsys, "keygen", "--key-id", "acme-2027", "--out-private", str(private))
    assert (code, out) == (2, "") and "never overwritten" in err
    assert private.read_text() == pem


def test_keygen_refuses_a_key_id_the_setting_would_refuse(tmp_path, capsys):
    for bad in ("", "with space", "a:b", "x" * 33, "a,b"):
        target = tmp_path / "k.pem"
        code, out, err = run(capsys, "keygen", "--key-id", bad, "--out-private", str(target))
        assert (code, out) == (2, "") and "key id" in err
        assert not target.exists()


def test_keygen_in_a_folder_that_does_not_exist(tmp_path, capsys):
    code, _, err = run(capsys, "keygen", "--key-id", "k", "--out-private", str(tmp_path / "no" / "k.pem"))
    assert code == 2 and "cannot write" in err


def test_a_key_id_with_blanks_around_it_is_the_id_the_setting_reads(tmp_path, capsys):
    """`parse_licence_keys` drops blanks around an id; `keygen` and `issue` write the id it
    reads, so the licence names a key the install has."""
    private = tmp_path / "k.pem"
    code, out, err = run(capsys, "keygen", "--key-id", " k ", "--out-private", str(private))
    assert (code, err) == (0, "")
    line = out.strip()
    assert list(parse_licence_keys(line)) == ["k"] and line.startswith("k:")
    code, out, err = run(
        capsys,
        "issue",
        "--private",
        str(private),
        "--key-id",
        " k ",
        "--id",
        "L-1",
        "--customer",
        "c",
        "--expires",
        "2099-12-31",
    )
    assert (code, err) == (0, "")
    assert licence_file.verify(out.strip(), parse_licence_keys(line)).key_id == "k"


def test_issue_prints_a_licence_the_install_accepts(vendor, capsys, monkeypatch):
    private, line = vendor
    code, out, err = run(
        capsys,
        "issue",
        "--private",
        str(private),
        "--key-id",
        "acme-2027",
        "--id",
        "L-2027-0042",
        "--customer",
        "Example Plant GmbH",
        "--expires",
        "2099-12-31",
        "--not-before",
        "2027-01-01",
        "--issued-at",
        "2027-01-01T08:00:00Z",
        "--max-series",
        "5000",
        "--max-seats",
        "40",
        "--pack",
        "energy",
        "--feature",
        "explorer",
        "--feature",
        "reports",
        "--feature",
        "explorer",
    )
    assert (code, err) == (0, "")
    text = out.strip()
    assert out.endswith("\n") and "\n" not in text and text.startswith("TBY1.")
    # The round trip: the install's verifier, with the key as the setting gives it.
    found = licence_file.verify(text, parse_licence_keys(line))
    assert (found.id, found.customer, found.key_id) == ("L-2027-0042", "Example Plant GmbH", "acme-2027")
    assert found.issued_at == datetime(2027, 1, 1, 8, tzinfo=UTC)
    # A date is its start for `--not-before` and its last second for `--expires`.
    assert found.not_before == datetime(2027, 1, 1, tzinfo=UTC)
    assert found.expires_at == datetime(2099, 12, 31, 23, 59, 59, tzinfo=UTC)
    held = found.entitlements
    assert (held.max_series, held.max_seats) == (5000, 40)
    assert held.check_packs == {"energy"} and held.features == {"explorer", "reports"}
    # And as a process reads it from `TABAYYUN_LICENCE`.
    licensed = Licensing(parse_licence_keys(line), text=text)
    assert licensed.status().state == "valid" and licensed.status().allows_feature("reports")
    # The private key is in no output.
    assert private.read_text().splitlines()[1] not in out + err

    # `verify` with the configured keys: the environment's, or the option's.
    licence = private.parent / "licence.txt"
    licence.write_text(out)
    monkeypatch.setenv("TABAYYUN_LICENCE_PUBLIC_KEYS", line)
    from tabayyun.settings import get_settings

    get_settings.cache_clear()
    try:
        code, shown, err = run(capsys, "verify", str(licence))
    finally:
        get_settings.cache_clear()
    assert (code, err) == (0, "")
    assert "state: valid" in shown and "id: L-2027-0042" in shown and "max_series: 5000" in shown
    assert "features: explorer, reports" in shown and text not in shown
    code, shown, _ = run(capsys, "verify", str(licence), "--public-keys", line)
    assert code == 0 and "customer: Example Plant GmbH" in shown


def test_issue_without_limits_and_an_rfc3339_end(vendor, capsys):
    private, line = vendor
    end = (datetime.now(UTC) + timedelta(days=10)).replace(microsecond=0)
    code, out, _ = run(
        capsys,
        "issue",
        "--private",
        str(private),
        "--key-id",
        "acme-2027",
        "--id",
        "L-1",
        "--customer",
        "C",
        "--expires",
        end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "--pack",
        "*",
        "--feature",
        "*",
    )
    assert code == 0
    found = licence_file.verify(out, parse_licence_keys(line))
    assert found.expires_at == end and found.not_before is None
    assert (found.entitlements.max_series, found.entitlements.max_seats) == (None, None)
    assert found.entitlements.allows_pack("energy") and found.entitlements.allows_feature("flight")
    licence = private.parent / "l.txt"
    licence.write_text(out)
    code, shown, _ = run(capsys, "verify", str(licence), "--public-keys", line)
    assert code == 0 and "state: expiring" in shown and "max_seats: no limit" in shown


def _issue_args(private, **changes: str) -> list[str]:
    values = {
        "--private": str(private),
        "--key-id": "acme-2027",
        "--id": "L-1",
        "--customer": "C",
        "--expires": "2099-01-01",
    }
    values.update(changes)
    return ["issue", *[part for pair in values.items() for part in pair]]


def test_issue_refuses_what_would_not_be_a_licence(vendor, tmp_path, capsys):
    private, _ = vendor
    cases = [
        ({"--feature": "teleport"}, "unknown feature teleport"),
        ({"--expires": "soon"}, "neither an RFC 3339 time nor a date"),
        ({"--expires": "2099-01-01T00:00:00"}, "has no zone"),
        ({"--not-before": "2099-06-01"}, "not_before must be earlier than expires_at"),
        ({"--id": "x" * 65}, "the field id must be text"),
        ({"--pack": "Not A Pack"}, "check_packs must hold pack names"),
        ({"--key-id": "bad id"}, "key id"),
        ({"--private": str(tmp_path / "absent.pem")}, "cannot read the private key file"),
    ]
    for changes, message in cases:
        code, out, err = run(capsys, *_issue_args(private, **changes))
        assert (code, out) == (2, ""), changes
        assert message in err, (changes, err)
    not_a_key = tmp_path / "text.pem"
    not_a_key.write_text("hello")
    code, out, err = run(capsys, *_issue_args(not_a_key))
    assert (code, out) == (2, "") and "not an unencrypted PEM private key" in err
    for bad in ("0", "-3", "many"):
        with pytest.raises(SystemExit):
            main(_issue_args(private, **{"--max-series": bad}))
        capsys.readouterr()


def test_the_private_key_is_not_taken_from_the_environment(vendor, capsys, monkeypatch):
    """`issue` needs the file: a key in a variable is not read, whatever the variable is called."""
    private, _ = vendor
    pem = private.read_text()
    for name in ("TABAYYUN_LICENCE_PRIVATE_KEY", "TABAYYUN_LICENCE_PRIVATE", "LICENCE_PRIVATE_KEY"):
        monkeypatch.setenv(name, pem)
    args = [a for a in _issue_args(private) if a not in ("--private", str(private))]
    with pytest.raises(SystemExit) as stopped:
        main(args)
    assert stopped.value.code == 2 and "--private" in capsys.readouterr().err


def test_show_prints_the_payload_without_verifying(vendor, tmp_path, capsys):
    private, _ = vendor
    _, out, _ = run(capsys, *_issue_args(private, **{"--max-seats": "3"}))
    licence = tmp_path / "licence.txt"
    # Tampered with after signing: `show` still shows it, and says it did not check.
    prefix, payload, signature = out.strip().split(".")
    licence.write_text(f"{prefix}.{payload}.{signature[:-2]}AA\n")
    code, shown, err = run(capsys, "show", str(licence))
    assert code == 0 and "not verified" in err
    body = json.loads(shown)
    assert body["id"] == "L-1" and body["entitlements"]["max_seats"] == 3 and body["v"] == 1
    assert signature not in shown
    licence.write_text("nothing like a licence")
    code, shown, err = run(capsys, "show", str(licence))
    assert (code, shown) == (1, "") and "not a licence" in err
    code, _, err = run(capsys, "show", str(tmp_path / "absent.txt"))
    assert code == 2 and "cannot read" in err


def test_verify_says_why_a_licence_is_refused(vendor, tmp_path, capsys):
    private, line = vendor
    _, out, _ = run(capsys, *_issue_args(private))
    licence = tmp_path / "licence.txt"
    licence.write_text(out)
    other = tmp_path / "other.pem"
    _, other_line, _ = run(capsys, "keygen", "--key-id", "acme-2027", "--out-private", str(other))
    code, shown, _ = run(capsys, "verify", str(licence), "--public-keys", other_line.strip())
    assert code == 1 and shown.startswith("invalid: the signature does not match")
    code, shown, _ = run(capsys, "verify", str(licence), "--public-keys", line.replace("acme-2027", "k2"))
    assert code == 1 and "which is not configured" in shown
    code, _, err = run(capsys, "verify", str(licence), "--public-keys", "nonsense")
    assert code == 2 and "key_id:base64" in err
    # An ended licence is a good licence in another state: accepted, and the state says so.
    _, ended, _ = run(
        capsys, *_issue_args(private, **{"--expires": "2020-01-01", "--issued-at": "2019-01-01"})
    )
    licence.write_text(ended)
    code, shown, _ = run(capsys, "verify", str(licence), "--public-keys", line)
    assert code == 0 and "state: expired" in shown
    code, shown, _ = run(capsys, "verify", str(licence), "--public-keys", line, "--grace-days", "0")
    assert code == 0 and "state: expired" in shown


def test_verify_without_any_key_says_so(vendor, tmp_path, capsys, monkeypatch):
    private, _ = vendor
    _, out, _ = run(capsys, *_issue_args(private))
    licence = tmp_path / "licence.txt"
    licence.write_text(out)
    monkeypatch.delenv("TABAYYUN_LICENCE_PUBLIC_KEYS", raising=False)
    monkeypatch.chdir(tmp_path)  # no `.env` here
    from tabayyun.settings import get_settings

    get_settings.cache_clear()
    try:
        code, shown, err = run(capsys, "verify", str(licence))
    finally:
        get_settings.cache_clear()
    assert (code, shown) == (2, "") and "no public key" in err


def test_keygen_leaves_no_wider_mode_under_a_loose_umask(tmp_path, capsys):
    before = os.umask(0)
    try:
        private = tmp_path / "loose.pem"
        code, _, _ = run(capsys, "keygen", "--key-id", "k", "--out-private", str(private))
    finally:
        os.umask(before)
    assert code == 0 and stat.S_IMODE(private.stat().st_mode) == 0o600

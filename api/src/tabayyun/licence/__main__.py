"""`python -m tabayyun.licence keygen | issue | show | verify` (spec 095): the vendor's side.

- `keygen --key-id K --out-private FILE` makes an Ed25519 key pair, writes the private key
  to FILE (PEM, mode 0600; an existing file is never overwritten) and prints the
  `K:base64` line for `TABAYYUN_LICENCE_PUBLIC_KEYS`.
- `issue --private FILE --key-id K --id … --customer … --expires … [--not-before …]
  [--max-series N] [--max-seats N] [--pack P]… [--feature F]…` prints a licence.
- `show FILE` prints a licence's payload as it is written, without checking the signature.
- `verify FILE` checks a licence against the configured keys (`TABAYYUN_LICENCE_PUBLIC_KEYS`,
  or `--public-keys`) and prints what the install would make of it now.

The private key is read from the file named on the command line only: never from an
environment variable, and it is never printed or logged. `keygen` and `issue` are run on a
machine that holds that key, which is no install (ADR-0042).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from datetime import UTC, datetime, time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tabayyun.licence import file as licence_file
from tabayyun.licence.state import evaluate
from tabayyun.settings import LICENCE_GRACE_MAX_DAYS, parse_licence_keys

FILE = "-"


class _UsageError(Exception):
    """A command that cannot be done as asked; its text goes to stderr, exit code 2."""


def _instant(value: str, *, end_of_day: bool) -> datetime:
    """An RFC 3339 time in UTC, or a date: the day's start, or its last second for an end."""
    text = value.strip()
    try:
        if "T" in text.upper():
            parsed = datetime.fromisoformat(text)
            if parsed.utcoffset() is None:
                raise _UsageError(f"{value!r} has no zone: write it in UTC, with Z")
            return parsed.astimezone(UTC)
        day = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC).date()
    except ValueError:
        raise _UsageError(f"{value!r} is neither an RFC 3339 time nor a date (YYYY-MM-DD)") from None
    return datetime.combine(day, time(23, 59, 59) if end_of_day else time(0, 0, 0), tzinfo=UTC)


def _public_line(key_id: str, key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return f"{key_id}:{base64.b64encode(raw).decode('ascii')}"


def _key_id(value: str) -> str:
    # The id as an install reads it from `TABAYYUN_LICENCE_PUBLIC_KEYS` (blanks around it
    # dropped): a licence must name exactly that, or the install has no key for it.
    try:
        keys = parse_licence_keys(f"{value}:{base64.b64encode(bytes(32)).decode('ascii')}")
    except ValueError:
        raise _UsageError("a key id is 1 to 32 characters of letters, digits, '.', '_' and '-'") from None
    if len(keys) != 1:
        raise _UsageError("a key id is 1 to 32 characters of letters, digits, '.', '_' and '-'")
    return next(iter(keys))


def keygen(args: argparse.Namespace) -> int:
    """Write a new private key and print the public key's line."""
    key_id = _key_id(args.key_id)
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    path = Path(args.out_private)
    try:
        # Created with its final mode and never over an existing file: a key is not lost by
        # a repeated command, and is at no moment readable by another user.
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise _UsageError(f"{path} exists; a private key is never overwritten") from None
    except OSError as exc:
        raise _UsageError(f"cannot write {path}: {exc.strerror}") from None
    with os.fdopen(descriptor, "wb") as out:
        out.write(pem)
    os.chmod(path, 0o600)
    sys.stdout.write(_public_line(key_id, key) + "\n")
    return 0


def _private_key(path: str) -> Ed25519PrivateKey:
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise _UsageError(f"cannot read the private key file: {exc.strerror}") from None
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError):
        raise _UsageError("the private key file is not an unencrypted PEM private key") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise _UsageError("the private key is not an Ed25519 key")
    return key


def issue(args: argparse.Namespace) -> int:
    """Print a licence signed with the private key of the file."""
    key_id = _key_id(args.key_id)
    unknown = sorted(set(args.feature) - set(licence_file.FEATURES) - {licence_file.ALL})
    if unknown:
        raise _UsageError(
            f"unknown feature {', '.join(unknown)}; the features are {', '.join(licence_file.FEATURES)} and *"
        )
    key = _private_key(args.private)
    issued_at = datetime.now(UTC) if args.issued_at is None else _instant(args.issued_at, end_of_day=False)
    payload = licence_file.build_payload(
        licence_id=args.id,
        key_id=key_id,
        customer=args.customer,
        issued_at=issued_at,
        expires_at=_instant(args.expires, end_of_day=True),
        not_before=None if args.not_before is None else _instant(args.not_before, end_of_day=False),
        max_series=args.max_series,
        max_seats=args.max_seats,
        check_packs=list(dict.fromkeys(args.pack)),
        features=list(dict.fromkeys(args.feature)),
    )
    text = licence_file.sign(payload, key)
    # What is printed is what an install accepts: checked with the key's own public half.
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    try:
        licence_file.verify(text, {key_id: public})
    except licence_file.LicenceError as exc:
        raise _UsageError(f"this would not be a valid licence: {exc}") from None
    sys.stdout.write(text + "\n")
    return 0


def _read(path: str) -> str:
    try:
        data = sys.stdin.buffer.read(licence_file.MAX_BYTES + 1) if path == FILE else Path(path).read_bytes()
    except OSError as exc:
        raise _UsageError(f"cannot read {path}: {exc.strerror}") from None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _UsageError("the licence file is not text") from None


def show(args: argparse.Namespace) -> int:
    """Print the payload as written. The signature is not checked."""
    try:
        payload = licence_file.payload_of(_read(args.file))
    except licence_file.LicenceError as exc:
        sys.stderr.write(f"not a licence: {exc}\n")
        return 1
    sys.stderr.write("not verified: the signature was not checked\n")
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return 0


def verify(args: argparse.Namespace) -> int:
    """Check the licence against the configured keys; 0 when it is accepted."""
    if args.public_keys is not None:
        try:
            keys = parse_licence_keys(args.public_keys)
        except ValueError as exc:
            raise _UsageError(str(exc)) from None
        grace_days = 14 if args.grace_days is None else args.grace_days
    else:
        # Imported here: the other commands need no settings (and no database URL).
        from tabayyun.settings import get_settings

        settings = get_settings()
        keys = settings.licence_keys
        grace_days = settings.licence_grace_days if args.grace_days is None else args.grace_days
    if not keys:
        raise _UsageError("no public key: set TABAYYUN_LICENCE_PUBLIC_KEYS or pass --public-keys")
    try:
        licence = licence_file.verify(_read(args.file), keys)
    except licence_file.LicenceError as exc:
        sys.stdout.write(f"invalid: {exc}\n")
        return 1
    status = evaluate(licence, datetime.now(UTC), grace_days)
    held = licence.entitlements
    lines = [
        f"state: {status.state}",
        f"id: {licence.id}",
        f"customer: {licence.customer}",
        f"key_id: {licence.key_id}",
        f"issued_at: {licence_file.rfc3339(licence.issued_at)}",
        f"not_before: {'-' if licence.not_before is None else licence_file.rfc3339(licence.not_before)}",
        f"expires_at: {licence_file.rfc3339(licence.expires_at)}",
        f"days_left: {status.days_left}",
        f"max_series: {'no limit' if held.max_series is None else held.max_series}",
        f"max_seats: {'no limit' if held.max_seats is None else held.max_seats}",
        f"check_packs: {', '.join(sorted(held.check_packs)) or '-'}",
        f"features: {', '.join(sorted(held.features)) or '-'}",
    ]
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _grace(value: str) -> int:
    number = int(value)
    if not 0 <= number <= LICENCE_GRACE_MAX_DAYS:
        raise argparse.ArgumentTypeError(f"must be 0 to {LICENCE_GRACE_MAX_DAYS}")
    return number


def parser() -> argparse.ArgumentParser:
    """The command line."""
    top = argparse.ArgumentParser(
        prog="python -m tabayyun.licence", description=(__doc__ or "").split("\n")[0]
    )
    commands = top.add_subparsers(dest="command", required=True)

    make = commands.add_parser("keygen", help="make a key pair; print the public key's line")
    make.add_argument("--key-id", required=True)
    make.add_argument("--out-private", required=True, metavar="FILE")
    make.set_defaults(run=keygen)

    sign = commands.add_parser("issue", help="print a licence signed with a private key file")
    sign.add_argument("--private", required=True, metavar="FILE")
    sign.add_argument("--key-id", required=True)
    sign.add_argument("--id", required=True)
    sign.add_argument("--customer", required=True)
    sign.add_argument("--expires", required=True, metavar="TIME", help="RFC 3339 in UTC, or a date (its end)")
    sign.add_argument("--not-before", metavar="TIME", help="RFC 3339 in UTC, or a date (its start)")
    sign.add_argument("--issued-at", metavar="TIME", help="default: now")
    sign.add_argument("--max-series", type=_positive, metavar="N", help="default: no limit")
    sign.add_argument("--max-seats", type=_positive, metavar="N", help="default: no limit")
    sign.add_argument("--pack", action="append", default=[], metavar="P", help="a check pack, or *")
    sign.add_argument("--feature", action="append", default=[], metavar="F", help="a feature, or *")
    sign.set_defaults(run=issue)

    look = commands.add_parser("show", help="print a licence's payload without verifying it")
    look.add_argument("file", metavar="FILE", help="the licence file, or - for standard input")
    look.set_defaults(run=show)

    check = commands.add_parser("verify", help="check a licence against the configured public keys")
    check.add_argument("file", metavar="FILE", help="the licence file, or - for standard input")
    check.add_argument("--public-keys", metavar="LIST", help="instead of TABAYYUN_LICENCE_PUBLIC_KEYS")
    check.add_argument("--grace-days", type=_grace, metavar="N")
    check.set_defaults(run=verify)
    return top


def main(argv: list[str] | None = None) -> int:
    """Parse the command and run it."""
    args = parser().parse_args(argv)
    try:
        return int(args.run(args))
    except _UsageError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

"""Offline licensing and entitlements (spec 095, ADR-0042).

An install checks a signed licence file without any network access and enforces what the
file names: how many series, how many seats, which check packs, which optional features.
With no public key configured (`TABAYYUN_LICENCE_PUBLIC_KEYS` empty, the default) licensing
is off: nothing is checked, nothing is gated and no count is asked of the database.

- `file`: the format `TBY1.<payload>.<signature>`, the Ed25519 signature, the fields.
- `state`: `Licensing`, one per process, and the `Status` it gives for the clock's now.
- `enforce`: the refusals (`licence_required`, `licence_limit`), the route dependency of a
  feature, the limits on series and seats, the checks a run may not run.
- `record`: the last state the api saw, in the database, with the audit event of a change.
- `__main__`: `python -m tabayyun.licence keygen | issue | show | verify`, for the vendor.

Verification is in this package and not in the Rust core, as the architecture document
once said: ADR-0042 records why.
"""

from tabayyun.licence.file import FEATURES, Entitlements, Licence, LicenceError
from tabayyun.licence.state import OFF, Licensing, State, Status

__all__ = ["FEATURES", "OFF", "Entitlements", "Licence", "LicenceError", "Licensing", "State", "Status"]

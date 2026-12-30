"""Source types `clickhouse`, `cognite` and `sitewise` (spec 092).

`sources.type` takes the three new connector types: the type check constraint is replaced,
nothing else changes (`config` is JSON, credentials are a ciphertext in `source_credentials`).

The downgrade puts the old check back `NOT VALID`, as the downgrade of 0008 does for
`synthetic`: sources of the new types stay with their series and their cached data, and the
old release, which has no connector for them, shows them without fetching. No new row of
those types can be written below 0045.

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-29 12:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0045"
down_revision: str | None = "0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TYPE_CHECK = "ck_sources_type"
OLD_TYPES = ("upload", "csv_dir", "pi_web_api", "opc_ua", "synthetic")
NEW_TYPES = ("clickhouse", "cognite", "sitewise")


def _replace_type_check(types: tuple[str, ...], *, validate: bool) -> None:
    listed = ", ".join(f"'{t}'" for t in types)
    suffix = "" if validate else " NOT VALID"
    op.drop_constraint(op.f(TYPE_CHECK), "sources", type_="check")
    op.execute(f"ALTER TABLE sources ADD CONSTRAINT {TYPE_CHECK} CHECK (type IN ({listed})){suffix}")


def upgrade() -> None:
    """The type check with the three new types."""
    _replace_type_check(OLD_TYPES + NEW_TYPES, validate=True)


def downgrade() -> None:
    """Back to the types of 0008, not validated: existing sources of the new types stay."""
    _replace_type_check(OLD_TYPES, validate=False)

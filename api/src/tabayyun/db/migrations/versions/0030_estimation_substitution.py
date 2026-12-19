"""Estimation presets and substitution codes (spec 057).

- `corrections.substitution`: null for a correction proposed without a preset; otherwise
  `{"preset": <id>, "codes": [...], "step_codes": [...]}` — the estimation preset it was
  proposed with, the preset's step codes as they stood at proposal time, and, once computed,
  the substitution codes of the steps that wrote samples, in precedence order.

No new table and no new policy: the column belongs to `corrections`, whose row-level
security by `org_id` and grants to `tabayyun_app` stay as they are.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-19 03:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "corrections"


def upgrade() -> None:
    """The column, null on every existing correction."""
    op.add_column(TABLE, sa.Column("substitution", postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    """Drop the column; no rows are lost beside it."""
    op.drop_column(TABLE, "substitution")

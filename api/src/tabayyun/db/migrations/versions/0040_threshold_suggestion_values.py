"""Threshold suggestions with a value (spec 086).

`threshold_suggestions` gains

- `suite_id`: the suite the suggested value was computed for (the suite of the newest false
  positive's last run); a deleted suite leaves the suggestion without one;
- `effect`: what the suggested value would do to the series' recent findings of the check;

and `status` also takes `accepted`: an editor wrote the value into the suite as a rule for
the series. `param`, `current_value` and `suggested_value` have been there since 0023.

The downgrade turns accepted suggestions into dismissed ones before the old status check
comes back: the job treats the two alike (a new suggestion needs newer signals), who decided,
when and the note stay, and the rule an accept wrote stays in its suite. That it was an
accept, the suite and the effect are lost.

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-23 10:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0040"
down_revision: str | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "threshold_suggestions"
STATUS_CHECK = "ck_threshold_suggestions_status"
SUITE_FK = "fk_threshold_suggestions_suite_id_check_suites"
OLD_STATUSES = ("open", "dismissed")
NEW_STATUSES = (*OLD_STATUSES, "accepted")


def _replace_status_check(statuses: tuple[str, ...]) -> None:
    op.drop_constraint(op.f(STATUS_CHECK), TABLE, type_="check")
    op.create_check_constraint(
        op.f(STATUS_CHECK), TABLE, f"status IN ({', '.join(repr(s) for s in statuses)})"
    )


def upgrade() -> None:
    """The two columns, the suite's foreign key and the status check with `accepted`."""
    op.add_column(TABLE, sa.Column("suite_id", sa.UUID(), nullable=True))
    op.add_column(TABLE, sa.Column("effect", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.create_foreign_key(op.f(SUITE_FK), TABLE, "check_suites", ["suite_id"], ["id"], ondelete="SET NULL")
    _replace_status_check(NEW_STATUSES)


def downgrade() -> None:
    """Accepted suggestions become dismissed ones; the columns go."""
    op.execute("UPDATE threshold_suggestions SET status = 'dismissed' WHERE status = 'accepted'")
    _replace_status_check(OLD_STATUSES)
    op.drop_constraint(op.f(SUITE_FK), TABLE, type_="foreignkey")
    op.drop_column(TABLE, "effect")
    op.drop_column(TABLE, "suite_id")

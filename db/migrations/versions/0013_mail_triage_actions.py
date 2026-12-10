"""What was done with a sorted message (SPEC 5.2, PLAN M5b-2).

`mail_triage` gains the record of acting on a verdict: when the space's rules were applied
to the message, which changes that was, and whether they were made in the mailbox or only
recorded because it was in shadow mode. The changes themselves are in `mail_actions`, as
for any change a mail tool makes.

Revision ID: 0013
Revises: 0012
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
TABLE = "mail_triage"
ADDED = "acted_at, actions, applied, act_tries, act_note"
CHECKS = {
    # Only a sorted message is acted on.
    "acted_only_if_sorted": "acted_at IS NULL OR state = 'sorted'",
    "applied_when_acted": "(acted_at IS NULL) = (applied IS NULL)",
    "actions_known": "actions <@ ARRAY['apply_labels', 'mark_read', 'archive']"
    " AND cardinality(actions) <= 3",
    "actions_when_acted": "acted_at IS NOT NULL OR cardinality(actions) = 0",
    "act_tries": "act_tries BETWEEN 0 AND 100",
    "act_note_shape": "act_note IS NULL OR act_note ~ '^[a-z][a-z0-9_]{0,59}$'",
}


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("acted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        TABLE,
        sa.Column(
            "actions",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )
    op.add_column(TABLE, sa.Column("applied", sa.Boolean(), nullable=True))
    op.add_column(
        TABLE,
        sa.Column("act_tries", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(TABLE, sa.Column("act_note", sa.Text(), nullable=True))
    for name, condition in CHECKS.items():
        op.create_check_constraint(op.f(f"ck_mail_triage_{name}"), TABLE, condition)
    for space in SPACES:
        op.execute(f"GRANT UPDATE ({ADDED}) ON {TABLE} TO af_{space}")


def downgrade() -> None:
    for space in SPACES:
        op.execute(f"REVOKE UPDATE ({ADDED}) ON {TABLE} FROM af_{space}")
    for name in CHECKS:
        op.drop_constraint(op.f(f"ck_mail_triage_{name}"), TABLE, type_="check")
    for column in ("act_note", "act_tries", "applied", "actions", "acted_at"):
        op.drop_column(TABLE, column)

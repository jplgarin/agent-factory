"""The reply drafted to a sorted message (SPEC 5.2, PLAN M5b-3, G12).

`mail_triage` gains the record of drafting a reply: the attempt that is running, how many
there were, and the draft that came of it. A message has one drafted reply at most: once
`drafted`, it is not asked for again. The draft itself, and its text, are in `mail_drafts`
and `message_content`, as for any draft a mail tool makes.

Revision ID: 0014
Revises: 0013
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
TABLE = "mail_triage"
ADDED = "draft_state, draft_task_id, draft_tries, draft_key, draft_reason, draft_asked_at"
CHECKS = {
    "draft_state_known": "draft_state IS NULL OR draft_state IN ('asked', 'drafted', 'failed')",
    # Only a sorted message is answered.
    "draft_only_if_sorted": "draft_state IS NULL OR state = 'sorted'",
    "draft_asked_whole": "(draft_state IS NULL) = (draft_task_id IS NULL)"
    " AND (draft_state IS NULL) = (draft_asked_at IS NULL)",
    "draft_key_when_drafted": "(draft_state = 'drafted') = (draft_key IS NOT NULL)",
    "draft_key_shape": "draft_key IS NULL OR draft_key ~ '^[0-9a-f]{64}$'",
    "draft_tries": "draft_tries BETWEEN 0 AND 100",
    "draft_reason_shape": "draft_reason IS NULL OR draft_reason ~ '^[a-z][a-z0-9_]{0,59}$'",
    "draft_reason_when_failed": "(draft_state = 'failed') = (draft_reason IS NOT NULL)",
}


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("draft_state", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("draft_task_id", postgresql.UUID(), nullable=True))
    op.add_column(
        TABLE,
        sa.Column("draft_tries", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(TABLE, sa.Column("draft_key", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("draft_reason", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("draft_asked_at", sa.DateTime(timezone=True), nullable=True))
    for name, condition in CHECKS.items():
        op.create_check_constraint(op.f(f"ck_mail_triage_{name}"), TABLE, condition)
    for space in SPACES:
        op.execute(f"GRANT UPDATE ({ADDED}) ON {TABLE} TO af_{space}")


def downgrade() -> None:
    for space in SPACES:
        op.execute(f"REVOKE UPDATE ({ADDED}) ON {TABLE} FROM af_{space}")
    for name in CHECKS:
        op.drop_constraint(op.f(f"ck_mail_triage_{name}"), TABLE, type_="check")
    for column in (
        "draft_asked_at",
        "draft_reason",
        "draft_key",
        "draft_tries",
        "draft_task_id",
        "draft_state",
    ):
        op.drop_column(TABLE, column)

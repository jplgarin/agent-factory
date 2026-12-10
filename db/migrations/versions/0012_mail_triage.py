"""What the email agent said about each message (SPEC 5.2, PLAN M5b).

`mail_triage` holds one row for a message of the stored copy that was given to the agent:
how far that got and, once the agent answered, its verdict. A row is written as `asked`
before the agent runs, with the task the run is recorded under. The summary is the model's
words about text someone else wrote.

Only a space's worker reads and writes its rows, and it deletes none.

Revision ID: 0012
Revises: 0011
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
TABLE = "mail_triage"
INSERTABLE = "space, mailbox_id, provider_id, task_id"
CHANGEABLE = (
    "state, attempts, task_id, category, priority, needs_reply, summary, confidence,"
    " reason, asked_at, decided_at"
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column(
            "space",
            sa.Enum("personal", "synaption", name="space", create_type=False),
            nullable=False,
        ),
        sa.Column("mailbox_id", sa.Text(), nullable=False),
        sa.Column("provider_id", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), server_default=sa.text("'asked'"), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("task_id", postgresql.UUID(), nullable=False),
        sa.Column("category", sa.Text(), nullable=True),
        sa.Column("priority", sa.SmallInteger(), nullable=True),
        sa.Column("needs_reply", sa.Boolean(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "asked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "mailbox_id ~ '^[a-z][a-z0-9_]{0,62}$'", name=op.f("ck_mail_triage_mailbox_id_shape")
        ),
        sa.CheckConstraint(
            "char_length(provider_id) BETWEEN 1 AND 200",
            name=op.f("ck_mail_triage_provider_id_length"),
        ),
        sa.CheckConstraint(
            "state IN ('asked', 'sorted', 'review', 'failed')",
            name=op.f("ck_mail_triage_state_known"),
        ),
        sa.CheckConstraint("attempts BETWEEN 0 AND 100", name=op.f("ck_mail_triage_attempts")),
        sa.CheckConstraint(
            "(state = 'asked') = (decided_at IS NULL)", name=op.f("ck_mail_triage_decided_when")
        ),
        # A verdict is whole or absent, and only an answer of the agent has one.
        sa.CheckConstraint(
            "(category IS NULL) = (priority IS NULL)"
            " AND (category IS NULL) = (needs_reply IS NULL)"
            " AND (category IS NULL) = (summary IS NULL)"
            " AND (category IS NULL) = (confidence IS NULL)",
            name=op.f("ck_mail_triage_verdict_whole"),
        ),
        sa.CheckConstraint(
            "(state IN ('sorted', 'review')) = (category IS NOT NULL)",
            name=op.f("ck_mail_triage_verdict_when_answered"),
        ),
        sa.CheckConstraint(
            "category IS NULL OR (category ~ '^[a-z][a-z_]{0,39}$' AND priority BETWEEN 1 AND 5"
            " AND char_length(summary) <= 400 AND confidence BETWEEN 0 AND 1)",
            name=op.f("ck_mail_triage_verdict_shape"),
        ),
        sa.CheckConstraint(
            "reason IS NULL OR reason ~ '^[a-z][a-z0-9_]{0,59}$'",
            name=op.f("ck_mail_triage_reason_shape"),
        ),
        sa.CheckConstraint(
            "(state <> 'sorted' OR reason IS NULL)"
            " AND (state NOT IN ('review', 'failed') OR reason IS NOT NULL)",
            name=op.f("ck_mail_triage_reason_when"),
        ),
        sa.PrimaryKeyConstraint("space", "mailbox_id", "provider_id", name=op.f("pk_mail_triage")),
    )
    op.create_index(
        op.f("ix_mail_triage_space_decided_at"), TABLE, ["space", "decided_at"], unique=False
    )
    statements = [
        f"REVOKE ALL ON {TABLE} FROM PUBLIC",
        f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY",
    ]
    for space in SPACES:
        worker, own = f"af_{space}", f"space = '{space}'::space"
        statements += [
            f"CREATE POLICY {TABLE}_{space}_select ON {TABLE} FOR SELECT TO {worker} USING ({own})",
            f"CREATE POLICY {TABLE}_{space}_insert ON {TABLE} FOR INSERT TO {worker}"
            f" WITH CHECK ({own})",
            f"CREATE POLICY {TABLE}_{space}_update ON {TABLE} FOR UPDATE TO {worker}"
            f" USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON {TABLE} TO {worker}",
            # A row begins as `asked`, now, on its first attempt.
            f"GRANT INSERT ({INSERTABLE}) ON {TABLE} TO {worker}",
            f"GRANT UPDATE ({CHANGEABLE}) ON {TABLE} TO {worker}",
        ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table(TABLE)

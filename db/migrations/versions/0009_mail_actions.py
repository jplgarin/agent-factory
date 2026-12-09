"""What the mail tools did to a message, or in shadow mode would have done (SPEC 5.2).

`mail_actions` holds one row for each different thing: marking a message as read, giving it
labels, archiving it. `shadow` says that it was only recorded and nothing was changed in the
mailbox. The same thing on the same message is one row, however often it is asked for.

Only a space's worker reads and writes its rows. Nothing is ever deleted by a worker.

Revision ID: 0009
Revises: 0008
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
TABLE = "mail_actions"
INSERTABLE = "space, mailbox_id, provider_id, action, labels, shadow, last_at"


def _timestamp(name: str, *, default: bool = False) -> sa.Column[object]:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        server_default=sa.text("now()") if default else None,
        nullable=False,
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
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("labels", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("shadow", sa.Boolean(), nullable=False),
        _timestamp("first_at", default=True),
        _timestamp("last_at"),
        sa.CheckConstraint(
            "mailbox_id ~ '^[a-z][a-z0-9_]{0,62}$'", name=op.f("ck_mail_actions_mailbox_id_shape")
        ),
        sa.CheckConstraint(
            "char_length(provider_id) BETWEEN 1 AND 200",
            name=op.f("ck_mail_actions_provider_id_length"),
        ),
        sa.CheckConstraint(
            "action IN ('mark_read', 'apply_labels', 'archive')",
            name=op.f("ck_mail_actions_action_known"),
        ),
        # Labels belong to labelling, and to nothing else.
        sa.CheckConstraint(
            "(action = 'apply_labels') = (cardinality(labels) > 0) AND cardinality(labels) <= 10",
            name=op.f("ck_mail_actions_labels_for_labelling"),
        ),
        sa.PrimaryKeyConstraint(
            "space",
            "mailbox_id",
            "provider_id",
            "action",
            "labels",
            "shadow",
            name=op.f("pk_mail_actions"),
        ),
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
            f"GRANT INSERT ({INSERTABLE}) ON {TABLE} TO {worker}",
            # Asked for again, only the time of the last asking changes.
            f"GRANT UPDATE (last_at) ON {TABLE} TO {worker}",
        ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table(TABLE)

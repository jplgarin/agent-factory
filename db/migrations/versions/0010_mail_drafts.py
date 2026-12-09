"""The replies the mail tools drafted, or in shadow mode would have drafted (SPEC 5.2).

`mail_drafts` holds one row for each draft: which message it answers, the hash of its text
and, once the draft is in the mailbox, the provider's ID of it. The text itself is in
`message_content`, where retention can delete it (PLAN G2). `shadow` says that the draft
was only recorded and the mailbox does not hold it.

A row's key is the same for the same text in answer to the same message, so asking for
the same draft again makes no second one.

Only a space's worker reads and writes its rows. Nothing is ever deleted by a worker.

Revision ID: 0010
Revises: 0009
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
TABLE = "mail_drafts"
INSERTABLE = "space, mailbox_id, draft_key, shadow, reply_to, body_hash, last_at"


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
        sa.Column("draft_key", sa.Text(), nullable=False),
        sa.Column("shadow", sa.Boolean(), nullable=False),
        sa.Column("reply_to", sa.Text(), nullable=False),
        sa.Column("body_hash", sa.LargeBinary(), nullable=False),
        sa.Column("provider_draft_id", sa.Text(), nullable=True),
        _timestamp("first_at", default=True),
        _timestamp("last_at"),
        sa.CheckConstraint(
            "mailbox_id ~ '^[a-z][a-z0-9_]{0,62}$'", name=op.f("ck_mail_drafts_mailbox_id_shape")
        ),
        sa.CheckConstraint(
            "draft_key ~ '^[0-9a-f]{64}$'", name=op.f("ck_mail_drafts_draft_key_shape")
        ),
        sa.CheckConstraint(
            "char_length(reply_to) BETWEEN 1 AND 200", name=op.f("ck_mail_drafts_reply_to_length")
        ),
        sa.CheckConstraint(
            "octet_length(body_hash) = 32", name=op.f("ck_mail_drafts_body_hash_size")
        ),
        # A draft that was only recorded has no place in the mailbox.
        sa.CheckConstraint(
            "provider_draft_id IS NULL"
            " OR (NOT shadow AND char_length(provider_draft_id) BETWEEN 1 AND 200)",
            name=op.f("ck_mail_drafts_in_the_mailbox_only_if_made"),
        ),
        sa.PrimaryKeyConstraint(
            "space", "mailbox_id", "draft_key", "shadow", name=op.f("pk_mail_drafts")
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
            # Where the draft is in the mailbox, once it is, and when it was last asked for.
            f"GRANT UPDATE (provider_draft_id, last_at) ON {TABLE} TO {worker}",
        ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table(TABLE)

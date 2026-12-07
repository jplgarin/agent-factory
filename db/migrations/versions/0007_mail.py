"""The copy of each mailbox's inbox and sent mail (SPEC 5.2).

`mail_messages` holds one row per message: who, when, subject, labels. No body.
`mail_sync_state` holds where the sync of each mailbox stands.

Only a space's worker reads and writes its rows. The gateway's roles have no access: what
the owner is told about a mailbox, the gateway asks the space's worker.

Revision ID: 0007
Revises: 0006
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
MAILBOX_ID = "mailbox_id ~ '^[a-z][a-z0-9_]{0,62}$'"
STATE_WRITABLE = (
    "phase, cursor, page, full_started_at, last_run_at, last_ok_at, last_outcome, last_detail"
)
MESSAGE_INSERTABLE = (
    "space, mailbox_id, provider_id, thread_id, message_id, sender, recipients, subject,"
    " snippet, received_at, labels, in_inbox, in_sent, unread, size_bytes, seen_at"
)
# What can change about a message after it was first stored. Not which mailbox it is in.
MESSAGE_UPDATABLE = (
    "thread_id, message_id, sender, recipients, subject, snippet, received_at, labels,"
    " in_inbox, in_sent, unread, size_bytes, seen_at, gone_at"
)


def _space_column() -> sa.Column[object]:
    return sa.Column(
        "space", sa.Enum("personal", "synaption", name="space", create_type=False), nullable=False
    )


def _timestamp(name: str, *, nullable: bool = True, default: bool = False) -> sa.Column[object]:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        server_default=sa.text("now()") if default else None,
        nullable=nullable,
    )


def _security_statements() -> list[str]:
    statements: list[str] = []
    for table in ("mail_sync_state", "mail_messages"):
        statements += [
            f"REVOKE ALL ON {table} FROM PUBLIC",
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        ]
        for space in SPACES:
            worker, own = f"af_{space}", f"space = '{space}'::space"
            statements += [
                f"CREATE POLICY {table}_{space}_select ON {table} FOR SELECT TO {worker}"
                f" USING ({own})",
                f"CREATE POLICY {table}_{space}_insert ON {table} FOR INSERT TO {worker}"
                f" WITH CHECK ({own})",
                f"CREATE POLICY {table}_{space}_update ON {table} FOR UPDATE TO {worker}"
                f" USING ({own}) WITH CHECK ({own})",
                f"GRANT SELECT ON {table} TO {worker}",
            ]
    for space in SPACES:
        worker = f"af_{space}"
        statements += [
            f"GRANT INSERT (space, mailbox_id, {STATE_WRITABLE}) ON mail_sync_state TO {worker}",
            f"GRANT UPDATE ({STATE_WRITABLE}) ON mail_sync_state TO {worker}",
            f"GRANT INSERT ({MESSAGE_INSERTABLE}) ON mail_messages TO {worker}",
            f"GRANT UPDATE ({MESSAGE_UPDATABLE}) ON mail_messages TO {worker}",
        ]
    return statements


def upgrade() -> None:
    op.create_table(
        "mail_sync_state",
        _space_column(),
        sa.Column("mailbox_id", sa.Text(), nullable=False),
        sa.Column("phase", sa.Text(), nullable=False),
        sa.Column("cursor", sa.Text(), nullable=True),
        sa.Column("page", sa.Text(), nullable=True),
        _timestamp("full_started_at"),
        _timestamp("last_run_at"),
        _timestamp("last_ok_at"),
        sa.Column("last_outcome", sa.Text(), nullable=True),
        sa.Column("last_detail", sa.Text(), nullable=True),
        _timestamp("created_at", nullable=False, default=True),
        sa.CheckConstraint(MAILBOX_ID, name=op.f("ck_mail_sync_state_mailbox_id_shape")),
        sa.CheckConstraint(
            "phase IN ('full', 'incremental')", name=op.f("ck_mail_sync_state_phase_known")
        ),
        # Following changes needs a cursor to follow them from.
        sa.CheckConstraint(
            "phase = 'full' OR cursor IS NOT NULL",
            name=op.f("ck_mail_sync_state_incremental_has_cursor"),
        ),
        sa.CheckConstraint(
            "char_length(cursor) <= 200 AND char_length(page) <= 2000"
            " AND char_length(last_outcome) <= 100 AND char_length(last_detail) <= 100",
            name=op.f("ck_mail_sync_state_lengths"),
        ),
        sa.PrimaryKeyConstraint("space", "mailbox_id", name=op.f("pk_mail_sync_state")),
    )
    op.create_table(
        "mail_messages",
        _space_column(),
        sa.Column("mailbox_id", sa.Text(), nullable=False),
        sa.Column("provider_id", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.Text(), nullable=True),
        sa.Column("message_id", sa.Text(), nullable=True),
        sa.Column("sender", sa.Text(), nullable=False),
        sa.Column("recipients", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("snippet", sa.Text(), nullable=False),
        _timestamp("received_at", nullable=False),
        sa.Column("labels", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("in_inbox", sa.Boolean(), nullable=False),
        sa.Column("in_sent", sa.Boolean(), nullable=False),
        sa.Column("unread", sa.Boolean(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        _timestamp("first_seen_at", nullable=False, default=True),
        _timestamp("seen_at", nullable=False),
        _timestamp("gone_at"),
        sa.CheckConstraint(MAILBOX_ID, name=op.f("ck_mail_messages_mailbox_id_shape")),
        sa.CheckConstraint(
            "char_length(provider_id) BETWEEN 1 AND 200",
            name=op.f("ck_mail_messages_provider_id_length"),
        ),
        # However long a sender made a header, a row stays small.
        sa.CheckConstraint(
            "char_length(sender) <= 1000 AND char_length(subject) <= 1000"
            " AND char_length(snippet) <= 500 AND char_length(message_id) <= 1000"
            " AND cardinality(recipients) <= 50 AND cardinality(labels) <= 100",
            name=op.f("ck_mail_messages_lengths"),
        ),
        sa.CheckConstraint("size_bytes >= 0", name=op.f("ck_mail_messages_size_not_negative")),
        sa.PrimaryKeyConstraint(
            "space", "mailbox_id", "provider_id", name=op.f("pk_mail_messages")
        ),
    )
    op.create_index(
        op.f("ix_mail_messages_space_mailbox_id_received_at"),
        "mail_messages",
        ["space", "mailbox_id", "received_at"],
    )
    for statement in _security_statements():
        op.execute(statement)


def downgrade() -> None:
    op.drop_index(op.f("ix_mail_messages_space_mailbox_id_received_at"), table_name="mail_messages")
    op.drop_table("mail_messages")
    op.drop_table("mail_sync_state")

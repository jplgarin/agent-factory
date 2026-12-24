"""What the owner wrote to the system, and what became of it (docs/CONVERSATION.md).

One row per message of his: the provider's number for it, the day and its place in the day,
his words, and how it ended. The row is written before anything is done about the
message, so that one the provider delivers twice is acted on once, and one that a worker
died in the middle of is found again.

Only the owner's messages are here. What anybody else writes to the bot is dropped before
this table and leaves nothing.

The place a message has in its day is the slot of its answer in `outbound_messages`,
which learns a fifth kind of message: a reply. A day has a hundred places, so a day has at
most a hundred answers, held by the two tables and not by the code.

Revision ID: 0029
Revises: 0028
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
SPACE = sa.Enum("personal", "synaption", name="space", create_type=False)
KIND = op.f("ck_outbound_messages_kind")
OUTCOMES = (
    "'answered', 'not_understood', 'too_old', 'not_words', 'not_his_words', 'too_long',"
    " 'limit', 'failed'"
)
# What a worker may write.
INSERTABLE = "space, id, channel, update_id, day, seq, sent_at, text"
CHANGEABLE = "state, command, outcome, finished_at"


def upgrade() -> None:
    op.drop_constraint(KIND, "outbound_messages", type_="check")
    op.create_check_constraint(
        KIND, "outbound_messages", "kind IN ('brief', 'fact', 'news', 'markets', 'reply')"
    )

    op.create_table(
        "inbound_messages",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("id", postgresql.UUID(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        # The provider's own number for what arrived.
        sa.Column("update_id", sa.BigInteger(), nullable=False),
        # The owner's day it arrived on, and which of the day's messages it is. Without a
        # place it was one more than a day takes, and it has no answer.
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("seq", sa.SmallInteger(), nullable=True),
        # When he wrote it, as the provider says.
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        # His words. Nothing, if what he sent was not words.
        sa.Column("text", sa.Text(), nullable=True),
        # What it was understood to ask for.
        sa.Column("command", sa.Text(), nullable=True),
        sa.Column("state", sa.Text(), server_default=sa.text("'received'"), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "channel IN ('telegram', 'whatsapp')", name=op.f("ck_inbound_messages_channel")
        ),
        sa.CheckConstraint("update_id >= 0", name=op.f("ck_inbound_messages_update_id")),
        sa.CheckConstraint(
            "seq IS NULL OR seq BETWEEN 0 AND 99", name=op.f("ck_inbound_messages_seq")
        ),
        sa.CheckConstraint(
            "state IN ('received', 'done')", name=op.f("ck_inbound_messages_state_known")
        ),
        sa.CheckConstraint(
            f"outcome IS NULL OR outcome IN ({OUTCOMES})",
            name=op.f("ck_inbound_messages_outcome_known"),
        ),
        sa.CheckConstraint(
            "(state = 'done') = (outcome IS NOT NULL)"
            " AND (state = 'done') = (finished_at IS NOT NULL)",
            name=op.f("ck_inbound_messages_done_iff_outcome"),
        ),
        # A message without a place in its day is the one a day's limit turned away.
        sa.CheckConstraint(
            "seq IS NOT NULL OR outcome IS NULL OR outcome = 'limit'",
            name=op.f("ck_inbound_messages_no_place_is_the_limit"),
        ),
        sa.CheckConstraint(
            "coalesce(char_length(text), 0) <= 500 AND coalesce(char_length(command), 0) <= 30",
            name=op.f("ck_inbound_messages_lengths"),
        ),
        sa.PrimaryKeyConstraint("space", "id", name=op.f("pk_inbound_messages")),
        # What arrived twice is one message. The number alone does not say so: a provider
        # may start its numbers somewhere else after a quiet week, so a number can come
        # round again. With the moment the message was written it is one message's own.
        sa.UniqueConstraint(
            "space",
            "channel",
            "update_id",
            "sent_at",
            name=op.f("uq_inbound_messages_space_channel_update_id_sent_at"),
        ),
        sa.UniqueConstraint("space", "day", "seq", name=op.f("uq_inbound_messages_space_day_seq")),
    )
    op.create_index(
        op.f("ix_inbound_messages_space_received_at"),
        "inbound_messages",
        ["space", "received_at"],
    )
    statements = [
        "REVOKE ALL ON inbound_messages FROM PUBLIC",
        "ALTER TABLE inbound_messages ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE inbound_messages FORCE ROW LEVEL SECURITY",
    ]
    for space in SPACES:
        worker, own = f"af_{space}", f"space = '{space}'::space"
        statements += [
            f"CREATE POLICY inbound_messages_{space}_select ON inbound_messages"
            f" FOR SELECT TO {worker} USING ({own})",
            f"CREATE POLICY inbound_messages_{space}_insert ON inbound_messages"
            f" FOR INSERT TO {worker} WITH CHECK ({own})",
            f"CREATE POLICY inbound_messages_{space}_update ON inbound_messages"
            f" FOR UPDATE TO {worker} USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON inbound_messages TO {worker}",
            f"GRANT INSERT ({INSERTABLE}) ON inbound_messages TO {worker}",
            f"GRANT UPDATE ({CHANGEABLE}) ON inbound_messages TO {worker}",
        ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("inbound_messages")
    # A reply cannot stay in a table that no longer knows the word.
    op.execute("ALTER TABLE outbound_messages NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM outbound_messages WHERE kind = 'reply'")
    op.execute("ALTER TABLE outbound_messages FORCE ROW LEVEL SECURITY")
    op.drop_constraint(KIND, "outbound_messages", type_="check")
    op.create_check_constraint(
        KIND, "outbound_messages", "kind IN ('brief', 'fact', 'news', 'markets')"
    )

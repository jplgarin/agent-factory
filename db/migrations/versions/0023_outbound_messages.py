"""What the system said to its owner, and through what (docs/MESSAGING.md).

One row per thing it set out to say: the day it covers, the channel it went through, the
text as it was built, and how the attempt ended. The row is written before the provider
is called, so that a worker that dies in the middle leaves a trace: an attempt with no
outcome is one nobody knows the end of, and it is not made again.

`covers` with `kind` is unique within a space, so one morning cannot be told to the owner
twice however often a schedule starts.

Nothing of anybody's mail is in here. The brief is counts and the system's own words.

Revision ID: 0023
Revises: 0022
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
SPACE = sa.Enum("personal", "synaption", name="space", create_type=False)
CHANNELS = "'telegram', 'whatsapp'"
KINDS = "'brief'"
OUTCOMES = (
    "'sent', 'shadow', 'not_configured', 'day_limit_reached', 'refused', 'unreachable',"
    " 'outcome_unknown'"
)
# What a worker may write.
INSERTABLE = "space, id, channel, kind, covers, text"
CHANGEABLE = "state, attempts, outcome, detail, finished_at"


def upgrade() -> None:
    op.create_table(
        "outbound_messages",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("id", postgresql.UUID(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        # The day the message is about, not the day it was sent.
        sa.Column("covers", sa.Date(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), server_default=sa.text("'intended'"), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(f"channel IN ({CHANNELS})", name=op.f("ck_outbound_messages_channel")),
        sa.CheckConstraint(f"kind IN ({KINDS})", name=op.f("ck_outbound_messages_kind")),
        sa.CheckConstraint(
            "state IN ('intended', 'done')", name=op.f("ck_outbound_messages_state_known")
        ),
        sa.CheckConstraint(
            f"outcome IS NULL OR outcome IN ({OUTCOMES})",
            name=op.f("ck_outbound_messages_outcome_known"),
        ),
        # An attempt is over when it has an outcome, and not before.
        sa.CheckConstraint(
            "(state = 'done') = (outcome IS NOT NULL)"
            " AND (state = 'done') = (finished_at IS NOT NULL)",
            name=op.f("ck_outbound_messages_done_iff_outcome"),
        ),
        sa.CheckConstraint(
            "attempts BETWEEN 0 AND 100", name=op.f("ck_outbound_messages_attempts")
        ),
        sa.CheckConstraint(
            "char_length(text) <= 4000 AND coalesce(char_length(detail), 0) <= 200",
            name=op.f("ck_outbound_messages_lengths"),
        ),
        sa.PrimaryKeyConstraint("space", "id", name=op.f("pk_outbound_messages")),
        # One morning is told once.
        sa.UniqueConstraint(
            "space", "kind", "covers", name=op.f("uq_outbound_messages_space_kind_covers")
        ),
    )
    op.create_index(
        op.f("ix_outbound_messages_space_created_at"),
        "outbound_messages",
        ["space", "created_at"],
    )
    statements = [
        "REVOKE ALL ON outbound_messages FROM PUBLIC",
        "ALTER TABLE outbound_messages ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE outbound_messages FORCE ROW LEVEL SECURITY",
    ]
    for space in SPACES:
        worker, own = f"af_{space}", f"space = '{space}'::space"
        statements += [
            f"CREATE POLICY outbound_messages_{space}_select ON outbound_messages"
            f" FOR SELECT TO {worker} USING ({own})",
            f"CREATE POLICY outbound_messages_{space}_insert ON outbound_messages"
            f" FOR INSERT TO {worker} WITH CHECK ({own})",
            f"CREATE POLICY outbound_messages_{space}_update ON outbound_messages"
            f" FOR UPDATE TO {worker} USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON outbound_messages TO {worker}",
            f"GRANT INSERT ({INSERTABLE}) ON outbound_messages TO {worker}",
            f"GRANT UPDATE ({CHANGEABLE}) ON outbound_messages TO {worker}",
        ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("outbound_messages")

"""Facts told to the owner, and what was turned down on the way (docs/FACTS.md).

One row for each time of the day a fact is due. It is written when the work begins, so a
schedule that starts twice makes one fact, and finished when it is known whether a claim
could be checked. A row with a claim that may be told holds at least three sources: the
database says so too, and not only the code that counts them.

`outbound_messages` learns a second kind of message. A day has one brief and several
facts, so what makes a message the same one is now its kind, its day and its slot in the
day. A brief is always slot 0, so a morning is still told once.

Revision ID: 0024
Revises: 0023
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
SPACE = sa.Enum("personal", "synaption", name="space", create_type=False)
KIND = op.f("ck_outbound_messages_kind")
ONE_OF_EACH = op.f("uq_outbound_messages_space_kind_covers")
ONE_OF_EACH_SLOT = op.f("uq_outbound_messages_space_kind_covers_slot")
# What a worker may write.
INSERTABLE = "space, id, day, slot, topic"
CHANGEABLE = "state, outcome, reason, claim, sources, rejected, finished_at"


def upgrade() -> None:
    op.add_column(
        "outbound_messages",
        sa.Column("slot", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
    )
    op.drop_constraint(KIND, "outbound_messages", type_="check")
    op.create_check_constraint(KIND, "outbound_messages", "kind IN ('brief', 'fact')")
    op.create_check_constraint(
        op.f("ck_outbound_messages_slot"),
        "outbound_messages",
        "slot BETWEEN 0 AND 99 AND (kind <> 'brief' OR slot = 0)",
    )
    op.drop_constraint(ONE_OF_EACH, "outbound_messages", type_="unique")
    op.create_unique_constraint(
        ONE_OF_EACH_SLOT, "outbound_messages", ["space", "kind", "covers", "slot"]
    )

    op.create_table(
        "facts",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("id", postgresql.UUID(), nullable=False),
        # The owner's day it is told on, and which of the day's facts it is.
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("slot", sa.SmallInteger(), nullable=False),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), server_default=sa.text("'making'"), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=True),
        # Why nothing was told, as a fixed word.
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("claim", sa.Text(), nullable=True),
        # The sites that state the claim, the page of each and its own words.
        sa.Column(
            "sources", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False
        ),
        # The claims that were proposed and not told, and why.
        sa.Column(
            "rejected", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("slot BETWEEN 0 AND 99", name=op.f("ck_facts_slot")),
        sa.CheckConstraint("state IN ('making', 'done')", name=op.f("ck_facts_state_known")),
        sa.CheckConstraint(
            "outcome IS NULL OR outcome IN ('checked', 'nothing')",
            name=op.f("ck_facts_outcome_known"),
        ),
        sa.CheckConstraint(
            "(state = 'done') = (outcome IS NOT NULL)"
            " AND (state = 'done') = (finished_at IS NOT NULL)",
            name=op.f("ck_facts_done_iff_outcome"),
        ),
        # Nothing is a checked fact without its claim and three sources, and nothing else
        # has a claim or gives no reason.
        sa.CheckConstraint(
            "(coalesce(outcome, '') = 'checked') = (claim IS NOT NULL)"
            " AND (claim IS NULL OR jsonb_array_length(sources) >= 3)"
            " AND (coalesce(outcome, '') = 'nothing') = (reason IS NOT NULL)",
            name=op.f("ck_facts_checked_has_sources"),
        ),
        sa.CheckConstraint(
            "char_length(topic) <= 60 AND coalesce(char_length(claim), 0) <= 320"
            " AND coalesce(char_length(reason), 0) <= 60"
            " AND octet_length(sources::text) <= 60000"
            " AND octet_length(rejected::text) <= 20000",
            name=op.f("ck_facts_lengths"),
        ),
        sa.PrimaryKeyConstraint("space", "id", name=op.f("pk_facts")),
        sa.UniqueConstraint("space", "day", "slot", name=op.f("uq_facts_space_day_slot")),
    )
    op.create_index(op.f("ix_facts_space_created_at"), "facts", ["space", "created_at"])
    statements = [
        "REVOKE ALL ON facts FROM PUBLIC",
        "ALTER TABLE facts ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE facts FORCE ROW LEVEL SECURITY",
    ]
    for space in SPACES:
        worker, own = f"af_{space}", f"space = '{space}'::space"
        statements += [
            f"GRANT INSERT (slot) ON outbound_messages TO {worker}",
            f"CREATE POLICY facts_{space}_select ON facts FOR SELECT TO {worker} USING ({own})",
            f"CREATE POLICY facts_{space}_insert ON facts"
            f" FOR INSERT TO {worker} WITH CHECK ({own})",
            f"CREATE POLICY facts_{space}_update ON facts"
            f" FOR UPDATE TO {worker} USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON facts TO {worker}",
            f"GRANT INSERT ({INSERTABLE}) ON facts TO {worker}",
            f"GRANT UPDATE ({CHANGEABLE}) ON facts TO {worker}",
        ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("facts")
    # The record of the facts that were sent has no place in the older table. Row-level
    # security is forced on its owner too, so it is lifted for the one statement.
    op.execute("ALTER TABLE outbound_messages NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM outbound_messages WHERE kind = 'fact'")
    op.execute("ALTER TABLE outbound_messages FORCE ROW LEVEL SECURITY")
    op.drop_constraint(ONE_OF_EACH_SLOT, "outbound_messages", type_="unique")
    op.drop_constraint(op.f("ck_outbound_messages_slot"), "outbound_messages", type_="check")
    op.drop_constraint(KIND, "outbound_messages", type_="check")
    op.drop_column("outbound_messages", "slot")
    op.create_check_constraint(KIND, "outbound_messages", "kind IN ('brief')")
    op.create_unique_constraint(ONE_OF_EACH, "outbound_messages", ["space", "kind", "covers"])

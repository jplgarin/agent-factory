"""How the markets closed, told to the owner (docs/MARKETS.md).

One row for each time of the day the markets were due. It is written when the work begins,
so a schedule that starts twice tells one, and closed once with the figures that were
told, those that were left out and why, and how each source answered. A figure that was
only compared with is not in it.

`outbound_messages` learns a fourth kind of message.

Revision ID: 0028
Revises: 0027
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
SPACE = sa.Enum("personal", "synaption", name="space", create_type=False)
KIND = op.f("ck_outbound_messages_kind")
# What a worker may write.
INSERTABLE = "space, id, day, slot"
CHANGEABLE = "state, outcome, reason, reading, finished_at"


def upgrade() -> None:
    op.drop_constraint(KIND, "outbound_messages", type_="check")
    op.create_check_constraint(
        KIND, "outbound_messages", "kind IN ('brief', 'fact', 'news', 'markets')"
    )

    op.create_table(
        "market_briefs",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("id", postgresql.UUID(), nullable=False),
        # The owner's day it is told on, and which of the day's it is.
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("slot", sa.SmallInteger(), nullable=False),
        sa.Column("state", sa.Text(), server_default=sa.text("'making'"), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=True),
        # Why nothing was told, as a fixed word.
        sa.Column("reason", sa.Text(), nullable=True),
        # The figures, what was left out, and how each source answered.
        sa.Column("reading", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("slot BETWEEN 0 AND 99", name=op.f("ck_market_briefs_slot")),
        sa.CheckConstraint(
            "state IN ('making', 'done')", name=op.f("ck_market_briefs_state_known")
        ),
        sa.CheckConstraint(
            "outcome IS NULL OR outcome IN ('told', 'nothing')",
            name=op.f("ck_market_briefs_outcome_known"),
        ),
        sa.CheckConstraint(
            "(state = 'done') = (outcome IS NOT NULL)"
            " AND (state = 'done') = (finished_at IS NOT NULL)",
            name=op.f("ck_market_briefs_done_iff_outcome"),
        ),
        # Told is told a figure, and nothing told says why.
        sa.CheckConstraint(
            "(coalesce(outcome, '') <> 'told'"
            " OR coalesce(jsonb_array_length(reading -> 'figures'), 0) > 0)"
            " AND (coalesce(outcome, '') = 'nothing') = (reason IS NOT NULL)",
            name=op.f("ck_market_briefs_told_has_figures"),
        ),
        sa.CheckConstraint(
            "coalesce(char_length(reason), 0) <= 60"
            " AND coalesce(octet_length(reading::text), 0) <= 60000",
            name=op.f("ck_market_briefs_lengths"),
        ),
        sa.PrimaryKeyConstraint("space", "id", name=op.f("pk_market_briefs")),
        sa.UniqueConstraint("space", "day", "slot", name=op.f("uq_market_briefs_space_day_slot")),
    )
    op.create_index(
        op.f("ix_market_briefs_space_created_at"), "market_briefs", ["space", "created_at"]
    )
    statements = [
        "REVOKE ALL ON market_briefs FROM PUBLIC",
        "ALTER TABLE market_briefs ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE market_briefs FORCE ROW LEVEL SECURITY",
    ]
    for space in SPACES:
        worker, own = f"af_{space}", f"space = '{space}'::space"
        statements += [
            f"CREATE POLICY market_briefs_{space}_select ON market_briefs"
            f" FOR SELECT TO {worker} USING ({own})",
            f"CREATE POLICY market_briefs_{space}_insert ON market_briefs"
            f" FOR INSERT TO {worker} WITH CHECK ({own})",
            f"CREATE POLICY market_briefs_{space}_update ON market_briefs"
            f" FOR UPDATE TO {worker} USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON market_briefs TO {worker}",
            f"GRANT INSERT ({INSERTABLE}) ON market_briefs TO {worker}",
            f"GRANT UPDATE ({CHANGEABLE}) ON market_briefs TO {worker}",
        ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("market_briefs")
    # The record of the markets that were sent has no place in the older table. Row-level
    # security is forced on its owner too, so it is lifted for the one statement.
    op.execute("ALTER TABLE outbound_messages NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM outbound_messages WHERE kind = 'markets'")
    op.execute("ALTER TABLE outbound_messages FORCE ROW LEVEL SECURITY")
    op.drop_constraint(KIND, "outbound_messages", type_="check")
    op.create_check_constraint(KIND, "outbound_messages", "kind IN ('brief', 'fact', 'news')")

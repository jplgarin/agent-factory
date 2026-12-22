"""The news told to the owner (docs/NEWS.md).

One row for each time of the day the news was due. It is written when the work begins, so
a schedule that starts twice makes one brief, and finished with the stories that were told
and how each feed answered. The stories keep every item that was grouped into them, which
is what keeps an item from being told on two days.

`outbound_messages` learns a third kind of message.

Revision ID: 0027
Revises: 0026
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
SPACE = sa.Enum("personal", "synaption", name="space", create_type=False)
KIND = op.f("ck_outbound_messages_kind")
# What a worker may write.
INSERTABLE = "space, id, day, slot"
CHANGEABLE = "state, outcome, reason, stories, feeds, grouped, finished_at"
EMPTY_LIST = sa.text("'[]'::jsonb")


def upgrade() -> None:
    op.drop_constraint(KIND, "outbound_messages", type_="check")
    op.create_check_constraint(KIND, "outbound_messages", "kind IN ('brief', 'fact', 'news')")

    op.create_table(
        "news_briefs",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("id", postgresql.UUID(), nullable=False),
        # The owner's day it is told on, and which of the day's it is.
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("slot", sa.SmallInteger(), nullable=False),
        sa.Column("state", sa.Text(), server_default=sa.text("'making'"), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=True),
        # Why nothing was told, as a fixed word.
        sa.Column("reason", sa.Text(), nullable=True),
        # The stories that were told, each with the items grouped into it.
        sa.Column("stories", postgresql.JSONB(), server_default=EMPTY_LIST, nullable=False),
        # How each feed answered.
        sa.Column("feeds", postgresql.JSONB(), server_default=EMPTY_LIST, nullable=False),
        # Whether a model said which items are one story. Without it every item is alone.
        sa.Column("grouped", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("slot BETWEEN 0 AND 99", name=op.f("ck_news_briefs_slot")),
        sa.CheckConstraint("state IN ('making', 'done')", name=op.f("ck_news_briefs_state_known")),
        sa.CheckConstraint(
            "outcome IS NULL OR outcome IN ('told', 'nothing')",
            name=op.f("ck_news_briefs_outcome_known"),
        ),
        sa.CheckConstraint(
            "(state = 'done') = (outcome IS NOT NULL)"
            " AND (state = 'done') = (finished_at IS NOT NULL)",
            name=op.f("ck_news_briefs_done_iff_outcome"),
        ),
        # Told is told something, and nothing told says why.
        sa.CheckConstraint(
            "(coalesce(outcome, '') = 'told') = (jsonb_array_length(stories) > 0)"
            " AND (coalesce(outcome, '') = 'nothing') = (reason IS NOT NULL)",
            name=op.f("ck_news_briefs_told_has_stories"),
        ),
        sa.CheckConstraint(
            "coalesce(char_length(reason), 0) <= 60"
            " AND octet_length(stories::text) <= 600000"
            " AND octet_length(feeds::text) <= 60000",
            name=op.f("ck_news_briefs_lengths"),
        ),
        sa.PrimaryKeyConstraint("space", "id", name=op.f("pk_news_briefs")),
        sa.UniqueConstraint("space", "day", "slot", name=op.f("uq_news_briefs_space_day_slot")),
    )
    op.create_index(op.f("ix_news_briefs_space_created_at"), "news_briefs", ["space", "created_at"])
    statements = [
        "REVOKE ALL ON news_briefs FROM PUBLIC",
        "ALTER TABLE news_briefs ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE news_briefs FORCE ROW LEVEL SECURITY",
    ]
    for space in SPACES:
        worker, own = f"af_{space}", f"space = '{space}'::space"
        statements += [
            f"CREATE POLICY news_briefs_{space}_select ON news_briefs"
            f" FOR SELECT TO {worker} USING ({own})",
            f"CREATE POLICY news_briefs_{space}_insert ON news_briefs"
            f" FOR INSERT TO {worker} WITH CHECK ({own})",
            f"CREATE POLICY news_briefs_{space}_update ON news_briefs"
            f" FOR UPDATE TO {worker} USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON news_briefs TO {worker}",
            f"GRANT INSERT ({INSERTABLE}) ON news_briefs TO {worker}",
            f"GRANT UPDATE ({CHANGEABLE}) ON news_briefs TO {worker}",
        ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("news_briefs")
    # The record of the news that was sent has no place in the older table. Row-level
    # security is forced on its owner too, so it is lifted for the one statement.
    op.execute("ALTER TABLE outbound_messages NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM outbound_messages WHERE kind = 'news'")
    op.execute("ALTER TABLE outbound_messages FORCE ROW LEVEL SECURITY")
    op.drop_constraint(KIND, "outbound_messages", type_="check")
    op.create_check_constraint(KIND, "outbound_messages", "kind IN ('brief', 'fact')")

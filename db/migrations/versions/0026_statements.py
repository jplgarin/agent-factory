"""The sentences of a fact, each with who states it (docs/FACTS.md).

A fact was one claim. It is now a claim and the details that give it depth, each checked
by itself: `statements` keeps them in order, with the sites that state each and why one was
left out. A sentence that has no reason against it is one that was told, and the database
holds every such sentence to three sites, as it already held the claim.

Revision ID: 0026
Revises: 0025
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
LENGTHS = op.f("ck_facts_lengths")
STATED = op.f("ck_facts_told_is_stated")
COMMON = (
    "char_length(topic) <= 60 AND coalesce(char_length(claim), 0) <= 320"
    " AND coalesce(char_length(reason), 0) <= 60"
)


def upgrade() -> None:
    op.add_column(
        "facts",
        sa.Column(
            "statements", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False
        ),
    )
    op.create_check_constraint(
        STATED,
        "facts",
        "NOT jsonb_path_exists(statements, '$[*] ? (@.why == null && !(@.stated_by.size() >= 3))')",
    )
    op.drop_constraint(LENGTHS, "facts", type_="check")
    op.create_check_constraint(
        LENGTHS,
        "facts",
        f"{COMMON} AND octet_length(sources::text) <= 160000"
        " AND octet_length(rejected::text) <= 360000"
        " AND octet_length(statements::text) <= 120000",
    )
    for space in SPACES:
        op.execute(f"GRANT UPDATE (statements) ON facts TO af_{space}")


def downgrade() -> None:
    op.drop_constraint(LENGTHS, "facts", type_="check")
    op.drop_constraint(STATED, "facts", type_="check")
    op.drop_column("facts", "statements")
    # Rows written since may be longer. They are kept, and only new ones are held to it.
    op.create_check_constraint(
        LENGTHS,
        "facts",
        f"{COMMON} AND octet_length(sources::text) <= 120000"
        " AND octet_length(rejected::text) <= 360000",
        postgresql_not_valid=True,
    )

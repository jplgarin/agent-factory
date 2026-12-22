"""Room to keep what was found about a claim that was dropped (docs/FACTS.md).

The first dropped claims were kept with a reason and no evidence, and nobody could say
whether they were dropped rightly. A dropped claim now keeps the sites that were found and
their words, like a told one, and there are up to three of them in a row. The new limits
hold the most a search can bring, for one claim and for three.

Revision ID: 0025
Revises: 0024
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LENGTHS = op.f("ck_facts_lengths")


def _limits(sources: int, rejected: int) -> str:
    return (
        "char_length(topic) <= 60 AND coalesce(char_length(claim), 0) <= 320"
        " AND coalesce(char_length(reason), 0) <= 60"
        f" AND octet_length(sources::text) <= {sources}"
        f" AND octet_length(rejected::text) <= {rejected}"
    )


def upgrade() -> None:
    op.drop_constraint(LENGTHS, "facts", type_="check")
    op.create_check_constraint(LENGTHS, "facts", _limits(120_000, 360_000))


def downgrade() -> None:
    op.drop_constraint(LENGTHS, "facts", type_="check")
    # Rows written since may be longer. They are kept, and only new ones are held to it.
    op.create_check_constraint(LENGTHS, "facts", _limits(60_000, 20_000), postgresql_not_valid=True)

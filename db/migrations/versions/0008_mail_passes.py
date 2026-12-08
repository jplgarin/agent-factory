"""What a mailbox without a record of changes needs (SPEC 5.2, ADR 0006).

`mail_messages.stamp` is what the provider's listing says about the state of a message. A
pass over the mailbox fetches a message again only when its stamp differs.

`mail_sync_state.refused_at` is set when the server refuses the credential of a mailbox
whose credential is not kept in the database, such as an iCloud app-specific password. The
sync leaves the mailbox alone until the owner has it checked again.

Revision ID: 0008
Revises: 0007
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
STAMP_LENGTH = "ck_mail_messages_stamp_length"


def upgrade() -> None:
    op.add_column("mail_messages", sa.Column("stamp", sa.Text(), nullable=True))
    op.create_check_constraint(STAMP_LENGTH, "mail_messages", "char_length(stamp) <= 64")
    op.add_column(
        "mail_sync_state", sa.Column("refused_at", sa.DateTime(timezone=True), nullable=True)
    )
    # The grants of 0007 name their columns, so a new column is granted here.
    for space in SPACES:
        worker = f"af_{space}"
        op.execute(f"GRANT INSERT (stamp), UPDATE (stamp) ON mail_messages TO {worker}")
        op.execute(f"GRANT INSERT (refused_at), UPDATE (refused_at) ON mail_sync_state TO {worker}")


def downgrade() -> None:
    op.drop_column("mail_sync_state", "refused_at")
    op.drop_constraint(STAMP_LENGTH, "mail_messages", type_="check")
    op.drop_column("mail_messages", "stamp")

"""What the mailbox's provider found out about a message's sender (docs/REDTEAM.md, A).

A sender line is what the sender wrote. The server that took the message in checks it
against what the domain of the From line publishes and writes the result into a header
of its own. `mail_messages.sender_check` holds that result as one word, read at the sync
(`core.mail.sender_check`).

NULL means it was not read: a copy from before this column, or a message into which the
provider wrote no result. That is not the same as `silent`, which is the provider having
written down its checks without a verdict on the address.

Revision ID: 0019
Revises: 0018
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
KNOWN = "ck_mail_messages_sender_check_known"


def upgrade() -> None:
    op.add_column("mail_messages", sa.Column("sender_check", sa.Text(), nullable=True))
    op.create_check_constraint(
        KNOWN, "mail_messages", "sender_check IN ('passed', 'failed', 'silent')"
    )
    # The grants of 0007 name their columns, so a new column is granted here. A worker
    # writes it with the rest of the copy. Nobody else writes to this table.
    for space in SPACES:
        op.execute(
            f"GRANT INSERT (sender_check), UPDATE (sender_check) ON mail_messages TO af_{space}"
        )


def downgrade() -> None:
    op.drop_constraint(KNOWN, "mail_messages", type_="check")
    op.drop_column("mail_messages", "sender_check")

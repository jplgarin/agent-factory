"""How far back a mailbox was copied (docs/MAIL_SYNC.md).

`mail_sync_state.window_days` is the number of days the full pass that led to the stored
state looked back over. The owner sets the window with `AF_MAIL_WINDOW_DAYS`; when he
asks for further back than a mailbox was copied from, the sync copies that mailbox again
from the new day on, once.

Rows stored before this column carry 30, the only value the window could have had.

Revision ID: 0020
Revises: 0019
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
RANGE = "ck_mail_sync_state_window_days_range"


def upgrade() -> None:
    op.add_column(
        "mail_sync_state",
        sa.Column("window_days", sa.Integer(), nullable=False, server_default="30"),
    )
    op.create_check_constraint(RANGE, "mail_sync_state", "window_days BETWEEN 1 AND 3650")
    # The grants of 0007 name their columns, so a new column is granted here. A worker
    # writes it with the rest of its mailbox's state.
    for space in SPACES:
        op.execute(
            f"GRANT INSERT (window_days), UPDATE (window_days) ON mail_sync_state TO af_{space}"
        )


def downgrade() -> None:
    op.drop_constraint(RANGE, "mail_sync_state", type_="check")
    op.drop_column("mail_sync_state", "window_days")

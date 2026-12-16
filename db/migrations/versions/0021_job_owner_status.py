"""A status the owner set by hand (docs/JOB_TRACKER.md).

How an application stands is worked out from its messages. Some things never arrive by
mail: a rejection read in a portal, an interview he turned down, a job he stopped
wanting. `owner_status` is what he said it is, and it wins over what the messages say.
`owner_status_at` is when he said it, so that news arriving afterwards can be marked
for him instead of silently disagreeing.

NULL in both means he has said nothing and the messages decide, which is the usual case.

Revision ID: 0021
Revises: 0020
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
KNOWN = "ck_job_applications_owner_status_known"
TOGETHER = "ck_job_applications_owner_status_together"
STATUSES = (
    "applied",
    "acknowledged",
    "assessment",
    "interview",
    "offer",
    "rejected",
    "no_response",
)


def upgrade() -> None:
    op.add_column("job_applications", sa.Column("owner_status", sa.Text(), nullable=True))
    op.add_column(
        "job_applications", sa.Column("owner_status_at", sa.TIMESTAMP(timezone=True), nullable=True)
    )
    listed = ", ".join(f"'{status}'" for status in STATUSES)
    op.create_check_constraint(
        KNOWN, "job_applications", f"owner_status IS NULL OR owner_status IN ({listed})"
    )
    # Either he said something and when, or neither.
    op.create_check_constraint(
        TOGETHER,
        "job_applications",
        "(owner_status IS NULL) = (owner_status_at IS NULL)",
    )
    # The grants of 0015 name their columns, so the new ones are granted here. Only
    # UPDATE: an application is never created with a status of his.
    for space in SPACES:
        op.execute(
            f"GRANT UPDATE (owner_status, owner_status_at) ON job_applications TO af_{space}"
        )


def downgrade() -> None:
    op.drop_constraint(TOGETHER, "job_applications", type_="check")
    op.drop_constraint(KNOWN, "job_applications", type_="check")
    op.drop_column("job_applications", "owner_status_at")
    op.drop_column("job_applications", "owner_status")

"""The names an application is compared by are no longer stored (docs/JOB_TRACKER.md).

`job_applications.company_key` and `role_key` held the company and the role as they were
compared when the application was first heard of. They are worked out from the names
themselves now, each time a message is linked. A key written months ago says how names
were compared then, and after an improvement it would send a message to an application of
its own: the same employer, written another way, twice on the owner's list.

The names themselves (`company`, `role`) are untouched, and nothing else reads these two.

Revision ID: 0022
Revises: 0021
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "ix_job_applications_space_company_key"
# Without op.f() the naming convention would put the prefix on a second time.
LENGTHS = op.f("ck_job_applications_lengths")


def upgrade() -> None:
    op.drop_index(INDEX, table_name="job_applications")
    op.drop_constraint(LENGTHS, "job_applications", type_="check")
    op.create_check_constraint(
        LENGTHS, "job_applications", "char_length(company) <= 120 AND char_length(role) <= 120"
    )
    op.drop_column("job_applications", "company_key")
    op.drop_column("job_applications", "role_key")


def downgrade() -> None:
    # The keys of the rows that are there come back empty: what they held is derived
    # from the names, and the code that reads them is gone.
    op.add_column(
        "job_applications",
        sa.Column("company_key", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "job_applications", sa.Column("role_key", sa.Text(), nullable=False, server_default="")
    )
    op.drop_constraint(LENGTHS, "job_applications", type_="check")
    op.create_check_constraint(
        LENGTHS,
        "job_applications",
        "char_length(company) <= 120 AND char_length(role) <= 120"
        " AND char_length(company_key) <= 120 AND char_length(role_key) <= 120",
    )
    op.create_index(INDEX, "job_applications", ["space", "company_key"])

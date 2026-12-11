"""The job applications tracker (SPEC 5.4, PLAN M6).

`job_scan` is how far the tracker has looked through a mailbox's copy. `job_mail` has one
row for a message that may be about an application: how far reading it got and, once the
job reader answered, what it said and which application the message belongs to.
`job_applications` has one row for an application. Its status is not stored: it is worked
out from its messages each time it is shown.

What the reader said is a model's words about mail somebody else wrote. Only a space's
worker reads and writes its rows, and it deletes none.

Revision ID: 0015
Revises: 0014
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
SPACE = sa.Enum("personal", "synaption", name="space", create_type=False)
MAILBOX = "mailbox_id ~ '^[a-z][a-z0-9_]{0,62}$'"
EVENTS = (
    "'application_sent', 'application_confirmation', 'rejection', 'interview_invite',"
    " 'assessment', 'offer', 'recruiter_outreach', 'other'"
)
# What a worker may write, table by table.
GRANTS = {
    "job_scan": ("space, mailbox_id, seen_until, last_id", "seen_until, last_id"),
    "job_applications": (
        "space, id, company, role, company_key, role_key, needs_review",
        "company, role, role_key, needs_review",
    ),
    "job_mail": (
        "space, mailbox_id, provider_id, thread_id, sent_by_owner, occurred_at",
        "state, attempts, task_id, asked_at, decided_at, reason, cv_file, is_job, event,"
        " company, role, location, source, contact, link, reference, next_step, deadline,"
        " confidence, application_id, needs_review",
    ),
}


def upgrade() -> None:
    op.create_table(
        "job_scan",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("mailbox_id", sa.Text(), nullable=False),
        sa.Column("seen_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_id", sa.Text(), nullable=False),
        sa.CheckConstraint(MAILBOX, name=op.f("ck_job_scan_mailbox_id_shape")),
        sa.PrimaryKeyConstraint("space", "mailbox_id", name=op.f("pk_job_scan")),
    )
    op.create_table(
        "job_applications",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("id", postgresql.UUID(), nullable=False),
        sa.Column("company", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("company_key", sa.Text(), nullable=False),
        sa.Column("role_key", sa.Text(), nullable=False),
        sa.Column("needs_review", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "char_length(company) <= 120 AND char_length(role) <= 120"
            " AND char_length(company_key) <= 120 AND char_length(role_key) <= 120",
            name=op.f("ck_job_applications_lengths"),
        ),
        sa.PrimaryKeyConstraint("space", "id", name=op.f("pk_job_applications")),
    )
    op.create_index(
        op.f("ix_job_applications_space_company_key"),
        "job_applications",
        ["space", "company_key"],
    )
    op.create_table(
        "job_mail",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("mailbox_id", sa.Text(), nullable=False),
        sa.Column("provider_id", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.Text(), nullable=True),
        sa.Column("sent_by_owner", sa.Boolean(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.Text(), server_default=sa.text("'waiting'"), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("task_id", postgresql.UUID(), nullable=True),
        sa.Column(
            "found_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("asked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("cv_file", sa.Text(), nullable=True),
        sa.Column("is_job", sa.Boolean(), nullable=True),
        sa.Column("event", sa.Text(), nullable=True),
        sa.Column("company", sa.Text(), nullable=True),
        sa.Column("role", sa.Text(), nullable=True),
        sa.Column("location", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=True),
        sa.Column("contact", sa.Text(), nullable=True),
        sa.Column("link", sa.Text(), nullable=True),
        sa.Column("reference", sa.Text(), nullable=True),
        sa.Column("next_step", sa.Text(), nullable=True),
        sa.Column("deadline", sa.Date(), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("application_id", postgresql.UUID(), nullable=True),
        sa.Column("needs_review", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.CheckConstraint(MAILBOX, name=op.f("ck_job_mail_mailbox_id_shape")),
        sa.CheckConstraint(
            "char_length(provider_id) BETWEEN 1 AND 200",
            name=op.f("ck_job_mail_provider_id_length"),
        ),
        sa.CheckConstraint(
            "state IN ('waiting', 'asked', 'read', 'failed')", name=op.f("ck_job_mail_state_known")
        ),
        sa.CheckConstraint("attempts BETWEEN 0 AND 100", name=op.f("ck_job_mail_attempts")),
        sa.CheckConstraint(
            "reason IS NULL OR reason ~ '^[a-z][a-z0-9_]{0,59}$'",
            name=op.f("ck_job_mail_reason_shape"),
        ),
        # A reading is whole or absent, and only a message that was read has one.
        sa.CheckConstraint(
            "(state = 'read') = (is_job IS NOT NULL) AND (is_job IS NULL) = (event IS NULL)"
            " AND (is_job IS NULL) = (confidence IS NULL)",
            name=op.f("ck_job_mail_reading_when_read"),
        ),
        sa.CheckConstraint(
            f"event IS NULL OR event IN ({EVENTS})", name=op.f("ck_job_mail_event_known")
        ),
        sa.CheckConstraint(
            "confidence IS NULL OR confidence BETWEEN 0 AND 1",
            name=op.f("ck_job_mail_confidence_range"),
        ),
        sa.CheckConstraint(
            "coalesce(char_length(company), 0) <= 120 AND coalesce(char_length(role), 0) <= 120"
            " AND coalesce(char_length(location), 0) <= 120"
            " AND coalesce(char_length(source), 0) <= 120"
            " AND coalesce(char_length(contact), 0) <= 120"
            " AND coalesce(char_length(link), 0) <= 500"
            " AND coalesce(char_length(reference), 0) <= 120"
            " AND coalesce(char_length(next_step), 0) <= 200"
            " AND coalesce(char_length(cv_file), 0) <= 200",
            name=op.f("ck_job_mail_lengths"),
        ),
        # Only a message that was read belongs to an application.
        sa.CheckConstraint(
            "application_id IS NULL OR state = 'read'", name=op.f("ck_job_mail_linked_when_read")
        ),
        sa.ForeignKeyConstraint(
            ["space", "application_id"],
            ["job_applications.space", "job_applications.id"],
            name=op.f("fk_job_mail_space_application_id_job_applications"),
        ),
        sa.PrimaryKeyConstraint("space", "mailbox_id", "provider_id", name=op.f("pk_job_mail")),
    )
    op.create_index(op.f("ix_job_mail_space_state"), "job_mail", ["space", "state"])
    op.create_index(
        op.f("ix_job_mail_space_application_id"), "job_mail", ["space", "application_id"]
    )
    for table, (insertable, changeable) in GRANTS.items():
        statements = [
            f"REVOKE ALL ON {table} FROM PUBLIC",
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        ]
        for space in SPACES:
            worker, own = f"af_{space}", f"space = '{space}'::space"
            statements += [
                f"CREATE POLICY {table}_{space}_select ON {table} FOR SELECT TO {worker}"
                f" USING ({own})",
                f"CREATE POLICY {table}_{space}_insert ON {table} FOR INSERT TO {worker}"
                f" WITH CHECK ({own})",
                f"CREATE POLICY {table}_{space}_update ON {table} FOR UPDATE TO {worker}"
                f" USING ({own}) WITH CHECK ({own})",
                f"GRANT SELECT ON {table} TO {worker}",
                f"GRANT INSERT ({insertable}) ON {table} TO {worker}",
                f"GRANT UPDATE ({changeable}) ON {table} TO {worker}",
            ]
        for statement in statements:
            op.execute(statement)


def downgrade() -> None:
    op.drop_table("job_mail")
    op.drop_table("job_applications")
    op.drop_table("job_scan")

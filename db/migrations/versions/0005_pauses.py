"""Pausing agents (SPEC 7, PLAN M4): the kill switch.

`agent_pauses` is a log. Each row pauses or resumes one agent of a space, or every agent of
the space (scope `*`). What holds now is the latest row of a scope. Only the gateway's roles
may add rows; a worker reads them and cannot resume itself.

Revision ID: 0005
Revises: 0004
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")


def _security_statements() -> list[str]:
    statements = [
        "REVOKE ALL ON agent_pauses FROM PUBLIC",
        "ALTER TABLE agent_pauses ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE agent_pauses FORCE ROW LEVEL SECURITY",
    ]
    for space in SPACES:
        worker, gateway = f"af_{space}", f"af_gateway_{space}"
        own = f"space = '{space}'::space"
        statements += [
            f"CREATE POLICY agent_pauses_{space}_select ON agent_pauses FOR SELECT TO {worker}"
            f" USING ({own})",
            f"GRANT SELECT ON agent_pauses TO {worker}",
            f"CREATE POLICY agent_pauses_gateway_{space}_select ON agent_pauses FOR SELECT"
            f" TO {gateway} USING ({own})",
            f"CREATE POLICY agent_pauses_gateway_{space}_insert ON agent_pauses FOR INSERT"
            f" TO {gateway} WITH CHECK ({own})",
            f"GRANT SELECT ON agent_pauses TO {gateway}",
            f"GRANT INSERT (space, scope, paused, changed_by) ON agent_pauses TO {gateway}",
        ]
    return statements


def upgrade() -> None:
    op.create_table(
        "agent_pauses",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "space",
            sa.Enum("personal", "synaption", name="space", create_type=False),
            nullable=False,
        ),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("changed_by", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "scope = '*' OR scope LIKE ('%.' || space::text)",
            name=op.f("ck_agent_pauses_scope_in_space"),
        ),
        sa.CheckConstraint(
            "char_length(changed_by) BETWEEN 1 AND 200",
            name=op.f("ck_agent_pauses_changed_by_length"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_pauses")),
    )
    op.create_index(
        op.f("ix_agent_pauses_space_scope_id"), "agent_pauses", ["space", "scope", "id"]
    )
    for statement in _security_statements():
        op.execute(statement)


def downgrade() -> None:
    op.drop_index(op.f("ix_agent_pauses_space_scope_id"), table_name="agent_pauses")
    op.drop_table("agent_pauses")

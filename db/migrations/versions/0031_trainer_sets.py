"""What he did in a session (docs/TRAINER.md, ADR 0009).

One table more for the trainer: the sets of an exercise he reports, one sealed row for
each exercise of a message. Which exercise, what load and how many repetitions are
sealed with the space's key before they reach the database (ADR 0005), as everything the
trainer keeps of him is. The day is in the clear: it is what a cycle is counted by. A
row he takes back is marked and stays.

Revision ID: 0031
Revises: 0030
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "trainer_sets"
SPACES = ("personal", "synaption")
SPACE = sa.Enum("personal", "synaption", name="space", create_type=False)
ENVELOPE = "key_version, wrapped_key, nonce, ciphertext"
# 12 bytes of nonce, a 32 byte key and a 16 byte tag.
WRAPPED_KEY_BYTES = 60
# What a worker may write: the columns of a new row, and of a row that is there only the
# mark that he took it back and the wrapping of its key.
INSERTABLE = f"space, id, user_id, day, cause, position, {ENVELOPE}"
CHANGEABLE = "withdrawn_at, key_version, wrapped_key"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("space", SPACE, nullable=False),
        sa.Column("id", postgresql.UUID(), nullable=False),
        sa.Column("user_id", postgresql.UUID(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("cause", postgresql.UUID(), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("key_version", sa.Integer(), nullable=False),
        sa.Column("wrapped_key", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint("key_version >= 1", name=op.f(f"ck_{TABLE}_key_version_positive")),
        sa.CheckConstraint(
            f"octet_length(wrapped_key) = {WRAPPED_KEY_BYTES}",
            name=op.f(f"ck_{TABLE}_wrapped_key_length"),
        ),
        sa.CheckConstraint("octet_length(nonce) = 12", name=op.f(f"ck_{TABLE}_nonce_length")),
        sa.CheckConstraint(
            "octet_length(ciphertext) BETWEEN 17 AND 8192",
            name=op.f(f"ck_{TABLE}_ciphertext_length"),
        ),
        sa.CheckConstraint("position BETWEEN 0 AND 11", name=op.f(f"ck_{TABLE}_position")),
        sa.ForeignKeyConstraint(
            ["space", "user_id"],
            ["trainer_users.space", "trainer_users.id"],
            name=op.f(f"fk_{TABLE}_space_user_id_trainer_users"),
        ),
        sa.PrimaryKeyConstraint("space", "id", name=op.f(f"pk_{TABLE}")),
        sa.UniqueConstraint(
            "space", "cause", "position", name=op.f(f"uq_{TABLE}_space_cause_position")
        ),
    )
    op.create_index(op.f(f"ix_{TABLE}_space_user_id_day"), TABLE, ["space", "user_id", "day"])

    statements = [
        f"REVOKE ALL ON {TABLE} FROM PUBLIC",
        f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY",
    ]
    for space in SPACES:
        worker, own = f"af_{space}", f"space = '{space}'::space"
        statements += [
            f"CREATE POLICY {TABLE}_{space}_select ON {TABLE} FOR SELECT TO {worker} USING ({own})",
            f"CREATE POLICY {TABLE}_{space}_insert ON {TABLE}"
            f" FOR INSERT TO {worker} WITH CHECK ({own})",
            f"CREATE POLICY {TABLE}_{space}_update ON {TABLE}"
            f" FOR UPDATE TO {worker} USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON {TABLE} TO {worker}",
            f"GRANT INSERT ({INSERTABLE}) ON {TABLE} TO {worker}",
            f"GRANT UPDATE ({CHANGEABLE}) ON {TABLE} TO {worker}",
        ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table(TABLE)

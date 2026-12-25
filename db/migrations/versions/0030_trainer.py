"""What the trainer keeps of the people it works for (docs/TRAINER.md, ADR 0009).

Four tables. Who a user is: the account his messages arrive from. What the trainer knows
of him: one sealed row for each time it changed, never changed and never removed. What
he measured of his body: one sealed row for each measure. And a change that waits for
his yes.

Everything that says something of his body or his health is sealed with the space's key
before it reaches the database (ADR 0005), so the database, its backups and whoever
reads them hold bytes. What is left in the clear is who, when and how many.

A worker may now also empty the words of a message of the owner's, which it does once
the message turned out to be for the trainer: what he tells it is kept sealed in these
tables, and not a second time in the clear.

Revision ID: 0030
Revises: 0029
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
SPACE = sa.Enum("personal", "synaption", name="space", create_type=False)
ENVELOPE = "key_version, wrapped_key, nonce, ciphertext"
# What rotating the space's key changes of a sealed row, and nothing else of it.
REWRAPPED = "key_version, wrapped_key"
# 12 bytes of nonce, a 32 byte key and a 16 byte tag.
WRAPPED_KEY_BYTES = 60

# His words can be emptied. They cannot be rewritten: a worker that could put other words
# in their place could make the record say he wrote what he did not.
ONLY_EMPTIED = """
CREATE FUNCTION inbound_text_only_emptied() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF NEW.text IS NOT NULL AND NEW.text IS DISTINCT FROM OLD.text THEN
        RAISE EXCEPTION 'the words of a message can be emptied and never changed'
            USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$
"""

# What a worker may write in each table: the columns of a new row, and the ones of a row
# that is there. Of a profile that is only the wrapping of its key: what it says is
# written once and left.
WRITES: dict[str, tuple[str, str]] = {
    "trainer_users": ("space, id, channel, account", "asked_at, asked"),
    "trainer_profiles": (f"space, user_id, version, cause, {ENVELOPE}", REWRAPPED),
    "trainer_measurements": (
        f"space, id, user_id, day, cause, position, {ENVELOPE}",
        f"withdrawn_at, {REWRAPPED}",
    ),
    "trainer_pending": (
        f"space, id, user_id, cause, asked_at, expires_at, {ENVELOPE}",
        f"closed_at, closed_as, {REWRAPPED}",
    ),
}


def _envelope(table: str) -> list[sa.Column[object] | sa.CheckConstraint]:
    return [
        sa.Column("key_version", sa.Integer(), nullable=False),
        sa.Column("wrapped_key", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint("key_version >= 1", name=op.f(f"ck_{table}_key_version_positive")),
        sa.CheckConstraint(
            f"octet_length(wrapped_key) = {WRAPPED_KEY_BYTES}",
            name=op.f(f"ck_{table}_wrapped_key_length"),
        ),
        sa.CheckConstraint("octet_length(nonce) = 12", name=op.f(f"ck_{table}_nonce_length")),
        sa.CheckConstraint(
            "octet_length(ciphertext) BETWEEN 17 AND 8192",
            name=op.f(f"ck_{table}_ciphertext_length"),
        ),
    ]


def _user(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["space", "user_id"],
        ["trainer_users.space", "trainer_users.id"],
        name=op.f(f"fk_{table}_space_user_id_trainer_users"),
    )


def _created() -> sa.Column[object]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "trainer_users",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("id", postgresql.UUID(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        # The account his messages arrive from, as the channel names it.
        sa.Column("account", sa.Text(), nullable=False),
        _created(),
        # What the trainer last asked him for, and when.
        sa.Column("asked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "asked",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "channel IN ('telegram', 'whatsapp')", name=op.f("ck_trainer_users_channel")
        ),
        sa.CheckConstraint(
            "char_length(account) BETWEEN 1 AND 40", name=op.f("ck_trainer_users_account_length")
        ),
        sa.CheckConstraint(
            "jsonb_typeof(asked) = 'array' AND jsonb_array_length(asked) <= 6",
            name=op.f("ck_trainer_users_asked_shape"),
        ),
        sa.CheckConstraint(
            "(asked_at IS NULL) = (jsonb_array_length(asked) = 0)",
            name=op.f("ck_trainer_users_asked_iff_when"),
        ),
        sa.PrimaryKeyConstraint("space", "id", name=op.f("pk_trainer_users")),
        sa.UniqueConstraint(
            "space", "channel", "account", name=op.f("uq_trainer_users_space_channel_account")
        ),
    )
    op.create_table(
        "trainer_profiles",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("user_id", postgresql.UUID(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        # The message of his that made the change.
        sa.Column("cause", postgresql.UUID(), nullable=False),
        _created(),
        *_envelope("trainer_profiles"),
        sa.CheckConstraint("version >= 1", name=op.f("ck_trainer_profiles_version_positive")),
        _user("trainer_profiles"),
        sa.PrimaryKeyConstraint("space", "user_id", "version", name=op.f("pk_trainer_profiles")),
        sa.UniqueConstraint("space", "cause", name=op.f("uq_trainer_profiles_space_cause")),
    )
    op.create_table(
        "trainer_measurements",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("id", postgresql.UUID(), nullable=False),
        sa.Column("user_id", postgresql.UUID(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("cause", postgresql.UUID(), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        _created(),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        *_envelope("trainer_measurements"),
        sa.CheckConstraint(
            "position BETWEEN 0 AND 8", name=op.f("ck_trainer_measurements_position")
        ),
        _user("trainer_measurements"),
        sa.PrimaryKeyConstraint("space", "id", name=op.f("pk_trainer_measurements")),
        sa.UniqueConstraint(
            "space", "cause", "position", name=op.f("uq_trainer_measurements_space_cause_position")
        ),
    )
    op.create_index(
        op.f("ix_trainer_measurements_space_user_id_day"),
        "trainer_measurements",
        ["space", "user_id", "day"],
    )
    op.create_table(
        "trainer_pending",
        sa.Column("space", SPACE, nullable=False),
        sa.Column("id", postgresql.UUID(), nullable=False),
        sa.Column("user_id", postgresql.UUID(), nullable=False),
        sa.Column("cause", postgresql.UUID(), nullable=False),
        sa.Column("asked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_as", sa.Text(), nullable=True),
        *_envelope("trainer_pending"),
        sa.CheckConstraint(
            "closed_as IS NULL OR closed_as IN ('yes', 'no', 'expired', 'replaced')",
            name=op.f("ck_trainer_pending_closed_as_known"),
        ),
        sa.CheckConstraint(
            "(closed_at IS NULL) = (closed_as IS NULL)",
            name=op.f("ck_trainer_pending_closed_iff_how"),
        ),
        sa.CheckConstraint("expires_at > asked_at", name=op.f("ck_trainer_pending_expires_later")),
        _user("trainer_pending"),
        sa.PrimaryKeyConstraint("space", "id", name=op.f("pk_trainer_pending")),
        sa.UniqueConstraint("space", "cause", name=op.f("uq_trainer_pending_space_cause")),
    )
    op.create_index(
        op.f("ix_trainer_pending_space_user_id_asked_at"),
        "trainer_pending",
        ["space", "user_id", "asked_at"],
    )

    statements: list[str] = []
    for table, (insertable, changeable) in WRITES.items():
        statements += [
            f"REVOKE ALL ON {table} FROM PUBLIC",
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        ]
        for space in SPACES:
            worker, own = f"af_{space}", f"space = '{space}'::space"
            statements += [
                f"CREATE POLICY {table}_{space}_select ON {table}"
                f" FOR SELECT TO {worker} USING ({own})",
                f"CREATE POLICY {table}_{space}_insert ON {table}"
                f" FOR INSERT TO {worker} WITH CHECK ({own})",
                f"GRANT SELECT ON {table} TO {worker}",
                f"GRANT INSERT ({insertable}) ON {table} TO {worker}",
                f"CREATE POLICY {table}_{space}_update ON {table}"
                f" FOR UPDATE TO {worker} USING ({own}) WITH CHECK ({own})",
                f"GRANT UPDATE ({changeable}) ON {table} TO {worker}",
            ]
    # The words of a message that was for the trainer are emptied once it is dealt with.
    statements += [
        ONLY_EMPTIED,
        "REVOKE ALL ON FUNCTION inbound_text_only_emptied() FROM PUBLIC",
        "CREATE TRIGGER inbound_text_only_emptied BEFORE UPDATE OF text ON inbound_messages"
        " FOR EACH ROW EXECUTE FUNCTION inbound_text_only_emptied()",
    ]
    statements += [f"GRANT UPDATE (text) ON inbound_messages TO af_{space}" for space in SPACES]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    for space in SPACES:
        op.execute(f"REVOKE UPDATE (text) ON inbound_messages FROM af_{space}")
    op.execute("DROP TRIGGER inbound_text_only_emptied ON inbound_messages")
    op.execute("DROP FUNCTION inbound_text_only_emptied()")
    for table in ("trainer_pending", "trainer_measurements", "trainer_profiles", "trainer_users"):
        op.drop_table(table)

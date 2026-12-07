"""Mailbox credentials (SPEC 5.3, ADR 0005, ADR 0007).

`mailbox_credentials` holds the encrypted refresh token of each Google mailbox.
`mailbox_auth_flows` holds an authorisation that is under way: the PKCE verifier, encrypted,
for the few minutes between the owner opening the consent page and coming back with a code.

Only a space's worker can read or write its rows. The gateway's roles have no access at all:
they could not decrypt anything, and they have no reason to see it.

Revision ID: 0006
Revises: 0005
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
ENVELOPE = "key_version, wrapped_key, nonce, ciphertext"
# 12 bytes of nonce, a 32 byte key and a 16 byte tag.
WRAPPED_KEY_BYTES = 60
MAILBOX_ID = "mailbox_id ~ '^[a-z][a-z0-9_]{0,62}$'"

SINGLE_USE = """
CREATE FUNCTION mailbox_auth_flow_single_use() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF OLD.consumed_at IS NOT NULL THEN
        RAISE EXCEPTION 'this authorisation was already used' USING ERRCODE = '23514';
    END IF;
    IF NEW.consumed_at IS NULL THEN
        RAISE EXCEPTION 'an authorisation can only be marked as used' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$
"""


def _envelope_columns() -> list[sa.Column[object]]:
    return [
        sa.Column("key_version", sa.Integer(), nullable=False),
        sa.Column("wrapped_key", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
    ]


def _envelope_checks(table: str) -> list[sa.CheckConstraint]:
    return [
        sa.CheckConstraint("key_version >= 1", name=op.f(f"ck_{table}_key_version_positive")),
        sa.CheckConstraint(
            f"octet_length(wrapped_key) = {WRAPPED_KEY_BYTES}",
            name=op.f(f"ck_{table}_wrapped_key_length"),
        ),
        sa.CheckConstraint("octet_length(nonce) = 12", name=op.f(f"ck_{table}_nonce_length")),
        # A 16 byte tag and at least one byte of secret.
        sa.CheckConstraint(
            "octet_length(ciphertext) BETWEEN 17 AND 8192",
            name=op.f(f"ck_{table}_ciphertext_length"),
        ),
    ]


def _space_column() -> sa.Column[object]:
    return sa.Column(
        "space", sa.Enum("personal", "synaption", name="space", create_type=False), nullable=False
    )


def _security_statements() -> list[str]:
    statements: list[str] = []
    for table in ("mailbox_credentials", "mailbox_auth_flows"):
        statements += [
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
            ]
    for space in SPACES:
        worker = f"af_{space}"
        statements += [
            f"GRANT INSERT (space, mailbox_id, kind, scopes, {ENVELOPE})"
            f" ON mailbox_credentials TO {worker}",
            # A new authorisation replaces the secret of the same mailbox. No column a row
            # is found by can change, and no table-wide grant exists that would allow a lock.
            f"GRANT UPDATE (kind, scopes, {ENVELOPE}, updated_at, refused_at)"
            f" ON mailbox_credentials TO {worker}",
            f"GRANT INSERT (space, id, mailbox_id, state_hash, redirect_uri, {ENVELOPE},"
            f" expires_at) ON mailbox_auth_flows TO {worker}",
            f"GRANT UPDATE (consumed_at) ON mailbox_auth_flows TO {worker}",
        ]
    statements += [
        SINGLE_USE,
        "REVOKE ALL ON FUNCTION mailbox_auth_flow_single_use() FROM PUBLIC",
        "CREATE TRIGGER single_use BEFORE UPDATE OF consumed_at ON mailbox_auth_flows"
        " FOR EACH ROW EXECUTE FUNCTION mailbox_auth_flow_single_use()",
    ]
    return statements


def upgrade() -> None:
    op.create_table(
        "mailbox_credentials",
        _space_column(),
        sa.Column("mailbox_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("scopes", sa.Text(), nullable=False),
        *_envelope_columns(),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("refused_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(MAILBOX_ID, name=op.f("ck_mailbox_credentials_mailbox_id_shape")),
        sa.CheckConstraint(
            "kind IN ('google_refresh_token')", name=op.f("ck_mailbox_credentials_kind_known")
        ),
        sa.CheckConstraint(
            "char_length(scopes) BETWEEN 1 AND 2000",
            name=op.f("ck_mailbox_credentials_scopes_length"),
        ),
        *_envelope_checks("mailbox_credentials"),
        sa.PrimaryKeyConstraint("space", "mailbox_id", name=op.f("pk_mailbox_credentials")),
    )
    op.create_table(
        "mailbox_auth_flows",
        _space_column(),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("mailbox_id", sa.Text(), nullable=False),
        sa.Column("state_hash", sa.LargeBinary(), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        *_envelope_columns(),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(MAILBOX_ID, name=op.f("ck_mailbox_auth_flows_mailbox_id_shape")),
        sa.CheckConstraint(
            "octet_length(state_hash) = 32", name=op.f("ck_mailbox_auth_flows_state_hash_length")
        ),
        sa.CheckConstraint(
            "redirect_uri ~ '^http://(127\\.0\\.0\\.1|\\[::1\\]):[0-9]{1,5}$'",
            name=op.f("ck_mailbox_auth_flows_redirect_is_loopback"),
        ),
        # An authorisation lives for minutes, whatever the code that opens it asks for.
        sa.CheckConstraint(
            "expires_at > created_at AND expires_at <= created_at + interval '15 minutes'",
            name=op.f("ck_mailbox_auth_flows_short_lived"),
        ),
        *_envelope_checks("mailbox_auth_flows"),
        sa.PrimaryKeyConstraint("space", "id", name=op.f("pk_mailbox_auth_flows")),
        sa.UniqueConstraint(
            "space", "state_hash", name=op.f("uq_mailbox_auth_flows_space_state_hash")
        ),
    )
    for statement in _security_statements():
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("mailbox_auth_flows")
    op.execute("DROP FUNCTION mailbox_auth_flow_single_use()")
    op.drop_table("mailbox_credentials")

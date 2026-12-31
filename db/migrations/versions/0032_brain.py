"""The brain: what the owner told his agents to keep in mind (docs/BRAIN.md, ADR 0010).

Two tables.

`brain_entries`. An entry is one line of the owner's own words, sealed with the space's
key before it reaches the database (ADR 0005). What kind of thing it is and which work
it is for are in the clear, because an agent's entries are picked by them. An entry is
written once. A worker may mark it as taken back and re-wrap its key, and nothing else:
a trigger keeps the mark from being moved or lifted. The retention sweep deletes an
entry 30 days after it was taken back, which is the one way a row leaves.

`brain_orders`. A worker changes the brain when a workflow tells it to, and Temporal
asks nobody who they are. So, as with a draft that is sent (0018), the owner's order is
what the gateway's role wrote here for a request that carried the space's token, and a
worker changes nothing without an unused one that is a few minutes old at most. An order
is bound to the whole request by a hash, and is used once.

Revision ID: 0032
Revises: 0031
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "brain_entries"
ORDERS = "brain_orders"
SPACES = ("personal", "synaption")
SPACE = sa.Enum("personal", "synaption", name="space", create_type=False)
ENVELOPE = "key_version, wrapped_key, nonce, ciphertext"
# 12 bytes of nonce, a 32 byte key and a 16 byte tag.
WRAPPED_KEY_BYTES = 60
# What a worker may write: the columns of a new row, and of a row that is there only the
# mark that he took it back and the wrapping of its key.
INSERTABLE = f"space, id, kind, areas, {ENVELOPE}"
CHANGEABLE = "retired_at, key_version, wrapped_key"
ORDERABLE = "id, space, entry_id, action, seal, asked_by"
# The same 30 days as everything else the sweep clears (docs/RETENTION.md).
PAST = "retired_at < now() - interval '30 days'"

RETIRED_ONCE = """
CREATE FUNCTION brain_entry_retired_once() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF OLD.retired_at IS NOT NULL AND NEW.retired_at IS DISTINCT FROM OLD.retired_at THEN
        RAISE EXCEPTION 'an entry of the brain is taken back once and stays so'
            USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$
"""

USED_ONCE = """
CREATE FUNCTION brain_order_used_once() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF OLD.used_at IS NOT NULL OR NEW.used_at IS NULL THEN
        RAISE EXCEPTION 'an order to change the brain is used once' USING ERRCODE = '55000';
    END IF;
    -- When it was used is the database's to say.
    NEW.used_at := now();
    RETURN NEW;
END $$
"""

# The sweep as it was is kept under another name and called by the new one, as in 0017,
# so that what it clears stays written in one place. Built from the constants above and
# nothing else.
SWEEP = f"""
CREATE FUNCTION retention_sweep() RETURNS TABLE (item text, cleared bigint)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RETURN QUERY SELECT s.item, s.cleared FROM public.retention_sweep_expired() AS s;

    DELETE FROM public.{TABLE} WHERE {PAST};
    GET DIAGNOSTICS cleared = ROW_COUNT;
    item := '{TABLE}';
    RETURN NEXT;
END;
$$
"""  # noqa: S608


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("space", SPACE, nullable=False),
        sa.Column("id", postgresql.UUID(), nullable=False),
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("areas", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("key_version", sa.Integer(), nullable=False),
        sa.Column("wrapped_key", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint("kind IN ('about', 'preference')", name=op.f(f"ck_{TABLE}_kind")),
        sa.CheckConstraint(
            "cardinality(areas) BETWEEN 1 AND 8"
            " AND array_to_string(areas, ',') ~ '^[a-z][a-z_]{0,31}(,[a-z][a-z_]{0,31})*$'",
            name=op.f(f"ck_{TABLE}_areas"),
        ),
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
        sa.PrimaryKeyConstraint("space", "id", name=op.f(f"pk_{TABLE}")),
        sa.UniqueConstraint("seq", name=op.f(f"uq_{TABLE}_seq")),
    )

    op.create_table(
        ORDERS,
        sa.Column("id", postgresql.UUID(), nullable=False),
        sa.Column("space", SPACE, nullable=False),
        sa.Column("entry_id", postgresql.UUID(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("seal", sa.Text(), nullable=False),
        sa.Column("asked_by", sa.Text(), nullable=False),
        sa.Column(
            "asked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("action IN ('keep', 'forget')", name=op.f(f"ck_{ORDERS}_action")),
        sa.CheckConstraint("seal ~ '^[0-9a-f]{64}$'", name=op.f(f"ck_{ORDERS}_seal_shape")),
        sa.CheckConstraint(
            "char_length(asked_by) BETWEEN 1 AND 100", name=op.f(f"ck_{ORDERS}_asked_by_length")
        ),
        sa.CheckConstraint(
            "used_at IS NULL OR used_at >= asked_at", name=op.f(f"ck_{ORDERS}_used_after_asked")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{ORDERS}")),
    )
    op.create_index(
        op.f(f"ix_{ORDERS}_space_entry_id_asked_at"), ORDERS, ["space", "entry_id", "asked_at"]
    )

    statements: list[str] = []
    for table in (TABLE, ORDERS):
        statements += [
            f"REVOKE ALL ON {table} FROM PUBLIC",
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        ]
    for space in SPACES:
        worker, gateway = f"af_{space}", f"af_gateway_{space}"
        own = f"space = '{space}'::space"
        statements += [
            # The gateway writes an order and reads none. It begins now and unused:
            # neither is the gateway's to choose.
            f"CREATE POLICY {ORDERS}_gateway_{space}_insert ON {ORDERS} FOR INSERT TO {gateway}"
            f" WITH CHECK ({own} AND used_at IS NULL)",
            f"GRANT INSERT ({ORDERABLE}) ON {ORDERS} TO {gateway}",
            f"CREATE POLICY {ORDERS}_{space}_select ON {ORDERS}"
            f" FOR SELECT TO {worker} USING ({own})",
            f"CREATE POLICY {ORDERS}_{space}_update ON {ORDERS}"
            f" FOR UPDATE TO {worker} USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON {ORDERS} TO {worker}",
            # A worker can use an order. It cannot write one, change one or delete one.
            f"GRANT UPDATE (used_at) ON {ORDERS} TO {worker}",
            f"CREATE POLICY {TABLE}_{space}_select ON {TABLE} FOR SELECT TO {worker} USING ({own})",
            f"CREATE POLICY {TABLE}_{space}_insert ON {TABLE}"
            f" FOR INSERT TO {worker} WITH CHECK ({own})",
            f"CREATE POLICY {TABLE}_{space}_update ON {TABLE}"
            f" FOR UPDATE TO {worker} USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON {TABLE} TO {worker}",
            f"GRANT INSERT ({INSERTABLE}) ON {TABLE} TO {worker}",
            f"GRANT UPDATE ({CHANGEABLE}) ON {TABLE} TO {worker}",
        ]
    statements += [
        USED_ONCE,
        "REVOKE ALL ON FUNCTION brain_order_used_once() FROM PUBLIC",
        f"CREATE TRIGGER used_once BEFORE UPDATE ON {ORDERS}"
        " FOR EACH ROW EXECUTE FUNCTION brain_order_used_once()",
        RETIRED_ONCE,
        "REVOKE ALL ON FUNCTION brain_entry_retired_once() FROM PUBLIC",
        f"CREATE TRIGGER brain_entry_retired_once BEFORE UPDATE OF retired_at ON {TABLE}"
        " FOR EACH ROW EXECUTE FUNCTION brain_entry_retired_once()",
        # The owner of the tables is under row-level security like every other role
        # (ADR 0002): it sees, and so can delete, only what was taken back long enough ago.
        f"CREATE POLICY {TABLE}_retention ON {TABLE} TO af_owner"
        f" USING ({PAST}) WITH CHECK ({PAST})",
        "REVOKE ALL ON FUNCTION retention_sweep() FROM af_retention",
        "ALTER FUNCTION retention_sweep() RENAME TO retention_sweep_expired",
        SWEEP,
        "REVOKE ALL ON FUNCTION retention_sweep() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION retention_sweep() TO af_retention",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    for statement in (
        "DROP FUNCTION retention_sweep()",
        "ALTER FUNCTION retention_sweep_expired() RENAME TO retention_sweep",
        "GRANT EXECUTE ON FUNCTION retention_sweep() TO af_retention",
    ):
        op.execute(statement)
    op.drop_table(ORDERS)
    op.drop_table(TABLE)
    op.execute("DROP FUNCTION brain_order_used_once()")
    op.execute("DROP FUNCTION brain_entry_retired_once()")

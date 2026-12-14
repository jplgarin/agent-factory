"""The owner's order to send a draft, written by the gateway (SPEC 5.1, red team 2026-12).

A worker sends a draft when a workflow tells it to. Until now it could not tell who had
started that workflow: it sent for anyone who could reach Temporal and name the draft's
seal, and Temporal asks nobody who they are. The seal is no secret either. A worker
hands it to whoever asks to be shown the draft.

`mail_send_orders` closes that. A row is one order of the owner's to send one draft under
one seal. Only a space's gateway role can write one, and the gateway writes it for a
request that carried the space's token. A worker reads its space's orders and can do one
thing to them: mark one as used. It sends nothing without an unused order that is a few
minutes old at most, for that draft and that seal, and an order is used once.

It is the rule approvals already follow: a worker acts on what the gateway's role wrote
in the database, never on what a workflow says the owner decided.

Revision ID: 0018
Revises: 0017
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
TABLE = "mail_send_orders"
INSERTABLE = "id, space, draft_key, seal, asked_by"

USED_ONCE = """
CREATE FUNCTION mail_send_order_used_once() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF OLD.used_at IS NOT NULL OR NEW.used_at IS NULL THEN
        RAISE EXCEPTION 'an order to send is used once' USING ERRCODE = '55000';
    END IF;
    -- When it was used is the database's to say.
    NEW.used_at := now();
    RETURN NEW;
END $$
"""


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "space",
            sa.Enum("personal", "synaption", name="space", create_type=False),
            nullable=False,
        ),
        sa.Column("draft_key", sa.Text(), nullable=False),
        sa.Column("seal", sa.Text(), nullable=False),
        sa.Column("asked_by", sa.Text(), nullable=False),
        sa.Column(
            "asked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "draft_key ~ '^[0-9a-f]{64}$'", name=op.f("ck_mail_send_orders_draft_key_shape")
        ),
        sa.CheckConstraint("seal ~ '^[0-9a-f]{64}$'", name=op.f("ck_mail_send_orders_seal_shape")),
        sa.CheckConstraint(
            "char_length(asked_by) BETWEEN 1 AND 100",
            name=op.f("ck_mail_send_orders_asked_by_length"),
        ),
        sa.CheckConstraint(
            "used_at IS NULL OR used_at >= asked_at",
            name=op.f("ck_mail_send_orders_used_after_asked"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mail_send_orders")),
    )
    op.create_index(
        op.f("ix_mail_send_orders_space_draft_key_asked_at"),
        TABLE,
        ["space", "draft_key", "asked_at"],
    )
    statements = [
        f"REVOKE ALL ON {TABLE} FROM PUBLIC",
        f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY",
    ]
    for space in SPACES:
        worker, gateway = f"af_{space}", f"af_gateway_{space}"
        own = f"space = '{space}'::space"
        statements += [
            # The gateway writes an order and reads none: it has nothing to learn there.
            f"CREATE POLICY {TABLE}_gateway_{space}_insert ON {TABLE} FOR INSERT TO {gateway}"
            f" WITH CHECK ({own} AND used_at IS NULL)",
            # An order begins now and unused: neither is the gateway's to choose.
            f"GRANT INSERT ({INSERTABLE}) ON {TABLE} TO {gateway}",
            f"CREATE POLICY {TABLE}_{space}_select ON {TABLE} FOR SELECT TO {worker} USING ({own})",
            f"CREATE POLICY {TABLE}_{space}_update ON {TABLE} FOR UPDATE TO {worker}"
            f" USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON {TABLE} TO {worker}",
            # A worker can use an order. It cannot write one, change one or delete one.
            f"GRANT UPDATE (used_at) ON {TABLE} TO {worker}",
        ]
    statements += [
        USED_ONCE,
        "REVOKE ALL ON FUNCTION mail_send_order_used_once() FROM PUBLIC",
        f"CREATE TRIGGER used_once BEFORE UPDATE ON {TABLE}"
        " FOR EACH ROW EXECUTE FUNCTION mail_send_order_used_once()",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table(TABLE)
    op.execute("DROP FUNCTION mail_send_order_used_once()")

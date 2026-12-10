"""The drafts the owner asked to have sent (SPEC 5.1, PLAN M5a-4d-3).

`mail_sends` holds one row for each draft the owner approved for sending: the word that
stands for what he was shown, and how far the send got. The row is written as `asked`
before the mailbox is asked to send, so that a send which was cut off can be told from
one that never began. A row that stays `asked` means: nobody knows whether the message
went out, and nothing sends it again.

The steps a row may take are the database's to keep, not only the code's:

    asked -> sent        the provider took the message. This is final.
    asked -> not_sent    the provider said no, and nothing went out.
    not_sent -> asked    the owner asks again.

Only a space's worker reads and writes its rows. Nothing is ever deleted by a worker.

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
TABLE = "mail_sends"
INSERTABLE = "space, mailbox_id, draft_key, seal, asked_by"
CHANGEABLE = "state, seal, asked_by, asked_at, done_at, provider_message_id"

STEP = """
CREATE FUNCTION mail_send_step() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF OLD.state = 'asked' AND NEW.state IN ('sent', 'not_sent') THEN
        RETURN NEW;
    END IF;
    IF OLD.state = 'not_sent' AND NEW.state = 'asked' THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'a send cannot go from % to %', OLD.state, NEW.state
        USING ERRCODE = '55000';
END $$
"""


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column(
            "space",
            sa.Enum("personal", "synaption", name="space", create_type=False),
            nullable=False,
        ),
        sa.Column("mailbox_id", sa.Text(), nullable=False),
        sa.Column("draft_key", sa.Text(), nullable=False),
        sa.Column("seal", sa.Text(), nullable=False),
        sa.Column("asked_by", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), server_default=sa.text("'asked'"), nullable=False),
        sa.Column(
            "asked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("done_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_message_id", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "mailbox_id ~ '^[a-z][a-z0-9_]{0,62}$'", name=op.f("ck_mail_sends_mailbox_id_shape")
        ),
        sa.CheckConstraint(
            "draft_key ~ '^[0-9a-f]{64}$'", name=op.f("ck_mail_sends_draft_key_shape")
        ),
        sa.CheckConstraint("seal ~ '^[0-9a-f]{64}$'", name=op.f("ck_mail_sends_seal_shape")),
        sa.CheckConstraint(
            "char_length(asked_by) BETWEEN 1 AND 100", name=op.f("ck_mail_sends_asked_by_length")
        ),
        sa.CheckConstraint(
            "state IN ('asked', 'sent', 'not_sent')", name=op.f("ck_mail_sends_state_known")
        ),
        # A send is over exactly when it says when.
        sa.CheckConstraint(
            "(state = 'asked') = (done_at IS NULL)", name=op.f("ck_mail_sends_done_when_over")
        ),
        sa.CheckConstraint(
            "provider_message_id IS NULL"
            " OR (state = 'sent' AND char_length(provider_message_id) BETWEEN 1 AND 200)",
            name=op.f("ck_mail_sends_message_only_if_sent"),
        ),
        sa.PrimaryKeyConstraint("space", "mailbox_id", "draft_key", name=op.f("pk_mail_sends")),
    )
    statements = [
        f"REVOKE ALL ON {TABLE} FROM PUBLIC",
        f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY",
    ]
    for space in SPACES:
        worker, own = f"af_{space}", f"space = '{space}'::space"
        statements += [
            f"CREATE POLICY {TABLE}_{space}_select ON {TABLE} FOR SELECT TO {worker} USING ({own})",
            f"CREATE POLICY {TABLE}_{space}_insert ON {TABLE} FOR INSERT TO {worker}"
            f" WITH CHECK ({own})",
            f"CREATE POLICY {TABLE}_{space}_update ON {TABLE} FOR UPDATE TO {worker}"
            f" USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON {TABLE} TO {worker}",
            # A row begins as `asked`, now: neither is the worker's to choose.
            f"GRANT INSERT ({INSERTABLE}) ON {TABLE} TO {worker}",
            f"GRANT UPDATE ({CHANGEABLE}) ON {TABLE} TO {worker}",
        ]
    statements += [
        STEP,
        "REVOKE ALL ON FUNCTION mail_send_step() FROM PUBLIC",
        f"CREATE TRIGGER step BEFORE UPDATE ON {TABLE}"
        " FOR EACH ROW EXECUTE FUNCTION mail_send_step()",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table(TABLE)
    op.execute("DROP FUNCTION mail_send_step()")

"""Retention: what has expired is deleted (PLAN M7, follow-ups of M3 and M5a-1).

Two kinds of row had an end written on them and stayed for good:

- `memory_items` past `expires_at`. Every search already ignores them.
- `mailbox_auth_flows` that ended more than a day ago. A flow lives fifteen minutes at
  most and can be used once, so such a row is of no use to anyone, and it holds a
  sealed secret.

The sweep now deletes both. It is still one function, and still the only thing the role
`af_retention` can do. The function of 0016 is kept under another name and called by the
new one, so that what it clears is written in one place.

Revision ID: 0017
Revises: 0016
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The owner of the tables is under row-level security like every other role (ADR 0002):
# it sees, and so can delete, only the rows that are past their end.
EXPIRED = {
    "memory_items": "expires_at < now()",
    "mailbox_auth_flows": "expires_at < now() - interval '1 day'",
}

SWEEP = """
CREATE FUNCTION retention_sweep() RETURNS TABLE (item text, cleared bigint)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RETURN QUERY SELECT s.item, s.cleared FROM public.retention_sweep_content() AS s;

    DELETE FROM public.memory_items WHERE expires_at < now();
    GET DIAGNOSTICS cleared = ROW_COUNT;
    item := 'memory_items';
    RETURN NEXT;

    DELETE FROM public.mailbox_auth_flows WHERE expires_at < now() - interval '1 day';
    GET DIAGNOSTICS cleared = ROW_COUNT;
    item := 'mailbox_auth_flows';
    RETURN NEXT;
END;
$$
"""


def upgrade() -> None:
    for statement in (
        "REVOKE ALL ON FUNCTION retention_sweep() FROM af_retention",
        "ALTER FUNCTION retention_sweep() RENAME TO retention_sweep_content",
        *(
            f"CREATE POLICY {table}_retention ON {table} TO af_owner"
            f" USING ({past}) WITH CHECK ({past})"
            for table, past in EXPIRED.items()
        ),
        SWEEP,
        "REVOKE ALL ON FUNCTION retention_sweep() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION retention_sweep() TO af_retention",
    ):
        op.execute(statement)


def downgrade() -> None:
    for statement in (
        "DROP FUNCTION retention_sweep()",
        *(f"DROP POLICY {table}_retention ON {table}" for table in EXPIRED),
        "ALTER FUNCTION retention_sweep_content() RENAME TO retention_sweep",
        "GRANT EXECUTE ON FUNCTION retention_sweep() TO af_retention",
    ):
        op.execute(statement)

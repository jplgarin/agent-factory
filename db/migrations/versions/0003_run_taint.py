"""Runs record that they have read untrusted text (PLAN G7).

`runs.tainted` can be set and never cleared. The episode of a tainted run must be untrusted:
the check that `core.memory.MemoryWriter` makes from the caller's word is now also made by
the database from the run itself.

Revision ID: 0003
Revises: 0002
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# One statement per item: asyncpg prepares each statement and rejects multi-statement strings.
TAINT_GUARDS = (
    r"""
CREATE FUNCTION runs_taint_is_permanent() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    RAISE EXCEPTION 'run % is tainted and cannot become untainted', OLD.id
        USING ERRCODE = 'check_violation';
END;
$$
""",
    r"""
CREATE TRIGGER taint_is_permanent BEFORE UPDATE ON runs
    FOR EACH ROW WHEN (OLD.tainted AND NOT NEW.tainted)
    EXECUTE FUNCTION runs_taint_is_permanent()
""",
    r"""
-- Runs as the inserting role, which sees only its own space's runs. The row lock makes a
-- concurrent update of the run's tainted flag finish first, so the check reads its result.
CREATE FUNCTION memory_episodes_follow_taint() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, public
AS $$
DECLARE
    run_is_tainted boolean;
BEGIN
    SELECT tainted INTO run_is_tainted FROM public.runs
        WHERE space = NEW.space AND id = NEW.run_id FOR SHARE;
    IF run_is_tainted AND NEW.trust = 'trusted' THEN
        RAISE EXCEPTION 'the episode of tainted run % must be untrusted', NEW.run_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$
""",
    r"""
CREATE TRIGGER follow_taint BEFORE INSERT ON memory_episodes
    FOR EACH ROW EXECUTE FUNCTION memory_episodes_follow_taint()
""",
    "REVOKE ALL ON FUNCTION runs_taint_is_permanent() FROM PUBLIC",
    "REVOKE ALL ON FUNCTION memory_episodes_follow_taint() FROM PUBLIC",
)


def upgrade() -> None:
    op.add_column(
        "runs",
        sa.Column("tainted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    for statement in TAINT_GUARDS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TRIGGER follow_taint ON memory_episodes")
    op.execute("DROP FUNCTION memory_episodes_follow_taint()")
    op.execute("DROP TRIGGER taint_is_permanent ON runs")
    op.execute("DROP FUNCTION runs_taint_is_permanent()")
    op.drop_column("runs", "tainted")

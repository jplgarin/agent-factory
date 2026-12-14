"""Retention: text that came from mail is cleared after 30 days (PLAN G2, M7).

One function, `retention_sweep()`, does all of it, and the role `af_retention` can do
nothing but call it. The 30 days are written inside the function, so whoever holds that
role's password can clear what is older than that and nothing younger, and can read
nothing at all. Until now the role had its own grants on `message_content`; they are
taken away.

What a sweep does to rows older than 30 days:

- `message_content`: deleted. These are the texts of drafted replies.
- `tasks.input`: replaced by a brief that says it was cleared. The brief of a task that
  read a message holds that message.
- `runs.result`: `output` and `detail`, which a model wrote, are emptied. How the run
  ended, what it cost and whether it was tainted stay.
- `tool_effects.output`: emptied. Its hash and length stay.
- `approvals.payload`: replaced by a mark, once the approval is no longer pending.
- `memory_episodes`: an episode of a run that read untrusted text is deleted.

Two triggers kept a finished run and a finished tool call from ever changing. They now
let through exactly this change, for a row that old, and nothing else.

Revision ID: 0016
Revises: 0015
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WINDOW = "interval '30 days'"
# A brief that is still a brief, so that whatever shows a task goes on showing it.
CLEARED_BRIEF = (
    '{"objective": "(cleared after 30 days)", "context": "", "constraints": [],'
    ' "success_criteria": [], "topic": null}'
)
CLEARED_PAYLOAD = '{"cleared": true}'


def cleared_result(result: str) -> str:
    """The expression for a result without what a model wrote. A run that ended well has
    an output by rule, so its output becomes an empty one and not none."""
    return (
        f"({result} - 'output' - 'detail') || jsonb_build_object('detail', NULL, 'output',"
        f" CASE WHEN jsonb_typeof({result} -> 'output') = 'object' THEN '{{}}'::jsonb"
        " ELSE 'null'::jsonb END)"
    )


CLEARED_RESULT = cleared_result("result")
FINISHED_TASK = "status NOT IN ('pending', 'running', 'waiting_approval')"

# The owner of the tables is under row-level security like every other role (ADR 0002).
# The sweep runs as the owner, and these let it reach the rows it clears and no others.
OWNER_POLICIES = {
    "message_content": f"created_at < now() - {WINDOW}",
    "tasks": f"created_at < now() - {WINDOW}",
    "runs": f"finished_at < now() - {WINDOW}",
    "tool_effects": f"finished_at < now() - {WINDOW}",
    "memory_episodes": f"created_at < now() - {WINDOW}",
}

# Built from the constants above and nothing else.
SWEEP = rf"""
CREATE FUNCTION retention_sweep() RETURNS TABLE (item text, cleared bigint)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    cutoff CONSTANT timestamptz := now() - {WINDOW};
BEGIN
    DELETE FROM public.message_content WHERE created_at < cutoff;
    GET DIAGNOSTICS cleared = ROW_COUNT;
    item := 'message_content';
    RETURN NEXT;

    UPDATE public.tasks SET input = '{CLEARED_BRIEF}'::jsonb
    WHERE created_at < cutoff AND {FINISHED_TASK} AND input <> '{CLEARED_BRIEF}'::jsonb;
    GET DIAGNOSTICS cleared = ROW_COUNT;
    item := 'tasks.input';
    RETURN NEXT;

    UPDATE public.runs SET result = {CLEARED_RESULT}
    WHERE finished_at < cutoff AND result <> {CLEARED_RESULT};
    GET DIAGNOSTICS cleared = ROW_COUNT;
    item := 'runs.result';
    RETURN NEXT;

    UPDATE public.tool_effects SET output = ''
    WHERE status = 'finished' AND finished_at < cutoff AND output <> '';
    GET DIAGNOSTICS cleared = ROW_COUNT;
    item := 'tool_effects.output';
    RETURN NEXT;

    UPDATE public.approvals SET payload = '{CLEARED_PAYLOAD}'::jsonb
    WHERE status <> 'pending' AND requested_at < cutoff
        AND payload <> '{CLEARED_PAYLOAD}'::jsonb;
    GET DIAGNOSTICS cleared = ROW_COUNT;
    item := 'approvals.payload';
    RETURN NEXT;

    DELETE FROM public.memory_episodes WHERE trust = 'untrusted' AND created_at < cutoff;
    GET DIAGNOSTICS cleared = ROW_COUNT;
    item := 'memory_episodes';
    RETURN NEXT;
END;
$$
"""  # noqa: S608

RUNS_TRIGGER = rf"""
CREATE OR REPLACE FUNCTION runs_progress_is_ordered() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    IF OLD.status <> 'running' AND (NEW.status, NEW.finished_at, NEW.result, NEW.transition_seq)
            IS DISTINCT FROM (OLD.status, OLD.finished_at, OLD.result, OLD.transition_seq) THEN
        -- Retention: after 30 days what a model wrote is taken out of the result. That
        -- one change is let through, for a run that old, and no other.
        IF OLD.finished_at < now() - {WINDOW}
                AND (NEW.status, NEW.finished_at, NEW.transition_seq)
                    IS NOT DISTINCT FROM (OLD.status, OLD.finished_at, OLD.transition_seq)
                AND NEW.result = {cleared_result("OLD.result")} THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'run % has finished and cannot change', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.transition_seq NOT IN (OLD.transition_seq, OLD.transition_seq + 1) THEN
        RAISE EXCEPTION 'run % records transition % after %',
            OLD.id, NEW.transition_seq, OLD.transition_seq
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$
"""

RUNS_TRIGGER_BEFORE = r"""
CREATE OR REPLACE FUNCTION runs_progress_is_ordered() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    IF OLD.status <> 'running' AND (NEW.status, NEW.finished_at, NEW.result, NEW.transition_seq)
            IS DISTINCT FROM (OLD.status, OLD.finished_at, OLD.result, OLD.transition_seq) THEN
        RAISE EXCEPTION 'run % has finished and cannot change', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.transition_seq NOT IN (OLD.transition_seq, OLD.transition_seq + 1) THEN
        RAISE EXCEPTION 'run % records transition % after %',
            OLD.id, NEW.transition_seq, OLD.transition_seq
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$
"""

EFFECTS_TRIGGER = rf"""
CREATE OR REPLACE FUNCTION tool_effects_finished_is_final() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    -- Retention: after 30 days the output is emptied. Nothing else about the row changes.
    IF OLD.finished_at < now() - {WINDOW} AND NEW.output = ''
            AND (to_jsonb(NEW) - 'output') = (to_jsonb(OLD) - 'output') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'tool effect % is finished and cannot change', OLD.idempotency_key
        USING ERRCODE = 'check_violation';
END;
$$
"""

EFFECTS_TRIGGER_BEFORE = r"""
CREATE OR REPLACE FUNCTION tool_effects_finished_is_final() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    RAISE EXCEPTION 'tool effect % is finished and cannot change', OLD.idempotency_key
        USING ERRCODE = 'check_violation';
END;
$$
"""


def upgrade() -> None:
    for statement in (
        "DROP POLICY message_content_retention_select ON message_content",
        "DROP POLICY message_content_retention_delete ON message_content",
        "REVOKE ALL ON message_content FROM af_retention",
        *(
            f"CREATE POLICY {table}_retention ON {table} TO af_owner"
            f" USING ({old}) WITH CHECK ({old})"
            for table, old in OWNER_POLICIES.items()
        ),
        RUNS_TRIGGER,
        EFFECTS_TRIGGER,
        SWEEP,
        "REVOKE ALL ON FUNCTION retention_sweep() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION retention_sweep() TO af_retention",
    ):
        op.execute(statement)


def downgrade() -> None:
    for statement in (
        "DROP FUNCTION retention_sweep()",
        EFFECTS_TRIGGER_BEFORE,
        RUNS_TRIGGER_BEFORE,
        *(f"DROP POLICY {table}_retention ON {table}" for table in OWNER_POLICIES),
        "CREATE POLICY message_content_retention_select ON message_content FOR SELECT"
        f" TO af_retention USING (created_at < now() - {WINDOW})",
        "CREATE POLICY message_content_retention_delete ON message_content FOR DELETE"
        f" TO af_retention USING (created_at < now() - {WINDOW})",
        "GRANT SELECT (space, content_hash, created_at) ON message_content TO af_retention",
        "GRANT DELETE ON message_content TO af_retention",
    ):
        op.execute(statement)

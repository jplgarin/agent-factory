"""Orchestration (PLAN M4): what workflows record, and who may decide an approval.

- `runs` records each transition once (`transition_seq`) and the result of the run.
- `approvals` can no longer be updated by any role. A decision is recorded by
  `approval_decide`, which only the gateway's roles may call; a worker may only open an
  approval and let it expire with `approval_expire`.
- `tool_effects` is the journal of tool calls (ADR 0001, decision 4): intent before the call,
  result after it, so a repeated activity does not repeat the effect.
- The gateway gets its own role per space, with read access to what the owner may see.
- Space roles lose the table-level UPDATE on `runs` and `approvals` that let them take a
  table lock (docs/DATABASE.md). `tasks` and `runs` keep UPDATE on the columns a worker sets.

Revision ID: 0004
Revises: 0003
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPACES = ("personal", "synaption")
WORKER_ROLES = {space: f"af_{space}" for space in SPACES}
GATEWAY_ROLES = {space: f"af_gateway_{space}" for space in SPACES}

RUN_COLUMNS_A_WORKER_SETS = "status, finished_at, tainted, result, transition_seq"
TASK_COLUMNS_A_WORKER_SETS = "status, updated_at"
# What 0001 granted: every column except the one the database sets.
TASK_COLUMNS_BEFORE = (
    "id, space, origin, requested_by, agent_id, input, priority, budget, status,"
    " parent_task_id, updated_at"
)
TASK_COLUMNS_THE_GATEWAY_INSERTS = (
    "id, space, origin, requested_by, agent_id, input, priority, budget, status"
)
TOOL_EFFECT_INSERT = "space, idempotency_key, run_id, step_no, tool, arguments_sha256, status"
TOOL_EFFECT_UPDATE = (
    "status, output, is_error, error_type, untrusted, full_chars, full_sha256, finished_at"
)
# What the gateway shows the owner: tasks, runs, their steps, approvals and the audit trail.
GATEWAY_READS = ("tasks", "runs", "steps", "approvals", "audit_events", "audit_chain_heads")

# One statement per item: asyncpg prepares each statement and rejects multi-statement strings.
FUNCTIONS = (
    r"""
-- The space of the role that logged in. SECURITY DEFINER functions run as af_owner, which sees
-- every space, so they ask this instead of trusting an argument.
CREATE FUNCTION af_session_space() RETURNS space
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT CASE session_user::text
        WHEN 'af_personal' THEN 'personal'::public.space
        WHEN 'af_gateway_personal' THEN 'personal'::public.space
        WHEN 'af_synaption' THEN 'synaption'::public.space
        WHEN 'af_gateway_synaption' THEN 'synaption'::public.space
    END
$$
""",
    r"""
-- Records the owner's decision. Only the gateway's roles may call it, so a worker cannot
-- approve what it asked for. Deciding the same way twice is harmless; deciding the other way,
-- or after the approval expired, is refused.
CREATE FUNCTION approval_decide(p_id uuid, p_approved boolean, p_decided_by text)
RETURNS approval_status
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    own public.space := public.af_session_space();
    wanted public.approval_status :=
        CASE WHEN p_approved THEN 'approved' ELSE 'rejected' END::public.approval_status;
    existing public.approvals%ROWTYPE;
BEGIN
    IF own IS NULL THEN
        RAISE EXCEPTION 'role % belongs to no space', session_user
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF p_decided_by IS NULL OR btrim(p_decided_by) = '' OR char_length(p_decided_by) > 200 THEN
        RAISE EXCEPTION 'a decision names who made it' USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO existing FROM public.approvals WHERE id = p_id AND space = own FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such approval' USING ERRCODE = 'no_data_found';
    END IF;
    IF existing.status = wanted THEN
        RETURN existing.status;
    END IF;
    IF existing.status <> 'pending' THEN
        RAISE EXCEPTION 'approval already %', existing.status
            USING ERRCODE = 'object_not_in_prerequisite_state';
    END IF;
    IF now() >= existing.expires_at THEN
        RAISE EXCEPTION 'approval expired' USING ERRCODE = 'object_not_in_prerequisite_state';
    END IF;
    UPDATE public.approvals
        SET status = wanted, decided_by = p_decided_by, decided_at = now()
        WHERE id = p_id AND space = own;
    RETURN wanted;
END;
$$
""",
    r"""
-- Lets a pending approval expire. A worker calls it when the workflow's 24 hour timer ends.
-- It can only turn pending into expired, so the worst a worker can do with it is make an
-- action not happen. An approval that was decided stays as it is.
CREATE FUNCTION approval_expire(p_id uuid) RETURNS approval_status
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    own public.space := public.af_session_space();
    existing public.approvals%ROWTYPE;
BEGIN
    IF own IS NULL THEN
        RAISE EXCEPTION 'role % belongs to no space', session_user
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO existing FROM public.approvals WHERE id = p_id AND space = own FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such approval' USING ERRCODE = 'no_data_found';
    END IF;
    IF existing.status <> 'pending' THEN
        RETURN existing.status;
    END IF;
    UPDATE public.approvals
        SET status = 'expired', decided_at = greatest(now(), existing.requested_at)
        WHERE id = p_id AND space = own;
    RETURN 'expired';
END;
$$
""",
    r"""
CREATE FUNCTION tool_effects_finished_is_final() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    RAISE EXCEPTION 'tool effect % is finished and cannot change', OLD.idempotency_key
        USING ERRCODE = 'check_violation';
END;
$$
""",
    r"""
CREATE TRIGGER finished_is_final BEFORE UPDATE ON tool_effects
    FOR EACH ROW WHEN (OLD.status = 'finished')
    EXECUTE FUNCTION tool_effects_finished_is_final()
""",
    r"""
-- A run's transitions are recorded in order, one at a time, and a finished run stays finished.
CREATE FUNCTION runs_progress_is_ordered() RETURNS trigger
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
""",
    r"""
CREATE TRIGGER progress_is_ordered BEFORE UPDATE ON runs
    FOR EACH ROW EXECUTE FUNCTION runs_progress_is_ordered()
""",
    "REVOKE ALL ON FUNCTION af_session_space() FROM PUBLIC",
    "REVOKE ALL ON FUNCTION approval_decide(uuid, boolean, text) FROM PUBLIC",
    "REVOKE ALL ON FUNCTION approval_expire(uuid) FROM PUBLIC",
    "REVOKE ALL ON FUNCTION tool_effects_finished_is_final() FROM PUBLIC",
    "REVOKE ALL ON FUNCTION runs_progress_is_ordered() FROM PUBLIC",
)


def _security_statements() -> list[str]:
    statements: list[str] = list(FUNCTIONS)
    statements += [
        "REVOKE ALL ON tool_effects FROM PUBLIC",
        "ALTER TABLE tool_effects ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE tool_effects FORCE ROW LEVEL SECURITY",
        # The two approval functions run as af_owner and must find the row in either space.
        "CREATE POLICY approvals_functions ON approvals TO af_owner USING (true) WITH CHECK (true)",
    ]
    for space in SPACES:
        worker, gateway = WORKER_ROLES[space], GATEWAY_ROLES[space]
        own = f"space = '{space}'::space"
        statements += [
            # Workers: no table-level UPDATE anywhere, so no table lock (docs/DATABASE.md).
            f"REVOKE UPDATE ON runs FROM {worker}",
            f"GRANT UPDATE ({RUN_COLUMNS_A_WORKER_SETS}) ON runs TO {worker}",
            f"REVOKE UPDATE ON tasks FROM {worker}",
            f"GRANT UPDATE ({TASK_COLUMNS_A_WORKER_SETS}) ON tasks TO {worker}",
            f"REVOKE UPDATE ON approvals FROM {worker}",
            # A worker opens an approval as pending and can do nothing else to it directly.
            f"DROP POLICY approvals_{space} ON approvals",
            f"CREATE POLICY approvals_{space}_select ON approvals FOR SELECT TO {worker}"
            f" USING ({own})",
            f"CREATE POLICY approvals_{space}_insert ON approvals FOR INSERT TO {worker}"
            f" WITH CHECK ({own} AND status = 'pending' AND decided_by IS NULL"
            " AND decided_at IS NULL)",
            f"GRANT EXECUTE ON FUNCTION approval_expire(uuid) TO {worker}",
            f"GRANT EXECUTE ON FUNCTION approval_decide(uuid, boolean, text) TO {gateway}",
            f"CREATE POLICY tool_effects_{space} ON tool_effects TO {worker}"
            f" USING ({own}) WITH CHECK ({own})",
            f"GRANT SELECT ON tool_effects TO {worker}",
            f"GRANT INSERT ({TOOL_EFFECT_INSERT}) ON tool_effects TO {worker}",
            f"GRANT UPDATE ({TOOL_EFFECT_UPDATE}) ON tool_effects TO {worker}",
        ]
        # The gateway: reads what the owner may see, takes in tasks, appends to the audit log.
        for table in GATEWAY_READS:
            statements += [
                f"CREATE POLICY {table}_gateway_{space}_select ON {table} FOR SELECT"
                f" TO {gateway} USING ({own})",
                f"GRANT SELECT ON {table} TO {gateway}",
            ]
        statements += [
            # Only a task of the owner, not yet started, addressed to this space.
            f"CREATE POLICY tasks_gateway_{space}_insert ON tasks FOR INSERT TO {gateway}"
            f" WITH CHECK ({own} AND origin = 'api' AND status = 'pending')",
            f"GRANT INSERT ({TASK_COLUMNS_THE_GATEWAY_INSERTS}) ON tasks TO {gateway}",
            f"CREATE POLICY audit_events_gateway_{space}_insert ON audit_events FOR INSERT"
            f" TO {gateway} WITH CHECK ({own})",
            f"GRANT INSERT (space, event_type, actor, task_id, run_id, payload)"
            f" ON audit_events TO {gateway}",
        ]
    return statements


def upgrade() -> None:
    op.add_column(
        "runs", sa.Column("transition_seq", sa.Integer(), server_default="0", nullable=False)
    )
    op.add_column(
        "runs",
        sa.Column(
            "result", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True
        ),
    )
    op.create_check_constraint(
        op.f("ck_runs_transition_seq_non_negative"), "runs", "transition_seq >= 0"
    )
    op.create_check_constraint(
        op.f("ck_runs_result_iff_finished"), "runs", "(status = 'running') = (result IS NULL)"
    )
    # No code wrote approvals before this revision, so the new columns need no backfill.
    op.add_column("approvals", sa.Column("call_id", sa.Text(), nullable=False))
    op.add_column("approvals", sa.Column("tool", sa.Text(), nullable=False))
    op.create_unique_constraint(
        op.f("uq_approvals_space_run_id_call_id"), "approvals", ["space", "run_id", "call_id"]
    )
    op.create_table(
        "tool_effects",
        sa.Column(
            "space",
            sa.Enum("personal", "synaption", name="space", create_type=False),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("step_no", sa.Integer(), nullable=False),
        sa.Column("tool", sa.Text(), nullable=False),
        sa.Column("arguments_sha256", sa.LargeBinary(), nullable=False),
        sa.Column(
            "status", sa.Enum("started", "finished", name="tool_effect_status"), nullable=False
        ),
        sa.Column("output", sa.Text(), nullable=True),
        sa.Column("is_error", sa.Boolean(), nullable=True),
        sa.Column("error_type", sa.Text(), nullable=True),
        sa.Column("untrusted", sa.Boolean(), nullable=True),
        sa.Column("full_chars", sa.Integer(), nullable=True),
        sa.Column("full_sha256", sa.LargeBinary(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "octet_length(arguments_sha256) = 32",
            name=op.f("ck_tool_effects_arguments_hash_size"),
        ),
        sa.CheckConstraint(
            "(status = 'finished') = (finished_at IS NOT NULL AND output IS NOT NULL"
            " AND is_error IS NOT NULL AND untrusted IS NOT NULL)",
            name=op.f("ck_tool_effects_result_iff_finished"),
        ),
        sa.CheckConstraint(
            "(full_chars IS NULL) = (full_sha256 IS NULL)"
            " AND (full_sha256 IS NULL OR octet_length(full_sha256) = 32)",
            name=op.f("ck_tool_effects_full_output_described"),
        ),
        sa.CheckConstraint("step_no >= 0", name=op.f("ck_tool_effects_step_no_non_negative")),
        sa.ForeignKeyConstraint(
            ["space", "run_id"],
            ["runs.space", "runs.id"],
            name=op.f("fk_tool_effects_space_run_id_runs"),
        ),
        sa.PrimaryKeyConstraint("space", "idempotency_key", name=op.f("pk_tool_effects")),
    )
    for statement in _security_statements():
        op.execute(statement)


def downgrade() -> None:
    for space in SPACES:
        worker, gateway = WORKER_ROLES[space], GATEWAY_ROLES[space]
        own = f"space = '{space}'::space"
        for statement in (
            f"DROP POLICY audit_events_gateway_{space}_insert ON audit_events",
            f"DROP POLICY tasks_gateway_{space}_insert ON tasks",
            *(f"DROP POLICY {table}_gateway_{space}_select ON {table}" for table in GATEWAY_READS),
            *(f"REVOKE ALL ON {table} FROM {gateway}" for table in GATEWAY_READS),
            f"DROP POLICY approvals_{space}_select ON approvals",
            f"DROP POLICY approvals_{space}_insert ON approvals",
            f"CREATE POLICY approvals_{space} ON approvals TO {worker}"
            f" USING ({own}) WITH CHECK ({own})",
            f"GRANT UPDATE ON approvals TO {worker}",
            f"REVOKE UPDATE ON tasks FROM {worker}",
            f"GRANT UPDATE ({TASK_COLUMNS_BEFORE}) ON tasks TO {worker}",
            f"REVOKE UPDATE ON runs FROM {worker}",
            f"GRANT UPDATE ON runs TO {worker}",
        ):
            op.execute(statement)
    for statement in (
        "DROP POLICY approvals_functions ON approvals",
        "DROP TRIGGER progress_is_ordered ON runs",
        "DROP FUNCTION runs_progress_is_ordered()",
        "DROP FUNCTION approval_expire(uuid)",
        "DROP FUNCTION approval_decide(uuid, boolean, text)",
        "DROP FUNCTION af_session_space()",
    ):
        op.execute(statement)
    op.drop_table("tool_effects")
    op.execute("DROP FUNCTION tool_effects_finished_is_final()")
    op.execute("DROP TYPE tool_effect_status")
    op.drop_constraint(op.f("uq_approvals_space_run_id_call_id"), "approvals", type_="unique")
    op.drop_column("approvals", "tool")
    op.drop_column("approvals", "call_id")
    op.drop_constraint(op.f("ck_runs_result_iff_finished"), "runs", type_="check")
    op.drop_constraint(op.f("ck_runs_transition_seq_non_negative"), "runs", type_="check")
    op.drop_column("runs", "result")
    op.drop_column("runs", "transition_seq")

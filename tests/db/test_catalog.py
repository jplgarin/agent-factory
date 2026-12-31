"""ADR 0002 catalog checks: every space-scoped table is under forced RLS for both space roles."""

import asyncpg

from core.domain.space import Space
from tests.db.catalog import all_tables, space_tables
from tests.db.conftest import Database

APP_ROLES = (
    "af_owner",
    "af_personal",
    "af_synaption",
    "af_gateway_personal",
    "af_gateway_synaption",
    "af_retention",
)
# Functions the migrations create. Listed so that a new one is checked here on purpose.
FUNCTIONS = {
    # A message's words can be emptied and never rewritten (migration 0030).
    "inbound_text_only_emptied",
    "audit_event_hash",
    "audit_events_guard",
    "audit_events_chain",
    "audit_events_immutable",
    "runs_taint_is_permanent",
    "memory_episodes_follow_taint",
    "af_session_space",
    "mailbox_auth_flow_single_use",
    "approval_decide",
    "approval_expire",
    "tool_effects_finished_is_final",
    "runs_progress_is_ordered",
    "mail_send_order_used_once",
    "mail_send_step",
    "retention_sweep",
    "retention_sweep_content",
    # The sweep as it was before the brain's entries joined it (migration 0032).
    "retention_sweep_expired",
    # An entry of the brain is taken back once, and an order to change it is used once.
    "brain_entry_retired_once",
    "brain_order_used_once",
}


async def test_every_table_except_alembic_version_is_space_scoped(
    database: Database, superuser: asyncpg.Connection
) -> None:
    scoped = await space_tables(superuser)
    assert scoped
    assert set(await all_tables(superuser)) - set(scoped) == {"alembic_version"}


async def test_rls_is_enabled_and_forced_on_every_space_table(
    superuser: asyncpg.Connection,
) -> None:
    rows = await superuser.fetch(
        "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class"
        " WHERE relname = ANY($1::text[]) AND relnamespace = 'public'::regnamespace",
        await space_tables(superuser),
    )
    assert rows
    assert [
        r["relname"] for r in rows if not (r["relrowsecurity"] and r["relforcerowsecurity"])
    ] == []


async def test_every_space_table_has_a_policy_for_each_space_role(
    superuser: asyncpg.Connection,
) -> None:
    for table in await space_tables(superuser):
        for space in Space:
            policies = await superuser.fetch(
                "SELECT qual, with_check FROM pg_policies"
                " WHERE schemaname = 'public' AND tablename = $1 AND $2 = ANY(roles)",
                table,
                space.db_role,
            )
            assert policies, f"{table} has no policy for {space.db_role}"
            own = f"'{space.value}'::space"
            for policy in policies:
                for expression in (policy["qual"], policy["with_check"]):
                    assert expression is None or own in expression, (table, expression)
                assert policy["qual"] or policy["with_check"]


async def test_no_policy_applies_to_public(superuser: asyncpg.Connection) -> None:
    rows = await superuser.fetch(
        "SELECT tablename, policyname FROM pg_policies WHERE 'public' = ANY(roles)"
    )
    assert rows == []


async def test_af_owner_owns_every_table_and_function(superuser: asyncpg.Connection) -> None:
    tables = await superuser.fetch(
        "SELECT relname, pg_get_userbyid(relowner) AS owner FROM pg_class"
        " WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p', 'S', 'v', 'm')"
    )
    # Everything in the schema that pgvector did not bring.
    functions = await superuser.fetch(
        "SELECT p.proname, pg_get_userbyid(p.proowner) AS owner FROM pg_proc p"
        " WHERE p.pronamespace = 'public'::regnamespace AND NOT EXISTS ("
        "   SELECT FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')"
    )
    assert tables
    assert {r["proname"] for r in functions} == FUNCTIONS
    assert {r["owner"] for r in [*tables, *functions]} == {"af_owner"}


async def test_no_function_can_be_called_by_public(superuser: asyncpg.Connection) -> None:
    """A function runs for whoever was granted it by name, and for nobody else."""
    rows = await superuser.fetch(
        "SELECT p.proname FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace"
        " AND p.proname = ANY($1::text[])"
        " AND has_function_privilege('public', p.oid, 'EXECUTE')",
        # The hash function is pure and is called by the chain trigger as its owner.
        sorted(FUNCTIONS - {"audit_event_hash"}),
    )
    assert [r["proname"] for r in rows] == []


async def test_app_roles_are_unprivileged_and_unrelated(superuser: asyncpg.Connection) -> None:
    rows = await superuser.fetch(
        "SELECT rolname, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication,"
        " rolcanlogin FROM pg_roles WHERE rolname = ANY($1::text[])",
        list(APP_ROLES),
    )
    assert {r["rolname"] for r in rows} == set(APP_ROLES)
    for row in rows:
        assert not any(row[k] for k in ("rolsuper", "rolbypassrls", "rolcreaterole")), row
        assert not row["rolcreatedb"], row
        assert not row["rolreplication"], row
    assert {r["rolname"] for r in rows if r["rolcanlogin"]} == set(APP_ROLES)
    memberships = await superuser.fetch(
        "SELECT r.rolname, m.rolname FROM pg_auth_members am"
        " JOIN pg_roles r ON r.oid = am.roleid JOIN pg_roles m ON m.oid = am.member"
        " WHERE r.rolname = ANY($1::text[]) OR m.rolname = ANY($1::text[])",
        list(APP_ROLES),
    )
    assert memberships == []


async def test_space_roles_cannot_change_audit_events(superuser: asyncpg.Connection) -> None:
    for role in [r for space in Space for r in (space.db_role, space.gateway_db_role)]:
        for privilege in ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            assert not await superuser.fetchval(
                "SELECT has_table_privilege($1, 'audit_events', $2)", role, privilege
            ), (role, privilege)
        for column in ("seq", "occurred_at", "prev_hash", "hash"):
            assert not await superuser.fetchval(
                "SELECT has_column_privilege($1, 'audit_events', $2, 'INSERT')", role, column
            ), (role, column)


async def test_public_has_no_access_to_the_database(
    database: Database, superuser: asyncpg.Connection
) -> None:
    assert not await superuser.fetchval(
        "SELECT has_database_privilege('public', $1, 'CONNECT')", database.name
    )
    assert not await superuser.fetchval("SELECT has_schema_privilege('public', 'public', 'CREATE')")
    for role in set(APP_ROLES) - {"af_owner"}:
        assert not await superuser.fetchval(
            "SELECT has_schema_privilege($1, 'public', 'CREATE')", role
        )


async def test_space_roles_cannot_write_database_set_columns(
    superuser: asyncpg.Connection,
) -> None:
    tables = await superuser.fetch(
        "SELECT table_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND column_name = 'created_at'"
    )
    assert {r["table_name"] for r in tables} >= {"tasks", "steps", "message_content"}
    for row in tables:
        for space in Space:
            for privilege in ("INSERT", "UPDATE"):
                for role in (space.db_role, space.gateway_db_role):
                    assert not await superuser.fetchval(
                        "SELECT has_column_privilege($1, $2, 'created_at', $3)",
                        role,
                        row["table_name"],
                        privilege,
                    ), (role, row["table_name"], privilege)


async def test_security_definer_functions_pin_search_path_with_pg_temp_last(
    superuser: asyncpg.Connection,
) -> None:
    rows = await superuser.fetch(
        "SELECT proname, proconfig FROM pg_proc"
        " WHERE pronamespace = 'public'::regnamespace AND prosecdef"
    )
    assert rows
    for row in rows:
        assert "search_path=pg_catalog, public, pg_temp" in (row["proconfig"] or []), row

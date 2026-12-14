# ADR 0002: Row-level security and space isolation

Status: accepted (2026-11-23)

## Context

SPEC 2.2 requires that nothing in one space can read or act on the other, enforced in Postgres RLS, the policy engine and tests. The common pattern (one app role plus a session variable such as `app.space`) depends on application code setting the variable correctly on every transaction; one bug or a pooled connection that keeps a stale value silently crosses spaces. A second common failure: when the application connects as the table owner, RLS and REVOKEs do not bind it (owners bypass RLS unless it is forced), so they guard only against mistakes.

## Decision

1. **Database roles**
   - `af_owner`: owns all tables; used only by the migration job; never used by gateway or workers.
   - `af_personal`, `af_synaption`: login roles for each space; `NOBYPASSRLS`; own nothing.
   - `af_retention`: may only DELETE from `message_content` past retention (G2 in PLAN).
2. **Policies keyed on the role, not a session variable.** Every space-scoped table has a `space` column (enum), `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY`, and per-role policies such as `CREATE POLICY space_personal ON t TO af_personal USING (space = 'personal') WITH CHECK (space = 'personal')`. A connection authenticated as `af_personal` cannot see or write synaption rows regardless of what the code does.
3. **Audit table grants**: space roles get INSERT and SELECT only on `audit_events`; no UPDATE, DELETE or TRUNCATE.
4. **Process isolation**: one worker process per space, configured with only that space's DB credentials, Temporal namespace (ADR 0001), encryption key (ADR 0005) and MCP servers (ADR 0003). The gateway holds one connection pool per space and selects the pool from the authenticated token's space.
5. **Catalog check**: a test queries `pg_class` and `pg_policies` and fails if any table with a `space` column lacks enabled and forced RLS or a policy for each space role. This prevents a new table from silently missing isolation.

## Amendment from M4a: the gateway has its own roles

Decision 4 had the gateway hold the two space roles. Since M4a it holds two roles of its own,
`af_gateway_personal` and `af_gateway_synaption`, with the same kind of policies keyed on the
role. The reason is approvals (SPEC 4.6): a decision must be recordable by the owner's path and
by nothing else. With one role per space shared by the gateway and the worker, whatever the
gateway could write the worker could write too. Now `approval_decide` is granted to the
gateway's roles alone, and no role may update `approvals` directly.

The gateway's roles read tasks, runs, steps, approvals and the audit trail of their space,
insert pending tasks of the owner, and append to the audit log. They have no access to memory,
message bodies or the tool journal. The workers' roles are unchanged except that they lost the
table-level `UPDATE` grants ([DATABASE.md](../DATABASE.md)).

## Amendment from M4b: pauses belong to the gateway's roles

Pausing an agent (SPEC 7) is the second thing only the owner's path may do. `agent_pauses` is a
log that the gateway's roles append to and the workers' roles only read, each in its own space.
So an agent that misbehaves cannot resume itself, the same way it cannot approve its own
action ([DATABASE.md](../DATABASE.md#pauses)).

## Alternatives considered

- *Single app role with `SET LOCAL app.space`*: one credential for both spaces; isolation depends on every code path setting the variable. Rejected as the primary control.
- *Separate databases per space*: strongest separation, but duplicates migrations and Temporal setup and is not what SPEC 3 describes. Can be adopted later without changing `core/`.

## Consequences

- Cross-space features are impossible by construction, which is intended.
- Two workers run even when one space is idle (memory cost measured in M0).
- Space-less operations (global pause) are implemented as one action per space.

## How it will be verified

The mandatory space isolation test (SPEC 6), in CI, at three levels:
- **DB**: as `af_personal`, select, insert, update and delete synaption rows on every space-scoped table; every attempt returns no rows or fails. Same in reverse.
- **Policy**: a tool call naming a mailbox, file or memory item from the other space is denied.
- **Runtime**: an agent instance of one space delegating to, or being given a task for, the other space is rejected.
Plus the catalog check above.

## Amendment, 2026-12-11 (M7-1, retention)

`af_retention` no longer has grants of its own on `message_content`. It may execute one
function, `retention_sweep()`, and holds no right on any table. The function runs as
`af_owner`, which stays under forced row-level security: five policies let the owner
reach rows older than 30 days in the tables the sweep clears, and no others. The reason
for the change is that retention grew from one table to six, and a role with grants on
six tables can do more with a stolen password than a role that can call one function
whose only input is the clock ([RETENTION.md](../RETENTION.md)).

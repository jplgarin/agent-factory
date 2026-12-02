"""Pausing agents (SPEC 7). The gateway's role writes the log, a worker's role reads it."""

from sqlalchemy import insert, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.space import Space
from db.models import AgentPauseRow

# The scope that stands for every agent of a space.
ALL_AGENTS = "*"


async def set_pause(
    conn: AsyncConnection, *, space: Space, scope: str, paused: bool, changed_by: str
) -> None:
    """Pause or resume one agent, or every agent of the space with `ALL_AGENTS`."""
    await conn.execute(
        insert(AgentPauseRow).values(space=space, scope=scope, paused=paused, changed_by=changed_by)
    )


async def pause_states(conn: AsyncConnection, space: Space) -> dict[str, bool]:
    """What holds now for every scope that was ever paused or resumed."""
    rows = await conn.execute(
        select(AgentPauseRow.scope, AgentPauseRow.paused)
        .where(AgentPauseRow.space == space)
        .order_by(AgentPauseRow.scope, AgentPauseRow.id.desc())
        .ext(distinct_on(AgentPauseRow.scope))
    )
    return {row.scope: row.paused for row in rows}


async def is_paused(conn: AsyncConnection, space: Space, agent_id: str) -> bool:
    """Whether the agent may not act now: it is paused itself, or its whole space is."""
    rows = await conn.execute(
        select(AgentPauseRow.scope, AgentPauseRow.paused)
        .where(AgentPauseRow.space == space, AgentPauseRow.scope.in_([agent_id, ALL_AGENTS]))
        .order_by(AgentPauseRow.scope, AgentPauseRow.id.desc())
        .ext(distinct_on(AgentPauseRow.scope))
    )
    return any(row.paused for row in rows)

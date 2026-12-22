"""What a space's agents cost, read back from the steps they wrote (docs/SPEND.md).

Nothing is stored for this. Every model call already records its cost, its tokens and
the run it belongs to, and every run records its agent, so the bill is three groupings
of rows that are already there. Adding a table of totals would mean two places that can
disagree, and the one that disagrees with the steps would be the wrong one.

Every function runs on a connection of one space's worker role, so row-level security
scopes each statement; the explicit `space` predicate is the second check.

A day is cut in the owner's own zone and not in UTC, so that the day a cost lands on is
the same day his brief talks about. That is done with `AT TIME ZONE`, which means the
index on `created_at` is not used for the grouping. At this system's volume, a few
thousand steps a month, that is nothing; if it ever matters, the period's own bounds can
be narrowed as timestamps before the grouping happens.

A period has a floor and no ceiling. `steps.created_at` is a column the database sets
and no space's role may write (migration 0001), so nothing is ever recorded later than
now and a ceiling would exclude nothing. It also means a bill is grouped by the
database's own times and not by a worker's word for them.
"""

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import Date, and_, case, cast, desc, func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.space import Space
from core.domain.step import StepKind
from core.spend.models import AgentSpend, DaySpend, MonthSpend
from db.models import RunRow, StepRow


def _local_day(zone: str) -> Any:
    """The calendar day a step landed on, in `zone`."""
    return cast(func.timezone(zone, StepRow.created_at), Date)


def _local_month(zone: str) -> Any:
    """The first day of the month a step landed in, in `zone`."""
    return cast(func.date_trunc("month", func.timezone(zone, StepRow.created_at)), Date)


def _totals() -> list[Any]:
    """What is summed for every grouping, in one order so the rows read the same way.

    The cost is every step's cost and the count is the model calls among them: a tool
    call costs nothing today, and on the day one does, its cost belongs in the bill
    without becoming a model call in the count.
    """
    return [
        func.coalesce(func.sum(StepRow.cost_usd), 0),
        func.coalesce(func.sum(case((StepRow.kind == StepKind.LLM, 1), else_=0)), 0),
        func.coalesce(func.sum(StepRow.input_tokens), 0),
        func.coalesce(func.sum(StepRow.output_tokens), 0),
    ]


def _amount(row: Any) -> dict[str, Any]:
    """The four summed columns, as the models name them."""
    return {
        "cost_usd": Decimal(row[1]),
        "calls": int(row[2]),
        "input_tokens": int(row[3]),
        "output_tokens": int(row[4]),
    }


async def spend_by_day(
    conn: AsyncConnection, space: Space, *, since: date, zone: str
) -> list[DaySpend]:
    """What each day since `since` cost, the most recent first.

    A day on which nothing was spent has no row at all rather than a row of zeros: the
    record knows what was spent, not what every day of the calendar was.
    """
    day = _local_day(zone)
    rows = await conn.execute(
        select(day.label("day"), *_totals())
        .where(and_(StepRow.space == space, day >= since))
        # Grouped and ordered by the label: written out again, the same expression
        # reaches Postgres as a second parameter and not as the same thing (the reason
        # `space_status` does it that way too).
        .group_by("day")
        .order_by(desc("day"))
    )
    return [DaySpend(day=row[0], **_amount(row)) for row in rows]


async def spend_by_month(
    conn: AsyncConnection, space: Space, *, since: date, zone: str
) -> list[MonthSpend]:
    """What each month since `since` cost, the most recent first. A month is named by
    its first day."""
    month = _local_month(zone)
    rows = await conn.execute(
        select(month.label("month"), *_totals())
        .where(and_(StepRow.space == space, month >= since))
        .group_by("month")
        .order_by(desc("month"))
    )
    return [MonthSpend(month=row[0], **_amount(row)) for row in rows]


async def spend_by_agent(
    conn: AsyncConnection, space: Space, *, since: date, zone: str, limit: int
) -> list[AgentSpend]:
    """What each agent cost since `since`, the dearest first.

    The join is on the space as well as the run, which is the foreign key `runs` is
    reached by. A run's id is a uuid and unique on its own today, so no test can tell
    this join from one on the id alone; it is written as the declared key because that is
    what keeps being right if the key ever changes. What the space boundary actually
    rests on is the `space` predicate below, and a test removes row-level security to
    check that it holds by itself.
    """
    rows = await conn.execute(
        select(RunRow.agent_id, *_totals())
        .select_from(StepRow)
        .join(RunRow, and_(RunRow.space == StepRow.space, RunRow.id == StepRow.run_id))
        .where(and_(StepRow.space == space, _local_day(zone) >= since))
        .group_by(RunRow.agent_id)
        .order_by(func.coalesce(func.sum(StepRow.cost_usd), 0).desc(), RunRow.agent_id)
        .limit(limit)
    )
    return [AgentSpend(agent=row[0], **_amount(row)) for row in rows]

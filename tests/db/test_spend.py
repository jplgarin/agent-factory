"""The bill read back from the record (docs/SPEND.md).

Two things here are worth a test of their own and not a reading of the code. A day is cut
in the owner's zone, so a call made late on a summer evening belongs to the day his brief
will talk about and not to the UTC day. And the cost of every step counts while only
model calls are counted as calls, so a tool that costs something one day joins the bill
without becoming a call.

The database is shared by the whole session, so each test seeds its own year and reads
only that year back. The rows are seeded as the superuser, because a step's `created_at`
is a column the database sets and a space's role may not write (migration 0001,
`DATABASE_SET_COLUMNS`). That is worth knowing here rather than being a test detail: the
times this bill is grouped by are the database's own, and not a worker's word for them.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import count

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.worker.spend import SpendActivities
from apps.worker.spend_messages import SpendRequest
from core.domain.space import Space
from core.spend.models import SPEND_ZONE
from db.engine import create_engine
from db.spend import spend_by_agent, spend_by_day, spend_by_month
from tests.db.conftest import SUPERUSER, Database

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
# From 1972 on, British summer time has kept the scheme it keeps today, and the time zone
# database projects it forward, so a summer evening in one of these years or a century
# after it is an hour ahead of UTC and a winter one is not.
_YEARS = count(1972)


@pytest.fixture
def year() -> int:
    """A year of this test alone. Everything else in the suite writes with `now()`, and
    every test here takes the next year, so no two read each other's rows."""
    return next(_YEARS)


@pytest.fixture
async def engine(database: Database) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database.space_url(OWN))
    yield engine
    await engine.dispose()


@pytest.fixture
def agent() -> str:
    """An agent of this test alone, so the breakdown by agent is this test's own."""
    return f"spend{uuid.uuid4().hex[:8]}"


async def a_run(conn: asyncpg.Connection, space: Space, agent: str) -> uuid.UUID:
    task_id, run_id = uuid.uuid4(), uuid.uuid4()
    budget = '{"max_steps": 4, "max_tokens": 1000, "max_cost_usd": "0.1", "timeout_s": 60}'
    await conn.execute(
        "INSERT INTO tasks (id, space, origin, requested_by, agent_id, input, priority,"
        " budget, status) VALUES ($1, $2, 'api', 'owner', $3, '{}', 'normal', $4, 'pending')",
        task_id,
        space.value,
        f"{agent}.{space.value}",
        budget,
    )
    await conn.execute(
        "INSERT INTO runs (id, space, task_id, agent_id, status, started_at)"
        " VALUES ($1, $2, $3, $4, 'running', now())",
        run_id,
        space.value,
        task_id,
        f"{agent}.{space.value}",
    )
    return run_id


async def a_step(
    conn: asyncpg.Connection,
    space: Space,
    run_id: uuid.UUID,
    *,
    at: datetime,
    cost: str,
    step_no: int = 0,
    kind: str = "llm",
) -> None:
    llm = kind == "llm"
    await conn.execute(
        "INSERT INTO steps (id, space, run_id, step_no, kind, name, model, prompt_version,"
        " input, input_tokens, output_tokens, cost_usd, latency_ms, created_at)"
        " VALUES ($1, $2, $3, $4, $5, 'sort', $6, $7, '{}', 100, 10, $8, 5, $9)",
        uuid.uuid4(),
        space.value,
        run_id,
        step_no,
        kind,
        "claude-haiku-5-5" if llm else None,
        "v1" if llm else None,
        Decimal(cost),
        at,
    )


async def test_a_day_is_cut_in_the_owners_zone_and_not_in_utc(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    # Half past eleven on a summer evening in London is already the next day there, and
    # still the previous day in UTC. The bill follows London, because that is the day the
    # owner's brief will be about.
    run_id = await a_run(superuser, OWN, agent)
    await a_step(superuser, OWN, run_id, at=datetime(year, 6, 30, 23, 30, tzinfo=UTC), cost="0.002")
    async with engine.connect() as conn:
        days = await spend_by_day(conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE)
    mine = {day.day: day for day in days if day.day.year == year}
    assert list(mine) == [date(year, 7, 1)]
    assert mine[date(year, 7, 1)].cost_usd == Decimal("0.002")


async def test_a_winter_evening_stays_on_its_utc_day(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    # The same hour in December: London is on UTC, so the day does not move. Without this
    # the test above would also pass for a zone that is simply always an hour ahead.
    run_id = await a_run(superuser, OWN, agent)
    await a_step(
        superuser, OWN, run_id, at=datetime(year, 12, 30, 23, 30, tzinfo=UTC), cost="0.003"
    )
    async with engine.connect() as conn:
        days = await spend_by_day(conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE)
    assert [day.day for day in days if day.day.year == year] == [date(year, 12, 30)]


async def test_every_step_costs_and_only_model_calls_are_counted_as_calls(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    run_id = await a_run(superuser, OWN, agent)
    at = datetime(year, 3, 4, 12, tzinfo=UTC)
    await a_step(superuser, OWN, run_id, at=at, cost="0.000168", step_no=0)
    await a_step(superuser, OWN, run_id, at=at, cost="0.000200", step_no=1)
    await a_step(superuser, OWN, run_id, at=at, cost="0.000002", step_no=2, kind="tool")
    async with engine.connect() as conn:
        days = await spend_by_day(conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE)
    day = next(one for one in days if one.day == date(year, 3, 4))
    assert day.cost_usd == Decimal("0.000370")
    assert day.calls == 2
    assert (day.input_tokens, day.output_tokens) == (300, 30)


async def test_a_day_with_nothing_spent_has_no_row_at_all(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    run_id = await a_run(superuser, OWN, agent)
    await a_step(superuser, OWN, run_id, at=datetime(year, 5, 1, 9, tzinfo=UTC), cost="0.001")
    await a_step(
        superuser, OWN, run_id, at=datetime(year, 5, 3, 9, tzinfo=UTC), cost="0.001", step_no=1
    )
    async with engine.connect() as conn:
        days = await spend_by_day(conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE)
    # The 2nd is absent rather than zero: the record knows what was spent, not what every
    # day of the calendar was.
    assert [day.day for day in days if day.day.year == year] == [
        date(year, 5, 3),
        date(year, 5, 1),
    ]


async def test_days_come_back_with_the_most_recent_first(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    run_id = await a_run(superuser, OWN, agent)
    for step_no, day in enumerate((8, 19, 2)):
        await a_step(
            superuser,
            OWN,
            run_id,
            at=datetime(year, 9, day, 10, tzinfo=UTC),
            cost="0.001",
            step_no=step_no,
        )
    async with engine.connect() as conn:
        days = await spend_by_day(conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE)
    assert [one.day.day for one in days if one.day.year == year] == [19, 8, 2]


async def test_a_month_gathers_its_days_and_is_named_by_its_first(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    run_id = await a_run(superuser, OWN, agent)
    for step_no, day in enumerate((2, 17, 28)):
        await a_step(
            superuser,
            OWN,
            run_id,
            at=datetime(year, 11, day, 10, tzinfo=UTC),
            cost="0.01",
            step_no=step_no,
        )
    async with engine.connect() as conn:
        months = await spend_by_month(conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE)
    mine = [month for month in months if month.month.year == year]
    assert [month.month for month in mine] == [date(year, 11, 1)]
    assert (mine[0].cost_usd, mine[0].calls) == (Decimal("0.03"), 3)


async def test_the_breakdown_is_by_the_agent_the_run_belongs_to(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    cheap, dear = f"{agent}cheap", f"{agent}dear"
    at = datetime(year, 2, 2, 11, tzinfo=UTC)
    await a_step(superuser, OWN, await a_run(superuser, OWN, cheap), at=at, cost="0.000168")
    await a_step(superuser, OWN, await a_run(superuser, OWN, dear), at=at, cost="0.040000")
    async with engine.connect() as conn:
        agents = await spend_by_agent(conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE, limit=50)
    mine = [one for one in agents if one.agent.startswith(agent)]
    # The dearest first, which is the order a bill is read in.
    assert [one.agent for one in mine] == [f"{dear}.personal", f"{cheap}.personal"]
    assert [one.cost_usd for one in mine] == [Decimal("0.04"), Decimal("0.000168")]


async def test_a_space_is_never_billed_for_another_spaces_steps(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    at = datetime(year, 8, 8, 10, tzinfo=UTC)
    await a_step(superuser, OTHER, await a_run(superuser, OTHER, agent), at=at, cost="9.000000")
    await a_step(superuser, OWN, await a_run(superuser, OWN, agent), at=at, cost="0.000100")
    async with engine.connect() as conn:
        days = await spend_by_day(conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE)
        agents = await spend_by_agent(conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE, limit=50)
    day = next(one for one in days if one.day == date(year, 8, 8))
    assert day.cost_usd == Decimal("0.0001")
    assert all(one.agent.endswith(".personal") for one in agents)


async def test_the_breakdown_by_agent_stops_at_the_limit_it_is_given(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    at = datetime(year, 4, 4, 10, tzinfo=UTC)
    for which in range(3):
        run_id = await a_run(superuser, OWN, f"{agent}n{which}")
        await a_step(superuser, OWN, run_id, at=at, cost=f"0.0{which + 1}")
    async with engine.connect() as conn:
        agents = await spend_by_agent(conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE, limit=2)
    assert len(agents) == 2


# The activity itself, which needs the database and a clock and no workflow server.


def activities(engine: AsyncEngine, now: datetime) -> SpendActivities:
    return SpendActivities(space=OWN, engine=engine, now=lambda: now)


async def test_the_activity_answers_for_today_and_for_the_month_today_is_in(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    today = datetime(year, 10, 15, 9, tzinfo=UTC)
    run_id = await a_run(superuser, OWN, agent)
    await a_step(superuser, OWN, run_id, at=today, cost="0.000168")
    # Earlier the same month, so it counts towards the month and not towards the day.
    await a_step(
        superuser, OWN, run_id, at=datetime(year, 10, 2, 9, tzinfo=UTC), cost="0.002", step_no=1
    )
    read = await activities(engine, today).read(SpendRequest(space=OWN, days=31, months=1))
    assert (read.today, read.zone) == (date(year, 10, 15), SPEND_ZONE)
    day = next(one for one in read.days if one.day == date(year, 10, 15))
    month = next(one for one in read.months if one.month == date(year, 10, 1))
    assert day.cost_usd == Decimal("0.000168")
    assert (month.cost_usd, month.calls) == (Decimal("0.002168"), 2)


async def test_the_activity_names_the_agent_that_spent_it(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    today = datetime(year, 7, 7, 9, tzinfo=UTC)
    await a_step(superuser, OWN, await a_run(superuser, OWN, agent), at=today, cost="0.0005")
    read = await activities(engine, today).read(SpendRequest(space=OWN, days=1, months=1))
    mine = [one for one in read.agents_today if one.agent.startswith(agent)]
    assert [one.agent for one in mine] == [f"{agent}.{OWN.value}"]
    assert mine[0].cost_usd == Decimal("0.0005")
    assert [one.agent for one in read.agents_this_month if one.agent.startswith(agent)] == [
        f"{agent}.{OWN.value}"
    ]


async def test_a_quiet_day_is_an_answer_and_not_an_error(engine: AsyncEngine, year: int) -> None:
    # A day nothing was written on. The answer still says which day and which zone it is
    # about, which is what the command needs in order to print a figure of zero honestly.
    # The clock is set past every other row in the database: a period has a floor and no
    # ceiling, because the database stamps `created_at` itself and nothing is ever
    # recorded in the future. A clock in the past would read the rest of the suite's day.
    quiet = datetime(year + 100, 5, 5, 9, tzinfo=UTC)
    read = await activities(engine, quiet).read(SpendRequest(space=OWN, days=1, months=1))
    assert read.today == date(year + 100, 5, 5)
    assert (read.days, read.agents_today) == ((), ())


async def test_a_workers_bill_is_its_own_spaces(engine: AsyncEngine) -> None:
    with pytest.raises(ValueError, match="that space's worker"):
        await activities(engine, datetime.now(UTC)).read(SpendRequest(space=OTHER))


async def test_the_activitys_today_is_todays_date_in_the_owners_zone(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    # Half past eleven on a summer evening in UTC is already tomorrow in London, and that
    # later date is the one the bill is about. Without the zone on the clock, `today`
    # would name the UTC day. The clock is set past every other row in the database,
    # because a period has a floor and no ceiling (see the quiet day below).
    late = datetime(year + 100, 6, 30, 23, 30, tzinfo=UTC)
    run_id = await a_run(superuser, OWN, agent)
    await a_step(superuser, OWN, run_id, at=late, cost="0.000900")
    read = await activities(engine, late).read(SpendRequest(space=OWN, days=1, months=1))
    assert read.today == date(year + 100, 7, 1)
    assert [one.day for one in read.days] == [date(year + 100, 7, 1)]
    assert [one.agent for one in read.agents_today] == [f"{agent}.{OWN.value}"]


async def test_the_month_by_agent_reaches_back_to_the_first_of_the_month(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    # Spent earlier in the month and nothing today. The month's breakdown has the agent
    # and today's has nobody, which is the difference between the two questions.
    today = datetime(year + 100, 8, 20, 9, tzinfo=UTC)
    run_id = await a_run(superuser, OWN, agent)
    await a_step(superuser, OWN, run_id, at=datetime(year + 100, 8, 3, 9, tzinfo=UTC), cost="0.007")
    read = await activities(engine, today).read(SpendRequest(space=OWN, days=31, months=1))
    assert [one.agent for one in read.agents_this_month] == [f"{agent}.{OWN.value}"]
    assert read.agents_this_month[0].cost_usd == Decimal("0.007")
    assert read.agents_today == ()


async def test_the_space_predicate_holds_even_where_row_level_security_does_not(
    superuser: asyncpg.Connection, database: Database, agent: str, year: int
) -> None:
    """Read as the superuser, for whom row-level security does not apply.

    In the stack a space's role is scoped by RLS and the explicit `space` predicate is
    the second line. This test removes the first line: if the predicate and the join
    were not themselves scoped, another space's costs would land on this bill.
    """
    at = datetime(year, 9, 9, 10, tzinfo=UTC)
    await a_step(superuser, OTHER, await a_run(superuser, OTHER, agent), at=at, cost="9.000000")
    await a_step(superuser, OWN, await a_run(superuser, OWN, agent), at=at, cost="0.000100")
    engine = create_engine(
        f"postgresql://{SUPERUSER}:{database.passwords[SUPERUSER]}"
        f"@{database.host}:{database.port}/{database.name}"
    )
    try:
        async with engine.connect() as conn:
            days = await spend_by_day(conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE)
            agents = await spend_by_agent(
                conn, OWN, since=date(year, 1, 1), zone=SPEND_ZONE, limit=50
            )
    finally:
        await engine.dispose()
    assert [one.cost_usd for one in days if one.day == date(year, 9, 9)] == [Decimal("0.0001")]
    assert [one.agent for one in agents if one.agent.startswith(agent)] == [f"{agent}.{OWN.value}"]

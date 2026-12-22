"""The bill read back from the record (docs/SPEND.md).

Three things here are worth a test of their own and not a reading of the code. A day is
cut in the owner's zone, so a call made late on a summer evening belongs to the day his
brief will talk about and not to the UTC day. The cost of every step counts while only
model calls are counted as calls, so a tool that costs something one day joins the bill
without becoming a call. And the parts of one answer are read in one snapshot, so a call
recorded while the bill is being read cannot be in one figure and missing from another.

The database is shared by the whole session, so each test seeds a year of its own and
asks for that year alone. The rows are seeded as the superuser, because a step's
`created_at` is a column the database sets and a space's role may not write (migration
0001, `DATABASE_SET_COLUMNS`). That is worth knowing here rather than being a test
detail: the times this bill is grouped by are the database's own, and not a worker's
word for them.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import count
from typing import Any

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.worker import spend as spend_module
from apps.worker.spend import SpendActivities
from apps.worker.spend_messages import SpendRequest
from core.domain.space import Space
from core.spend.models import MAX_DAYS, SPEND_ZONE
from db.engine import create_engine
from db.spend import spend_by_agent, spend_by_day, spend_by_month
from tests.db.conftest import SUPERUSER, Database

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
# From 1972 on, British summer time has kept the scheme it keeps today, so a summer
# evening in one of these years is an hour ahead of UTC and a winter one is not.
_YEARS = count(1972)


@pytest.fixture
def year() -> int:
    """A year of this test alone. Everything else in the suite writes with `now()`, and
    every test here takes the next year, so no two read each other's rows."""
    return next(_YEARS)


def whole(year: int) -> dict[str, Any]:
    """The period that is this test's year and nothing else."""
    return {"since": date(year, 1, 1), "until": date(year, 12, 31), "zone": SPEND_ZONE}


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
        days = await spend_by_day(conn, OWN, **whole(year))
    assert [(day.day, day.cost_usd) for day in days] == [(date(year, 7, 1), Decimal("0.002"))]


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
        days = await spend_by_day(conn, OWN, **whole(year))
    assert [day.day for day in days] == [date(year, 12, 30)]


async def test_every_step_costs_and_only_model_calls_are_counted_as_calls(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    run_id = await a_run(superuser, OWN, agent)
    at = datetime(year, 3, 4, 12, tzinfo=UTC)
    await a_step(superuser, OWN, run_id, at=at, cost="0.000168", step_no=0)
    await a_step(superuser, OWN, run_id, at=at, cost="0.000200", step_no=1)
    await a_step(superuser, OWN, run_id, at=at, cost="0.000002", step_no=2, kind="tool")
    async with engine.connect() as conn:
        (day,) = await spend_by_day(conn, OWN, **whole(year))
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
        days = await spend_by_day(conn, OWN, **whole(year))
    # The 2nd is absent rather than zero: the record knows what was spent, not what every
    # day of the calendar was.
    assert [day.day for day in days] == [date(year, 5, 3), date(year, 5, 1)]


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
        days = await spend_by_day(conn, OWN, **whole(year))
    assert [one.day.day for one in days] == [19, 8, 2]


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
        (month,) = await spend_by_month(conn, OWN, **whole(year))
    assert (month.month, month.cost_usd, month.calls) == (date(year, 11, 1), Decimal("0.03"), 3)


async def test_the_breakdown_is_by_the_agent_the_run_belongs_to(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    cheap, dear = f"{agent}cheap", f"{agent}dear"
    at = datetime(year, 2, 2, 11, tzinfo=UTC)
    await a_step(superuser, OWN, await a_run(superuser, OWN, cheap), at=at, cost="0.000168")
    await a_step(superuser, OWN, await a_run(superuser, OWN, dear), at=at, cost="0.040000")
    async with engine.connect() as conn:
        agents = await spend_by_agent(conn, OWN, **whole(year), limit=50)
    # The dearest first, which is the order a bill is read in.
    assert [(one.agent, one.cost_usd) for one in agents] == [
        (f"{dear}.personal", Decimal("0.04")),
        (f"{cheap}.personal", Decimal("0.000168")),
    ]


async def test_a_space_is_never_billed_for_another_spaces_steps(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    at = datetime(year, 8, 8, 10, tzinfo=UTC)
    await a_step(superuser, OTHER, await a_run(superuser, OTHER, agent), at=at, cost="9.000000")
    await a_step(superuser, OWN, await a_run(superuser, OWN, agent), at=at, cost="0.000100")
    async with engine.connect() as conn:
        (day,) = await spend_by_day(conn, OWN, **whole(year))
        agents = await spend_by_agent(conn, OWN, **whole(year), limit=50)
    assert day.cost_usd == Decimal("0.0001")
    assert [one.agent for one in agents] == [f"{agent}.personal"]


async def test_the_breakdown_by_agent_stops_at_the_limit_it_is_given(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    at = datetime(year, 4, 4, 10, tzinfo=UTC)
    for which in range(3):
        run_id = await a_run(superuser, OWN, f"{agent}n{which}")
        await a_step(superuser, OWN, run_id, at=at, cost=f"0.0{which + 1}")
    async with engine.connect() as conn:
        agents = await spend_by_agent(conn, OWN, **whole(year), limit=2)
    assert len(agents) == 2


async def test_nothing_stamped_after_the_last_day_asked_for_is_counted(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    # The day "today" is read from one clock and the stamps are set by another. A step
    # the database stamped on a day the worker has not reached belongs to tomorrow's bill.
    run_id = await a_run(superuser, OWN, agent)
    await a_step(superuser, OWN, run_id, at=datetime(year, 6, 10, 12, tzinfo=UTC), cost="0.001")
    await a_step(
        superuser, OWN, run_id, at=datetime(year, 6, 11, 12, tzinfo=UTC), cost="0.5", step_no=1
    )
    period = {"since": date(year, 1, 1), "until": date(year, 6, 10), "zone": SPEND_ZONE}
    async with engine.connect() as conn:
        (day,) = await spend_by_day(conn, OWN, **period)
        (month,) = await spend_by_month(conn, OWN, **period)
        (of_agent,) = await spend_by_agent(conn, OWN, **period, limit=50)
    assert (day.day, day.cost_usd) == (date(year, 6, 10), Decimal("0.001"))
    # The month is counted as far as the last day and no further, so it agrees with it.
    assert month.cost_usd == Decimal("0.001")
    assert of_agent.cost_usd == Decimal("0.001")


async def test_the_space_predicate_holds_even_where_row_level_security_does_not(
    superuser: asyncpg.Connection, database: Database, agent: str, year: int
) -> None:
    """Read as the superuser, for whom row-level security does not apply.

    In the stack a space's role is scoped by RLS and the explicit `space` predicate is
    the second line. This test removes the first line: if the predicates were not there,
    another space's costs would land on this bill.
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
            (day,) = await spend_by_day(conn, OWN, **whole(year))
            (month,) = await spend_by_month(conn, OWN, **whole(year))
            agents = await spend_by_agent(conn, OWN, **whole(year), limit=50)
    finally:
        await engine.dispose()
    assert day.cost_usd == month.cost_usd == Decimal("0.0001")
    assert [one.agent for one in agents] == [f"{agent}.{OWN.value}"]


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
    read = await activities(engine, today).read(SpendRequest(space=OWN, days=1, months=1))
    assert (read.today, read.zone) == (date(year, 10, 15), SPEND_ZONE)
    (day,) = read.days
    (month,) = read.months
    assert (day.day, day.cost_usd) == (date(year, 10, 15), Decimal("0.000168"))
    assert (month.month, month.cost_usd, month.calls) == (
        date(year, 10, 1),
        Decimal("0.002168"),
        2,
    )


async def test_the_activity_names_the_agent_that_spent_it(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    today = datetime(year, 7, 7, 9, tzinfo=UTC)
    await a_step(superuser, OWN, await a_run(superuser, OWN, agent), at=today, cost="0.0005")
    read = await activities(engine, today).read(SpendRequest(space=OWN, days=1, months=1))
    assert [(one.agent, one.cost_usd) for one in read.agents_today] == [
        (f"{agent}.{OWN.value}", Decimal("0.0005"))
    ]
    assert [one.agent for one in read.agents_this_month] == [f"{agent}.{OWN.value}"]


async def test_a_quiet_day_is_an_answer_and_not_an_error(engine: AsyncEngine, year: int) -> None:
    # A day nothing was written on. The answer still says which day and which zone it is
    # about, which is what the command needs in order to print a figure of zero honestly.
    quiet = datetime(year, 5, 5, 9, tzinfo=UTC)
    read = await activities(engine, quiet).read(SpendRequest(space=OWN, days=1, months=1))
    assert read.today == date(year, 5, 5)
    assert (read.days, read.months, read.agents_today) == ((), (), ())


async def test_a_workers_bill_is_its_own_spaces(engine: AsyncEngine) -> None:
    with pytest.raises(ValueError, match="that space's worker"):
        await activities(engine, datetime.now(UTC)).read(SpendRequest(space=OTHER))


async def test_the_activitys_today_is_todays_date_in_the_owners_zone(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    # Half past eleven on a summer evening in UTC is already tomorrow in London, and that
    # later date is the one the bill is about. Without the zone on the clock, `today`
    # would name the UTC day and the call made that evening would be on nobody's bill.
    late = datetime(year, 6, 30, 23, 30, tzinfo=UTC)
    run_id = await a_run(superuser, OWN, agent)
    await a_step(superuser, OWN, run_id, at=late, cost="0.000900")
    read = await activities(engine, late).read(SpendRequest(space=OWN, days=1, months=1))
    assert read.today == date(year, 7, 1)
    assert [one.day for one in read.days] == [date(year, 7, 1)]
    assert [one.agent for one in read.agents_today] == [f"{agent}.{OWN.value}"]


async def test_the_month_by_agent_reaches_back_to_the_first_of_the_month(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    # Spent earlier in the month and nothing today. The month's breakdown has the agent
    # and today's has nobody, which is the difference between the two questions.
    today = datetime(year, 8, 20, 9, tzinfo=UTC)
    run_id = await a_run(superuser, OWN, agent)
    await a_step(superuser, OWN, run_id, at=datetime(year, 8, 3, 9, tzinfo=UTC), cost="0.007")
    read = await activities(engine, today).read(SpendRequest(space=OWN, days=31, months=1))
    assert [(one.agent, one.cost_usd) for one in read.agents_this_month] == [
        (f"{agent}.{OWN.value}", Decimal("0.007"))
    ]
    assert read.agents_today == ()


async def test_the_parts_of_one_answer_are_read_from_one_snapshot(
    superuser: asyncpg.Connection,
    engine: AsyncEngine,
    agent: str,
    year: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent records a call while the bill is being read.

    The call lands after the days were read and before the months and the agents are.
    Read one statement at a time, each seeing whatever is there by then, it would be in
    the month and in the breakdown by agent and missing from the day, and the parts of
    one answer would not add up to each other.
    """
    today = datetime(year, 3, 10, 9, tzinfo=UTC)
    run_id = await a_run(superuser, OWN, agent)
    await a_step(superuser, OWN, run_id, at=today, cost="0.001")
    read_months = spend_module.spend_by_month

    async def a_call_lands_meanwhile(*args: Any, **kwargs: Any) -> Any:
        await a_step(superuser, OWN, run_id, at=today, cost="0.5", step_no=1)
        return await read_months(*args, **kwargs)

    monkeypatch.setattr(spend_module, "spend_by_month", a_call_lands_meanwhile)
    read = await activities(engine, today).read(SpendRequest(space=OWN, days=1, months=1))
    (day,) = read.days
    (month,) = read.months
    (of_agent,) = read.agents_today
    assert day.cost_usd == month.cost_usd == of_agent.cost_usd == Decimal("0.001")
    # And the call that landed meanwhile is not lost: the next reading has it.
    monkeypatch.setattr(spend_module, "spend_by_month", read_months)
    again = await activities(engine, today).read(SpendRequest(space=OWN, days=1, months=1))
    assert again.days[0].cost_usd == Decimal("0.501")


async def test_a_call_stamped_past_the_workers_today_cannot_overfill_the_answer(
    superuser: asyncpg.Connection, engine: AsyncEngine, agent: str, year: int
) -> None:
    """The longest period that can be asked for, with every day of it spent on, and one
    more step that the database stamped a minute after the worker read its clock.

    Without a ceiling that step is one day more than the answer may hold, and the bill
    would fail to be given at all on the one night it happens.
    """
    last = datetime(year, 12, 30, 23, 59, tzinfo=UTC)
    run_id = await a_run(superuser, OWN, agent)
    for back in range(MAX_DAYS):
        await a_step(
            superuser,
            OWN,
            run_id,
            at=datetime.fromordinal(last.toordinal() - back).replace(hour=12, tzinfo=UTC),
            cost="0.001",
            step_no=back,
        )
    await a_step(
        superuser,
        OWN,
        run_id,
        at=datetime(year, 12, 31, 0, 0, 30, tzinfo=UTC),
        cost="0.5",
        step_no=MAX_DAYS,
    )
    read = await activities(engine, last).read(SpendRequest(space=OWN, days=MAX_DAYS, months=1))
    assert len(read.days) == MAX_DAYS
    assert read.days[0].day == date(year, 12, 30)
    assert all(day.cost_usd == Decimal("0.001") for day in read.days)

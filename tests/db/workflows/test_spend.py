"""The bill through the real workflow (docs/SPEND.md).

Only the wiring is here: that the gateway's question reaches a space's own worker and
comes back as a bill, and that it cannot be asked of another space. What the activity
answers is tested in tests/db/test_spend.py, which needs no workflow server.
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import asyncpg
import pytest

from apps.gateway.runs import TemporalRuns
from apps.worker.spend_messages import SpendRead, SpendRequest
from core.domain.space import Space
from core.spend.models import SPEND_ZONE
from tests.db.test_spend import a_run, a_step
from tests.db.workflows.conftest import Harness


async def test_the_gateway_reaches_the_bill_through_the_workflow(harness: Harness) -> None:
    runs = TemporalRuns(harness.client, harness.space)
    read = await runs.read_spend(SpendRequest(space=harness.space, days=7, months=2))
    assert isinstance(read, SpendRead)
    assert read.space is harness.space
    assert read.zone == SPEND_ZONE
    # The clock here is the real one, so what is asserted is the shape and not a figure.
    # Today is London's today: for an hour on a summer night that is not the UTC date,
    # and a test that compared it with the UTC date would fail on those nights only.
    assert read.today == datetime.now(ZoneInfo(SPEND_ZONE)).date()


async def test_an_amount_crosses_the_workflow_without_losing_a_millionth(
    harness: Harness, superuser: asyncpg.Connection
) -> None:
    """The bill goes from the worker to the gateway through Temporal, as data. An amount
    that became a float on the way could come back a millionth out, and a millionth is
    what a call of the cheapest model is counted in. So one is sent across with a
    figure in every place the record keeps, and has to come back as it went."""
    agent = f"spend{uuid.uuid4().hex[:8]}"
    run_id = await a_run(superuser, harness.space, agent)
    await a_step(superuser, harness.space, run_id, at=datetime.now(UTC), cost="7.654321")
    runs = TemporalRuns(harness.client, harness.space)
    read = await runs.read_spend(SpendRequest(space=harness.space, days=1, months=1))
    (mine,) = [one for one in read.agents_today if one.agent.startswith(agent)]
    assert mine.cost_usd == Decimal("7.654321")
    assert (mine.calls, mine.input_tokens, mine.output_tokens) == (1, 100, 10)
    assert read.days[0].cost_usd >= Decimal("7.654321")


async def test_the_gateway_cannot_ask_one_space_for_anothers_bill(harness: Harness) -> None:
    other = Space.SYNAPTION if harness.space is Space.PERSONAL else Space.PERSONAL
    runs = TemporalRuns(harness.client, harness.space)
    with pytest.raises(ValueError, match="read in that space"):
        await runs.read_spend(SpendRequest(space=other))

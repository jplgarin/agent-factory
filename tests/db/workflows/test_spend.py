"""The bill through the real workflow (docs/SPEND.md).

Only the wiring is here: that the gateway's question reaches a space's own worker and
comes back as a bill, and that it cannot be asked of another space. What the activity
answers is tested in tests/db/test_spend.py, which needs no workflow server.
"""

from datetime import UTC, datetime

import pytest

from apps.gateway.runs import TemporalRuns
from apps.worker.spend_messages import SpendRead, SpendRequest
from core.domain.space import Space
from core.spend.models import SPEND_ZONE
from tests.db.workflows.conftest import Harness


async def test_the_gateway_reaches_the_bill_through_the_workflow(harness: Harness) -> None:
    runs = TemporalRuns(harness.client, harness.space)
    read = await runs.read_spend(SpendRequest(space=harness.space, days=7, months=2))
    assert isinstance(read, SpendRead)
    assert read.space is harness.space
    assert read.zone == SPEND_ZONE
    # The clock here is the real one, so what is asserted is the shape and not a figure.
    assert read.today == datetime.now(UTC).date()


async def test_the_gateway_cannot_ask_one_space_for_anothers_bill(harness: Harness) -> None:
    other = Space.SYNAPTION if harness.space is Space.PERSONAL else Space.PERSONAL
    runs = TemporalRuns(harness.client, harness.space)
    with pytest.raises(ValueError, match="read in that space"):
        await runs.read_spend(SpendRequest(space=other))

"""The workflow that tells how the markets closed (docs/MARKETS.md).

It takes the day's time, has the sources read and settled in one activity, writes down
what came of it and says it. It holds no agent. Where nothing closed on the day, or no
figure could be told, nothing is said and the record holds why.
"""

from contextlib import suppress
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

from apps.worker.markets_messages import (
    MARKETS_BEGIN,
    MARKETS_FINISH,
    MARKETS_LIST,
    MARKETS_LIST_WORKFLOW,
    MARKETS_READ,
    MARKETS_WORKFLOW,
    FinishMarkets,
    ListMarkets,
    MarketsBegun,
    MarketsListed,
    MarketsMade,
    ReadMarkets,
    Start,
    TellMarkets,
)
from apps.worker.messaging_messages import SEND_MARKETS, BriefSent, SendMarkets
from core.markets.figures import markets_closed
from core.markets.models import Reading
from core.markets.telling import message_of

BEGIN_TIMEOUT = timedelta(seconds=30)
# The activity gives the sources a little over a minute between them (apps/worker/markets.py).
READ_TIMEOUT = timedelta(seconds=100)
SAY_TIMEOUT = timedelta(seconds=60)
LIST_TIMEOUT = timedelta(seconds=15)
ONCE = RetryPolicy(maximum_attempts=1)
# A write to our own database, repeated until it succeeds.
STORE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=60),
)
# Why nothing was told.
NOT_READ, NO_FIGURES, CLOSED = "not_read", "no_figures", "markets_closed"


def _why_nothing(reading: Reading | None) -> str | None:
    if reading is None:
        return NOT_READ
    if not reading.figures:
        return NO_FIGURES
    return CLOSED if markets_closed(reading) else None


@workflow.defn(name=MARKETS_WORKFLOW)
class MarketsWorkflow:
    @workflow.run
    async def run(self, request: TellMarkets) -> MarketsMade:
        begun = await workflow.execute_activity(
            MARKETS_BEGIN,
            request,
            result_type=MarketsBegun,
            start_to_close_timeout=BEGIN_TIMEOUT,
            retry_policy=ONCE,
        )
        if begun.start is not Start.OK or begun.brief_id is None or begun.day is None:
            return MarketsMade(start=begun.start)
        space = request.space
        reading: Reading | None = None
        with suppress(ActivityError):
            reading = await workflow.execute_activity(
                MARKETS_READ,
                ReadMarkets(space=space),
                result_type=Reading,
                start_to_close_timeout=READ_TIMEOUT,
                # Once: every look is counted by a source that answers so many a day.
                retry_policy=ONCE,
            )
        reason = _why_nothing(reading)
        await workflow.execute_activity(
            MARKETS_FINISH,
            FinishMarkets(space=space, brief_id=begun.brief_id, reading=reading, reason=reason),
            result_type=bool,
            start_to_close_timeout=BEGIN_TIMEOUT,
            retry_policy=STORE_RETRY,
        )
        if reading is None or reason is not None:
            return MarketsMade(start=Start.OK, reason=reason)
        said = await workflow.execute_activity(
            SEND_MARKETS,
            SendMarkets(
                space=space,
                covers=begun.day,
                slot=begun.slot,
                markets=message_of(reading),
                shadow=begun.shadow,
            ),
            result_type=BriefSent,
            start_to_close_timeout=SAY_TIMEOUT,
            # Once, like a brief: whether a send happened is read from the record.
            retry_policy=ONCE,
        )
        return MarketsMade(start=Start.OK, told=len(reading.figures), said=said)


@workflow.defn(name=MARKETS_LIST_WORKFLOW)
class MarketsListedWorkflow:
    @workflow.run
    async def run(self, request: ListMarkets) -> MarketsListed:
        return await workflow.execute_activity(
            MARKETS_LIST,
            request,
            result_type=MarketsListed,
            start_to_close_timeout=LIST_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )

"""Telling how the markets closed (docs/MARKETS.md) through the real workflow and
activities, with the sources and the channel played by fakes.

What these pin down: a figure that its check does not bear out reaches nobody; a source
that fails takes only its own figures with it; what FRED says is kept nowhere; a morning
on which nothing closed is not told; and neither shadow mode lets it out.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import timedelta
from typing import Any, cast

import asyncpg
import pytest
from temporalio.service import RPCError

from apps.gateway.runs import MARKETS_BY_HAND, TemporalRuns
from apps.shared.markets import Markets as MarketsSettings
from apps.shared.messaging import ZONE, Messaging
from apps.worker.markets import READ_LIMIT_S
from apps.worker.markets_messages import (
    MARKETS_WORKFLOW,
    MAX_EXTRA_A_DAY,
    ListMarkets,
    MarketsMade,
    ReadMarkets,
    Start,
    TellMarkets,
)
from apps.worker.markets_workflows import READ_TIMEOUT
from apps.worker.schedules import (
    MARKETS_CATCHUP_WINDOW,
    MARKETS_SCHEDULE_ID,
    set_up_markets_schedule,
)
from core.domain.space import Space
from core.markets.models import Doc, Instrument, Source
from core.messaging.models import Channel, Markets, Outcome
from core.news.feeds import Fetched
from tests.db.workflows.conftest import FakeChannel, Harness, MailAuth, schedules_settle
from tests.unit import market_docs as docs
from tests.unit.market_docs import TODAY, all_agree, climbing


@pytest.fixture
def space() -> Space:
    return Space.PERSONAL


@pytest.fixture(autouse=True)
async def _nothing_told_yet(superuser: asyncpg.Connection) -> None:
    """Each test starts with a space that was told of no market. The record is shared, and
    no role of the stack can delete from it, so this is done as the superuser."""
    await superuser.execute("DELETE FROM market_briefs")
    await superuser.execute("DELETE FROM outbound_messages WHERE kind = 'markets'")


def switch_on(mail_auth: MailAuth, *, markets: bool = False, channel: bool = False) -> None:
    """Both switched on, each in shadow mode or not, and every source agreeing."""
    mail_auth.market_settings[0] = MarketsSettings(enabled=True, shadow=markets)
    mail_auth.channel_settings[0] = Messaging(enabled=True, to="1000000001", shadow=channel)
    mail_auth.sources.documents = dict(all_agree())


async def tell(harness: Harness, slot: int | None = 0) -> MarketsMade:
    return await harness.client.execute_workflow(
        MARKETS_WORKFLOW,
        TellMarkets(space=harness.space, slot=slot),
        id=f"markets-{uuid.uuid4()}",
        task_queue=harness.space.task_queue,
        result_type=MarketsMade,
    )


async def record(mail_auth: MailAuth) -> Any:
    (line,) = (await mail_auth.markets.listed(ListMarkets(space=mail_auth.space))).lines
    return line


async def test_nothing_is_asked_unless_the_owner_switched_it_on(
    harness: Harness, mail_auth: MailAuth
) -> None:
    assert await tell(harness) == MarketsMade(start=Start.OFF)
    listed = await mail_auth.markets.listed(ListMarkets(space=harness.space))
    assert (listed.configured, listed.lines, listed.at) == (False, (), None)
    assert mail_auth.sources.asked == []


async def test_every_figure_is_told_with_its_day_and_where_it_comes_from(
    harness: Harness, mail_auth: MailAuth
) -> None:
    switch_on(mail_auth)
    made = await tell(harness)
    assert (made.start, made.told, made.reason) == (Start.OK, len(Instrument), None)
    assert made.said is not None
    assert made.said.outcome is Outcome.SENT
    (told,) = mail_auth.carried
    assert isinstance(told, Markets)
    assert (told.day, told.left_out) == (TODAY - timedelta(days=1), ())
    assert [section.name for section in told.sections] == [
        "indices",
        "commodities",
        "currencies",
        "crypto",
    ]
    # Each document is asked for once: a source counts how often it is asked.
    assert sorted(mail_auth.sources.asked) == sorted(Doc)
    # No model has a part in it.
    assert harness.llm.requests == []
    line = await record(mail_auth)
    assert (line.day, line.outcome, len(line.reading.figures)) == (TODAY, "told", len(Instrument))


async def test_what_is_not_borne_out_reaches_nobody_and_fred_is_kept_nowhere(
    harness: Harness, mail_auth: MailAuth
) -> None:
    switch_on(mail_auth)
    official = {day: 4321.09 for day in climbing()}
    mail_auth.sources.documents[Doc.FRED_SP500] = docs.fred(official)
    handle = await harness.client.start_workflow(
        MARKETS_WORKFLOW,
        TellMarkets(space=harness.space, slot=0),
        id=f"markets-{uuid.uuid4()}",
        task_queue=harness.space.task_queue,
        result_type=MarketsMade,
    )
    assert (await handle.result()).told == len(Instrument) - 1
    (told,) = mail_auth.carried
    assert isinstance(told, Markets)
    assert told.left_out == ("S&P 500",)
    line = await record(mail_auth)
    assert [(one.instrument, one.why) for one in line.reading.left_out] == [
        (Instrument.SP500, "disagree")
    ]
    history = (await handle.fetch_history()).to_json()
    for kept in (history, line.model_dump_json(), told.model_dump_json()):
        assert "4321.09" not in kept


async def test_a_source_that_fails_takes_only_its_own_figures_with_it(
    harness: Harness, mail_auth: MailAuth
) -> None:
    switch_on(mail_auth)
    good = all_agree()
    mail_auth.sources.documents |= {
        Doc.EIA_BRENT: "no_key",
        # One that was having a bad moment is asked once more, and one that says no is not.
        Doc.ECB_RATES: ["http_503", good[Doc.ECB_RATES]],
        Doc.EODHD_NASDAQ: ["http_402"],
    }
    assert (await tell(harness)).told == len(Instrument) - 2
    line = await record(mail_auth)
    assert {one.instrument: one.why for one in line.reading.left_out} == {
        Instrument.BRENT: "no_key",
        Instrument.NASDAQ: "http_402",
    }
    assert mail_auth.sources.asked.count(Doc.ECB_RATES) == 2


async def test_a_source_that_does_not_answer_in_time_is_given_up(
    harness: Harness, mail_auth: MailAuth, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch_on(mail_auth)
    read = mail_auth.sources.read

    async def slow(doc: Doc) -> Fetched:
        if doc is Doc.BDE_INDICATORS:
            await asyncio.sleep(60)
        return await read(doc)

    monkeypatch.setattr(mail_auth.sources, "read", slow)
    monkeypatch.setattr("apps.worker.markets.READ_LIMIT_S", 0.3)
    reading = await mail_auth.markets.read(ReadMarkets(space=harness.space))
    assert {one.instrument: one.why for one in reading.left_out} == {
        Instrument.IBEX35: "unchecked",
        Instrument.EUROSTOXX50: "unchecked",
    }
    assert [state.problem for state in reading.reads if state.problem] == ["timed_out"]


def test_the_sources_are_given_up_before_the_workflow_gives_up_on_them() -> None:
    assert READ_TIMEOUT.total_seconds() > READ_LIMIT_S


async def test_a_day_on_which_nothing_closed_is_not_told_and_the_record_says_why(
    harness: Harness, mail_auth: MailAuth
) -> None:
    switch_on(mail_auth)
    holiday = all_agree(TODAY - timedelta(days=1), trading=False)
    mail_auth.sources.documents |= {
        doc: body for doc, body in holiday.items() if doc.source is not Source.KRAKEN
    }
    made = await tell(harness)
    assert (made.told, made.reason, made.said) == (0, "markets_closed", None)
    line = await record(mail_auth)
    assert (line.outcome, line.reason) == ("nothing", "markets_closed")
    assert mail_auth.carried == []


async def test_when_no_source_answers_nothing_is_told(
    harness: Harness, mail_auth: MailAuth
) -> None:
    switch_on(mail_auth)
    mail_auth.sources.documents = {}
    made = await tell(harness)
    assert (made.told, made.reason, made.said) == (0, "no_figures", None)
    assert mail_auth.carried == []


@pytest.mark.parametrize(("markets", "channel"), [(True, False), (False, True), (True, True)])
async def test_either_shadow_mode_keeps_the_markets_in(
    harness: Harness, mail_auth: MailAuth, markets: bool, channel: bool
) -> None:
    switch_on(mail_auth, markets=markets, channel=channel)
    made = await tell(harness)
    assert made.said is not None
    assert made.said.outcome is Outcome.SHADOW
    assert made.said.text.startswith("Markets, close of")
    assert cast(FakeChannel, mail_auth.messaging.channels[Channel.TELEGRAM]).carried == []


async def test_a_day_is_told_once_however_often_its_hour_strikes(
    harness: Harness, mail_auth: MailAuth
) -> None:
    switch_on(mail_auth)
    assert (await tell(harness)).told == len(Instrument)
    assert await tell(harness) == MarketsMade(start=Start.TAKEN)
    assert len(mail_auth.carried) == 1


async def test_the_owner_may_ask_for_them_twice_more_by_hand(
    harness: Harness, mail_auth: MailAuth
) -> None:
    switch_on(mail_auth)
    begun = [
        await mail_auth.markets.begin(TellMarkets(space=harness.space))
        for _ in range(MAX_EXTRA_A_DAY + 1)
    ]
    assert [one.start for one in begun] == [Start.OK] * MAX_EXTRA_A_DAY + [Start.DAY_LIMIT]
    asked = sum(doc.source is Source.EODHD for doc in Doc) * (1 + MAX_EXTRA_A_DAY)
    # What EODHD's free plan answers in a day.
    assert asked <= 20


async def test_asked_for_by_hand_it_goes_through_the_gateway_one_at_a_time(
    harness: Harness, mail_auth: MailAuth
) -> None:
    switch_on(mail_auth, markets=True)
    runs = TemporalRuns(harness.client, harness.space)
    assert await runs.tell_markets(TellMarkets(space=harness.space)) is True
    assert await runs.tell_markets(TellMarkets(space=harness.space)) is False
    await harness.client.get_workflow_handle(MARKETS_BY_HAND).result()
    listed = await runs.list_markets(ListMarkets(space=harness.space))
    assert [(line.outcome, line.slot) for line in listed.lines] == [("told", 50)]
    for asks in (
        runs.list_markets(ListMarkets(space=Space.SYNAPTION)),
        runs.tell_markets(TellMarkets(space=Space.SYNAPTION)),
    ):
        with pytest.raises(ValueError, match="in that space"):
            await asks


@pytest.fixture
async def clean_schedules(harness: Harness) -> AsyncIterator[Harness]:
    """The namespace is shared with every other test, and some list all its schedules."""
    yield harness
    with suppress(RPCError):
        await harness.client.get_schedule_handle(MARKETS_SCHEDULE_ID).delete()


async def test_the_schedule_is_the_morning_after_each_day_the_markets_open(
    clean_schedules: Harness, mail_auth: MailAuth
) -> None:
    harness = clean_schedules
    settings = mail_auth.market_settings

    async def set_up() -> Any:
        return await set_up_markets_schedule(harness.client, harness.space, lambda: settings[0])

    assert (await set_up()).created == []
    switch_on(mail_auth)
    assert (await set_up()).created == [MARKETS_SCHEDULE_ID]
    described = await harness.client.get_schedule_handle(MARKETS_SCHEDULE_ID).describe()
    (at,) = described.schedule.spec.calendars
    assert (at.hour[0].start, at.minute[0].start) == (8, 30)
    # Sunday is 0: from Tuesday to Saturday.
    assert (at.day_of_week[0].start, at.day_of_week[0].end) == (2, 6)
    assert described.schedule.spec.time_zone_name == ZONE
    assert described.schedule.policy.catchup_window == MARKETS_CATCHUP_WINDOW
    await schedules_settle(harness.client, lambda listed: MARKETS_SCHEDULE_ID in listed)
    settings[0] = MarketsSettings()
    assert (await set_up()).removed == [MARKETS_SCHEDULE_ID]
    synaption = await set_up_markets_schedule(harness.client, Space.SYNAPTION, lambda: settings[0])
    assert synaption is None


async def test_a_workers_markets_are_its_own_spaces(mail_auth: MailAuth) -> None:
    for asks in (
        mail_auth.markets.begin(TellMarkets(space=Space.SYNAPTION)),
        mail_auth.markets.read(ReadMarkets(space=Space.SYNAPTION)),
        mail_auth.markets.listed(ListMarkets(space=Space.SYNAPTION)),
    ):
        with pytest.raises(Exception, match="wrong_space"):
            await asks

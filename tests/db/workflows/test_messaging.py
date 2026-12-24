"""The channel to the owner (PLAN M8), through the real activities and the real workflow,
with the channel itself played by a fake.

What these tests pin down: a space says nothing unless its owner switched the channel on;
shadow mode carries nothing; a day has one brief however often a schedule starts; a send
whose end nobody knows is not made again; and nothing anybody wrote reaches the message.
"""

from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import date, timedelta
from typing import cast
from uuid import uuid4

import asyncpg
import pytest
from temporalio.service import RPCError

from apps.gateway.runs import TemporalRuns
from apps.shared.messaging import Messaging
from apps.worker.messaging_messages import (
    MAX_A_DAY,
    BriefSent,
    RecentMessages,
    SendBrief,
)
from apps.worker.schedules import BRIEF_SCHEDULE, set_up_brief_schedule
from core.domain.space import Space
from core.messaging.models import Channel, Outcome
from db.messaging import BRIEF, intend_message, start_attempt
from tests.db.workflows.conftest import FakeChannel, Harness, MailAuth, schedules_settle
from tests.db.workflows.test_mail_triage import sync

CHAT = "1000000001"
# The record outlives one test, so each takes a day of its own and finds it untold.
_DAYS = iter(date(2020, 1, 1) + timedelta(days=n) for n in range(10_000))


def a_day() -> date:
    return next(_DAYS)


@pytest.fixture(autouse=True)
async def _nothing_said_yet(superuser: asyncpg.Connection, mail_auth: MailAuth) -> None:
    """Each test starts with a space that has said nothing.

    The record is shared by the tests of a run, and what a day's limit counts is
    everything that left the space, so a test of the limit needs the count to be its own.
    No role of the stack can delete from this table, not even the one that owns it, so
    this is done as the superuser of the test server.
    """
    await superuser.execute("DELETE FROM outbound_messages WHERE space = $1", mail_auth.space.value)


@pytest.fixture
async def box(mail_auth: MailAuth) -> str:
    """An authorised Gmail mailbox of the space."""
    mailbox_id = mail_auth.add_mailbox()
    await mail_auth.authorise(mailbox_id)
    return mailbox_id


def on(**changes: object) -> Messaging:
    fields: dict[str, object] = {"enabled": True, "to": CHAT, "shadow": False}
    return Messaging.model_validate(fields | changes)


def channel(mail_auth: MailAuth) -> FakeChannel:
    return cast(FakeChannel, mail_auth.messaging.channels[Channel.TELEGRAM])


async def say(mail_auth: MailAuth, **changes: object) -> BriefSent:
    return await mail_auth.messaging.send_brief(
        SendBrief.model_validate({"space": mail_auth.space} | changes)
    )


async def test_a_space_whose_owner_switched_nothing_on_says_nothing(mail_auth: MailAuth) -> None:
    said = await say(mail_auth)
    assert said.outcome is Outcome.NOT_CONFIGURED
    assert channel(mail_auth).carried == []
    # Nothing was written down either: there was nothing to say.
    assert (await mail_auth.messaging.recent(RecentMessages(space=mail_auth.space))).lines == ()


async def test_looking_at_the_brief_carries_nothing_and_records_nothing(
    mail_auth: MailAuth,
) -> None:
    mail_auth.channel_settings[0] = on()
    covers = a_day()
    said = await say(mail_auth, covers=covers, dry_run=True)
    assert (said.outcome, channel(mail_auth).carried) == (Outcome.SHADOW, [])
    assert "Mail of" in said.text
    read = await mail_auth.messaging.recent(RecentMessages(space=mail_auth.space))
    assert read.lines == ()
    # And the day is still free to be said for real.
    assert (await say(mail_auth, covers=covers)).outcome is Outcome.SENT


async def test_a_channel_in_shadow_mode_records_the_message_and_carries_it_nowhere(
    mail_auth: MailAuth,
) -> None:
    mail_auth.channel_settings[0] = on(shadow=True)
    said = await say(mail_auth, covers=a_day())
    assert (said.outcome, channel(mail_auth).carried) == (Outcome.SHADOW, [])
    read = await mail_auth.messaging.recent(RecentMessages(space=mail_auth.space))
    (recorded,) = read.lines
    assert (recorded.outcome, recorded.kind) == (Outcome.SHADOW, BRIEF)
    assert recorded.text == said.text
    assert (read.shadow, read.channel, read.sent_today) == (True, Channel.TELEGRAM, 0)


async def test_a_day_is_said_once_however_often_the_schedule_starts(mail_auth: MailAuth) -> None:
    mail_auth.channel_settings[0] = on()
    covers = a_day()
    first = await say(mail_auth, covers=covers)
    assert (first.outcome, first.already) == (Outcome.SENT, False)
    again = await say(mail_auth, covers=covers)
    assert (again.outcome, again.already) == (Outcome.SENT, True)
    assert len(channel(mail_auth).carried) == 1
    assert len((await mail_auth.messaging.recent(RecentMessages(space=mail_auth.space))).lines) == 1


async def test_another_day_is_another_brief(mail_auth: MailAuth) -> None:
    mail_auth.channel_settings[0] = on()
    assert (await say(mail_auth, covers=a_day())).outcome is Outcome.SENT
    assert (await say(mail_auth, covers=a_day())).outcome is Outcome.SENT
    assert len(channel(mail_auth).carried) == 2


async def test_a_provider_that_refuses_is_on_the_record_in_its_own_words(
    mail_auth: MailAuth,
) -> None:
    mail_auth.channel_settings[0] = on()
    channel(mail_auth).refuse = "Forbidden: bot was blocked by the user"
    covers = a_day()
    said = await say(mail_auth, covers=covers)
    assert said.outcome is Outcome.REFUSED
    assert said.detail == "Forbidden: bot was blocked by the user"
    (recorded,) = (await mail_auth.messaging.recent(RecentMessages(space=mail_auth.space))).lines
    assert recorded.outcome is Outcome.REFUSED
    # It was tried, and it is not tried again: the day has its answer.
    assert recorded.attempts == 1
    channel(mail_auth).refuse = None
    assert (await say(mail_auth, covers=covers)).already is True
    assert channel(mail_auth).carried == []


async def test_a_provider_that_could_not_be_reached_is_told_from_one_that_refused(
    mail_auth: MailAuth,
) -> None:
    mail_auth.channel_settings[0] = on()
    channel(mail_auth).away = "telegram could not be reached"
    assert (await say(mail_auth, covers=a_day())).outcome is Outcome.UNREACHABLE


async def test_a_send_that_left_and_was_never_answered_is_on_record_as_not_known(
    mail_auth: MailAuth,
) -> None:
    """The request was on its way and no answer came back. It may have arrived, so the
    record does not say unreachable, and the day is not tried again."""
    mail_auth.channel_settings[0] = on()
    channel(mail_auth).unknown = "telegram was asked and did not answer"
    covers = a_day()
    said = await say(mail_auth, covers=covers)
    assert (said.outcome, said.detail) == (
        Outcome.OUTCOME_UNKNOWN,
        "telegram was asked and did not answer",
    )
    (recorded,) = (await mail_auth.messaging.recent(RecentMessages(space=mail_auth.space))).lines
    assert (recorded.outcome, recorded.attempts) == (Outcome.OUTCOME_UNKNOWN, 1)
    channel(mail_auth).unknown = None
    assert (await say(mail_auth, covers=covers)).already is True
    assert channel(mail_auth).carried == []


async def test_an_adapter_that_breaks_closes_the_attempt_and_its_words_go_nowhere(
    mail_auth: MailAuth,
) -> None:
    """An adapter fails a way it did not foresee, with a text that holds its token. The
    attempt is closed at once as not known, since the provider may have been called, and
    nothing of the error's text is kept or given back."""
    mail_auth.channel_settings[0] = on()
    token = "1234567890:a-token-that-is-not-one"
    channel(mail_auth).breaks = RuntimeError(f"https://api.telegram.org/bot{token}/sendMessage")
    covers = a_day()
    said = await say(mail_auth, covers=covers)
    assert (said.outcome, said.detail) == (
        Outcome.OUTCOME_UNKNOWN,
        "the channel broke while it was sending",
    )
    (recorded,) = (await mail_auth.messaging.recent(RecentMessages(space=mail_auth.space))).lines
    assert recorded.outcome is Outcome.OUTCOME_UNKNOWN
    assert token not in f"{recorded.detail} {recorded.text} {said.text}"
    # Closed, and so not waiting for the next start to find it open.
    channel(mail_auth).breaks = None
    assert (await say(mail_auth, covers=covers)).already is True
    assert channel(mail_auth).carried == []


async def test_an_attempt_written_off_while_it_was_out_is_put_right_when_it_comes_back(
    mail_auth: MailAuth,
) -> None:
    """The owner asks for the brief at the very moment the schedule is carrying it.

    The second asker finds an attempt that was counted and has no end, which is also
    what a dead worker leaves, so it is told the end is not known and nothing is sent
    twice. That was true when it was said. Then the first attempt comes back with a yes,
    and it is the one that called the provider: what it found out is what stays on
    record, and the message counts against the day like any other that left.
    """
    mail_auth.channel_settings[0] = on()
    covers = a_day()
    asked_meanwhile: list[BriefSent] = []

    async def somebody_asks() -> None:
        asked_meanwhile.append(await say(mail_auth, covers=covers))

    channel(mail_auth).meanwhile = somebody_asks
    said = await say(mail_auth, covers=covers)
    (second,) = asked_meanwhile
    assert second.outcome is Outcome.OUTCOME_UNKNOWN
    assert len(channel(mail_auth).carried) == 1
    assert said.outcome is Outcome.SENT
    record = await mail_auth.messaging.recent(RecentMessages(space=mail_auth.space))
    (recorded,) = record.lines
    assert (recorded.outcome, recorded.attempts) == (Outcome.SENT, 1)
    assert record.sent_today == 1


async def test_a_send_whose_end_nobody_knows_is_never_made_again(mail_auth: MailAuth) -> None:
    """A worker that died between the call and the record leaves a try that was counted
    and never closed. Whether the message went out cannot be told, so it is not sent
    again: the owner would rather miss a morning than stop trusting what arrives."""
    mail_auth.channel_settings[0] = on()
    covers = a_day()
    async with mail_auth.engine.begin() as conn:
        attempt = await intend_message(
            conn,
            mail_auth.space,
            message_id=uuid4(),
            channel=Channel.TELEGRAM,
            kind=BRIEF,
            covers=covers,
            text="Mail of a day nobody knows the end of.",
        )
        await start_attempt(conn, mail_auth.space, attempt.id)

    said = await say(mail_auth, covers=covers)
    assert said.outcome is Outcome.OUTCOME_UNKNOWN
    assert channel(mail_auth).carried == []
    # And it stays that way: asking again does not send it either.
    assert (await say(mail_auth, covers=covers)).already is True
    assert channel(mail_auth).carried == []


async def test_a_space_sends_no_more_in_a_day_than_a_day_allows(mail_auth: MailAuth) -> None:
    mail_auth.channel_settings[0] = on()
    for n in range(MAX_A_DAY):
        said = await say(mail_auth, covers=a_day())
        assert said.outcome is Outcome.SENT, n
    stopped = await say(mail_auth, covers=a_day())
    assert stopped.outcome is Outcome.DAY_LIMIT_REACHED
    read = await mail_auth.messaging.recent(RecentMessages(space=mail_auth.space, limit=1))
    assert (read.sent_today, read.day_limit) == (MAX_A_DAY, MAX_A_DAY)
    assert len(channel(mail_auth).carried) == MAX_A_DAY


async def test_shadow_mode_does_not_run_the_days_limit_down(mail_auth: MailAuth) -> None:
    mail_auth.channel_settings[0] = on(shadow=True)
    for _ in range(3):
        await say(mail_auth, covers=a_day())
    read = await mail_auth.messaging.recent(RecentMessages(space=mail_auth.space))
    assert read.sent_today == 0


async def test_nothing_anybody_wrote_reaches_the_message(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    mail_auth.channel_settings[0] = on()
    mail_auth.gmail.deliver(
        "m1",
        days_old=0,
        sender="recruiter@example.com",
        subject="Your application to Initech",
        body="We would like to talk.",
    )
    await sync(mail_auth, box)
    said = await say(mail_auth, covers=a_day())
    for leaked in ("recruiter@example.com", "Initech", "We would like to talk"):
        assert leaked not in said.text
    assert "Mail of" in said.text


async def test_the_brief_goes_through_the_spaces_own_workflow(
    harness: Harness, mail_auth: MailAuth
) -> None:
    mail_auth.channel_settings[0] = on()
    runs = TemporalRuns(harness.client, harness.space)
    covers = a_day()
    said = await runs.send_brief(SendBrief(space=mail_auth.space, covers=covers))
    assert said.outcome is Outcome.SENT
    read = await runs.what_was_said(RecentMessages(space=mail_auth.space, limit=1))
    assert read.lines[0].covers == covers


@pytest.fixture
async def clean_schedules(harness: Harness) -> AsyncIterator[Harness]:
    """A harness whose namespace is left without a brief schedule.

    The namespace outlives one test, and another test lists every schedule in it and
    compares the list exactly. A schedule one of these tests made must not outlive it,
    however the test ended.
    """
    try:
        yield harness
    finally:
        with suppress(RPCError):
            await harness.client.get_schedule_handle(BRIEF_SCHEDULE).delete()


async def test_a_space_whose_channel_is_off_has_no_morning_schedule(
    clean_schedules: Harness, mail_auth: MailAuth
) -> None:
    harness = clean_schedules
    changes = await set_up_brief_schedule(
        harness.client, mail_auth.space, lambda: mail_auth.channel_settings[0]
    )
    assert changes is not None
    assert changes.created == []
    # A schedule another test just deleted can still be listed for a moment.
    listed = await schedules_settle(harness.client, lambda ids: BRIEF_SCHEDULE not in ids)
    assert BRIEF_SCHEDULE not in listed


async def test_switching_the_channel_on_gives_the_space_its_morning_schedule(
    clean_schedules: Harness, mail_auth: MailAuth
) -> None:
    harness = clean_schedules
    mail_auth.channel_settings[0] = on()
    changes = await set_up_brief_schedule(
        harness.client, mail_auth.space, lambda: mail_auth.channel_settings[0]
    )
    assert changes is not None
    assert changes.created == [BRIEF_SCHEDULE]
    found = await harness.client.get_schedule_handle(BRIEF_SCHEDULE).describe()
    # A machine that wakes at nine still says the brief of eight.
    assert found.schedule.policy.catchup_window == timedelta(hours=4)
    calendar = found.schedule.spec.calendars[0]
    assert (calendar.hour[0].start, calendar.minute[0].start) == (8, 0)
    # And switching it off again takes the schedule away.
    mail_auth.channel_settings[0] = Messaging()
    off = await set_up_brief_schedule(
        harness.client, mail_auth.space, lambda: mail_auth.channel_settings[0]
    )
    assert off is not None
    assert off.removed == [BRIEF_SCHEDULE]


async def test_a_message_of_another_space_is_refused(mail_auth: MailAuth) -> None:
    other = Space.SYNAPTION if mail_auth.space is Space.PERSONAL else Space.PERSONAL
    with pytest.raises(ValueError, match="that space's worker"):
        await mail_auth.messaging.send_brief(SendBrief(space=other))
    with pytest.raises(ValueError, match="that space's worker"):
        await mail_auth.messaging.recent(RecentMessages(space=other))

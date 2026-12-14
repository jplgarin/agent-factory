"""The owner's digest and the record of shadow mode (SPEC 5.2, PLAN M5b-4), read from a
database the real triage wrote into, with the mailboxes and the models played by fakes."""

from datetime import UTC, datetime, timedelta

import pytest
from temporalio.exceptions import ApplicationError

from apps.gateway.runs import TemporalRuns
from apps.shared.space_config import ConfigFileError
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.mail_digest_messages import (
    Attention,
    DigestRequest,
    MailDigest,
    ReplyState,
    ShadowRequest,
)
from apps.worker.mail_sync import MailSyncActivities
from apps.worker.mail_triage import MailTriageActivities
from apps.worker.mail_triage_messages import TriageMailbox, TriageOutcome
from core.domain.agent import AgentSpec
from core.domain.mail import Mailbox, MailProviderKind
from core.domain.space import Space
from core.mail.digest import digest_window
from integrations.mail.tools import ApplyLabelsInput, CreateDraftInput
from tests.db import seeds
from tests.db.workflows.conftest import Harness, MailAuth
from tests.db.workflows.test_mail_drafting import TEXT, WRITER, wrote
from tests.db.workflows.test_mail_triage import SORTER, said, sync, triage
from tests.fixtures import gmail_fake


@pytest.fixture
def specs() -> tuple[AgentSpec, ...]:
    return (SORTER, WRITER)


@pytest.fixture
async def box(mail_auth: MailAuth) -> str:
    mailbox_id = mail_auth.add_mailbox()
    await mail_auth.authorise(mailbox_id)
    mail_auth.change(mailbox_id, triage=True)
    return mailbox_id


def of(digest: MailDigest, box: str) -> dict[str, list[tuple[str | None, int, ReplyState | None]]]:
    """The messages of one mailbox that a digest names, under each heading."""
    return {
        heading: [(m.subject, m.priority, m.reply) for m in lines if m.mailbox_id == box]
        for heading, lines in (
            ("waiting", digest.waiting_for_reply),
            ("urgent", digest.urgent),
            ("owner", digest.for_the_owner),
        )
    }


async def test_the_digest_of_today_says_what_needs_the_owner_and_what_was_filed(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    gmail = mail_auth.gmail
    gmail.deliver("lunch", days_old=1.5, subject="Lunch on Friday?", body="Are you free?")
    gmail.deliver("alert", days_old=1.4, subject="Unusual sign-in", body="Was this you?")
    gmail.deliver("offers", days_old=1.3, subject="This week", body="Offers.")
    gmail.deliver("odd", days_old=1.2, subject="Hm", body="?")
    await sync(mail_auth, box)
    harness.llm.script(
        SORTER,
        said(),
        said(category="important", priority=5, needs_reply=False),
        said(category="newsletters", priority=1, needs_reply=False),
        said(confidence=0.2),
    )
    harness.llm.script(WRITER, wrote())
    result = await triage(harness, box)
    assert (result.sorted, result.review, result.drafted, result.acted) == (3, 1, 1, 3)

    today = DigestRequest(space=harness.space, until_now=True)
    digest = await mail_auth.digest.digest(today)
    assert of(digest, box) == {
        "waiting": [("Lunch on Friday?", 3, ReplyState.RECORDED)],
        "urgent": [("Unusual sign-in", 5, None)],
        "owner": [("Hm", 3, None)],
    }
    (mailbox,) = [m for m in digest.mailboxes if m.mailbox_id == box]
    assert (mailbox.sorting, mailbox.shadow, mailbox.attention) == (True, True, None)
    # The counts are the space's, so other tests' mail is in them too.
    assert digest.sorted_into["newsletters"] >= 1
    assert digest.recorded["archive"] >= 1
    assert digest.recorded["apply_labels"] >= 3
    assert digest.configured is True
    since, until = digest_window(datetime.now(UTC), until_now=True)
    assert (digest.since, abs(digest.until - until) < timedelta(minutes=1)) == (since, True)

    # What was sorted on an earlier day is not in today's.
    await harness.conn.execute(
        "UPDATE mail_triage SET asked_at = now() - interval '2 days'"
        " WHERE mailbox_id = $1 AND provider_id = 'alert'",
        box,
    )
    assert of(await mail_auth.digest.digest(today), box)["urgent"] == []
    digest = digest.model_copy(update={"urgent": ()})

    # The last whole day does not hold what was sorted just now.
    yesterday = await mail_auth.digest.digest(DigestRequest(space=harness.space))
    assert of(yesterday, box) == {"waiting": [], "urgent": [], "owner": []}
    assert yesterday.until == since
    # Asked for tomorrow, it does.
    tomorrow = MailDigestActivities(
        space=harness.space,
        engine=harness.engine,
        sync=mail_auth.sync,
        now=lambda: datetime.now(UTC) + timedelta(days=1),
    )
    whole = await tomorrow.digest(DigestRequest(space=harness.space))
    assert of(whole, box)["waiting"] == [("Lunch on Friday?", 3, ReplyState.RECORDED)]
    # By then the mailbox has not been synced for a day, and the digest says so.
    (stale,) = [m for m in whole.mailboxes if m.mailbox_id == box]
    assert stale.attention is Attention.SYNC_STALE

    # The owner asks through the gateway, in his own space.
    runs = TemporalRuns(harness.client, harness.space)
    asked = await runs.mail_digest(today)
    assert of(asked, box) == of(digest, box)
    other = next(space for space in Space if space is not harness.space)
    with pytest.raises(ValueError, match="space"):
        await runs.mail_digest(DigestRequest(space=other))


async def test_the_digest_says_when_the_days_sorting_is_used_up_and_what_waits(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    """A flood of mail uses up the day's sorting, and what comes after it is not sorted
    that day. The digest says so, and how many messages are waiting as they came."""
    gmail = mail_auth.gmail
    for n in range(5):
        gmail.deliver(f"m{n}", days_old=1 + n / 100, body="Hello.")
    # Not what sorting takes: too old, already out of the inbox, the owner's own.
    gmail.deliver("old", days_old=5, body="Hello.")
    gmail.deliver("filed", days_old=1, body="Hello.")
    gmail.deliver("mine", days_old=1, labels=("INBOX", "SENT"), body="Hello.")
    await sync(mail_auth, box)
    await harness.conn.execute(
        "UPDATE mail_messages SET in_inbox = false WHERE mailbox_id = $1 AND provider_id = 'filed'",
        box,
    )
    # Another mailbox of the space holds the same mail, and is counted for itself.
    other = mail_auth.add_mailbox()
    await mail_auth.authorise(other)
    mail_auth.change(other, triage=True)
    await sync(mail_auth, other)

    def digests(max_per_day: int) -> MailDigestActivities:
        return MailDigestActivities(
            space=harness.space,
            engine=harness.engine,
            sync=mail_auth.sync,
            max_per_day=max_per_day,
            now=lambda: gmail_fake.NOW,
        )

    async def of_box(max_per_day: int) -> tuple[bool, int]:
        made = await digests(max_per_day).digest(DigestRequest(space=harness.space))
        (mailbox,) = [m for m in made.mailboxes if m.mailbox_id == box]
        return mailbox.day_limit_reached, mailbox.unsorted

    # Nothing sorted yet: five wait, and the day has room.
    assert await of_box(2) == (False, 5)
    harness.llm.script(SORTER, said(needs_reply=False), said(needs_reply=False))
    sorting = MailTriageActivities(
        space=harness.space,
        engine=harness.engine,
        reach=mail_auth.reach(),
        max_per_day=2,
        now=lambda: gmail_fake.NOW,
    )
    wanted = TriageMailbox(space=harness.space, mailbox_id=box, max_messages=10)
    assert len((await sorting.pending(wanted)).items) == 2
    assert (await sorting.pending(wanted)).outcome is TriageOutcome.DAILY_LIMIT
    # The day's two are used up. Three wait, untouched.
    assert await of_box(2) == (True, 3)
    assert await of_box(3) == (False, 3)
    # What was sorted more than a day ago is no part of today's.
    await harness.conn.execute(
        "UPDATE mail_triage SET asked_at = $2 WHERE mailbox_id = $1 AND provider_id = 'm4'",
        box,
        gmail_fake.NOW - timedelta(days=2),
    )
    assert await of_box(2) == (False, 3)
    # A mailbox that is not sorted has nothing waiting to be sorted.
    mail_auth.change(box, triage=False)
    assert await of_box(2) == (False, 0)


async def test_a_reply_in_the_mailbox_and_a_mailbox_that_needs_the_owner_are_named_as_that(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    mail_auth.set_shadow(box, False)
    mail_auth.gmail.deliver("lunch", subject="Lunch on Friday?", body="Are you free?")
    await sync(mail_auth, box)
    harness.llm.script(SORTER, said())
    harness.llm.script(WRITER, wrote())
    assert (await triage(harness, box)).drafted == 1
    never = mail_auth.add_mailbox()
    icloud = mail_auth.add_mailbox(MailProviderKind.ICLOUD)
    digest = await mail_auth.digest.digest(DigestRequest(space=harness.space, until_now=True))
    assert of(digest, box)["waiting"] == [("Lunch on Friday?", 3, ReplyState.IN_MAILBOX)]
    assert digest.done["apply_labels"] >= 1
    needing = {m.mailbox_id: (m.sorting, m.shadow, m.attention) for m in digest.mailboxes}
    assert needing[box] == (True, False, None)
    assert needing[never] == (False, True, Attention.NOT_AUTHORISED)
    assert needing[icloud] == (False, True, Attention.NEVER_SYNCED)


async def test_a_worker_that_cannot_read_its_mailboxes_says_so_in_the_digest(
    harness: Harness, mail_auth: MailAuth
) -> None:
    def unreadable() -> list[Mailbox]:
        raise ConfigFileError("spaces/personal/mailboxes.yaml: not valid YAML")

    blind = MailSyncActivities(
        space=harness.space,
        engine=harness.engine,
        mailboxes=unreadable,
        access=mail_auth.access,
        http=mail_auth.gmail_http,
        imap=mail_auth.reached,
    )
    activities = MailDigestActivities(space=harness.space, engine=harness.engine, sync=blind)
    digest = await activities.digest(DigestRequest(space=harness.space, until_now=True))
    assert (digest.configured, digest.mailboxes) == (False, ())


async def test_the_record_of_shadow_mode_shows_each_change_and_each_drafted_text(
    harness: Harness, mail_auth: MailAuth, box: str
) -> None:
    gmail = mail_auth.gmail
    gmail.deliver("lunch", days_old=1.5, subject="Lunch on Friday?", body="Are you free?")
    gmail.deliver("offers", days_old=1.3, subject="This week", body="Offers.")
    await sync(mail_auth, box)
    harness.llm.script(SORTER, said(), said(category="newsletters", priority=1, needs_reply=False))
    harness.llm.script(WRITER, wrote())
    await triage(harness, box)
    # A change somebody asked a tool for is on the same record.
    await mail_auth.tools.apply_labels(
        ApplyLabelsInput(mailbox_id=box, message_id="offers", labels=("AF/travel",))
    )
    record = await mail_auth.digest.shadow(ShadowRequest(space=harness.space, limit=100))
    mine = {line.subject: line for line in record.lines if line.mailbox_id == box}
    assert set(mine) == {"Lunch on Friday?", "This week"}
    lunch, offers = mine["Lunch on Friday?"], mine["This week"]
    assert (lunch.actions, lunch.labels, lunch.drafts) == (
        ("apply_labels",),
        ("AF/personal",),
        (TEXT,),
    )
    assert sorted(offers.actions) == ["apply_labels", "archive"]
    assert sorted(offers.labels) == ["AF/newsletters", "AF/travel"]
    assert offers.drafts == ()
    assert lunch.sender == 'sam@example.com (name shown: "Sam Sender")'
    assert lunch.received_at is not None
    # The latest first, and no more than was asked for.
    assert next(line.subject for line in record.lines if line.mailbox_id == box) == "This week"
    assert (
        len((await mail_auth.digest.shadow(ShadowRequest(space=harness.space, limit=1))).lines) == 1
    )

    # What was done in a mailbox is not on the record of what was only recorded.
    mail_auth.set_shadow(box, False)
    gmail.deliver("live", subject="Done for real", body="Hello.")
    await sync(mail_auth, box)
    await mail_auth.tools.apply_labels(
        ApplyLabelsInput(mailbox_id=box, message_id="live", labels=("AF/travel",))
    )
    await mail_auth.tools.create_draft(
        CreateDraftInput(mailbox_id=box, message_id="live", body="A real draft.")
    )
    again = await mail_auth.digest.shadow(ShadowRequest(space=harness.space, limit=100))
    assert "Done for real" not in [line.subject for line in again.lines]

    runs = TemporalRuns(harness.client, harness.space)
    asked = await runs.mail_shadow(ShadowRequest(space=harness.space, limit=100))
    assert [line for line in asked.lines if line.mailbox_id == box] == [
        line for line in again.lines if line.mailbox_id == box
    ]
    other = next(space for space in Space if space is not harness.space)
    with pytest.raises(ValueError, match="space"):
        await runs.mail_shadow(ShadowRequest(space=other))


async def test_a_message_the_copy_no_longer_holds_is_still_on_the_shadow_record(
    harness: Harness, mail_auth: MailAuth
) -> None:
    box = mail_auth.add_mailbox()
    await seeds.mail_message(harness.conn, harness.space, box, "m1")
    await mail_auth.tools.create_draft(
        CreateDraftInput(mailbox_id=box, message_id="m1", body="Kept for a while.")
    )
    # Retention has deleted the draft's text, and nothing knows the message.
    await harness.conn.execute(
        "INSERT INTO mail_actions (space, mailbox_id, provider_id, action, labels, shadow, last_at)"
        " VALUES ($1, $2, 'unknown', 'archive', '{}', true, now())",
        harness.space.value,
        box,
    )
    record = await mail_auth.digest.shadow(ShadowRequest(space=harness.space, limit=100))
    mine = [line for line in record.lines if line.mailbox_id == box]
    assert [(line.sender, line.actions, line.drafts) for line in mine] == [
        (None, ("archive",), ()),
        ('sam@example.com (name shown: "Sam Sender")', (), ("Kept for a while.",)),
    ]


async def test_the_digest_and_the_shadow_record_are_read_by_the_own_spaces_worker_only(
    harness: Harness, mail_auth: MailAuth
) -> None:
    other = next(space for space in Space if space is not harness.space)
    for ask in (
        mail_auth.digest.digest(DigestRequest(space=other)),
        mail_auth.digest.shadow(ShadowRequest(space=other)),
    ):
        with pytest.raises(ApplicationError, match="wrong_space"):
            await ask

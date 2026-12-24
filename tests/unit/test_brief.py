from datetime import UTC, date, datetime
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.shared.messaging import Messaging
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.mail_digest_messages import (
    Attention,
    DigestLine,
    DigestMailbox,
    DigestRequest,
    MailDigest,
)
from apps.worker.messaging import MessagingActivities, attention_lines, brief_of
from apps.worker.messaging_messages import SendBrief
from core.domain.space import Space
from core.messaging.models import MAX_ATTENTION_LINES, MAX_MAIL_LINES, MailLine

DAY = date(2026, 12, 21)
SINCE = datetime(2026, 12, 21, 7, tzinfo=UTC)
UNTIL = datetime(2026, 12, 22, 7, tzinfo=UTC)


def line(**changes: object) -> DigestLine:
    fields: dict[str, object] = {
        "mailbox_id": "personal_gmail",
        "category": "work",
        "priority": 3,
        "summary": "a sender's words about something",
    }
    return DigestLine.model_validate(fields | changes)


def digest(**changes: object) -> MailDigest:
    fields: dict[str, object] = {"space": Space.PERSONAL, "since": SINCE, "until": UNTIL}
    return MailDigest.model_validate(fields | changes)


def mailbox(**changes: object) -> DigestMailbox:
    fields: dict[str, object] = {"mailbox_id": "personal_gmail", "sorting": True, "shadow": False}
    return DigestMailbox.model_validate(fields | changes)


def test_a_brief_counts_what_the_day_did() -> None:
    brief = brief_of(
        digest(
            sorted_into={"work": 8, "newsletter": 4},
            waiting_for_reply=(line(), line()),
            urgent=(line(priority=5),),
        ),
        DAY,
    )
    assert (brief.day, brief.sorted_today) == (DAY, 12)
    assert (brief.waiting_for_reply, brief.urgent) == (2, 1)


def test_a_brief_says_how_many_of_each_kind_the_most_first() -> None:
    sorted_into = {"finance": 2, "newsletters": 35, "recruiters": 9, "bookings_travel": 2}
    brief = brief_of(digest(sorted_into=sorted_into), DAY)
    assert [(one.kind, one.count) for one in brief.kinds] == [
        ("newsletters", 35),
        ("jobs", 9),
        ("travel", 2),
        ("finance", 2),
    ]


def test_who_wrote_is_said_only_if_the_owner_asked_for_it() -> None:
    needs_him = digest(
        urgent=(
            line(who="Acme Talent", who_site="hiring.example", category="recruiters"),
            line(who_site="bank.example", category="finance", received_at=SINCE),
        ),
        waiting_for_reply=(line(who="Alex", who_site="mail.example", category="personal"),),
    )
    counts = brief_of(needs_him, DAY)
    assert (counts.urgent, counts.urgent_from, counts.waiting_from) == (2, (), ())
    named = brief_of(needs_him, DAY, senders=True)
    assert named.urgent_from == (
        MailLine(name="Acme Talent", site="hiring.example", kind="jobs"),
        MailLine(site="bank.example", kind="finance", at="07:00"),
    )
    assert named.waiting_from == (MailLine(name="Alex", site="mail.example", kind="personal"),)


@pytest.mark.parametrize("senders", [False, True])
async def test_the_owners_file_is_what_decides_whether_a_sender_is_named(senders: bool) -> None:
    class Digests:
        async def digest(self, request: DigestRequest) -> MailDigest:
            return digest(urgent=(line(who="Acme Talent", who_site="hiring.example"),))

    says = MessagingActivities(
        space=Space.PERSONAL,
        engine=cast(AsyncEngine, None),
        digests=cast(MailDigestActivities, Digests()),
        channels={},
        messaging=lambda: Messaging(senders=senders),
    )
    # Looking at it writes nothing down, so there is no database here.
    shown = await says.send_brief(SendBrief(space=Space.PERSONAL, dry_run=True))
    assert ("Acme Talent (hiring.example)" in shown.text) is senders
    assert "Urgent 1." in shown.text


def test_the_hour_is_the_owners_and_only_the_first_few_are_named() -> None:
    summer = datetime(2026, 7, 1, 22, 30, tzinfo=UTC)
    many = tuple(line(who_site="a.example", received_at=summer) for _ in range(20))
    brief = brief_of(digest(urgent=many), DAY, senders=True)
    assert (brief.urgent, len(brief.urgent_from)) == (20, MAX_MAIL_LINES)
    assert brief.urgent_from[0].at == "23:30"


@pytest.mark.parametrize("senders", [False, True])
def test_nothing_anybody_wrote_reaches_the_brief(senders: bool) -> None:
    # The sender's line, the subject and the model's summary are in the digest and must not
    # be in a message that leaves the owner's machine for a provider's.
    written = brief_of(
        digest(
            waiting_for_reply=(line(sender="someone@example.com", subject="a subject"),),
            urgent=(line(sender="someone@example.com", subject="a subject"),),
            for_the_owner=(line(summary="a model's words"),),
            mailboxes=(mailbox(),),
        ),
        DAY,
        senders=senders,
    ).model_dump_json()
    for leaked in ("someone@example.com", "a subject", "a model's words", "a sender's words"):
        assert leaked not in written


def test_a_mailbox_that_needs_the_owner_is_named_with_what_is_wrong() -> None:
    carried, left_out = attention_lines(
        digest(mailboxes=(mailbox(attention=Attention.NEEDS_AUTHORISING),))
    )
    assert carried == ("personal_gmail: needs authorising",)
    assert left_out == 0


def test_sorting_that_stopped_and_mail_nobody_sorted_are_said() -> None:
    stopped = attention_lines(digest(mailboxes=(mailbox(day_limit_reached=True),)))[0]
    assert stopped == ("personal_gmail: sorting stopped for today",)
    waiting = attention_lines(digest(mailboxes=(mailbox(unsorted=7),)))[0]
    assert waiting == ("personal_gmail: 7 not sorted yet",)


def test_a_mailbox_that_needs_him_says_that_and_not_the_rest() -> None:
    # Being asked to authorise it again is why nothing was sorted, so saying both would
    # be saying one thing twice.
    carried = attention_lines(
        digest(
            mailboxes=(mailbox(attention=Attention.SYNC_STALE, day_limit_reached=True, unsorted=9),)
        )
    )[0]
    assert carried == ("personal_gmail: sync stale",)


def test_verdicts_left_for_the_owner_are_counted_and_not_quoted() -> None:
    carried = attention_lines(digest(for_the_owner=(line(), line(), line())))[0]
    assert carried == ("not sure how to sort: 3",)


def test_a_mailboxes_file_that_cannot_be_read_is_the_first_thing_said() -> None:
    carried = attention_lines(digest(configured=False, for_the_owner=(line(),)))[0]
    assert carried[0] == "the mailboxes file cannot be read"


def test_a_quiet_day_needs_nothing_from_him() -> None:
    assert attention_lines(digest(mailboxes=(mailbox(),))) == ((), 0)


def test_more_than_a_message_carries_is_counted_rather_than_cut_away() -> None:
    many = digest(
        mailboxes=tuple(
            mailbox(mailbox_id=f"box_{n}", attention=Attention.NEVER_SYNCED) for n in range(9)
        )
    )
    carried, left_out = attention_lines(many)
    assert len(carried) == MAX_ATTENTION_LINES
    assert left_out == 9 - MAX_ATTENTION_LINES
    brief = brief_of(many, DAY)
    assert brief.attention_left_out == left_out


@pytest.mark.parametrize("attention", list(Attention))
def test_every_reason_a_mailbox_needs_him_reads_as_words(attention: Attention) -> None:
    (said,) = attention_lines(digest(mailboxes=(mailbox(attention=attention),)))[0]
    assert "_" not in said.split(": ", 1)[1]

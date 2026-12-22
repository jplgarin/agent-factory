from datetime import UTC, date, datetime

import pytest

from apps.worker.mail_digest_messages import Attention, DigestLine, DigestMailbox, MailDigest
from apps.worker.messaging import attention_lines, brief_of
from core.domain.space import Space
from core.messaging.models import MAX_ATTENTION_LINES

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


def test_nothing_anybody_wrote_reaches_the_brief() -> None:
    # The sender, the subject and the model's summary are in the digest and must not be
    # in a message that leaves the owner's machine for a provider's.
    written = brief_of(
        digest(
            waiting_for_reply=(line(sender="someone@example.com", subject="a subject"),),
            for_the_owner=(line(summary="a model's words"),),
            mailboxes=(mailbox(),),
        ),
        DAY,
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
    assert waiting == ("personal_gmail: 7 not sorted",)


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
    assert carried == ("3 verdicts left for you",)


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

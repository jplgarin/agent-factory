"""The owner's daily digest of his mail (SPEC 5.2, PLAN M5b-4): the day it covers, what
makes a mailbox need him, and how a day's record is laid out. Pure code."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from apps.worker.mail_digest import Backlog, attention, build_digest
from apps.worker.mail_digest_messages import MAX_DIGEST_LINES, Attention, ReplyState
from apps.worker.mail_messages import MailboxState
from core.domain.mail import MailProviderKind
from core.domain.space import Space
from core.mail.digest import digest_window
from core.mail.triage import TriageState, Verdict
from db.triage import TriageRecord

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SINCE, UNTIL = datetime(2026, 12, 9, 7, 0, tzinfo=UTC), datetime(2026, 12, 10, 7, 0, tzinfo=UTC)
KEY = "ab" * 32


def utc(*when: int) -> datetime:
    return datetime(*when, tzinfo=UTC)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize(
    ("now", "since", "until"),
    [
        # After seven: the day that ended this morning.
        (utc(2026, 12, 10, 12, 0), utc(2026, 12, 9, 7, 0), utc(2026, 12, 10, 7, 0)),
        (utc(2026, 12, 10, 7, 0), utc(2026, 12, 9, 7, 0), utc(2026, 12, 10, 7, 0)),
        # Before seven: the one that ended yesterday morning.
        (utc(2026, 12, 10, 6, 59), utc(2026, 12, 8, 7, 0), utc(2026, 12, 9, 7, 0)),
        # In summer London is an hour ahead: seven there is six in UTC.
        (utc(2026, 7, 1, 6, 30), utc(2026, 6, 30, 6, 0), utc(2026, 7, 1, 6, 0)),
        (utc(2026, 7, 1, 5, 59), utc(2026, 6, 29, 6, 0), utc(2026, 6, 30, 6, 0)),
        # The day the clocks go forward is 23 hours long, the one they go back 25.
        (utc(2026, 3, 29, 12, 0), utc(2026, 3, 28, 7, 0), utc(2026, 3, 29, 6, 0)),
        (utc(2026, 10, 25, 12, 0), utc(2026, 10, 24, 6, 0), utc(2026, 10, 25, 7, 0)),
    ],
)
def test_a_digest_covers_the_last_whole_day_from_seven_to_seven_in_london(
    now: datetime, since: datetime, until: datetime
) -> None:
    assert digest_window(now) == (since, until)


def test_a_digest_of_today_runs_from_this_morning_until_now() -> None:
    assert digest_window(NOW, until_now=True) == (utc(2026, 12, 10, 7, 0), NOW)
    early = utc(2026, 12, 10, 3, 0)
    assert digest_window(early, until_now=True) == (utc(2026, 12, 9, 7, 0), early)
    # The same moment, said in another zone, is the same day.
    elsewhere = NOW.astimezone(datetime(2026, 1, 1).astimezone().tzinfo)
    assert digest_window(elsewhere) == digest_window(NOW)
    with pytest.raises(ValueError, match="zone"):
        digest_window(datetime(2026, 12, 10, 12, 0))


def test_the_day_is_a_day_on_the_owners_clock_wherever_that_is() -> None:
    """Eight in the morning in Tokyo is still the evening before in UTC. The day that
    ended an hour ago there is the one the digest covers."""
    now = utc(2026, 12, 9, 23, 0)
    assert digest_window(now, zone="Asia/Tokyo") == (
        utc(2026, 12, 8, 22, 0),
        utc(2026, 12, 9, 22, 0),
    )
    assert digest_window(now, zone="Asia/Tokyo", hour=9) == (
        utc(2026, 12, 8, 0, 0),
        utc(2026, 12, 9, 0, 0),
    )


def state(**changes: Any) -> MailboxState:
    fields: dict[str, Any] = {
        "mailbox_id": "personal_gmail",
        "provider": MailProviderKind.GMAIL,
        "authorised": True,
        "needs_authorisation": False,
        "last_ok_at": NOW - timedelta(minutes=5),
        "triage": True,
    }
    return MailboxState.model_validate(fields | changes)


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({}, None),
        ({"last_ok_at": NOW - timedelta(days=1)}, None),
        ({"last_ok_at": NOW - timedelta(days=1, seconds=1)}, Attention.SYNC_STALE),
        ({"last_ok_at": None}, Attention.NEVER_SYNCED),
        ({"needs_authorisation": True}, Attention.NEEDS_AUTHORISING),
        ({"needs_authorisation": True, "provider": "icloud"}, Attention.REFUSED),
        ({"authorised": False}, Attention.NOT_AUTHORISED),
        ({"authorised": False, "provider": "icloud"}, Attention.NOT_GIVEN),
        # What only the owner can put right is named before what may pass by itself.
        ({"needs_authorisation": True, "last_ok_at": None}, Attention.NEEDS_AUTHORISING),
    ],
)
def test_a_mailbox_needs_the_owner_when_only_he_can_put_it_right(
    changes: dict[str, Any], why: Attention | None
) -> None:
    assert attention(state(**changes), NOW) is why


def record(name: str, state: TriageState = TriageState.SORTED, **changes: Any) -> TriageRecord:
    verdict: dict[str, Any] = {
        "category": "personal",
        "priority": 3,
        "needs_reply": False,
        "summary": f"About {name}.",
        "confidence": 0.9,
    }
    known = {key: changes.pop(key) for key in list(changes) if key in verdict}
    fields: dict[str, Any] = {
        "mailbox_id": "personal_gmail",
        "provider_id": name,
        "state": state,
        "attempts": 1,
        "reason": None,
        "verdict": Verdict.model_validate(verdict | known),
        "asked_at": SINCE + timedelta(hours=1),
        "decided_at": SINCE + timedelta(hours=1),
        "sender": "Sam Sender <sam@example.com>",
        "subject": name,
        "received_at": SINCE + timedelta(minutes=30),
    }
    return TriageRecord(**(fields | changes))


def test_what_needs_the_owner_comes_first_and_the_rest_is_counted() -> None:
    found = [
        record("lunch", needs_reply=True, priority=3, draft_state="drafted", draft_key=KEY),
        record("contract", needs_reply=True, priority=5, draft_state="asked"),
        record("older", needs_reply=True, priority=5, received_at=SINCE, draft_state="failed"),
        record("fraud alert", priority=4, category="finance"),
        record(
            "offers",
            priority=1,
            category="newsletters",
            actions=("apply_labels", "archive"),
            applied=False,
        ),
        record("receipt", priority=2, category="finance", actions=("apply_labels",), applied=True),
        record("odd", TriageState.REVIEW, reason="low_confidence", needs_reply=True, priority=5),
        record("broken", TriageState.FAILED, verdict=None, reason="llm_authentication"),
        record("broken too", TriageState.FAILED, verdict=None, reason=None),
        record("waiting", TriageState.ASKED, verdict=None),
    ]
    digest = build_digest(Space.PERSONAL, SINCE, UNTIL, found, [state()], now=NOW)
    assert [(m.subject, m.priority, m.reply) for m in digest.waiting_for_reply] == [
        ("older", 5, ReplyState.NOT_DRAFTED),
        ("contract", 5, ReplyState.BEING_DRAFTED),
        ("lunch", 3, ReplyState.RECORDED),
    ]
    assert [(m.subject, m.category) for m in digest.urgent] == [("fraud alert", "finance")]
    # A verdict that was not taken is listed apart, and counted nowhere else.
    assert [(m.subject, m.reason) for m in digest.for_the_owner] == [("odd", "low_confidence")]
    assert digest.sorted_into == {"finance": 2, "newsletters": 1, "personal": 3}
    assert digest.not_sorted == {"failed": 1, "llm_authentication": 1}
    assert digest.being_sorted == 1
    assert (digest.done, digest.recorded) == (
        {"apply_labels": 1},
        {"apply_labels": 1, "archive": 1},
    )
    assert (digest.space, digest.since, digest.until, digest.cut) == (
        Space.PERSONAL,
        SINCE,
        UNTIL,
        False,
    )
    (mailbox,) = digest.mailboxes
    assert (mailbox.mailbox_id, mailbox.sorting, mailbox.shadow, mailbox.attention) == (
        "personal_gmail",
        True,
        True,
        None,
    )


def test_a_line_says_who_wrote_in_words_that_may_leave_the_machine() -> None:
    disguised = '"Northbank <service@northbank.example>" <a@evil.example>'
    digest = build_digest(
        Space.PERSONAL,
        SINCE,
        UNTIL,
        [
            record("one", needs_reply=True),
            record("two", needs_reply=True, sender=disguised),
            record("three", needs_reply=True, sender=None),
        ],
        [state()],
        now=NOW,
    )
    said = {line.subject: (line.who, line.who_site) for line in digest.waiting_for_reply}
    assert said == {
        "one": ("Sam Sender", "example.com"),
        "two": ("", "evil.example"),
        "three": ("", ""),
    }


def test_a_reply_a_mailbox_holds_is_told_from_one_that_was_only_recorded() -> None:
    drafted = record("lunch", needs_reply=True, draft_state="drafted", draft_key=KEY)
    held = build_digest(
        Space.PERSONAL, SINCE, UNTIL, [drafted], [], now=NOW, in_mailbox={("personal_gmail", KEY)}
    )
    other = build_digest(
        Space.PERSONAL, SINCE, UNTIL, [drafted], [], now=NOW, in_mailbox={("other_box", KEY)}
    )
    assert held.waiting_for_reply[0].reply is ReplyState.IN_MAILBOX
    assert other.waiting_for_reply[0].reply is ReplyState.RECORDED
    none = build_digest(Space.PERSONAL, SINCE, UNTIL, [record("x", needs_reply=True)], [], now=NOW)
    assert none.waiting_for_reply[0].reply is None


def test_a_digest_names_a_bounded_number_of_messages_and_says_when_there_were_more() -> None:
    many = [record(f"m{n:03}", needs_reply=True) for n in range(MAX_DIGEST_LINES + 1)]
    digest = build_digest(Space.PERSONAL, SINCE, UNTIL, many, [], now=NOW)
    assert (len(digest.waiting_for_reply), digest.cut) == (MAX_DIGEST_LINES, True)
    assert digest.sorted_into == {"personal": MAX_DIGEST_LINES + 1}
    exact = build_digest(Space.PERSONAL, SINCE, UNTIL, many[:-1], [], now=NOW)
    assert (len(exact.waiting_for_reply), exact.cut) == (MAX_DIGEST_LINES, False)
    assert build_digest(Space.PERSONAL, SINCE, UNTIL, [], [], now=NOW, cut=True).cut is True


def test_a_digest_says_where_sorting_stopped_for_the_day_and_how_much_mail_waits() -> None:
    """A flood of mail uses up a day's sorting. Before, only the worker's log said so."""
    flooded, calm = state(mailbox_id="flooded"), state(mailbox_id="calm")
    digest = build_digest(
        Space.PERSONAL,
        SINCE,
        UNTIL,
        [],
        [flooded, calm],
        now=NOW,
        backlog={"flooded": Backlog(day_limit_reached=True, unsorted=412)},
    )
    assert {m.mailbox_id: (m.day_limit_reached, m.unsorted) for m in digest.mailboxes} == {
        "flooded": (True, 412),
        "calm": (False, 0),
    }
    # Neither is a mailbox that needs the owner to put something right.
    assert all(m.attention is None for m in digest.mailboxes)


def test_an_empty_day_is_an_empty_digest_with_its_mailboxes() -> None:
    quiet = state(mailbox_id="quiet", triage=False, shadow=False, last_ok_at=None)
    digest = build_digest(Space.PERSONAL, SINCE, UNTIL, [], [quiet], now=NOW)
    assert (digest.waiting_for_reply, digest.urgent, digest.for_the_owner) == ((), (), ())
    assert (digest.sorted_into, digest.not_sorted, digest.done, digest.recorded) == ({}, {}, {}, {})
    (mailbox,) = digest.mailboxes
    assert (mailbox.sorting, mailbox.shadow, mailbox.attention) == (
        False,
        False,
        Attention.NEVER_SYNCED,
    )

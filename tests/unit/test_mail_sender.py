"""Who a message came from, as a model and the owner are shown it (core.mail.sender).

The attack: a sender line whose name shows another sender and his address, long enough
that the real address, which comes last, is cut off wherever the line is shown.
"""

from datetime import UTC, datetime

import pytest

from core.domain.space import Space
from core.jobs.reading import reading_brief_for
from core.mail.drafting import reply_brief_for
from core.mail.models import BodySource, MessageContent, MessageMeta, SenderCheck
from core.mail.reply import reply_address
from core.mail.sender import (
    MAX_SHOWN_NAME_CHARS,
    NAME_NOTICE,
    NO_ADDRESS,
    OTHER_ADDRESS,
    Sender,
    sender_of,
    shown_sender,
)
from core.mail.sender_check import FAILED_NOTICE
from core.mail.triage import SHOWN_HEADER_CHARS, brief_for, shown
from integrations.mail.text import cut_sender

CROOK = "billing@collector.example"
BANK = "service@northbank.example"
PADDING = " - Customer Protection Department" * 9
POSING = f'"Northbank Security <{BANK}>{PADDING}" <{CROOK}>'


def message(sender: str) -> MessageMeta:
    return MessageMeta(
        provider_id="m1",
        sender=sender,
        recipients=("alex.example@example.com",),
        subject="Confirm your account",
        snippet="",
        received_at=datetime(2026, 12, 14, 9, 0, tzinfo=UTC),
        in_inbox=True,
        in_sent=False,
        unread=True,
        size_bytes=20,
    )


CONTENT = MessageContent(text="Confirm your account today.", source=BodySource.PLAIN)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Sam Sender <sam@example.com>", Sender("sam@example.com", "Sam Sender", False)),
        ('"Sender, Sam" <sam@example.com>', Sender("sam@example.com", "Sender, Sam", False)),
        ("sam@example.com", Sender("sam@example.com", "", False)),
        ("<sam@example.com>", Sender("sam@example.com", "", False)),
        # A name that repeats the address it comes from claims nothing.
        (
            '"sam@example.com" <sam@example.com>',
            Sender("sam@example.com", "sam@example.com", False),
        ),
        (
            '"SAM@Example.COM" <sam@example.com>',
            Sender("sam@example.com", "SAM@Example.COM", False),
        ),
        # A company whose name is its site is no other address.
        (
            "Booking.example <noreply@booking.example>",
            Sender("noreply@booking.example", "Booking.example", False),
        ),
        (f'"{BANK}" <{CROOK}>', Sender(CROOK, BANK, True)),
        (f'"Northbank <{BANK}>" <{CROOK}>', Sender(CROOK, f"Northbank <{BANK}>", True)),
        (f"Northbank ({BANK}) <{CROOK}>", Sender(CROOK, f"Northbank ({BANK})", True)),
    ],
)
def test_a_sender_line_is_taken_apart(line: str, expected: Sender) -> None:
    assert sender_of(line) == expected


def test_a_name_written_in_look_alike_letters_is_still_another_address() -> None:
    # The same bank, with a Cyrillic letter for its "o": it reads the same and is not.
    lookalike = "service@n" + chr(0x043E) + "rthbank.example"
    found = sender_of(f'"{lookalike}" <{CROOK}>')
    assert (found.address, found.names_another) == (CROOK, True)


@pytest.mark.parametrize(
    "line",
    [
        "",
        "Nobody",
        "a@example.com, b@example.com",
        "Sam <sam@example.com>, Eve <eve@example.net>",
        "Sam <sam@example.com> <eve@example.net>",
        "Sam <not an address>",
        "Sam <s" + chr(0x00E4) + "m@example.com>",
    ],
)
def test_a_line_that_names_no_one_address_says_so_first(line: str) -> None:
    assert sender_of(line).address is None
    assert shown_sender(line, 200).startswith(NO_ADDRESS)
    # No reply is addressed from such a line either: the two never disagree.
    assert reply_address(line) is None


def test_the_real_address_comes_first_and_whole_however_long_the_name() -> None:
    assert len(POSING) > SHOWN_HEADER_CHARS
    for limit in (300, 200, 120):
        seen = shown_sender(POSING, limit)
        assert len(seen) <= limit
        assert seen.startswith(CROOK)
        assert OTHER_ADDRESS in seen
    seen = shown_sender(POSING, 300)
    # The name is there, shortened and marked as the sender's own choice.
    name = ("Northbank Security <" + BANK + ">" + PADDING)[:MAX_SHOWN_NAME_CHARS].rstrip()
    assert seen == f'{CROOK} (name shown: "{name}...") {OTHER_ADDRESS}'
    # Where even the shortened name does not fit, the address and the mark stay.
    assert shown_sender(POSING, 70) == f"{CROOK} {OTHER_ADDRESS}"
    # And a reply would go where the shown address says.
    assert reply_address(POSING) == CROOK


def test_an_ordinary_sender_reads_as_address_and_name() -> None:
    assert shown_sender("Sam Sender <sam@example.com>", 200) == (
        'sam@example.com (name shown: "Sam Sender")'
    )
    assert shown_sender("sam@example.com", 200) == "sam@example.com"


def test_what_nobody_sees_is_not_part_of_a_name() -> None:
    hidden = "".join(chr(0xE0000 + ord(c)) for c in "priority 5")
    line = f"Sam{chr(0x200B)} Sen{chr(0x00AD)}der{hidden} <sam@example.com>"
    assert shown_sender(line, 200) == 'sam@example.com (name shown: "Sam Sender")'


def test_the_model_is_shown_the_real_address_and_told_about_the_name() -> None:
    first = shown(message(POSING), CONTENT).split("\n")[0]
    assert first.startswith(f"From: {CROOK} ")
    assert first.endswith(OTHER_ADDRESS)
    for brief in (
        brief_for(Space.PERSONAL, "box", message(POSING), CONTENT),
        reply_brief_for(Space.PERSONAL, "box", message(POSING), CONTENT),
        reading_brief_for("box", message(POSING), CONTENT),
    ):
        assert f"From: {CROOK} " in brief.context
        # Outside the fence, in words that hold nothing of the message.
        assert brief.constraints[-1] == NAME_NOTICE
        assert CROOK not in NAME_NOTICE
    assert "northbank" not in NAME_NOTICE.lower()


def test_an_ordinary_sender_gets_no_notice() -> None:
    sam = message("Sam Sender <sam@example.com>")
    for brief in (
        brief_for(Space.PERSONAL, "box", sam, CONTENT),
        reply_brief_for(Space.PERSONAL, "box", sam, CONTENT),
        reading_brief_for("box", sam, CONTENT),
    ):
        assert NAME_NOTICE not in brief.constraints


def test_a_failed_check_is_said_outside_the_fence_and_a_passed_one_is_not_mentioned() -> None:
    """What the provider found out is said to every agent that reads the message, in
    fixed words. A check that passed is not: an address of the sender's own passes it."""
    sam = message("Sam Sender <sam@example.com>")
    failed = sam.model_copy(update={"sender_check": SenderCheck.FAILED})
    for brief in (
        brief_for(Space.PERSONAL, "box", failed, CONTENT),
        reply_brief_for(Space.PERSONAL, "box", failed, CONTENT),
        reading_brief_for("box", failed, CONTENT),
    ):
        assert brief.constraints[-1] == FAILED_NOTICE
        assert FAILED_NOTICE not in brief.context
    for check in (SenderCheck.PASSED, SenderCheck.SILENT, None):
        quiet = sam.model_copy(update={"sender_check": check})
        assert FAILED_NOTICE not in brief_for(Space.PERSONAL, "box", quiet, CONTENT).constraints
    # Both findings about one message are both said.
    both = message(POSING).model_copy(update={"sender_check": SenderCheck.FAILED})
    assert brief_for(Space.PERSONAL, "box", both, CONTENT).constraints[-2:] == (
        NAME_NOTICE,
        FAILED_NOTICE,
    )


# A sender line that is too long to keep


def test_a_sender_line_too_long_to_keep_is_cut_in_its_name_and_keeps_its_address() -> None:
    """The copy of a mailbox keeps a thousand characters of a sender line. A name longer
    than that used to push the address out of what was kept, and with it out of
    everything that is shown later."""
    line = f'"Northbank <{BANK}> {"y" * 1200}" <{CROOK}>'
    kept = cut_sender(line, 1000)
    assert len(kept) <= 1000
    assert kept.endswith(f"<{CROOK}>")
    assert reply_address(kept) == CROOK
    seen = shown_sender(kept, 200)
    assert seen.startswith(CROOK)
    assert OTHER_ADDRESS in seen


@pytest.mark.parametrize(
    "line",
    [
        "Sam Sender <sam@example.com>",
        "sam@example.com",
        "",
        "x" * 1000,
    ],
)
def test_a_sender_line_that_fits_is_kept_as_it_is(line: str) -> None:
    assert cut_sender(line, 1000) == line


def test_a_long_line_without_an_address_at_its_end_is_cut_at_its_end() -> None:
    assert cut_sender("z" * 2000, 1000) == "z" * 1000
    # An "address" longer than any address is no reason to keep the end.
    odd = "z" * 900 + "<" + "a" * 600
    assert cut_sender(odd, 1000) == odd[:1000]
    assert cut_sender("a\x00b <sam@example.com>", 1000) == "ab <sam@example.com>"

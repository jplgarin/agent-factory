"""A reply to a message, put together by code (SPEC 5.1, 5.2). A model gives the text and
nothing else: who the reply goes to, what it is called and which message it answers come
from the message that is answered, and nothing a sender wrote into that message can add a
recipient or a header. Every message is synthetic."""

import re
from datetime import UTC, datetime
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import SMTP, default
from typing import Any

import pytest
from pydantic import ValidationError

from core.domain.space import Space
from core.mail.models import MessageMeta
from core.mail.reply import (
    ANSWERS,
    GONE,
    MAX_DRAFT_CHARS,
    MAX_REPLY_SUBJECT_CHARS,
    NOT_PLAIN_TEXT,
    NOT_TEXT,
    OTHER_HEADERS,
    RECIPIENT,
    SENDER,
    SUBJECT,
    TEXT,
    UNREADABLE,
    ReplyDraft,
    as_message,
    build_reply,
    difference,
    draft_key,
    reply_address,
    reply_subject,
    says_the_same,
    seal,
)

ALL_DIFFERENCES = {GONE, NOT_PLAIN_TEXT, OTHER_HEADERS, RECIPIENT, SENDER, SUBJECT, ANSWERS}
ALL_DIFFERENCES |= {TEXT, UNREADABLE}
OWNER = "alex.example@example.com"
BOX = "personal_gmail"
EVE = "eve@example.net"
# Line ends that are not ASCII. A mail program may break a line at them.
LINE_SEPARATOR, PARAGRAPH_SEPARATOR = chr(0x2028), chr(0x2029)


def received(**changed: Any) -> MessageMeta:
    """A message the mailbox was sent."""
    message: dict[str, Any] = {
        "provider_id": "m1",
        "thread_id": "thread1",
        "message_id": "<CAF=abc123@mail.example>",
        "sender": "Sam Sender <sam@example.com>",
        "recipients": (OWNER,),
        "subject": "Lunch on Friday?",
        "snippet": "Are you free on Friday?",
        "received_at": datetime(2026, 12, 7, 12, 0, tzinfo=UTC),
        "labels": ("INBOX",),
        "in_inbox": True,
        "in_sent": False,
        "unread": True,
        "size_bytes": 4096,
    }
    return MessageMeta(**(message | changed))


def reply_to(original: MessageMeta, body: str = "Friday works for me.") -> ReplyDraft:
    reply = build_reply(
        space=Space.PERSONAL, mailbox_id=BOX, owner=OWNER, original=original, body=body
    )
    assert reply is not None
    return reply


def read(reply: ReplyDraft) -> EmailMessage:
    """The reply as a mail program reads what a provider is handed."""
    message = message_from_bytes(as_message(reply), policy=default)
    assert isinstance(message, EmailMessage)
    return message


def text_in(message: EmailMessage) -> str:
    content = message.get_content()
    assert isinstance(content, str)
    return content.replace("\r\n", "\n")


def lines_of(reply: ReplyDraft) -> list[bytes]:
    return as_message(reply).split(b"\r\n")


# Who it goes to, what it is called, what it answers


def test_a_reply_goes_to_the_sender_under_the_subject_of_the_message_it_answers() -> None:
    reply = reply_to(received())
    assert (reply.sender, reply.to, reply.subject) == (
        OWNER,
        "sam@example.com",
        "Re: Lunch on Friday?",
    )
    assert (reply.in_reply_to, reply.thread_id) == ("<CAF=abc123@mail.example>", "thread1")
    assert reply.body == "Friday works for me."
    # Its own Message-ID carries the beginning of its key and the owner's domain.
    assert reply.message_id == f"<af.{reply.key[:32]}@example.com>"
    assert re.fullmatch(r"[0-9a-f]{64}", reply.key)


def test_the_message_handed_to_a_provider_has_these_headers_and_no_other() -> None:
    reply = reply_to(received())
    message = read(reply)
    assert message.keys() == [
        "From",
        "To",
        "Subject",
        "Message-ID",
        "In-Reply-To",
        "References",
        "Content-Type",
        "Content-Transfer-Encoding",
        "MIME-Version",
    ]
    assert (str(message["From"]), str(message["To"])) == (OWNER, "sam@example.com")
    assert str(message["Subject"]) == "Re: Lunch on Friday?"
    assert str(message["Message-ID"]) == reply.message_id
    assert str(message["In-Reply-To"]) == str(message["References"]) == reply.in_reply_to
    assert message.get_content_type() == "text/plain"
    assert text_in(message) == "Friday works for me.\n"
    # No copy to anybody, and no date: the provider gives it one when it is sent.
    for absent in ("Cc", "Bcc", "Reply-To", "Date", "Sender"):
        assert absent not in message


@pytest.mark.parametrize(
    ("sender", "address"),
    [
        ("Sam Sender <sam@example.com>", "sam@example.com"),
        ("sam@example.com", "sam@example.com"),
        (" sam@example.com ", "sam@example.com"),
        ('"Sender, Sam" <sam@example.com>', "sam@example.com"),
        ("=?utf-8?q?Sam?= <sam@example.com>", "sam@example.com"),
        ("<sam@example.com>", "sam@example.com"),
        ("Sam Sender<sam@example.com>", "sam@example.com"),
        ('"Sam Sender" <sam@example.com> (work)', "sam@example.com"),
        ('"Sam \\"The Man\\" Sender" <sam@example.com>', "sam@example.com"),
        # A long line that was folded over two.
        ('"Sam Sender"\r\n <sam@example.com>', "sam@example.com"),
        # A name that looks like an address is a name, and so is a comment.
        (f'"{EVE}" <sam@example.com>', "sam@example.com"),
        (f'"Sam <{EVE}>" <sam@example.com>', "sam@example.com"),
        (f"{EVE} <sam@example.com>", "sam@example.com"),
        (f"sam@example.com ({EVE})", "sam@example.com"),
        (f"Sam (work, {EVE}) <sam@example.com>", "sam@example.com"),
        # More than one address, however it is written, is none.
        (f"sam@example.com, {EVE}", None),
        (f"Sam <sam@example.com>, {EVE}", None),
        (f"sam@example.com;{EVE}", None),
        (f"sam@example.com {EVE}", None),
        (f"<sam@example.com> <{EVE}>", None),
        (f"Sam <{EVE}> <sam@example.com>", None),
        (f"friends: sam@example.com, {EVE};", None),
        ("friends: sam@example.com;", None),
        ("Sender, Sam <sam@example.com>", None),
        ("<sam@example.com>,", None),
        ("Sam <sam@example.com> and more", None),
        # A line that does not end as it began.
        ('Sam "unclosed <sam@example.com>', None),
        ("Sam (unclosed <sam@example.com>", None),
        ("Sam <sam@example.com> (unclosed", None),
        ("Sam <sam@example.com", None),
        ("Sam sam@example.com>", None),
        # A line end or anything else that is not part of an address.
        (f"sam@example.com\r\nBcc: {EVE}", None),
        (f"sam@example.com\n,{EVE}", None),
        (f"sam@example.com\x00{EVE}", None),
        ("Sam \x00<sam@example.com>", None),
        ("Sam \x1b[2J<sam@example.com>", None),
        # No address, or none this system writes to.
        ("", None),
        ("Sam Sender", None),
        ("sam@localhost", None),
        ("sam@ex\u00e4mple.com", None),
        ("s\u00e4m@example.com", None),
        ("sam@example.com" + ".a" * 9, None),
        ("s" * 65 + "@example.com", None),
    ],
)
def test_a_reply_is_written_to_the_one_address_a_message_came_from(
    sender: str, address: str | None
) -> None:
    assert reply_address(sender) == address
    reply = build_reply(
        space=Space.PERSONAL,
        mailbox_id=BOX,
        owner=OWNER,
        original=received(sender=sender),
        body="Friday works for me.",
    )
    if address is None:
        assert reply is None
        return
    assert reply is not None
    message = read(reply)
    assert message.get_all("To") == [address]
    assert EVE not in as_message(reply).decode("ascii")


@pytest.mark.parametrize(
    ("subject", "called"),
    [
        ("Lunch on Friday?", "Re: Lunch on Friday?"),
        ("Re: Lunch on Friday?", "Re: Lunch on Friday?"),
        ("RE: Lunch", "RE: Lunch"),
        ("re : Lunch", "re : Lunch"),
        ("Re:Lunch", "Re:Lunch"),
        ("\tRe: Lunch", "Re: Lunch"),
        # A word that only begins like one.
        ("Reminder", "Re: Reminder"),
        ("AW: Lunch", "Re: AW: Lunch"),
        ("", "Re:"),
        ("  spaced   out ", "Re: spaced out"),
        ("Men\u00fa del d\u00eda", "Re: Men\u00fa del d\u00eda"),
        # Whatever would end the line is a space.
        (f"Lunch\r\nBcc: {EVE}", f"Re: Lunch Bcc: {EVE}"),
        (f"Lunch\nBcc: {EVE}", f"Re: Lunch Bcc: {EVE}"),
        (f"Lunch\rBcc: {EVE}", f"Re: Lunch Bcc: {EVE}"),
        (f"Lunch{LINE_SEPARATOR}Bcc: {EVE}", f"Re: Lunch Bcc: {EVE}"),
        (f"Lunch{PARAGRAPH_SEPARATOR}Bcc: {EVE}", f"Re: Lunch Bcc: {EVE}"),
        (f"Lunch\u0085Bcc: {EVE}", f"Re: Lunch Bcc: {EVE}"),
        (f"Lunch\x0b\x0c\x00\x1f\x7fBcc: {EVE}", f"Re: Lunch Bcc: {EVE}"),
    ],
)
def test_the_subject_is_the_one_of_the_message_on_one_line(subject: str, called: str) -> None:
    assert reply_subject(subject) == called
    message = read(reply_to(received(subject=subject)))
    assert str(message["Subject"]) == called
    # Nothing a sender wrote into a subject became a header of its own.
    assert "Bcc" not in message
    assert message.get_all("To") == ["sam@example.com"]


def test_a_long_subject_is_cut_and_still_one_header() -> None:
    reply = reply_to(received(subject="word " * 199 + "last"))
    assert len(reply.subject) <= MAX_REPLY_SUBJECT_CHARS
    assert reply.subject.startswith("Re: word word")
    assert not reply.subject.endswith(" ")
    assert str(read(reply)["Subject"]) == reply.subject


LONG_ID = "<" + "DB9PR08MB1234" * 8 + "@DB9PR08MB1234.eurprd08.prod.mail.example>"


@pytest.mark.parametrize(
    "message_id",
    [
        "<CAF=abc123@mail.example>",
        "<a@b>",
        "<1.2.3@host.example>",
        "<a!#$%&'*+/=?^_`{|}~-z@b!#$%&'*+/=?^_`{|}~-y>",
        "<.a..b.@.c..d.>",
        # Longer than a header line usually is. Written as free text it would be broken
        # into encoded words, and name no message any more.
        LONG_ID,
        "<" + "a" * 400 + "@" + "b" * 400 + ">",
        # It only looks like an encoded word.
        "<=?utf-8?q?x?=@=?utf-8?b?eA==?=>",
    ],
)
def test_the_message_that_is_answered_is_named_exactly_as_it_names_itself(
    message_id: str,
) -> None:
    reply = reply_to(received(message_id=message_id))
    assert (reply.in_reply_to, reply.thread_id) == (message_id, "thread1")
    lines = lines_of(reply)
    assert b"In-Reply-To: " + message_id.encode() in lines
    assert b"References: " + message_id.encode() in lines
    # A line a mail server takes (RFC 5322: at most 998 characters).
    assert max(len(line) for line in lines) <= 998


@pytest.mark.parametrize("character", "ABCZabcz019!#$%&'*+/=?^_`{|}~.-")
def test_every_character_a_plain_message_id_may_hold_is_written_as_it_is(character: str) -> None:
    for shape in ("<a{0}b@c{0}d.example>", "<{0}a@b{0}>", "<{0}{0}@{0}{0}>"):
        message_id = shape.format(character)
        lines = lines_of(reply_to(received(message_id=message_id)))
        assert b"In-Reply-To: " + message_id.encode() in lines, message_id
        assert b"References: " + message_id.encode() in lines, message_id


@pytest.mark.parametrize(
    "message_id",
    [
        None,
        "",
        "CAF=abc123@mail.example",
        "<abc>",
        "<a@b@c>",
        "<a b@c>",
        "<a@b> <c@d>",
        "<a@[192.0.2.1]>",
        '<"quoted"@mail.example>',
        "<a:b@c>",
        "<a,b@c>",
        "<a;b@c>",
        "<a\\b@c>",
        "<a(b)@c>",
        "<a<b@c>",
        "<a@b>>",
        f"<a@b>\r\nBcc: {EVE}",
        f"<a@b>\nBcc: {EVE}",
        "<a\u00e4@b>",
        "<" + "a" * 401 + "@b>",
        "<a@" + "b" * 401 + ">",
    ],
)
def test_a_message_id_of_another_kind_is_not_written_and_the_reply_stands_alone(
    message_id: str | None,
) -> None:
    reply = reply_to(received(message_id=message_id))
    # Without the message it answers, a reply joins no thread either.
    assert (reply.in_reply_to, reply.thread_id) == (None, None)
    message = read(reply)
    assert "In-Reply-To" not in message
    assert "References" not in message
    assert "Bcc" not in message
    assert (str(message["To"]), str(message["Subject"])) == (
        "sam@example.com",
        "Re: Lunch on Friday?",
    )


@pytest.mark.parametrize("message_id", ["<a@b@c>", "<a:b;c,d@e>", "<a(b)@c>"])
def test_a_reply_that_would_name_another_message_is_handed_to_nobody(message_id: str) -> None:
    """The two headers that name a message are written by the standard library, in a way
    it does not promise. What it wrote is read back, and a reply that does not name
    exactly the message it answers is not turned into bytes at all."""
    # Past the checks of the model, as only code that goes out of its way can.
    reply = reply_to(received()).model_copy(update={"in_reply_to": message_id})
    with pytest.raises((ValueError, IndexError)):
        as_message(reply)


@pytest.mark.parametrize(
    "unusable",
    [
        {"to": f"sam@example.com, {EVE}"},
        {"to": f"sam@example.com\r\nBcc: {EVE}"},
        {"to": "Sam Sender <sam@example.com>"},
        {"sender": f"alex@example.com\nBcc: {EVE}"},
        {"sender": "alex@ex\u00e4mple.com"},
        {"subject": f"Lunch\r\nBcc: {EVE}"},
        {"subject": "x" * (MAX_REPLY_SUBJECT_CHARS + 1)},
        {"message_id": f"<a@b>\r\nBcc: {EVE}"},
        {"message_id": "a@b"},
        {"in_reply_to": f"<a@b>\r\nBcc: {EVE}"},
        {"in_reply_to": "<a@b> <c@d>"},
        {"thread_id": "t" * 201},
        {"body": ""},
        {"body": "x" * (MAX_DRAFT_CHARS + 1)},
        {"key": "short"},
        {"cc": EVE},
    ],
)
def test_a_reply_cannot_be_built_with_what_is_not_a_header(unusable: dict[str, str]) -> None:
    reply = reply_to(received())
    with pytest.raises(ValidationError):
        ReplyDraft(**(reply.model_dump() | unusable))


def test_a_mailbox_whose_own_address_is_not_plain_writes_no_reply() -> None:
    for owner in ("alex@ex\u00e4mple.com", f"alex@example.com\nBcc: {EVE}", "Alex <a@example.com>"):
        with pytest.raises(ValueError, match="own address"):
            build_reply(
                space=Space.PERSONAL, mailbox_id=BOX, owner=owner, original=received(), body="Fine."
            )


def test_spaces_around_a_message_id_are_not_part_of_it() -> None:
    assert reply_to(received(message_id="  <a@b>\t")).in_reply_to == "<a@b>"


def test_a_message_without_a_thread_is_answered_without_one() -> None:
    reply = reply_to(received(thread_id=None))
    assert (reply.in_reply_to, reply.thread_id) == ("<CAF=abc123@mail.example>", None)


# The text


@pytest.mark.parametrize(
    "body",
    [
        "Friday works for me.",
        "Two lines.\nAnd a second one.\n\nAnd a paragraph.",
        "Con e\u00f1e y acentos: ma\u00f1ana a las 13:00. "
        + LINE_SEPARATOR
        + " \u65e5\u672c\u8a9e",
        # Lines that look like headers, or like the end of a message, are text.
        f"To: {EVE}\nBcc: {EVE}\n\nSubject: another\n.\nFrom here on",
        "x" * 2000 + "\n" + "A long line, and a short one.",
        "ends with empty lines\n\n",
        "\ttabs\tstay",
    ],
)
def test_the_text_arrives_as_it_was_written(body: str) -> None:
    reply = reply_to(received(), body)
    message = read(reply)
    assert text_in(message).rstrip("\n") == body.rstrip("\n")
    assert message.get_all("To") == ["sam@example.com"]
    assert "Bcc" not in message
    assert max(len(line) for line in lines_of(reply)) <= 998


def test_line_ends_are_written_one_way_so_the_same_text_is_the_same_draft() -> None:
    unix = reply_to(received(), "One.\nTwo.\nThree.")
    windows = reply_to(received(), "One.\r\nTwo.\r\nThree.")
    old_mac = reply_to(received(), "One.\rTwo.\rThree.")
    assert unix == windows == old_mac
    assert unix.body == "One.\nTwo.\nThree."


def test_a_reply_that_was_built_is_not_changed() -> None:
    reply = reply_to(received())
    with pytest.raises(ValidationError):
        reply.to = EVE


def test_what_is_not_text_is_told_from_text() -> None:
    for character in "\x00\x01\x08\x0b\x0c\x0e\x1b\x1f\x7f":
        assert NOT_TEXT.search(f"a{character}b") is not None, repr(character)
    assert NOT_TEXT.search("a line\n\tand another\r\nwith \u00f1 and " + LINE_SEPARATOR) is None


# What makes a draft this draft


def test_the_same_text_in_answer_to_the_same_message_is_the_same_draft() -> None:
    first, again = reply_to(received()), reply_to(received(unread=False, labels=()))
    assert (first.key, first.message_id) == (again.key, again.message_id)
    assert first.key == draft_key(Space.PERSONAL, BOX, "m1", "Friday works for me.")


def test_another_text_message_mailbox_or_space_is_another_draft() -> None:
    same = (Space.PERSONAL, BOX, "m1", "Friday works for me.")
    others = [
        (Space.SYNAPTION, BOX, "m1", "Friday works for me."),
        (Space.PERSONAL, "personal_icloud", "m1", "Friday works for me."),
        (Space.PERSONAL, BOX, "m2", "Friday works for me."),
        (Space.PERSONAL, BOX, "m1", "Friday works for me"),
        # The same characters, divided differently between the parts.
        (Space.PERSONAL, BOX + "m", "1", "Friday works for me."),
        (Space.PERSONAL, BOX, "m1F", "riday works for me."),
    ]
    keys = {draft_key(*parts) for parts in [same, *others]}
    assert len(keys) == len(others) + 1
    assert reply_to(received(), "Friday works for me").message_id != reply_to(received()).message_id


def test_the_mailbox_a_draft_is_for_is_named_in_its_message_id_by_its_domain_only() -> None:
    reply = build_reply(
        space=Space.PERSONAL,
        mailbox_id="personal_icloud",
        owner="alex.example@mail.example.org",
        original=received(),
        body="Friday works for me.",
    )
    assert reply is not None
    assert reply.message_id == f"<af.{reply.key[:32]}@mail.example.org>"
    assert "alex.example" not in reply.message_id


# The seal: one word for everything of a reply that its recipient gets


def test_the_same_reply_has_the_same_seal() -> None:
    assert seal(reply_to(received())) == seal(reply_to(received()))
    assert re.fullmatch(r"[0-9a-f]{64}", seal(reply_to(received())))


@pytest.mark.parametrize(
    "changed",
    [
        {"to": EVE},
        {"sender": "other@example.com"},
        {"subject": "Re: Lunch on Saturday?"},
        {"body": "Saturday works for me."},
        {"in_reply_to": "<another@mail.example>"},
        {"in_reply_to": None},
        {"message_id": "<af.another@example.com>"},
        {"key": "0" * 64},
    ],
)
def test_a_reply_that_differs_in_anything_a_recipient_gets_has_another_seal(
    changed: dict[str, Any],
) -> None:
    reply = reply_to(received())
    other = ReplyDraft.model_validate(reply.model_dump() | changed)
    assert seal(other) != seal(reply)


def test_a_seal_tells_apart_fields_that_only_together_read_the_same() -> None:
    """Each part goes in with its length. Without that, a reply that answers a message
    would read the same as one that answers none and begins its text with that name."""
    answered = "<CAF=abc123@mail.example>"
    reply = reply_to(received(), "Friday works for me.")
    assert reply.in_reply_to == answered
    moved = ReplyDraft.model_validate(
        reply.model_dump() | {"in_reply_to": None, "body": answered + reply.body}
    )
    assert (reply.in_reply_to or "") + reply.body == (moved.in_reply_to or "") + moved.body
    assert seal(moved) != seal(reply)


# Whether a message a mailbox holds is still the reply as it was written


def kept(reply: ReplyDraft, **headers: str | None) -> bytes:
    """The reply as a mailbox holds it, with headers changed, added or taken out the way
    somebody does in a mail program."""
    message = read(reply)
    for name, value in headers.items():
        header = name.replace("_", "-")
        del message[header]
        if value is not None:
            message[header] = value
    return message.as_bytes()


def test_a_draft_that_was_not_touched_is_the_reply() -> None:
    reply = reply_to(received())
    assert says_the_same(as_message(reply), reply)
    assert says_the_same(as_message(reply, date=datetime(2026, 12, 8, tzinfo=UTC)), reply)


def test_what_a_mailbox_does_to_a_draft_by_itself_leaves_it_the_reply() -> None:
    reply = reply_to(received(), "Friday works.\nSee you then.")
    # Gmail gives a draft a Message-ID of its own, and may put the owner's name to the
    # address. A mail server ends a line with two characters.
    held = kept(
        reply,
        Message_ID="<CAsynthetic1@mail.example>",
        From=f"Alex Example <{OWNER.upper()}>",
        To="Sam Sender <sam@example.com>",
    )
    assert says_the_same(held, reply)
    assert says_the_same(held.replace(b"\r\n", b"\n"), reply)


def test_a_reply_in_another_alphabet_is_still_the_reply() -> None:
    original = received(subject="Caf\u00e9 am Freitag? \u65e5\u672c")
    reply = reply_to(original, "Gr\u00fc\u00dfe, \u3042\u308a\u304c\u3068\u3046")
    assert says_the_same(as_message(reply), reply)


@pytest.mark.parametrize(
    "headers",
    [
        {"To": EVE},
        {"To": f"sam@example.com, {EVE}"},
        {"To": f"sam@example.com; {EVE}"},
        {"To": None},
        {"Cc": EVE},
        {"Bcc": EVE},
        {"Cc": ""},
        {"CC": EVE},
        {"bcc": EVE},
        {"Reply_To": EVE},
        {"Sender": EVE},
        {"Resent_To": EVE},
        {"Resent_Bcc": EVE},
        {"From": EVE},
        {"From": None},
        {"Subject": "Re: Something else"},
        {"Subject": None},
        {"In_Reply_To": "<another@mail.example>"},
        {"In_Reply_To": None},
    ],
)
def test_a_draft_whose_headers_were_changed_is_not_the_reply(
    headers: dict[str, str | None],
) -> None:
    reply = reply_to(received())
    assert not says_the_same(kept(reply, **headers), reply)


def test_a_second_recipient_line_is_not_overlooked() -> None:
    reply = reply_to(received())
    twice = as_message(reply).replace(
        b"To: sam@example.com", b"To: sam@example.com\r\nTo: " + EVE.encode()
    )
    assert b"To: " + EVE.encode() in twice
    assert not says_the_same(twice, reply)


def test_a_draft_that_answers_a_message_is_not_a_reply_that_answers_none() -> None:
    alone = reply_to(received(message_id=None))
    assert alone.in_reply_to is None
    assert says_the_same(as_message(alone), alone)
    assert not says_the_same(kept(alone, In_Reply_To="<another@mail.example>"), alone)


def test_a_draft_with_another_text_is_not_the_reply() -> None:
    reply = reply_to(received())
    other = reply_to(received(), "Friday works for me. And send me the keys.")
    assert not says_the_same(
        as_message(other).replace(other.message_id.encode(), reply.message_id.encode()), reply
    )


def test_a_draft_that_was_given_a_file_or_another_form_is_not_the_reply() -> None:
    reply = reply_to(received())
    with_file = read(reply)
    with_file.add_attachment(b"%PDF-1.7", maintype="application", subtype="pdf", filename="a.pdf")
    assert not says_the_same(with_file.as_bytes(), reply)
    # The same words, said to be a web page: a mail program would show them as one.
    as_page = read(reply)
    as_page.set_content(reply.body, subtype="html")
    assert not says_the_same(as_page.as_bytes(), reply)


@pytest.mark.parametrize(
    "written",
    [
        b"",
        b"not a message at all",
        b"To: sam@example.com\r\n\r\n\xff\xfe",
        b"Content-Type: text/plain; charset=no-such-charset\r\n\r\nFriday works for me.",
    ],
)
def test_what_cannot_be_read_is_not_the_reply(written: bytes) -> None:
    assert not says_the_same(written, reply_to(received()))


def test_a_text_in_a_charset_nobody_knows_is_not_the_reply() -> None:
    reply = reply_to(received())
    odd = as_message(reply).replace(b'charset="utf-8"', b'charset="no-such-charset"')
    assert b"no-such-charset" in odd
    assert not says_the_same(odd, reply)


# What differs, in one word


@pytest.mark.parametrize(
    ("headers", "word"),
    [
        ({"To": EVE}, "recipient"),
        ({"To": f"sam@example.com, {EVE}"}, "recipient"),
        ({"To": None}, "recipient"),
        ({"Cc": EVE}, "other headers"),
        ({"Bcc": EVE}, "other headers"),
        ({"Reply_To": EVE}, "other headers"),
        ({"Resent_To": EVE}, "other headers"),
        ({"From": EVE}, "sender"),
        ({"From": None}, "sender"),
        ({"Subject": "Re: Something else"}, "subject"),
        ({"Subject": None}, "subject"),
        ({"In_Reply_To": "<another@mail.example>"}, "message answered"),
        ({"In_Reply_To": None}, "message answered"),
        # Of several things, the first one found is said.
        ({"Cc": EVE, "To": EVE, "Subject": "Re: Other"}, "other headers"),
        ({"To": EVE, "Subject": "Re: Other"}, "recipient"),
    ],
)
def test_what_differs_about_a_draft_is_said_in_one_fixed_word(
    headers: dict[str, str | None], word: str
) -> None:
    reply = reply_to(received())
    assert difference(kept(reply, **headers), reply) == word
    assert not says_the_same(kept(reply, **headers), reply)


def test_a_draft_that_was_not_touched_differs_in_nothing() -> None:
    reply = reply_to(received())
    assert difference(as_message(reply), reply) is None


def test_another_text_a_file_and_what_cannot_be_read_each_have_their_word() -> None:
    reply = reply_to(received())
    other = read(reply)
    other.set_content("Friday works for me. And send me the keys.")
    assert difference(other.as_bytes(), reply) == "text"
    with_file = read(reply)
    with_file.add_attachment(b"%PDF-1.7", maintype="application", subtype="pdf", filename="a.pdf")
    assert difference(with_file.as_bytes(), reply) == "not plain text"
    as_page = read(reply)
    as_page.set_content(reply.body, subtype="html")
    assert difference(as_page.as_bytes(), reply) == "not plain text"
    odd = as_message(reply).replace(b'charset="utf-8"', b'charset="no-such-charset"')
    assert difference(odd, reply) == "unreadable"


def test_no_word_for_a_difference_holds_anything_of_the_draft() -> None:
    """The words are said to the owner and written to the log. They are fixed, so nothing
    a draft says can be among them."""
    private = "The door code is 4471"
    reply = reply_to(received())
    for headers in ({"To": f"{private} <{EVE}>"}, {"Subject": private}, {"Cc": private}):
        word = difference(kept(reply, **headers), reply)
        assert word in ALL_DIFFERENCES
        assert private not in str(word)
    assert {
        "gone",
        "not plain text",
        "other headers",
        "recipient",
        "sender",
        "subject",
        "message answered",
        "text",
        "unreadable",
    } == ALL_DIFFERENCES


# A Message-ID of any length (found on the real mailbox, 2026-12-10)

# As long as the ones Gmail gives its messages. With the name of the header before it, it
# no longer fits on one line of 78 characters, and the library folds the header.
GMAIL_LONG = "<CA" + "x" * 51 + "@mail.example>"


def test_a_message_id_that_makes_the_header_fold_is_still_named_exactly() -> None:
    assert len(GMAIL_LONG) == 68
    reply = reply_to(received(message_id=GMAIL_LONG))
    assert reply.in_reply_to == GMAIL_LONG
    written = as_message(reply)
    # Folded: the ID stands on a line of its own, after a space.
    assert b"In-Reply-To:\r\n " + GMAIL_LONG.encode() + b"\r\n" in written
    assert b"References:\r\n " + GMAIL_LONG.encode() + b"\r\n" in written
    # And read back the way a mail server reads it, it is the ID and nothing else.
    message = read(reply)
    assert str(message["In-Reply-To"]).strip() == GMAIL_LONG
    assert str(message["References"]).strip() == GMAIL_LONG
    assert says_the_same(written, reply)
    assert difference(written, reply) is None


def test_a_message_id_of_every_length_is_written_and_read_back_as_it_is() -> None:
    """The first reply to a real message from Gmail was refused: its ID was of a length
    no test had, between the ones that fit on the header's line and the ones too long to
    fit on any. So every length is tried, with and without a date."""
    sent_at = datetime(2026, 12, 10, 21, 0, tzinfo=UTC)
    for length in range(5, 400):
        for host in ("@m.example", "@mail.gmail.example"):
            room = length - len("<>") - len(host)
            if room < 1:
                continue
            message_id = f"<{'x' * room}{host}>"
            reply = reply_to(received(message_id=message_id))
            assert reply.in_reply_to == message_id, length
            for date in (None, sent_at):
                written = as_message(reply, date=date)
                message = message_from_bytes(written, policy=default)
                assert str(message["In-Reply-To"]).strip() == message_id, length
                assert str(message["References"]).strip() == message_id, length
                assert says_the_same(written, reply), length
                # No line longer than a mail server has to take (RFC 5322, 2.1.1).
                assert max(len(line) for line in written.split(b"\r\n")) <= 998, length


def test_a_line_of_the_text_that_reads_like_the_header_does_not_stand_in_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the library ever wrote the header another way, the reply must not go out. The
    text of a reply is a model's, and it could hold the very line that is looked for."""
    as_a_line = f"In-Reply-To: {LONG_ID}\nReferences: {LONG_ID}"
    reply = reply_to(received(message_id=LONG_ID), as_a_line)
    assert as_message(reply)
    # The library without what makes it write a long ID as one: it breaks it into
    # encoded words, which name no message.
    monkeypatch.setattr("core.mail.reply._POLICY", SMTP)
    with pytest.raises(ValueError, match="not written as it is"):
        as_message(reply)
    # A short ID it writes as it is, with or without that.
    assert as_message(reply_to(received(), as_a_line))


def test_a_reply_names_the_message_it_answers_once_in_each_header() -> None:
    reply = reply_to(received(message_id=GMAIL_LONG))
    head = as_message(reply).partition(b"\r\n\r\n")[0].lower()
    assert head.count(b"in-reply-to:") == 1
    assert head.count(b"references:") == 1

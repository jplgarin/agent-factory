"""A reply to a message, put together by code (SPEC 5.1, 5.2).

A model writes the text of a reply and nothing else. Who the reply goes to, what it is
called and which message it answers are taken from the message that is answered. So
nothing a model was talked into can address mail to somebody else, and nothing a sender
wrote into a header can add a recipient or a header of its own.

A reply goes to the address the message came from. A `Reply-To` header is not looked at:
the copy does not hold it, and a reply that goes where the sender's address says is the
harder one to divert.

A sender line is read here, by two patterns, and not by the standard library: what that
makes of an odd line has changed between versions of Python, and a line this does not
understand is simply not answered.
"""

import hashlib
import re
from datetime import datetime
from email import message_from_bytes
from email.errors import MessageError
from email.header import decode_header, make_header
from email.headerregistry import HeaderRegistry, MessageIDHeader
from email.message import EmailMessage
from email.policy import SMTP, EmailPolicy
from email.utils import format_datetime
from typing import Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.domain.space import Space
from core.mail.models import MessageMeta

MAX_DRAFT_CHARS = 10_000
MAX_REPLY_SUBJECT_CHARS = 200
KEY_CHARS = 64
MAX_THREAD_ID_CHARS = 200
# How much of the key a draft's Message-ID carries: 128 bits.
_ID_KEY_CHARS = 32

# One plain address, in ASCII. Stricter than what a mailbox may be configured with.
_ADDRESS = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63}){1,8}"
)
# The two ways a sender line may be written: a name and the address in angle brackets, or
# the address alone. A name may hold quoted text and comments. A comma or a semicolon
# outside of those would begin a second address, and such a line is not understood.
_QUOTED = r'"(?:[^"\\]|\\.)*"'
_COMMENT = r"\([^()]*\)"
_NAMED = re.compile(rf'(?:{_QUOTED}|{_COMMENT}|[^"(),;<>])*<([^<>\s]+)>(?:\s*{_COMMENT})?')
_BARE = re.compile(rf'([^\s"(),;<>]+)(?:\s*{_COMMENT})?')
# A Message-ID of the plain kind (RFC 5322): the characters of a word and dots on both
# sides of one `@`. Nearly every mail program writes these. A message with another kind
# is answered without naming it, and the draft stands alone.
_WORD = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]"
_MESSAGE_ID = re.compile(rf"<{_WORD}{{1,400}}@{_WORD}{{1,400}}>")
# Everything a header must not carry: line ends first of all.
_NOT_IN_A_HEADER = re.compile(r"[\x00-\x1f\x7f\u0085\u2028\u2029]+")
_REPLY_PREFIX = re.compile(r"re\s*:", re.IGNORECASE)
# Not text: everything below a space but a line end and a tab.
NOT_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class ReplyDraft(BaseModel):
    """A reply that is ready to be put into a mailbox's drafts. Only `body` was written by
    a model."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # The same for the same text in answer to the same message, whoever asks and when.
    key: str = Field(pattern=rf"^[0-9a-f]{{{KEY_CHARS}}}$")
    # The mailbox's own address.
    sender: str
    to: str
    subject: str
    body: str = Field(min_length=1, max_length=MAX_DRAFT_CHARS)
    # The draft's own Message-ID. It carries the key, so that a mailbox which keeps it
    # can find the draft again by it. Gmail does not: it gives a draft one of its own.
    message_id: str
    # The Message-ID of the message that is answered, if it has a usable one.
    in_reply_to: str | None = None
    # The provider's thread of that message, where the provider has threads.
    thread_id: str | None = Field(default=None, max_length=MAX_THREAD_ID_CHARS)

    @model_validator(mode="after")
    def _fits_its_headers(self) -> Self:
        """Whoever builds a reply, what becomes a header is of the shape of one."""
        named = [self.message_id, *([self.in_reply_to] if self.in_reply_to is not None else [])]
        if (
            _ADDRESS.fullmatch(self.sender) is None
            or _ADDRESS.fullmatch(self.to) is None
            or any(_MESSAGE_ID.fullmatch(message_id) is None for message_id in named)
            or _NOT_IN_A_HEADER.search(self.subject) is not None
            or len(self.subject) > MAX_REPLY_SUBJECT_CHARS
        ):
            raise ValueError("not a reply a mail server takes")
        return self


def draft_key(space: Space, mailbox_id: str, provider_id: str, body: str) -> str:
    """What makes a draft this draft: the message it answers and its text."""
    digest = hashlib.sha256()
    for part in (space.value, mailbox_id, provider_id, body):
        encoded = part.encode()
        # Each part with its length, so that no two sets of parts read the same.
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def seal(reply: ReplyDraft) -> str:
    """One word for everything of a reply that a recipient gets: who it is from and to,
    what it is called, which message it answers and what it says. The owner approves a
    reply under this word, and only a reply with the same word is sent."""
    digest = hashlib.sha256()
    for part in (
        reply.key,
        reply.sender,
        reply.to,
        reply.subject,
        reply.message_id,
        reply.in_reply_to or "",
        reply.body,
    ):
        encoded = part.encode()
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def reply_address(sender: str) -> str | None:
    """The one address a message came from, or None if its sender line does not hold
    exactly one, written in one of the two usual ways."""
    # A long line is folded over several. Its line ends are spaces.
    line = " ".join(sender.split())
    if _NOT_IN_A_HEADER.search(line) is not None:
        return None
    found = _NAMED.fullmatch(line) or _BARE.fullmatch(line)
    if found is None:
        return None
    address = found[1]
    return address if _ADDRESS.fullmatch(address) else None


def reply_subject(subject: str) -> str:
    """`Re:` and the subject of the message that is answered, on one line."""
    one_line = " ".join(_NOT_IN_A_HEADER.sub(" ", subject).split())
    if _REPLY_PREFIX.match(one_line) is None:
        one_line = f"Re: {one_line}".rstrip()
    return one_line[:MAX_REPLY_SUBJECT_CHARS].rstrip()


def text_of(body: str) -> str:
    """A model's text with its line ends written one way."""
    return body.replace("\r\n", "\n").replace("\r", "\n")


def build_reply(
    *, space: Space, mailbox_id: str, owner: str, original: MessageMeta, body: str
) -> ReplyDraft | None:
    """The reply to `original` with this text, or None if the message has no address a
    reply can go to. `owner` is the mailbox's own address."""
    if _ADDRESS.fullmatch(owner) is None:
        # A matter of the space's configuration, and not of the message.
        raise ValueError("the mailbox's own address is not a plain one")
    to = reply_address(original.sender)
    if to is None:
        return None
    text = text_of(body)
    key = draft_key(space, mailbox_id, original.provider_id, text)
    answered = original.message_id.strip() if original.message_id else ""
    in_reply_to = answered if _MESSAGE_ID.fullmatch(answered) else None
    return ReplyDraft(
        key=key,
        sender=owner,
        to=to,
        subject=reply_subject(original.subject),
        body=text,
        message_id=f"<af.{key[:_ID_KEY_CHARS]}@{owner.rpartition('@')[2]}>",
        in_reply_to=in_reply_to,
        # A thread is joined by naming the message that is answered. Without that the
        # draft stands alone.
        thread_id=original.thread_id if in_reply_to else None,
    )


def _policy() -> "EmailPolicy[EmailMessage]":
    # In quotes: the class takes its parameter in the type stubs only.
    # Python writes a header it does not know as free text, and free text that is too
    # long for one line as encoded words. A long Message-ID written like that names no
    # message any more. These two headers hold a Message-ID and are written as one.
    headers = HeaderRegistry()
    for name in ("in-reply-to", "references"):
        # The registry makes the header's class out of this one and its own base, as it
        # does for `Message-ID` itself. The type stubs ask for the finished class.
        headers.map_to_type(name, MessageIDHeader)  # pyright: ignore[reportArgumentType]
    return SMTP.clone(header_factory=headers)


_POLICY = _policy()
# Where a header that is too long for one line was folded: a line break that a space or
# a tab follows.
_FOLD = re.compile(rb"\r\n(?=[ \t])")


def as_message(reply: ReplyDraft, *, date: datetime | None = None) -> bytes:
    """The reply as a message a mail server takes (RFC 5322). Without `date` it has
    none: Gmail gives a draft its own. A server that keeps a message exactly as it was
    handed over, as an IMAP server does, is given the moment the draft was written."""
    message = EmailMessage(policy=_POLICY)
    message["From"] = reply.sender
    message["To"] = reply.to
    message["Subject"] = reply.subject
    if date is not None:
        message["Date"] = format_datetime(date)
    message["Message-ID"] = reply.message_id
    if reply.in_reply_to is not None:
        message["In-Reply-To"] = reply.in_reply_to
        message["References"] = reply.in_reply_to
    message.set_content(reply.body)
    written = message.as_bytes()
    if reply.in_reply_to is not None:
        # How the standard library writes these two headers is its own business, and
        # this relies on it. A reply that would name another message, or none, is not
        # handed to anybody. So the headers are read back the way a mail server reads
        # them: a header that does not fit on one line is folded, with its value on the
        # next line after a space, and the reader takes the line break out again
        # (RFC 5322, 2.2.3). Read so, each of the two has to be there once, and be the
        # ID and nothing else. Only the headers count: a line of the text that reads
        # like one of them names nothing.
        named = reply.in_reply_to.encode("ascii")
        head = written.partition(b"\r\n\r\n")[0]
        lines = _FOLD.sub(b"", head).split(b"\r\n")
        for name in (b"In-Reply-To:", b"References:"):
            if [line for line in lines if line.startswith(name)] != [name + b" " + named]:
                raise ValueError("a Message-ID that was not written as it is")
    return written


# Headers a reply never carries, and that would add a recipient to it or have its answer
# go somewhere else.
_NEVER_WRITTEN = frozenset({"cc", "bcc", "reply-to", "sender"})


def _one_line(value: str) -> str:
    return " ".join(value.split())


# What can be wrong with a draft a mailbox holds, one word each. None of them holds
# anything out of the draft, so they can be said and logged.
GONE = "gone"
NOT_PLAIN_TEXT = "not plain text"
OTHER_HEADERS = "other headers"
RECIPIENT = "recipient"
SENDER = "sender"
SUBJECT = "subject"
ANSWERS = "message answered"
TEXT = "text"
UNREADABLE = "unreadable"


def difference(written: bytes, reply: ReplyDraft) -> str | None:
    """What about a message, as a mailbox holds it, is not this reply: the first thing
    found, as one fixed word. None if it is still this reply and nothing more: plain
    text, from the mailbox's own address to the one address the reply goes to, with the
    same subject and the same text, in answer to the same message, and with no header
    that names anybody else.

    This is asked before a draft is sent. A draft somebody changed in a mail program,
    gave a second recipient or a file, is not what the owner was shown. Neither is
    anything this cannot read."""
    try:
        message = message_from_bytes(written)
        if message.is_multipart() or message.get_content_type() != "text/plain":
            return NOT_PLAIN_TEXT
        if any(
            name.lower() in _NEVER_WRITTEN or name.lower().startswith("resent-") for name in message
        ):
            # A header of this name, even an empty one, is not something this wrote.
            return OTHER_HEADERS
        to, sender, subject = (
            [str(value) for value in message.get_all(name) or []]
            for name in ("To", "From", "Subject")
        )
        # The addresses are read by this module's own two patterns, as a sender line is:
        # a line that could hold a second address is not understood, and is refused.
        if len(to) != 1 or (reply_address(to[0]) or "").casefold() != reply.to.casefold():
            return RECIPIENT
        if len(sender) != 1 or (
            (reply_address(sender[0]) or "").casefold() != reply.sender.casefold()
        ):
            return SENDER
        if len(subject) != 1 or (
            _one_line(str(make_header(decode_header(subject[0])))) != _one_line(reply.subject)
        ):
            return SUBJECT
        answered = [_one_line(str(value)) for value in message.get_all("In-Reply-To") or []]
        if answered != ([reply.in_reply_to] if reply.in_reply_to is not None else []):
            return ANSWERS
        # One part, read with its transfer encoding undone: that is bytes.
        content = cast(bytes, message.get_payload(decode=True))
        text = content.decode(message.get_content_charset() or "utf-8")
    except (ValueError, LookupError, TypeError, MessageError):
        return UNREADABLE
    # A mail server ends a line with two characters and a text with a line end.
    return None if text_of(text).rstrip("\n") == reply.body.rstrip("\n") else TEXT


def says_the_same(written: bytes, reply: ReplyDraft) -> bool:
    """Whether a message, as a mailbox holds it, is still this reply and nothing more."""
    return difference(written, reply) is None

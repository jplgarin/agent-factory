"""What the system says to its owner, and through what.

The owner is told things: his mail of the day, and in time whatever else a space is asked
to watch. What is said and how it is carried are kept apart on purpose.

A `Brief` is the thing itself, as numbers and short lines. It is not text. Two channels
cannot take the same text: Telegram takes a message written freely, and WhatsApp, outside
the day its owner last wrote, takes an approved template whose holes may not hold a line
break. A brief that was built as a block of text would have to be written again for the
second channel; built as data, each channel renders what it can carry.

Nothing here reaches a provider by itself. The channel is a platform-owned interface and
no agent is given a tool for it: there is no tool to deny, so a run that has read somebody
else's mail cannot write to the owner however it is talked into trying.
"""

from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

# How many short lines about what needs the owner are carried. Beyond this the brief says
# how many were left out, because a message he does not read is worse than a shorter one.
MAX_ATTENTION_LINES = 5
# One of those lines. Long enough for a mailbox and what is wrong with it.
MAX_LINE_CHARS = 120
# How many messages a brief names under each heading. How many more there are is said.
MAX_MAIL_LINES = 6
# How many lines an answer to the owner runs to.
MAX_REPLY_LINES = 30
# How large a file sent to the owner may be. Far under what a channel takes.
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
# What a whole rendered message may run to. Telegram refuses more than 4096 characters.
MAX_MESSAGE_CHARS = 3500


# How many outlets a line of the news names. The rest are counted.
MAX_OUTLETS_NAMED = 5
# How many sites a fact names. How many more there are is said, and they are in the record.
MAX_SITES = 10


class Channel(StrEnum):
    """Where a message to the owner goes."""

    TELEGRAM = "telegram"
    WHATSAPP = "whatsapp"


class Outcome(StrEnum):
    """How an attempt to say something to the owner ended."""

    SENT = "sent"
    # The space is in shadow mode: the message was recorded and carried nowhere.
    SHADOW = "shadow"
    # The channel is not configured for this space: no token, no destination.
    NOT_CONFIGURED = "not_configured"
    # As many messages were sent today as a day allows.
    DAY_LIMIT_REACHED = "day_limit_reached"
    # The provider refused it. The reason is stored next to this word.
    REFUSED = "refused"
    # The provider could not be reached.
    UNREACHABLE = "unreachable"
    # The provider was called and the answer never arrived. Whether it went out is not
    # known, so it is not sent again: see docs/MESSAGING.md.
    OUTCOME_UNKNOWN = "outcome_unknown"


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


ReplyLine = Annotated[str, StringConstraints(min_length=1, max_length=MAX_LINE_CHARS)]


FactDetail = Annotated[str, StringConstraints(min_length=1, max_length=320)]


class Fact(_Model):
    """One thing worth knowing, each sentence of it stated by three independent sources
    (docs/FACTS.md).

    The sentences are what this system's own agent proposed, word for word, before anything
    was looked up. Of what was read on the web there is only the name of each site: no
    title, no quote and no address, so no page can put a word or a link of its own on the
    owner's telephone.
    """

    topic: str = Field(min_length=1, max_length=60)
    claim: str = Field(min_length=1, max_length=320)
    # The sentences that give it depth, those of them that could be checked.
    details: tuple[FactDetail, ...] = Field(default=(), max_length=6)
    sites: tuple[str, ...] = Field(min_length=3, max_length=MAX_SITES)
    sites_left_out: int = Field(default=0, ge=0)


class KindCount(_Model):
    """How many messages of one kind there were, the kind in the system's own word."""

    kind: str = Field(min_length=1, max_length=30)
    count: int = Field(ge=1)


class MailLine(_Model):
    """One message that needs the owner: who wrote, what kind of mail it is, and when.

    Neither its subject nor anything it says. The name is what is left of the one the
    sender chose once only its letters are kept (core/mail/who.py)."""

    name: str = Field(default="", max_length=30)
    # The site of the real address. Empty if the message has no address that can be read.
    site: str = Field(default="", max_length=60)
    kind: str = Field(min_length=1, max_length=30)
    # On the owner's clock.
    at: str = Field(default="", pattern=r"^([0-2][0-9]:[0-5][0-9])?$")


class Brief(_Model):
    """One morning's worth of what the owner's mail did, as data.

    The counts come from the record and not from a model. Who wrote is in here only for
    what is urgent or waits for a reply, and only if the owner's file says so. Then a
    provider that carries this learns that much. It never learns a subject, an address or
    a word of what anything said. That is a decision and not an oversight
    ([docs/MESSAGING.md](../../docs/MESSAGING.md)).
    """

    day: date
    sorted_today: int = Field(ge=0)
    waiting_for_reply: int = Field(ge=0)
    urgent: int = Field(ge=0)
    # What was sorted, by kind, the most first.
    kinds: tuple[KindCount, ...] = Field(default=(), max_length=20)
    # The first of those that are urgent and of those that wait for a reply.
    urgent_from: tuple[MailLine, ...] = Field(default=(), max_length=MAX_MAIL_LINES)
    waiting_from: tuple[MailLine, ...] = Field(default=(), max_length=MAX_MAIL_LINES)
    # What the owner has to do something about, in the system's own words: a mailbox that
    # needs authorising again, sorting that stopped for the day. Never a line of mail.
    attention: tuple[str, ...] = Field(default=(), max_length=MAX_ATTENTION_LINES)
    # How many such lines there were beyond the ones carried.
    attention_left_out: int = Field(default=0, ge=0)


# An address the owner can tap. Which addresses may be one is not decided here
# (core/news/links.py): this only holds it to being a plain one.
Address = Annotated[str, StringConstraints(pattern=r"^https://[!-~]+$", max_length=500)]


class NewsLink(_Model):
    """Where one outlet has a story."""

    outlet: str = Field(min_length=1, max_length=40)
    url: Address


class NewsLine(_Model):
    """One story: an outlet's own headline, the line under it, and who reports it."""

    headline: str = Field(min_length=1, max_length=200)
    summary: str = Field(default="", max_length=240)
    outlets: tuple[str, ...] = Field(min_length=1, max_length=20)
    # Where the headline can be read, and where each outlet has the story, on the outlet's
    # own site. Left out where the feed gave no such address.
    link: Address | None = None
    links: tuple[NewsLink, ...] = Field(default=(), max_length=20)


class NewsSection(_Model):
    name: str = Field(min_length=1, max_length=30)
    lines: tuple[NewsLine, ...] = Field(min_length=1, max_length=4)


class News(_Model):
    """The news of a day from the owner's own outlets (docs/NEWS.md).

    The headlines are the outlets' words and nobody else's: no model wrote or rewrote a
    line of this. Each is one plain line that holds no address, and the names in it are
    the names the owner gave his outlets. The links are beside the words and never in them.
    """

    day: date
    sections: tuple[NewsSection, ...] = Field(min_length=1, max_length=10)
    # How many of the owner's feeds there are, and how many gave nothing this time.
    feeds: int = Field(default=0, ge=0)
    feeds_silent: int = Field(default=0, ge=0)


MarketName = Annotated[str, StringConstraints(min_length=1, max_length=40)]


class MarketLine(_Model):
    """One close: a name, a number and what it did since the close before it."""

    name: MarketName
    value: Decimal = Field(allow_inf_nan=False)
    # How many decimals it is quoted with, and what it is counted in, if that needs saying.
    decimals: int = Field(ge=0, le=6)
    unit: str = Field(default="", max_length=30)
    change_pct: Decimal = Field(allow_inf_nan=False)
    # The day it is the close of. Said on the line when it is not the day of the message.
    day: date


class MarketSection(_Model):
    name: str = Field(min_length=1, max_length=30)
    lines: tuple[MarketLine, ...] = Field(min_length=1, max_length=20)


class MarketOrigin(_Model):
    """Where some of the figures come from and what they are worth, in our own words."""

    says: str = Field(min_length=1, max_length=160)
    names: tuple[MarketName, ...] = Field(min_length=1, max_length=20)


class Markets(_Model):
    """How the markets closed (docs/MARKETS.md).

    Numbers, days, and this system's own words. Nothing in it was written by a model or by
    whoever publishes a figure.
    """

    day: date
    sections: tuple[MarketSection, ...] = Field(min_length=1, max_length=6)
    origins: tuple[MarketOrigin, ...] = Field(min_length=1, max_length=8)
    # What the owner asked for and is not told this time, because it could not be read or
    # did not agree with its check.
    left_out: tuple[MarketName, ...] = Field(default=(), max_length=20)


# What a channel can be asked to carry.
class Reply(_Model):
    """An answer to something the owner wrote: a few lines of the system's own words.

    Nothing he wrote to the bot is repeated in it, so nothing that reached the bot can
    come back out of it as the assistant's own words ([inbound.py](inbound.py)). One
    answer holds lines of his own: the brain's, which he typed at his terminal and which
    passed its rules before they were kept (docs/BRAIN.md)."""

    lines: tuple[ReplyLine, ...] = Field(min_length=1, max_length=MAX_REPLY_LINES)
    # It is carried and its words are not written down: the record keeps that an answer
    # was given, and when. For an answer that says something of his health.
    private: bool = False


class Document(_Model):
    """A file of the owner's own, sent because he asked for it himself, with a few lines
    of the system's own words about it.

    The first thing that leaves through the channel which is not a short text. Whoever
    carries it holds the whole file, so it is sent only if the owner's own file says files
    may be ([docs/CONVERSATION.md](../../docs/CONVERSATION.md)). What is recorded of it is
    its name and its size, never what is in it."""

    lines: tuple[ReplyLine, ...] = Field(min_length=1, max_length=MAX_REPLY_LINES)
    filename: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
    media_type: str = Field(pattern=r"^[a-z]+/[a-z0-9.+-]{1,100}$")
    content: bytes = Field(min_length=1, max_length=MAX_DOCUMENT_BYTES, repr=False)


Message = Brief | Fact | News | Markets | Reply | Document

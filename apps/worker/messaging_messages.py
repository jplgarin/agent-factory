"""What the gateway and the schedules ask about the channel to the owner, and what comes
back (docs/MESSAGING.md).

Nothing in here holds a token. What comes back holds the message as it was built, which
is counts and the system's own words, and never a line of anybody's mail.
"""

from datetime import date

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.domain.space import Space
from core.messaging.models import MAX_MESSAGE_CHARS, Channel, Fact, Markets, News, Outcome

SEND_BRIEF = "messaging.send_brief"
BRIEF_WORKFLOW = "MessagingBriefWorkflow"
SEND_FACT = "messaging.send_fact"
SEND_NEWS = "messaging.send_news"
SEND_MARKETS = "messaging.send_markets"
RECENT_MESSAGES = "messaging.recent"
RECENT_WORKFLOW = "MessagingRecentWorkflow"
# How many past messages the owner is shown at once.
MAX_SHOWN = 30
# How many messages a space may actually send in a day, whatever asks for them. A cap in
# code and not a setting: it is there for the day something goes wrong, and a setting
# would be wrong on that day too.
MAX_A_DAY = 20


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SendBrief(_Message):
    """Say the morning's brief, or show what would be said."""

    space: Space
    # The day the brief is about. The schedule leaves it out and the day that just ended
    # is taken.
    covers: date | None = None
    # Build it and record it without carrying it, whatever the configuration says. What
    # the owner gets when he asks to see the brief rather than to be sent it.
    dry_run: bool = False


class SendFact(_Message):
    """Say one checked fact, in its own time of the day."""

    space: Space
    covers: date
    slot: int = Field(ge=0, le=99)
    fact: Fact
    # The facts' own shadow mode. The channel's holds as well: either one is enough to
    # carry nothing.
    shadow: bool = True


class SendNews(_Message):
    """Say the news, in its own time of the day."""

    space: Space
    covers: date
    slot: int = Field(ge=0, le=99)
    news: News
    # The news' own shadow mode. The channel's holds as well.
    shadow: bool = True


class SendMarkets(_Message):
    """Say how the markets closed, in its own time of the day."""

    space: Space
    covers: date
    slot: int = Field(ge=0, le=99)
    markets: Markets
    # The markets' own shadow mode. The channel's holds as well.
    shadow: bool = True


class BriefSent(_Message):
    """How it went. `text` is the message as it was built, sent or not."""

    outcome: Outcome
    channel: Channel | None = None
    covers: date | None = None
    text: str = Field(default="", max_length=MAX_MESSAGE_CHARS)
    # The provider's own short reason for a refusal, or why nothing was carried.
    detail: str | None = Field(default=None, max_length=200)
    # The day already had its message and this attempt did not make a second one.
    already: bool = False


class RecentMessages(_Message):
    space: Space
    limit: int = Field(default=MAX_SHOWN, ge=1, le=MAX_SHOWN)


class SaidLine(_Message):
    """One thing the system set out to say."""

    covers: date
    channel: Channel
    kind: str = Field(max_length=20)
    outcome: Outcome | None = None
    detail: str | None = Field(default=None, max_length=200)
    attempts: int = Field(ge=0)
    created_at: AwareDatetime
    text: str = Field(default="", max_length=MAX_MESSAGE_CHARS)


class WhatWasSaid(_Message):
    """What the channel of a space did, the latest first."""

    space: Space
    # False while the space has no messaging.yaml, so nothing was ever going to be said.
    configured: bool = True
    shadow: bool = True
    channel: Channel | None = None
    sent_today: int = Field(default=0, ge=0)
    day_limit: int = Field(default=MAX_A_DAY, ge=0)
    lines: tuple[SaidLine, ...] = Field(default=(), max_length=MAX_SHOWN)

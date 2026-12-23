"""What the gateway, the workflow and the activities send each other to tell how the
markets closed (docs/MARKETS.md). Plain data, stored in a workflow's history. No address
is in here, because some of them hold a key, and no figure of a source whose terms do not
let it be kept."""

from datetime import date
from enum import StrEnum
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from apps.worker.messaging_messages import BriefSent
from core.domain.space import Space
from core.markets.models import Reading

MARKETS_WORKFLOW = "MarketsTold"
MARKETS_LIST_WORKFLOW = "MarketsListed"
MARKETS_BEGIN = "af.markets_begin"
MARKETS_READ = "af.markets_read"
MARKETS_FINISH = "af.markets_finish"
MARKETS_LIST = "af.markets_list"

MAX_LISTED = 10
# How many times a day the owner may ask for them by hand. EODHD's free plan answers
# twenty questions a day and a look asks it six.
MAX_EXTRA_A_DAY = 2
# The spaces that have this. It is the owner's own, and not the company's.
MARKETS_SPACES = frozenset({Space.PERSONAL})


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TellMarkets(_Message):
    space: Space
    # 0 for the day's own. None for one the owner asked for by hand.
    slot: int | None = Field(default=None, ge=0, le=49)


class Start(StrEnum):
    OK = "ok"
    # The owner has not switched it on, or its file cannot be read.
    OFF = "off"
    # This time of this day was begun already.
    TAKEN = "taken"
    # As many were asked for by hand today as a day allows.
    DAY_LIMIT = "day_limit"


class MarketsBegun(_Message):
    start: Start
    brief_id: UUID | None = None
    day: date | None = None
    slot: int = 0
    shadow: bool = True


class ReadMarkets(_Message):
    space: Space


class FinishMarkets(_Message):
    space: Space
    brief_id: UUID
    reading: Reading | None = None
    # Why nothing is told. None if something is.
    reason: str | None = Field(default=None, max_length=60)


class MarketsMade(_Message):
    """How the telling of the markets ended."""

    start: Start
    told: int = 0
    reason: str | None = None
    # How saying it went. None if there was nothing to say.
    said: BriefSent | None = None


class ListMarkets(_Message):
    space: Space
    limit: int = Field(default=1, ge=1, le=MAX_LISTED)


class MarketsRead(_Message):
    """One time the markets were due, and what came of it."""

    day: date
    slot: int
    # `told`, `nothing`, or None for one that was cut off or is under way.
    outcome: str | None = None
    reason: str | None = None
    reading: Reading | None = None
    created_at: AwareDatetime


class MarketsListed(_Message):
    space: Space
    configured: bool
    shadow: bool
    # The hour, as the file has it now.
    at: str | None = None
    lines: tuple[MarketsRead, ...] = Field(default=(), max_length=MAX_LISTED)

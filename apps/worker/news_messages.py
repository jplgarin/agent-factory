"""What the gateway, the workflow and the activities send each other to tell the news
(docs/NEWS.md). Plain data, stored in a workflow's history. The headlines of public feeds
are in here; nothing of the owner's is."""

from datetime import date
from enum import StrEnum
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from apps.worker.messaging_messages import BriefSent
from core.domain.space import Space
from core.news.models import MAX_ITEMS, MAX_STORIES, FeedState, Item, Story

NEWS_WORKFLOW = "NewsTold"
NEWS_LIST_WORKFLOW = "NewsListed"
NEWS_FEEDS_WORKFLOW = "NewsFeedsRead"
NEWS_BEGIN = "af.news_begin"
NEWS_GATHER = "af.news_gather"
NEWS_FINISH = "af.news_finish"
NEWS_LIST = "af.news_list"
NEWS_FEEDS = "af.news_feeds"

# The one agent, by the name of its folder in `agents/`.
GROUPER_AGENT = "news_grouper"
# Who its task is asked by, in the task and in the audit log.
NEWS_ACTOR = "news"
MAX_LISTED = 10
# How many times a day the owner may ask for the news by hand.
MAX_EXTRA_A_DAY = 3
# The spaces that have this. It is the owner's own, and not the company's.
NEWS_SPACES = frozenset({Space.PERSONAL})


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class MakeNews(_Message):
    space: Space
    # Which of the day's times this is. None for one the owner asked for by hand.
    slot: int | None = Field(default=None, ge=0, le=49)


class Start(StrEnum):
    OK = "ok"
    # The owner has not switched it on, or its file cannot be read.
    OFF = "off"
    # This time of this day was begun already.
    TAKEN = "taken"
    # As many were asked for by hand today as a day allows.
    DAY_LIMIT = "day_limit"


class NewsBegun(_Message):
    start: Start
    brief_id: UUID | None = None
    day: date | None = None
    slot: int = 0
    shadow: bool = True


class Gather(_Message):
    space: Space


class Gathered(_Message):
    """What the feeds hold that was not told before, and what the owner's file says is
    to be made of it."""

    items: tuple[Item, ...] = Field(default=(), max_length=MAX_ITEMS)
    feeds: tuple[FeedState, ...] = ()
    sections: tuple[str, ...] = ()
    per_section: int = Field(default=1, ge=1)
    # The owner's outlets, the first he wants to hear from first.
    order: tuple[str, ...] = ()


class FinishNews(_Message):
    space: Space
    brief_id: UUID
    stories: tuple[Story, ...] = Field(default=(), max_length=MAX_STORIES)
    # Why nothing is told. Set if and only if there is no story.
    reason: str | None = Field(default=None, max_length=60)
    feeds: tuple[FeedState, ...] = ()
    grouped: bool = False


class NewsMade(_Message):
    """How the telling of the news ended."""

    start: Start
    told: int = 0
    reason: str | None = None
    # How saying it went. None if there was nothing to say.
    said: BriefSent | None = None


class ListNews(_Message):
    space: Space
    limit: int = Field(default=3, ge=1, le=MAX_LISTED)


class NewsRead(_Message):
    """One time the news was due, and what came of it."""

    day: date
    slot: int
    # `told`, `nothing`, or None for one whose making was cut off or is under way.
    outcome: str | None = None
    reason: str | None = None
    stories: tuple[Story, ...] = ()
    feeds: tuple[FeedState, ...] = ()
    grouped: bool = False
    created_at: AwareDatetime


class NewsListed(_Message):
    space: Space
    configured: bool
    shadow: bool
    # The hours of the day, as the file has them now.
    at: tuple[str, ...] = ()
    lines: tuple[NewsRead, ...] = Field(default=(), max_length=MAX_LISTED)


class ReadFeeds(_Message):
    space: Space


class FeedsRead(_Message):
    """How each of the owner's feeds answers now."""

    space: Space
    configured: bool
    feeds: tuple[FeedState, ...] = ()

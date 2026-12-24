"""The news of the day, told to the owner from the outlets he chose (docs/NEWS.md).

Nothing here is written by a model. A headline is the outlet's own, read from the feed the
outlet publishes for that purpose, and what a model is asked is only which items of
different outlets report the same event. It answers with numbers, and code decides what
is told: the stories most of his outlets report, each with who reports it.

A headline is somebody else's words all the same. It is shown as one plain line, never
with an address in it, and this system follows no link of a feed. The owner may tap one
that leads to the outlet's own site (core/news/links.py).
"""

import hashlib
from datetime import timedelta
from decimal import Decimal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.domain.budget import Budget

MAX_NAME_CHARS = 40
MAX_SECTION_CHARS = 30
MAX_TITLE_CHARS = 200
MAX_SUMMARY_CHARS = 240
MAX_URL_CHARS = 500
# How old an item may be and still be news.
MAX_AGE = timedelta(hours=36)
# How far ahead of this machine's clock an outlet's may run.
CLOCK_SLACK = timedelta(hours=1)
# How many items of one feed are looked at, the first it lists, and of all feeds together.
PER_FEED = 8
MAX_ITEMS = 120
# How many stories one brief tells at most, whatever the settings say.
MAX_STORIES = 12
# A group larger than this is not one story: it is a model that put everything together.
MAX_GROUP = 15
MAX_GROUPS = 60
# How many items the grouper may say matter most.
MAX_PICKS = 24

GROUP_BUDGET = Budget(max_steps=3, max_tokens=40_000, max_cost_usd=Decimal("0.08"), timeout_s=180)


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class FeedRef(_Model):
    """One feed of one outlet, as the owner's file names it."""

    outlet: str = Field(min_length=1, max_length=MAX_NAME_CHARS)
    section: str = Field(min_length=1, max_length=MAX_SECTION_CHARS)
    url: str = Field(min_length=1, max_length=MAX_URL_CHARS)


class Item(_Model):
    """One thing an outlet published: its headline and, if the feed gives one, the line
    under it. Cleaned by code, and somebody else's words all the same."""

    outlet: str = Field(min_length=1, max_length=MAX_NAME_CHARS)
    section: str = Field(min_length=1, max_length=MAX_SECTION_CHARS)
    title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)
    summary: str = Field(default="", max_length=MAX_SUMMARY_CHARS)
    # Where the outlet says the article is. Never opened by this system.
    url: str = Field(default="", max_length=MAX_URL_CHARS)
    published: AwareDatetime
    # Where it stands among the news of its feed, the first being 0. An outlet puts first
    # what it thinks matters most, or what is newest.
    place: int = Field(default=0, ge=0)

    @property
    def key(self) -> str:
        """What makes it the same item tomorrow: its outlet and its address, or its
        headline where the feed gave no address. An outlet rewrites its headlines."""
        return hashlib.sha256(f"{self.outlet}\n{self.url or self.title}".encode()).hexdigest()[:24]


class FeedState(_Model):
    """What came of reading one feed."""

    outlet: str
    section: str
    url: str
    # Why it gave nothing, as a fixed word. None if it was read.
    problem: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$", max_length=40)
    # How many items it lists, how many of them are new enough to be news, and when its
    # newest was published.
    listed: int = Field(default=0, ge=0)
    fresh: int = Field(default=0, ge=0)
    newest: AwareDatetime | None = None


class Group(_Model):
    """The numbers of the items that report one event."""

    items: tuple[int, ...] = Field(min_length=2, max_length=40)


class Grouping(_Model):
    """What the grouper answers: the items that belong together, and those that matter
    most, the first of them first. Numbers and no text, so there is nothing in its answer
    for a headline to have put there."""

    stories: tuple[Group, ...] = Field(default=(), max_length=MAX_GROUPS)
    matters: tuple[int, ...] = Field(default=(), max_length=2 * MAX_PICKS)


class Story(_Model):
    """One event, as the first of the owner's outlets that reports it words it."""

    section: str = Field(max_length=MAX_SECTION_CHARS)
    headline: str = Field(max_length=MAX_TITLE_CHARS)
    summary: str = Field(default="", max_length=MAX_SUMMARY_CHARS)
    # The outlets that report it, each counted once and copies of one text counted once,
    # in the owner's order.
    outlets: tuple[str, ...] = Field(min_length=1)
    # Where the item whose words are shown stands in its feed.
    place: int = Field(default=0, ge=0)
    # Where the grouper put it among those that matter most, the first being 0. None if it
    # did not name it.
    pick: int | None = Field(default=None, ge=0)
    newest: AwareDatetime
    # Everything that was grouped into it. None of these is told again.
    items: tuple[Item, ...] = Field(min_length=1)

"""Reads which news the owner wants and from whom from `spaces/<space>/news.yaml` of the
private configuration (docs/NEWS.md).

Without the file nothing is read from the web and nothing is told. The outlets and their
feeds are the owner's choice and nobody else's: the worker asks for the addresses written
here and for no other. It starts in a shadow mode of its own, apart from the channel's.
Errors name the file and the field, never a value."""

from datetime import time
from pathlib import Path
from typing import Annotated, Self

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    ValidationError,
    model_validator,
)
from pydantic_core import PydanticCustomError

from apps.shared.clock_time import ClockTime
from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.space import Space
from core.domain.tool import validation_problems
from core.facts.sources import site_of
from core.news.models import MAX_NAME_CHARS, MAX_SECTION_CHARS, FeedRef

FILE = "news.yaml"
# How many times a day the news may be told.
MAX_A_DAY = 3
# A quarter of an hour after the brief of the mail, in London.
DEFAULT_AT = (time(8, 15),)
DEFAULT_SECTIONS = ("world", "politics", "economy", "science", "environment", "spain")
MAX_OUTLETS = 20
MAX_FEEDS = 40
MAX_FEED_URL_CHARS = 300


def _wrong(rule: str) -> PydanticCustomError:
    """A rule of this file that was broken, as the one word an error may show: the error
    names where and which rule, and never the value."""
    return PydanticCustomError(rule, rule.replace("_", " "))  # pyright: ignore[reportArgumentType]


def _in_order(at: tuple[time, ...]) -> tuple[time, ...]:
    if len(set(at)) != len(at):
        raise _wrong("hour_repeats")
    return tuple(sorted(at))


def _feed_address(url: str) -> str:
    """A plain page over HTTPS: a name, no port, no login. `site_of` says what that is."""
    if not (url.startswith("https://") and url.isascii() and site_of(url) is not None):
        raise _wrong("not_a_plain_https_address")
    return url


Section = Annotated[
    str,
    StringConstraints(min_length=2, max_length=MAX_SECTION_CHARS, pattern=r"^[a-z][a-z ]*[a-z]$"),
]
Name = Annotated[
    str,
    StringConstraints(
        min_length=1, max_length=MAX_NAME_CHARS, strip_whitespace=True, pattern=r"^[^\x00-\x1f]+$"
    ),
]


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Feed(_Model):
    section: Section
    url: Annotated[str, Field(max_length=MAX_FEED_URL_CHARS), AfterValidator(_feed_address)]


class Outlet(_Model):
    name: Name
    feeds: tuple[Feed, ...] = Field(min_length=1, max_length=8)


class News(_Model):
    """What the owner decided about the news of one space."""

    enabled: StrictBool = False
    shadow: StrictBool = True
    # When the news is told, in London, like the brief.
    at: Annotated[
        tuple[ClockTime, ...], Field(min_length=1, max_length=MAX_A_DAY), AfterValidator(_in_order)
    ] = DEFAULT_AT
    # The sections, in the order they are told, and how many stories of each.
    sections: tuple[Section, ...] = Field(default=DEFAULT_SECTIONS, min_length=1, max_length=10)
    per_section: int = Field(default=2, ge=1, le=4)
    # The outlets, the one whose words are shown first where several report a story.
    outlets: tuple[Outlet, ...] = Field(default=(), max_length=MAX_OUTLETS)

    @model_validator(mode="after")
    def _fits_together(self) -> Self:
        names = [outlet.name for outlet in self.outlets]
        feeds = [feed for outlet in self.outlets for feed in outlet.feeds]
        if len(set(self.sections)) != len(self.sections):
            raise _wrong("section_repeats")
        if len(set(names)) != len(names):
            raise _wrong("outlet_repeats")
        if len({feed.url for feed in feeds}) != len(feeds):
            raise _wrong("feed_repeats")
        if len(feeds) > MAX_FEEDS:
            raise _wrong("too_many_feeds")
        if any(feed.section not in self.sections for feed in feeds):
            raise _wrong("feed_of_a_section_not_in_sections")
        if self.enabled and not self.outlets:
            raise _wrong("switched_on_with_no_outlets")
        return self

    def feeds(self) -> tuple[FeedRef, ...]:
        return tuple(
            FeedRef(outlet=outlet.name, section=feed.section, url=feed.url)
            for outlet in self.outlets
            for feed in outlet.feeds
        )

    def order(self) -> tuple[str, ...]:
        return tuple(outlet.name for outlet in self.outlets)


OFF = News()


def load_news(config_dir: Path, space: Space) -> News:
    """What `news.yaml` says, or `OFF` when the space has no such file."""
    relative = f"spaces/{space.value}/{FILE}"
    if not (config_dir / "spaces" / space.value / FILE).is_file():
        return OFF
    file = read_config_file(config_dir, relative)
    try:
        document = yaml.safe_load(file.data.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError):
        raise ConfigFileError(f"{relative}: not valid YAML") from None
    if not isinstance(document, dict):
        raise ConfigFileError(f"{relative}: must be a YAML mapping")
    try:
        return News.model_validate(document)
    except ValidationError as error:
        raise ConfigFileError(f"{relative}: {'; '.join(validation_problems(error))}") from None

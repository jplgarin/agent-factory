"""Looking a fact up on the web, as the rest of the system sees it.

Its sentences go out and passages come back. Nothing in this system opens a page: the
provider of the search does the reading on its own machines, and what comes back is short
passages with the address they were found at. No agent holds this. It is called by the
worker's own code, with sentences a model wrote before it had read anything."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from core.facts.models import MAX_PASSAGES, Passage
from core.llm.models import LLMUsage


class Found(BaseModel):
    """What a search brought, and what it cost."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passages: tuple[Passage, ...] = Field(default=(), max_length=MAX_PASSAGES)
    model: str
    usage: LLMUsage
    searches: int = Field(ge=0)
    # How many addresses the search brought, and how many of the pages chosen among them
    # could be read.
    results: int = Field(default=0, ge=0)
    pages: int = Field(default=0, ge=0)
    cost_usd: Decimal = Field(ge=0, max_digits=12, decimal_places=6)
    # The provider's own word for a search it could not carry out, if there was one.
    problem: str | None = Field(default=None, pattern=r"^[a-z_]{1,40}$")
    # Why the provider's answer ended, in its own word. Anything but `end_turn` may have
    # left pages out.
    stopped: str | None = Field(default=None, max_length=40)


class FactSearch(Protocol):
    async def look_up(self, statements: Sequence[str]) -> Found:
        """What the web says about the sentences of one fact. Raises `LLMError`."""
        ...

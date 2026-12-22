"""Reading a feed from the web, as the rest of the system sees it.

An address goes in and a document comes out, or a fixed word for why none did. No agent
holds this: the worker's own code calls it, with addresses from the owner's file and no
other, and nothing found in a feed is ever asked for."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class Fetched:
    body: bytes | None = None
    # Why there is no document, as a fixed word.
    problem: str | None = None


class FeedReader(Protocol):
    async def read(self, url: str) -> Fetched:
        """The document at one of the owner's feed addresses. Never raises."""
        ...

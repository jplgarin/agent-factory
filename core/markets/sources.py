"""Reading a market document, as the rest of the system sees it.

A document is asked for by its name and not by its address: the addresses are fixed in
code, and some of them hold a key. No agent holds this and nothing outside chooses what
is asked for."""

from typing import Protocol

from core.markets.models import Doc
from core.news.feeds import Fetched

# There is no key for this source in the worker's environment.
NO_KEY = "no_key"


class MarketReader(Protocol):
    async def read(self, doc: Doc) -> Fetched:
        """The document, or a fixed word for why there is none. Never raises."""
        ...

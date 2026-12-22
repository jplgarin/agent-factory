"""Anthropic API prices in USD per million tokens.

Read from the pricing page of the Claude Platform documentation on the date below. Check
them again whenever a model is added or the page changes: a wrong price makes the cost budget
of every run wrong (SPEC 2.8). Cache writes use the 5 minute price, because the adapter never
asks for the 1 hour cache.
"""

from datetime import date
from decimal import Decimal

from core.llm.pricing import ModelPrice, PriceTable, Rates

SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
VERIFIED_ON = date(2026, 12, 2)


def _rates(input_: str, output: str, cache_write: str, cache_read: str) -> Rates:
    return Rates(
        input=Decimal(input_),
        output=Decimal(output),
        cache_write=Decimal(cache_write),
        cache_read=Decimal(cache_read),
    )


PRICES = PriceTable(
    prices={
        # A request whose prompt is over 100,000 tokens is billed at the higher rates as a
        # whole. Cache reads and writes count towards the prompt length.
        "claude-haiku-5-5": ModelPrice(
            rates=_rates("0.10", "0.50", "0.125", "0.01"),
            long_prompt_over=100_000,
            long_prompt=_rates("0.50", "2.50", "0.625", "0.05"),
        ),
        "claude-sonnet-5-5": ModelPrice(rates=_rates("2", "10", "2.50", "0.10")),
        "claude-opus-5-5": ModelPrice(rates=_rates("4", "20", "5", "0.20")),
    }
)

# One search of the web search tool, on top of the tokens it brings: $10 for a thousand. A
# search that ends in an error is not billed. Read from the tool's own page of the same
# documentation on 2026-12-22.
WEB_SEARCH_SOURCE = "https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool"
WEB_SEARCH_USD = Decimal("0.01")

"""What a model call costs (SPEC 2.8).

The runtime computes cost itself from reported token counts, so the cost budget does not
depend on a figure a provider adapter hands back. The prices are data and live next to each
adapter, for example `integrations/llm/anthropic/pricing.py`.
"""

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.llm.models import LLMUsage

_MILLION = Decimal(1_000_000)
_MICRO_USD = Decimal("0.000001")
_Price = Field(ge=0, max_digits=12, decimal_places=6)


class UnknownModelError(Exception):
    """A model without a price cannot be called: its cost budget could not be enforced."""


class Rates(BaseModel):
    """USD per million tokens."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input: Decimal = _Price
    output: Decimal = _Price
    cache_write: Decimal = _Price
    cache_read: Decimal = _Price

    @property
    def dearest_prompt_rate(self) -> Decimal:
        return max(self.input, self.cache_write, self.cache_read)


class ModelPrice(BaseModel):
    """The price of one model. Some models cost more for a whole request once its prompt is
    longer than a threshold; `long_prompt` holds those rates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rates: Rates
    long_prompt_over: int | None = Field(default=None, gt=0)
    long_prompt: Rates | None = None

    @model_validator(mode="after")
    def _both_or_neither(self) -> "ModelPrice":
        if (self.long_prompt_over is None) != (self.long_prompt is None):
            raise ValueError("long_prompt_over and long_prompt are set together")
        return self

    def rates_for(self, prompt_tokens: int) -> Rates:
        if (
            self.long_prompt is not None
            and self.long_prompt_over is not None
            and prompt_tokens > self.long_prompt_over
        ):
            return self.long_prompt
        return self.rates

    def cost(self, usage: LLMUsage) -> Decimal:
        """The cost of one call, rounded up to a millionth of a dollar."""
        rates = self.rates_for(usage.prompt_tokens)
        total = (
            usage.input_tokens * rates.input
            + usage.cache_write_tokens * rates.cache_write
            + usage.cache_read_tokens * rates.cache_read
            + usage.output_tokens * rates.output
        ) / _MILLION
        return total.quantize(_MICRO_USD, rounding=ROUND_CEILING)

    def worst_case(self, prompt_tokens: int, output_tokens: int) -> Decimal:
        """The most a call with this many tokens can cost: every prompt token at the dearest
        rate that applies to a prompt of this size."""
        rates = self.rates_for(prompt_tokens)
        total = (
            prompt_tokens * rates.dearest_prompt_rate + output_tokens * rates.output
        ) / _MILLION
        return total.quantize(_MICRO_USD, rounding=ROUND_CEILING)

    def max_output_within(self, prompt_tokens: int, budget_usd: Decimal) -> int:
        """How many output tokens a call may produce and still cost at most `budget_usd` in
        the worst case. Zero if the prompt alone may not fit."""
        rates = self.rates_for(prompt_tokens)
        left = budget_usd - self.worst_case(prompt_tokens, 0)
        if left <= 0:
            return 0
        if rates.output == 0:
            return 2**31 - 1
        return int((left * _MILLION / rates.output).to_integral_value(rounding=ROUND_FLOOR))


class PriceTable(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    prices: dict[str, ModelPrice]

    def price(self, model: str) -> ModelPrice:
        try:
            return self.prices[model]
        except KeyError:
            raise UnknownModelError(f"no price is configured for model {model!r}") from None

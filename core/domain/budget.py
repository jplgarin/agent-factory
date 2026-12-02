from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class Budget(BaseModel):
    """Hard limits for one task. Exceeding any of them stops the task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_steps: int = Field(gt=0)
    max_tokens: int = Field(gt=0)
    max_cost_usd: Decimal = Field(gt=0, max_digits=12, decimal_places=6)
    timeout_s: int = Field(gt=0)

    def within(self, limit: "Budget") -> "Budget":
        """This budget, with no part larger than the same part of `limit`."""
        return Budget(
            max_steps=min(self.max_steps, limit.max_steps),
            max_tokens=min(self.max_tokens, limit.max_tokens),
            max_cost_usd=min(self.max_cost_usd, limit.max_cost_usd),
            timeout_s=min(self.timeout_s, limit.timeout_s),
        )

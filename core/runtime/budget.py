"""Hard budgets of a run (SPEC 2.8): steps, tokens, cost and time.

The runtime checks them before every command it issues. Time comes from the caller, never from
the clock, so a workflow can replay a run and reach the same decisions (ADR 0001).
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from core.domain.budget import Budget
from core.llm.models import LLMUsage


class BudgetKind(StrEnum):
    STEPS = "steps"
    TOKENS = "tokens"
    COST = "cost"
    TIME = "time"


class BudgetExceeded(BaseModel):
    """Why a run stopped. `used` is what had been spent when it stopped.

    `projected` is set when the run stopped before a model call that could not fit: it is the
    least the total would have reached with that call.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: BudgetKind
    limit: Decimal
    used: Decimal
    projected: Decimal | None = None


class RunUsage(BaseModel):
    """What a run has spent so far. A step is one model call or one executed tool call."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    llm_calls: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    cost_usd: Decimal = Field(default=Decimal(0), ge=0)
    # Time spent waiting for the owner's approval. It is not charged to the time budget:
    # an approval has its own 24 hour limit (SPEC 4.6).
    approval_wait_s: float = Field(default=0.0, ge=0)
    # Tasks handed to other agents. What they spent is already included in the counts above,
    # so a task's usage is the usage of everything done on its behalf (SPEC 4.5).
    delegations: int = Field(default=0, ge=0)

    @property
    def steps(self) -> int:
        return self.llm_calls + self.tool_calls

    @property
    def tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )

    def with_llm_call(self, usage: LLMUsage, cost_usd: Decimal) -> "RunUsage":
        return self.model_copy(
            update={
                "llm_calls": self.llm_calls + 1,
                "input_tokens": self.input_tokens + usage.input_tokens,
                "output_tokens": self.output_tokens + usage.output_tokens,
                "cache_read_tokens": self.cache_read_tokens + usage.cache_read_tokens,
                "cache_write_tokens": self.cache_write_tokens + usage.cache_write_tokens,
                "cost_usd": self.cost_usd + cost_usd,
            }
        )

    def with_tool_call(self) -> "RunUsage":
        return self.model_copy(update={"tool_calls": self.tool_calls + 1})

    def with_delegated(self, spent: "RunUsage") -> "RunUsage":
        """Add what a delegated run spent. Its wait for approvals is credited separately,
        because runs that waited side by side waited once."""
        return self.model_copy(
            update={
                "llm_calls": self.llm_calls + spent.llm_calls,
                "tool_calls": self.tool_calls + spent.tool_calls,
                "input_tokens": self.input_tokens + spent.input_tokens,
                "output_tokens": self.output_tokens + spent.output_tokens,
                "cache_read_tokens": self.cache_read_tokens + spent.cache_read_tokens,
                "cache_write_tokens": self.cache_write_tokens + spent.cache_write_tokens,
                "cost_usd": self.cost_usd + spent.cost_usd,
                "delegations": self.delegations + spent.delegations + 1,
            }
        )

    def with_approval_wait(self, seconds: float) -> "RunUsage":
        return self.model_copy(update={"approval_wait_s": self.approval_wait_s + max(seconds, 0.0)})


def elapsed_s(usage: RunUsage, started_at: datetime, now: datetime) -> float:
    """Seconds the run has worked: wall time minus time spent waiting for approvals."""
    return max((now - started_at).total_seconds() - usage.approval_wait_s, 0.0)


def exceeded(
    budget: Budget, usage: RunUsage, started_at: datetime, now: datetime
) -> BudgetExceeded | None:
    """The first budget that is used up, or None if the run may issue another command."""
    elapsed = elapsed_s(usage, started_at, now)
    checks = (
        (BudgetKind.TIME, Decimal(budget.timeout_s), Decimal(str(elapsed))),
        (BudgetKind.STEPS, Decimal(budget.max_steps), Decimal(usage.steps)),
        (BudgetKind.TOKENS, Decimal(budget.max_tokens), Decimal(usage.tokens)),
        (BudgetKind.COST, budget.max_cost_usd, usage.cost_usd),
    )
    for kind, limit, used in checks:
        if used >= limit:
            return BudgetExceeded(kind=kind, limit=limit, used=used)
    return None

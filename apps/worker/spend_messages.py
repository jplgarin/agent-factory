"""What the gateway asks a space's worker about its bill, and what comes back
(docs/SPEND.md).

Only counts and sums of money, and the id of the agent each sum belongs to. Nothing of
what any agent was working on: not a task, not a prompt, not a line of anybody's mail.
"""

from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from core.domain.space import Space
from core.spend.models import (
    DEFAULT_DAYS,
    DEFAULT_MONTHS,
    MAX_AGENTS,
    MAX_DAYS,
    MAX_MONTHS,
    AgentSpend,
    DaySpend,
    MonthSpend,
)

SPEND = "spend.read"
SPEND_WORKFLOW = "SpendWorkflow"


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SpendRequest(_Message):
    space: Space
    days: int = Field(default=DEFAULT_DAYS, ge=1, le=MAX_DAYS)
    months: int = Field(default=DEFAULT_MONTHS, ge=1, le=MAX_MONTHS)


class SpendRead(_Message):
    """A space's bill, read from its own record.

    A day or a month on which nothing was spent is absent rather than zero, so an empty
    answer means the space has spent nothing in the period and not that the question
    failed.
    """

    space: Space
    # The zone the days and months are cut in, said out loud because a bill that is a
    # day out is worse than one that says which day it means.
    zone: str
    # The day it was `today` when this was read, in that zone.
    today: date
    days: tuple[DaySpend, ...] = Field(default=(), max_length=MAX_DAYS)
    months: tuple[MonthSpend, ...] = Field(default=(), max_length=MAX_MONTHS)
    # By agent, for today and for the month today falls in, the dearest first.
    agents_today: tuple[AgentSpend, ...] = Field(default=(), max_length=MAX_AGENTS)
    agents_this_month: tuple[AgentSpend, ...] = Field(default=(), max_length=MAX_AGENTS)

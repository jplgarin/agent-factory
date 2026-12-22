"""What the agents of a space cost, by the day, by the month and by agent.

Every model call already writes down what it cost and which run made it, and every run
says which agent it belongs to. So none of this is new bookkeeping: it is the record
read back, grouped three ways.

What it counts is what agents spent inside a run of this system. The live smoke test and
the evaluations are called by hand and write no step, so they are not here. That is the
right line to draw for keeping accounts, since those are the cost of building the thing
and not of running it, but it has to be said rather than left to be discovered.
"""

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

# Where a day begins and ends for the purpose of a bill. The same zone the digest and
# the job report use, so that "today" means one thing across the whole system. The three
# of them each hold their own copy of the name; putting one zone in one place is its own
# small piece of work, recorded in docs/PLAN.md.
SPEND_ZONE = "Europe/London"

# How far back the owner can ask at once. Two months of daily lines and two years of
# monthly ones is more than anybody reads, and the point of a limit is that an answer
# cannot grow without one.
MAX_DAYS = 62
MAX_MONTHS = 24
# What is shown when no period is asked for: a fortnight of days and half a year of
# months. Enough to see a trend without a wall of lines.
DEFAULT_DAYS = 14
DEFAULT_MONTHS = 6
# How many agents are named in the breakdown. A space has a handful; the cap is there
# for the day something starts creating them.
MAX_AGENTS = 50
# An agent's id is its name and its space (`email.personal`).
MAX_AGENT_CHARS = 120


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Amount(_Model):
    """What some set of recorded steps cost.

    `cost_usd` is every step's cost, and `calls` counts the model calls among them. The
    two are kept apart on purpose: a tool call costs nothing today, and if one ever does,
    its cost belongs in the bill without being counted as a model call.
    """

    cost_usd: Decimal = Field(default=Decimal(0), ge=0, max_digits=12, decimal_places=6)
    calls: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)


class DaySpend(_Amount):
    """One day of spending, in `SPEND_ZONE`."""

    day: date


class MonthSpend(_Amount):
    """One month of spending, named by its first day."""

    month: date


class AgentSpend(_Amount):
    """What one agent cost over the period asked for."""

    agent: str = Field(max_length=MAX_AGENT_CHARS)

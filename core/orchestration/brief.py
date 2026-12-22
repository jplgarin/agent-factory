"""The typed brief an agent works from (SPEC 4.5).

A task the owner starts and a task one agent hands to another carry the same fields. The
delegated one also names the output the delegating agent expects back, so a mismatch is caught
before the work starts and not after it.
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from core.memory.models import TOPIC_PATTERN

Statement = Annotated[str, StringConstraints(min_length=1, max_length=500)]


class TaskBrief(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    objective: str = Field(min_length=1, max_length=4000)
    context: str = Field(default="", max_length=24_000)
    constraints: tuple[Statement, ...] = Field(default=(), max_length=20)
    success_criteria: tuple[Statement, ...] = Field(default=(), max_length=20)
    # Files the run under a thread or subject: earlier runs with the same topic are recalled,
    # and this run's episode is stored under it (docs/MEMORY.md).
    topic: str | None = Field(default=None, pattern=TOPIC_PATTERN)


class DelegationBrief(TaskBrief):
    # Must equal the `output_schema` of the agent the task is handed to.
    expected_output_schema: str = Field(min_length=1, max_length=200)

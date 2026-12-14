"""What crosses between the workflow that closes lost runs and its activity (PLAN M7).
No text of any run is in it: counts only."""

from pydantic import BaseModel, ConfigDict, Field

from core.domain.space import Space

LOST_RUNS_WORKFLOW = "LostRunsClosed"
CLOSE_LOST_RUNS = "af.close_lost_runs"
# The reason a run closed this way carries. A fixed label, like every reason.
LOST_REASON = "workflow_lost"


class CloseLostRuns(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    space: Space


class LostRunsClosed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Runs the database showed as under way, and were asked about.
    looked: int = Field(default=0, ge=0)
    # Of those, the ones whose workflow is no more, which were closed.
    closed: int = Field(default=0, ge=0)
    # Of those, the ones Temporal could not be asked about. They are looked at again.
    unknown: int = Field(default=0, ge=0)

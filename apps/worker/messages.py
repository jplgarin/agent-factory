"""What workflows and activities send each other. Plain data, so it can be stored in a
workflow's history and read back."""

from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.audit.chain import AuditEventDraft
from core.context.builder import BuiltContext
from core.domain.agent import AgentInstance
from core.domain.budget import Budget
from core.domain.space import Space
from core.domain.task import TaskOrigin
from core.llm.models import LLMRequest
from core.llm.pricing import PriceTable
from core.orchestration.brief import DelegationBrief, TaskBrief
from core.runtime.machine import RuntimeSettings
from core.runtime.state import CallTool, LLMPurpose, RequestApproval, RunResult

WORKFLOW = "AgentRun"
APPROVAL_SIGNAL = "resolve_approval"

BEGIN_RUN = "af.begin_run"
RECORD_TRANSITION = "af.record_transition"
CALL_LLM = "af.call_llm"
CALL_TOOL = "af.call_tool"
OPEN_APPROVAL = "af.open_approval"
EXPIRE_APPROVAL = "af.expire_approval"


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RunRequest(_Message):
    """One task for one agent: the input of the workflow."""

    space: Space
    task_id: UUID
    agent_id: str
    # The delegated form first: it has one more field, and a brief with that field is one.
    brief: DelegationBrief | TaskBrief
    # The most the task may spend. The run gets this or the agent's own budget, whichever
    # is smaller in each part.
    budget: Budget
    origin: TaskOrigin
    requested_by: str = Field(min_length=1, max_length=200)
    parent_task_id: UUID | None = None
    depth: int = Field(default=0, ge=0)
    depth_limit: int | None = Field(default=None, ge=0)
    tainted_brief: bool = False


class BeginRun(_Message):
    request: RunRequest
    run_id: UUID
    started_at: AwareDatetime


class RunPlan(_Message):
    """What a run is carried out with. It is stored in the workflow's history, so a replay
    uses the agent, budget and price of the day the run began.

    `refused` is set, and `context` is not, when the run could not begin. The run is then
    already recorded as failed."""

    agent: AgentInstance | None = None
    budget: Budget | None = None
    prices: PriceTable | None = None
    settings: RuntimeSettings | None = None
    context: BuiltContext | None = None
    refused: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$", max_length=60)


class RecordTransition(_Message):
    """One step of the state machine, to be written once."""

    space: Space
    task_id: UUID
    run_id: UUID
    agent_id: str
    # 1 for the first transition of a run, then one more each time.
    seq: int = Field(ge=1)
    audit: tuple[AuditEventDraft, ...]
    tainted: bool
    waiting_approval: bool = False
    at: AwareDatetime
    # Set on the last transition, with what the episode of the run is filed under.
    result: RunResult | None = None
    objective: str = ""
    topic: str | None = None


class RecordAck(_Message):
    """What the workflow learns when a transition is recorded: whether the owner has paused
    the agent or its space in the meantime (SPEC 7)."""

    paused: bool = False


class LLMCall(_Message):
    space: Space
    run_id: UUID
    agent_id: str
    agent_version: str
    step_no: int = Field(ge=0)
    purpose: LLMPurpose
    request: LLMRequest


class ToolCall(_Message):
    command: CallTool
    agent_id: str
    # The approval the owner gave for this call, when the tool needed one.
    approval_id: UUID | None = None


class OpenApproval(_Message):
    request: RequestApproval
    approval_id: UUID
    requested_at: AwareDatetime


class ExpireApproval(_Message):
    space: Space
    approval_id: UUID


class ApprovalDecision(_Message):
    """The signal the gateway sends after it recorded the owner's decision."""

    approval_id: UUID
    approved: bool

"""What the runtime needs from the outside: something to run tools, something to ask the
owner, something to run delegated tasks, and somewhere to write audit events.
Implementations live outside `core/`."""

from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from core.audit.chain import AuditEventDraft
from core.domain.approval import Approval, ApprovalStatus
from core.runtime.state import CallTool, Delegation, DelegationOutcome, RequestApproval


class ToolOutput(BaseModel):
    """What a tool produced. A tool that failed sets `is_error`; it does not raise."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    is_error: bool = False
    error_type: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$", max_length=60)
    untrusted: bool = False


class ToolUnavailableError(Exception):
    """The tool could not be reached at all: its server is down or the connection broke.
    The same call may work later."""


class ToolExecutor(Protocol):
    async def execute(self, command: CallTool) -> ToolOutput:
        """Run one tool call. Raises `ToolUnavailableError` if the tool cannot be reached."""
        ...


class ApprovalResolver(Protocol):
    async def resolve(self, request: RequestApproval) -> ApprovalStatus:
        """Return the owner's decision: approved, rejected or expired."""
        ...


class AuditSink(Protocol):
    async def append(self, draft: AuditEventDraft) -> None: ...


class RejectApprovals:
    """The safe default when nobody can be asked: every irreversible action is refused."""

    async def resolve(self, request: RequestApproval) -> ApprovalStatus:
        return ApprovalStatus.REJECTED


class Delegator(Protocol):
    async def run(self, delegation: Delegation) -> DelegationOutcome:
        """Run one delegated task to its end and report how it ended."""
        ...


class NoDelegation:
    """The default when nothing can run a delegated task: every delegation fails."""

    async def run(self, delegation: Delegation) -> DelegationOutcome:
        return DelegationOutcome(call_id=delegation.call_id, error="delegation_unavailable")


class ApprovalChannel(Protocol):
    """How the owner hears that an approval is waiting (SPEC 4.6). The approval itself is in
    the database and is decided through the gateway, whatever the channel: a channel only
    announces, so adding one, such as a messaging app, cannot add a way to approve."""

    async def announce(self, approval: Approval) -> None: ...

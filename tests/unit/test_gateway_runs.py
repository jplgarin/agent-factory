"""How the gateway talks to Temporal about one space's runs (apps/gateway/runs.py)."""

import uuid
from typing import Any, cast

import pytest
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from apps.gateway.runs import TemporalRuns
from apps.worker.messages import APPROVAL_SIGNAL, WORKFLOW, ApprovalDecision, RunRequest
from core.domain.space import Space
from core.domain.task import TaskOrigin
from core.orchestration.brief import TaskBrief
from tests.unit.runtime_fakes import SPEC


class FakeHandle:
    def __init__(self, client: "FakeClient") -> None:
        self._client = client

    async def signal(self, name: str, arg: Any) -> None:
        if self._client.signal_error is not None:
            raise self._client.signal_error
        self._client.signals.append((name, arg))


class FakeClient:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []
        self.signals: list[tuple[str, Any]] = []
        self.handles: list[str] = []
        self.start_error: Exception | None = None
        self.signal_error: Exception | None = None

    async def start_workflow(self, workflow: str, arg: Any, **options: Any) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.started.append({"workflow": workflow, "arg": arg, **options})

    def get_workflow_handle(self, workflow_id: str) -> FakeHandle:
        self.handles.append(workflow_id)
        return FakeHandle(self)


def runs(client: FakeClient, space: Space = Space.PERSONAL) -> TemporalRuns:
    return TemporalRuns(cast(Client, client), space)


def request(space: Space = Space.PERSONAL) -> RunRequest:
    return RunRequest(
        space=space,
        task_id=uuid.uuid4(),
        agent_id=f"email.{space.value}",
        brief=TaskBrief(objective="Triage the newest message."),
        budget=SPEC.budgets,
        origin=TaskOrigin.API,
        requested_by="owner",
    )


async def test_a_task_starts_as_a_workflow_named_after_it_on_its_spaces_queue() -> None:
    client = FakeClient()
    task = request()
    await runs(client).start(task)
    (started,) = client.started
    assert started == {
        "workflow": WORKFLOW,
        "arg": task,
        "id": str(task.task_id),
        "task_queue": Space.PERSONAL.task_queue,
        # A task ID is never run a second time, also not after its run has ended.
        "id_reuse_policy": WorkflowIDReusePolicy.REJECT_DUPLICATE,
    }


async def test_starting_a_task_that_has_started_already_changes_nothing() -> None:
    client = FakeClient()
    client.start_error = WorkflowAlreadyStartedError("id", WORKFLOW)
    await runs(client).start(request())


async def test_a_start_that_fails_is_not_hidden() -> None:
    client = FakeClient()
    client.start_error = RPCError("away", RPCStatusCode.UNAVAILABLE, b"")
    with pytest.raises(RPCError):
        await runs(client).start(request())


async def test_a_task_of_the_other_space_is_never_started() -> None:
    client = FakeClient()
    with pytest.raises(ValueError, match="its own space"):
        await runs(client, Space.SYNAPTION).start(request(Space.PERSONAL))
    assert client.started == []


async def test_a_decision_is_signalled_to_the_tasks_workflow() -> None:
    client = FakeClient()
    task_id = uuid.uuid4()
    decision = ApprovalDecision(approval_id=uuid.uuid4(), approved=True)
    assert await runs(client).decide(task_id, decision) is True
    assert client.handles == [str(task_id)]
    assert client.signals == [(APPROVAL_SIGNAL, decision)]


async def test_a_decision_for_a_run_that_has_ended_is_reported_as_not_delivered() -> None:
    client = FakeClient()
    client.signal_error = RPCError("gone", RPCStatusCode.NOT_FOUND, b"")
    decision = ApprovalDecision(approval_id=uuid.uuid4(), approved=False)
    assert await runs(client).decide(uuid.uuid4(), decision) is False


async def test_a_decision_that_could_not_be_sent_is_not_reported_as_delivered() -> None:
    client = FakeClient()
    client.signal_error = RPCError("away", RPCStatusCode.UNAVAILABLE, b"")
    decision = ApprovalDecision(approval_id=uuid.uuid4(), approved=True)
    with pytest.raises(RPCError):
        await runs(client).decide(uuid.uuid4(), decision)

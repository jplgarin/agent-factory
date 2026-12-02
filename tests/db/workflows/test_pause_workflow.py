"""Pausing in running workflows (SPEC 7): the kill switch. A paused agent begins nothing,
and a run of it ends before its next command is carried out, whatever it was about to do."""

import asyncio

from temporalio.worker import Replayer

from apps.worker.worker import DATA_CONVERTER, workflow_runner
from apps.worker.workflows import AgentRunWorkflow
from core.domain.task import RunStatus
from core.llm.models import LLMRequest, LLMResponse
from tests.db.workflows.conftest import EMAIL, LEAD, Harness, output
from tests.unit.runtime_fakes import PURGE, call, delegate, final, reply


def _pause_during_the_model_call(harness: Harness, agent_id: str | None) -> None:
    """Have the owner pause while the model is answering: the run is in the middle."""
    answer = harness.llm.complete

    async def paused_meanwhile(request: LLMRequest) -> LLMResponse:
        await harness.pause(agent_id)
        return await answer(request)

    harness.llm.complete = paused_meanwhile  # type: ignore[method-assign]


async def test_a_task_for_a_paused_agent_ends_before_any_model_call(harness: Harness) -> None:
    await harness.pause("email.personal")
    harness.llm.script(EMAIL, final())
    request, result = await harness.run()
    assert (result.status, result.reason) == (RunStatus.FAILED, "agent_paused")
    assert harness.llm.requests == []
    task = await harness.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "failed"


async def test_a_run_ends_before_its_next_tool_once_its_agent_is_paused(harness: Harness) -> None:
    harness.llm.script(EMAIL, reply(call("c1", "tracker.get_status")), final())
    harness.tools.answer("tracker.get_status", output("3 applications"))
    _pause_during_the_model_call(harness, "email.personal")
    request, result = await harness.run()
    assert (result.status, result.reason) == (RunStatus.ESCALATED, "paused")
    # The model had asked for a tool. It was not called, and the model was not asked again.
    assert harness.tools.commands == []
    assert len(harness.llm.of(EMAIL)) == 1
    assert (result.usage.llm_calls, result.usage.tool_calls) == (1, 0)
    task = await harness.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "escalated"
    events = await harness.events(request.task_id)
    assert "tool_call" not in [kind for kind, _ in events]
    kind, payload = events[-1]
    assert (kind, payload["status"], payload["reason"]) == ("result", "escalated", "paused")
    # A run that was stopped replays like any other (ADR 0001).
    history = await harness.client.get_workflow_handle(str(request.task_id)).fetch_history()
    replayer = Replayer(
        workflows=[AgentRunWorkflow],
        workflow_runner=workflow_runner(),
        data_converter=DATA_CONVERTER,
    )
    await replayer.replay_workflow(history)


async def test_pausing_the_space_stops_an_approved_call_from_running(harness: Harness) -> None:
    """The owner approves, then pauses everything before the run has acted on it: the
    pause wins and the approved call does not happen."""
    harness.llm.script(EMAIL, reply(call("c1", PURGE.name)), final())
    harness.tools.answer(PURGE.name, output("purged"))
    request = harness.request()
    handle = await harness.start(request)
    approval_id = await harness.pending_approval(request.task_id)
    await harness.approve(approval_id)
    await harness.pause()
    await harness.signal(request.task_id, approval_id, approved=True)
    result = await asyncio.wait_for(handle.result(), timeout=30)
    assert (result.status, result.reason) == (RunStatus.ESCALATED, "paused")
    assert harness.tools.commands == []
    assert len(harness.llm.of(EMAIL)) == 1


async def test_a_task_delegated_to_a_paused_agent_does_not_run(harness: Harness) -> None:
    await harness.pause("email.personal")
    harness.llm.script(LEAD, reply(delegate("d1", "email.personal", "Check the tracker.")), final())
    harness.llm.script(EMAIL, final())
    request, result = await harness.run(LEAD)
    # The agent that delegated is not paused: it is told, and goes on to its own answer.
    assert result.status is RunStatus.DONE
    (child,) = await harness.child_tasks(request.task_id)
    assert child["status"] == "failed"
    assert harness.llm.of(EMAIL) == []
    (told,) = await harness.told(LEAD)
    assert (told["type"], told["reason"]) == ("delegation_failed", "agent_paused")


async def test_pausing_the_space_stops_the_run_that_delegated_and_the_delegated_one(
    harness: Harness,
) -> None:
    harness.llm.script(LEAD, reply(delegate("d1", "email.personal", "Check the tracker.")), final())
    harness.llm.script(EMAIL, reply(call("c1", "tracker.get_status")), final())
    harness.tools.answer("tracker.get_status", output("3 applications"))
    answer = harness.llm.complete

    async def paused_meanwhile(request: LLMRequest) -> LLMResponse:
        if request.model == EMAIL.model:
            await harness.pause()
        return await answer(request)

    harness.llm.complete = paused_meanwhile  # type: ignore[method-assign]
    request, result = await harness.run(LEAD)
    assert (result.status, result.reason) == (RunStatus.ESCALATED, "paused")
    (child,) = await harness.child_tasks(request.task_id)
    assert child["status"] == "escalated"
    assert harness.tools.commands == []
    # Neither run asked its model again.
    assert (len(harness.llm.of(LEAD)), len(harness.llm.of(EMAIL))) == (1, 1)


async def test_a_resumed_agent_takes_tasks_again(harness: Harness) -> None:
    await harness.pause("email.personal")
    await harness.pause("email.personal", paused=False)
    harness.llm.script(EMAIL, final())
    _, result = await harness.run()
    assert result.status is RunStatus.DONE

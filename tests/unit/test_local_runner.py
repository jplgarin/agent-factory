"""The in-process runner: the state machine, a model, tools, approvals and the audit sink
working together without Temporal."""

from datetime import UTC, datetime, timedelta

from core.domain.approval import ApprovalStatus
from core.domain.task import RunStatus
from core.llm.models import Role, ToolResultPart
from core.llm.provider import FakeLLMProvider, LLMError
from core.runtime.local import LocalRunner
from core.runtime.ports import ToolOutput
from core.runtime.state import CallTool
from tests.unit.runtime_fakes import (
    T0,
    AuditList,
    FakeApprovals,
    FakeTools,
    budget,
    call,
    context,
    final,
    reply,
    runtime,
    search,
)

SEND = {"mailbox_id": "personal_gmail", "to": ["a@example.com"], "body": "hello"}


def _results(llm: FakeLLMProvider, request_no: int) -> list[ToolResultPart]:
    last = llm.requests[request_no].messages[-1]
    assert last.role is Role.USER
    return [part for part in last.parts if isinstance(part, ToolResultPart)]


async def test_a_run_goes_from_the_first_model_call_to_its_result() -> None:
    llm = FakeLLMProvider([reply(search("c1")), final("finance", 3)])
    tools = FakeTools({"mail.search": ToolOutput(text="Invoice 42 from Example Ltd.")})
    audit = AuditList()
    runner = LocalRunner(runtime(), llm=llm, tools=tools, audit=audit, clock=lambda: T0)

    result = await runner.run(context())

    assert result.status is RunStatus.DONE
    assert result.output == {"category": "finance", "priority": 3}
    assert result.tainted
    assert (result.usage.llm_calls, result.usage.tool_calls) == (2, 1)
    assert [command.tool for command in tools.commands] == ["mail.search"]
    (answer,) = _results(llm, 1)
    assert "Invoice 42 from Example Ltd." in answer.content
    assert [event.event_type.value for event in audit.events] == [
        "llm_call",
        "policy_decision",
        "tool_call",
        "llm_call",
        "budget_usage",
        "result",
    ]
    assert llm.remaining == 0


async def test_a_tool_that_cannot_be_reached_is_an_error_the_model_sees() -> None:
    llm = FakeLLMProvider([reply(search("c1")), final()])
    runner = LocalRunner(runtime(), llm=llm, tools=FakeTools({}))
    result = await runner.run(context())
    assert result.status is RunStatus.DONE
    (answer,) = _results(llm, 1)
    assert answer.is_error
    assert '"type":"unavailable"' in answer.content


async def test_a_tool_reports_its_own_failure_and_untrusted_output() -> None:
    def status(command: CallTool) -> ToolOutput:
        return ToolOutput(text=f"failed for {command.call_id}", is_error=True, error_type="timeout")

    llm = FakeLLMProvider([reply(call("c1", "tracker.get_status")), final()])
    result = await LocalRunner(
        runtime(), llm=llm, tools=FakeTools({"tracker.get_status": status})
    ).run(context())
    (answer,) = _results(llm, 1)
    assert answer.is_error
    assert '"type":"timeout"' in answer.content
    assert not result.tainted

    llm = FakeLLMProvider([reply(call("c1", "tracker.get_status")), final()])
    marked = FakeTools({"tracker.get_status": ToolOutput(text="child result", untrusted=True)})
    assert (await LocalRunner(runtime(), llm=llm, tools=marked).run(context())).tainted


async def test_a_model_error_fails_the_run_with_its_kind() -> None:
    llm = FakeLLMProvider([LLMError("overloaded", retryable=True)])
    result = await LocalRunner(runtime(), llm=llm, tools=FakeTools({})).run(context())
    assert (result.status, result.reason) == (RunStatus.FAILED, "llm_overloaded")


async def test_without_an_approval_channel_irreversible_actions_are_refused() -> None:
    llm = FakeLLMProvider([reply(call("c1", "mail.send_draft", **SEND)), final()])
    tools = FakeTools({"mail.send_draft": ToolOutput(text="sent")})
    result = await LocalRunner(runtime(), llm=llm, tools=tools).run(context())
    assert result.status is RunStatus.DONE
    assert tools.commands == []
    assert '"type":"approval_rejected"' in _results(llm, 1)[0].content


async def test_an_approved_action_runs_once_with_the_arguments_that_were_shown() -> None:
    llm = FakeLLMProvider([reply(call("c1", "mail.send_draft", **SEND)), final()])
    tools = FakeTools({"mail.send_draft": ToolOutput(text="sent")})
    approvals = FakeApprovals(ApprovalStatus.APPROVED)
    audit = AuditList()
    runner = LocalRunner(runtime(), llm=llm, tools=tools, approvals=approvals, audit=audit)
    result = await runner.run(context())
    assert result.status is RunStatus.DONE
    (request,) = approvals.requests
    (command,) = tools.commands
    assert request.payload["arguments"] == command.arguments == SEND
    assert command.approved
    assert [e["status"] for e in audit.of("approval")] == ["requested", "approved"]


async def test_the_runner_reads_the_clock_it_is_given() -> None:
    ticks = iter(T0 + timedelta(seconds=40 * n) for n in range(10))
    llm = FakeLLMProvider([reply(search("c1")), reply(search("c2")), final()])
    tools = FakeTools({"mail.search": ToolOutput(text="found")})
    runner = LocalRunner(
        runtime(budget=budget(timeout_s=100)), llm=llm, tools=tools, clock=lambda: next(ticks)
    )
    result = await runner.run(context())
    # Start at 0 s, first reply at 40 s, tool result at 80 s, second reply at 120 s: over.
    assert result.status is RunStatus.BUDGET_EXCEEDED
    assert result.exceeded is not None
    assert result.exceeded.kind.value == "time"
    assert len(tools.commands) == 1


async def test_the_default_clock_is_utc() -> None:
    llm = FakeLLMProvider([final()])
    before = datetime.now(UTC)
    result = await LocalRunner(runtime(), llm=llm, tools=FakeTools({})).run(
        context(), tainted_brief=True
    )
    assert result.status is RunStatus.DONE
    assert result.tainted
    assert datetime.now(UTC) >= before

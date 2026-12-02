"""SPEC 2.8 and 6: each budget type (steps, tokens, cost, time) stops a run cleanly, with a
structured result and without an exception."""

from decimal import Decimal
from typing import Any

import pytest

from core.domain.approval import ApprovalStatus
from core.domain.task import RunStatus
from core.llm.models import StopReason, TextPart
from core.runtime.budget import BudgetExceeded, BudgetKind, RunUsage, elapsed_s, exceeded
from core.runtime.machine import RuntimeSettings
from core.runtime.state import CallLLM, CallTool, Finish, LLMFailed, Phase, RequestApproval
from tests.unit.runtime_fakes import (
    MODEL,
    PRICES,
    T0,
    Run,
    at,
    budget,
    call,
    final,
    reply,
    runtime,
    search,
    usage,
)

SEND = {"mailbox_id": "personal_gmail", "to": ["a@example.com"], "body": "hello"}


def _run(**limits: Any) -> Run:
    return Run(runtime(budget=budget(**limits)))


def _stopped(run: Run, kind: BudgetKind) -> BudgetExceeded:
    """The run ended cleanly for `kind`: a Finish command, a result, and both audit events."""
    command = run.command
    assert isinstance(command, Finish)
    result = command.result
    assert result.status is RunStatus.BUDGET_EXCEEDED
    assert result.exceeded is not None
    assert result.exceeded.kind is kind
    assert (result.output, result.reason) == (None, None)
    assert (run.state.phase, run.state.awaiting) == (Phase.BUDGET_EXCEEDED, None)
    assert run.state.result == result
    assert run.events("budget_usage")[-1]["exceeded"] == kind.value
    assert run.events("result")[-1]["status"] == "budget_exceeded"
    return result.exceeded


def test_steps_a_model_call_and_a_tool_call_are_one_step_each() -> None:
    run = _run(max_steps=3)
    run.llm(reply(search("c1")))
    run.tool("found")
    assert run.state.usage.steps == 2
    run.llm(reply(search("c2")))
    over = _stopped(run, BudgetKind.STEPS)
    assert (over.limit, over.used) == (3, 3)
    # The third step was the model call that proposed c2; c2 itself never ran.
    assert run.state.usage.tool_calls == 1


def test_steps_the_model_is_not_called_once_they_are_used_up() -> None:
    run = _run(max_steps=2)
    run.llm(reply(search("c1")))
    run.tool("found")
    assert _stopped(run, BudgetKind.STEPS).used == 2
    assert run.state.usage.llm_calls == 1


def test_steps_a_run_that_fits_exactly_finishes() -> None:
    run = _run(max_steps=3)
    run.llm(reply(search("c1")))
    run.tool("found")
    assert run.llm(final()).result.status is RunStatus.DONE


def test_steps_denied_calls_cost_no_step_but_the_model_calls_bound_the_run() -> None:
    run = _run(max_steps=3)
    for n in range(3):
        assert run.state.usage.steps == n
        run.llm(reply(call(f"c{n}", "mail.delete")))
    assert _stopped(run, BudgetKind.STEPS).used == 3
    assert run.state.usage.tool_calls == 0


def test_tokens_the_run_stops_once_they_are_used_up() -> None:
    run = _run(max_tokens=5000)
    run.llm(reply(search("c1"), tokens=usage(4000, 1000)))
    over = _stopped(run, BudgetKind.TOKENS)
    assert (over.limit, over.used, over.projected) == (5000, 5000, None)
    assert run.state.usage.tool_calls == 0


def test_tokens_cached_tokens_count_too() -> None:
    run = _run(max_tokens=5000)
    run.llm(
        reply(search("c1"), tokens=usage(10, 10, cache_read_tokens=4000, cache_write_tokens=980))
    )
    assert _stopped(run, BudgetKind.TOKENS).used == 5000


def test_tokens_a_call_whose_prompt_cannot_fit_is_not_made() -> None:
    run = _run(max_tokens=1500)
    run.llm(reply(search("c1"), tokens=usage(700, 10)))
    # The result adds about 700 estimated tokens to a prompt of about 660. With 710 already
    # used, the next call cannot fit in 1,500.
    run.tool("x" * 3000)
    over = _stopped(run, BudgetKind.TOKENS)
    assert over.used == 710
    assert over.projected is not None
    assert over.projected > over.limit
    assert run.state.usage.llm_calls == 1


def test_tokens_the_output_of_a_call_is_capped_to_what_is_left() -> None:
    run = _run(max_tokens=3000)
    first = run.command
    assert isinstance(first, CallLLM)
    cap = first.request.max_output_tokens
    assert 0 < cap < RuntimeSettings().max_output_tokens
    prompt = 3000 - cap
    # If the model uses the whole cap, the budget is met exactly and never passed.
    run.llm(
        reply(
            TextPart(text='{"category": "fin'),
            stop=StopReason.MAX_TOKENS,
            tokens=usage(prompt, cap),
        )
    )
    assert _stopped(run, BudgetKind.TOKENS).used == 3000


def test_tokens_a_capped_call_that_runs_out_of_room_is_a_budget_stop_not_a_failure() -> None:
    run = _run(max_tokens=3000)
    cap = run.command.request.max_output_tokens
    # The provider counted fewer prompt tokens than the estimate, so the total stays under the
    # limit. The reply was still cut by the budget's cap.
    run.llm(reply(TextPart(text="{"), stop=StopReason.MAX_TOKENS, tokens=usage(100, cap)))
    over = _stopped(run, BudgetKind.TOKENS)
    assert over.used == 100 + cap < over.limit


def test_cost_the_run_stops_once_it_is_spent() -> None:
    run = _run(max_cost_usd=Decimal("0.002"))
    # 1000 prompt tokens at 1 per million and 100 output tokens at 10 per million: 0.002.
    run.llm(reply(search("c1"), tokens=usage(1000, 100)))
    over = _stopped(run, BudgetKind.COST)
    assert (over.limit, over.used) == (Decimal("0.002"), Decimal("0.002"))
    assert run.state.usage.tool_calls == 0


def test_cost_a_call_that_may_not_fit_even_without_output_is_not_made() -> None:
    run = _run(max_cost_usd=Decimal("0.0015"))
    run.llm(reply(search("c1"), tokens=usage(900, 10)))
    assert run.state.usage.cost_usd == Decimal("0.001")
    run.tool("found")
    over = _stopped(run, BudgetKind.COST)
    assert over.used == Decimal("0.001")
    assert over.projected is not None
    assert over.projected > over.limit
    assert run.state.usage.llm_calls == 1


def test_cost_the_output_of_a_call_is_capped_to_what_the_money_left_buys() -> None:
    limit = Decimal("0.01")
    machine = runtime(budget=budget(max_cost_usd=limit))
    run = Run(machine)
    request = run.command.request
    cap = request.max_output_tokens
    assert 0 < cap < RuntimeSettings().max_output_tokens
    estimate = machine.config.counter.count(request.model_dump_json())
    price = PRICES.price(MODEL)
    # A reply of `cap` tokens fits the budget even if the whole prompt is billed at the
    # dearest rate, and one more output token would not fit for the estimated prompt.
    for prompt_tokens in (0, 300, 663):
        assert price.worst_case(prompt_tokens, cap) <= limit
    assert estimate >= 663
    assert price.worst_case(663, cap + 1) > limit
    run.llm(reply(TextPart(text="{"), stop=StopReason.MAX_TOKENS, tokens=usage(10, cap)))
    over = _stopped(run, BudgetKind.COST)
    assert over.used < limit


def test_time_the_run_stops_at_the_deadline() -> None:
    run = _run(timeout_s=60)
    assert run.command.timeout_s == 60
    run.llm(reply(search("c1")), seconds=59.5)
    assert isinstance(run.command, CallTool)
    run.tool("found", seconds=60)
    over = _stopped(run, BudgetKind.TIME)
    assert (over.limit, over.used) == (60, 60)
    assert run.state.usage.llm_calls == 1


def test_time_a_tool_is_not_started_after_the_deadline() -> None:
    run = _run(timeout_s=60)
    run.llm(reply(search("c1")), seconds=61)
    _stopped(run, BudgetKind.TIME)
    assert run.state.usage.tool_calls == 0


def test_time_commands_carry_the_time_that_is_left() -> None:
    run = _run(timeout_s=60)
    command = run.llm(reply(search("c1")), seconds=55)
    # The tool's own limit is 10 s, but only 5 s of the run are left.
    assert command.timeout_s == 5
    command = run.tool("found", seconds=58)
    assert isinstance(command, CallLLM)
    assert command.timeout_s == 2


def test_time_waiting_for_the_owner_is_not_charged() -> None:
    run = _run(timeout_s=60)
    command = run.llm(reply(call("c1", "mail.send_draft", **SEND)), seconds=10)
    assert isinstance(command, RequestApproval)
    two_hours = 10 + 2 * 3600
    command = run.approval(ApprovalStatus.APPROVED, seconds=two_hours)
    assert isinstance(command, CallTool)
    assert run.state.usage.approval_wait_s == 2 * 3600
    assert command.timeout_s == 10
    command = run.tool("sent", seconds=two_hours + 5)
    assert isinstance(command, CallLLM)
    assert command.timeout_s == 45
    run.llm(reply(search("c2")), seconds=two_hours + 51)
    assert _stopped(run, BudgetKind.TIME).used == 61
    assert run.events("budget_usage")[-1]["approval_wait_s"] == 7200


def test_a_model_call_that_fails_once_the_time_is_used_up_stops_for_the_time_budget() -> None:
    """The caller waits for a model call no longer than the run has left. When that wait
    ends the call, the run stopped for its time budget, and that is what it reports."""
    run = _run(timeout_s=60)
    command = run.feed(LLMFailed(error="timeout"), seconds=60)
    assert _stopped(run, BudgetKind.TIME).used == 60
    assert command.result.reason is None
    # A call that fails with time to spare is a failure of the model call.
    early = _run(timeout_s=60)
    command = early.feed(LLMFailed(error="timeout"), seconds=59)
    assert (command.result.status, command.result.reason) == (RunStatus.FAILED, "llm_timeout")


def test_a_run_inside_every_budget_reports_what_it_used() -> None:
    run = _run()
    run.llm(reply(search("c1"), tokens=usage(1000, 100)), seconds=1)
    run.tool("found", seconds=2)
    command = run.llm(final(tokens=usage(1200, 50)), seconds=3.25)
    assert command.result.status is RunStatus.DONE
    (spent,) = run.events("budget_usage")
    assert spent == {
        "steps": 3,
        "llm_calls": 2,
        "tool_calls": 1,
        "tokens": 2350,
        "cost_usd": "0.003700",
        "delegations": 0,
        "elapsed_s": 3.25,
        "approval_wait_s": 0.0,
        "limits": {
            "max_steps": 20,
            "max_tokens": 50000,
            "max_cost_usd": "1",
            "timeout_s": 300,
        },
        "exceeded": None,
    }


@pytest.mark.parametrize(
    ("spent", "seconds", "kind"),
    [
        (RunUsage(), 299.9, None),
        (RunUsage(), 300, BudgetKind.TIME),
        (RunUsage(llm_calls=12, tool_calls=8), 0, BudgetKind.STEPS),
        (RunUsage(llm_calls=12, tool_calls=7), 0, None),
        (RunUsage(input_tokens=49_999), 0, None),
        (
            RunUsage(input_tokens=20_000, output_tokens=10_000, cache_read_tokens=20_000),
            0,
            BudgetKind.TOKENS,
        ),
        (RunUsage(cost_usd=Decimal("0.999999")), 0, None),
        (RunUsage(cost_usd=Decimal("1")), 0, BudgetKind.COST),
        (RunUsage(approval_wait_s=100), 399.9, None),
        (RunUsage(approval_wait_s=100), 400, BudgetKind.TIME),
    ],
)
def test_a_budget_is_used_up_exactly_at_its_limit(
    spent: RunUsage, seconds: float, kind: BudgetKind | None
) -> None:
    over = exceeded(budget(), spent, T0, at(seconds))
    assert (None if over is None else over.kind) == kind


def test_elapsed_time_never_goes_below_zero() -> None:
    assert elapsed_s(RunUsage(approval_wait_s=50), T0, at(10)) == 0
    assert RunUsage().with_approval_wait(-5).approval_wait_s == 0

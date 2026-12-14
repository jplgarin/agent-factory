"""Delegation as child workflows (SPEC 4.5, ADR 0001 decision 6): a delegated task is a
workflow of its own in the same space, with its own agent, budget and permissions."""

import asyncio
import json
import uuid
from decimal import Decimal
from typing import Any

import pytest
from temporalio.client import WorkflowFailureError

from apps.worker.messages import RunRequest
from core.domain.agent import AgentSpec
from core.domain.space import Space
from core.domain.task import RunStatus
from core.runtime.state import RunResult
from tests.db.workflows.conftest import EMAIL, LEAD, RESEARCH, Harness, output
from tests.unit.runtime_fakes import call, delegate, final, reply, search, usage

SEND = {"mailbox_id": "personal_gmail", "to": ["a@example.com"], "body": "hello"}


def _spec(base: AgentSpec, **changes: Any) -> AgentSpec:
    return AgentSpec.model_validate(base.model_dump() | changes)


async def test_a_delegated_task_runs_as_its_own_workflow_and_reports_back(
    harness: Harness,
) -> None:
    harness.llm.script(LEAD, reply(delegate("d1", "email.personal", "Check the tracker.")), final())
    harness.llm.script(EMAIL, reply(call("c1", "tracker.get_status")), final("bookings", 4))
    harness.tools.answer("tracker.get_status", output("3 applications"))
    request, result = await harness.run(LEAD)
    assert result.status is RunStatus.DONE

    (child,) = await harness.child_tasks(request.task_id)
    assert (child["agent_id"], child["origin"], child["status"]) == (
        "email.personal",
        "agent",
        "succeeded",
    )
    assert child["requested_by"] == "orchestrator.personal"
    # The orchestrator read the child's answer.
    (told,) = await harness.told(LEAD)
    assert told == {"status": "done", "output": {"category": "bookings", "priority": 4}}
    # What the child spent is part of what the task spent.
    child_result = RunResult.model_validate_json(child["result"])
    assert (child_result.usage.llm_calls, child_result.usage.tool_calls) == (2, 1)
    assert (result.usage.llm_calls, result.usage.tool_calls) == (4, 1)
    assert result.usage.delegations == 1
    assert result.usage.cost_usd == child_result.usage.cost_usd * 2

    # Each task has its own trail, and the parent's names the child.
    parent_events = await harness.events(request.task_id)
    delegations = [payload for kind, payload in parent_events if kind == "delegation"]
    assert [d["status"] for d in delegations] == ["started", "done"]
    assert delegations[0]["child_task_id"] == str(child["id"])
    child_events = await harness.events(child["id"])
    assert child_events[0][0] == "task_created"
    assert child_events[0][1]["parent_task_id"] == str(request.task_id)
    assert child_events[0][1]["depth"] == 1
    # The child's brief is the delegation brief and nothing of the parent's conversation.
    first = harness.llm.of(EMAIL)[0]
    assert "Check the tracker." in first.messages[0].parts[0].text  # type: ignore[union-attr]
    assert len(first.messages) == 1


async def test_a_delegated_task_gets_no_more_budget_than_the_run_has_left(
    harness: Harness,
) -> None:
    """The orchestrator has used 30,000 of its 50,000 tokens when it delegates. The email
    agent's own budget is 50,000. It gets the 20,000 that are left and stops there, and the
    whole tree has then spent exactly the task's budget and not a token more."""
    harness.llm.script(LEAD, reply(delegate("d1"), tokens=usage(29_980, 20)), final())
    harness.llm.script(
        EMAIL,
        *(reply(call(f"c{n}", "tracker.get_status"), tokens=usage(4_980, 20)) for n in range(6)),
    )
    harness.tools.answer("tracker.get_status", output("ok"))
    request, result = await harness.run(LEAD)
    (child,) = await harness.child_tasks(request.task_id)
    given = json.loads(child["budget"])
    assert (given["max_tokens"], given["max_steps"]) == (20_000, 19)
    assert Decimal(given["max_cost_usd"]) == Decimal("1") - result.usage.cost_usd + (
        RunResult.model_validate_json(child["result"]).usage.cost_usd
    )
    child_result = RunResult.model_validate_json(child["result"])
    assert child_result.status is RunStatus.BUDGET_EXCEEDED
    assert child_result.exceeded is not None
    assert child_result.exceeded.kind.value == "tokens"
    assert child_result.usage.tokens == 20_000
    assert child["status"] == "budget_exceeded"
    # Nothing is left for the orchestrator's own next model call.
    assert result.status is RunStatus.BUDGET_EXCEEDED
    assert result.usage.tokens == 50_000
    assert len(harness.llm.of(LEAD)) == 1


async def test_delegations_of_one_reply_run_side_by_side_with_their_own_permissions(
    harness: Harness,
) -> None:
    """Both agents declare the search tool. The email agent holds the mailbox and may use
    it. The researcher holds none and may not: nothing was handed down with the task."""
    harness.llm.script(
        LEAD,
        reply(delegate("d1", "email.personal"), delegate("d2", "researcher.personal")),
        final(),
    )
    harness.llm.script(EMAIL, reply(search("c1")), final())
    harness.llm.script(RESEARCH, reply(search("c1")), final())
    harness.tools.answer("mail.search", output("one message"))
    request, result = await harness.run(LEAD)
    assert result.status is RunStatus.DONE
    children = await harness.child_tasks(request.task_id)
    assert [c["agent_id"] for c in children] == ["email.personal", "researcher.personal"]
    assert [c["status"] for c in children] == ["succeeded", "succeeded"]
    # Equal parts of what was left, each no larger than the agent's own budget.
    budgets = [json.loads(c["budget"]) for c in children]
    assert sum(b["max_steps"] for b in budgets) <= 19
    assert budgets[1]["max_tokens"] == RESEARCH.budgets.max_tokens
    # One search ran: the email agent's.
    assert len(harness.tools.commands) == 1
    assert (await harness.told(RESEARCH))[0]["rule"] == "arguments.limit"
    assert [r.get("status") for r in await harness.told(LEAD)] == [None, "done"]
    assert result.usage.delegations == 2


async def test_what_a_delegated_run_read_taints_the_run_that_delegated(harness: Harness) -> None:
    harness.llm.script(LEAD, reply(delegate("d1", "email.personal")), final())
    harness.llm.script(EMAIL, reply(search("c1")), final())
    harness.tools.answer("mail.search", output("an email body"))
    request, result = await harness.run(LEAD)
    assert result.tainted is True
    parent = await harness.row("SELECT id, tainted FROM runs WHERE task_id = $1", request.task_id)
    assert parent["tainted"] is True
    (told,) = await harness.told(LEAD)
    assert told["text"].startswith('<untrusted_data source="delegate:email.personal" id="')
    episode = await harness.row("SELECT trust FROM memory_episodes WHERE run_id = $1", parent["id"])
    assert episode["trust"] == "untrusted"


async def test_a_tainted_run_hands_its_taint_down(harness: Harness) -> None:
    """The brief was written by a run that had read untrusted text, so the delegated run
    starts tainted and is refused the irreversible tool without an approval being asked."""
    harness.llm.script(LEAD, reply(delegate("d1", "email.personal")), final())
    harness.llm.script(EMAIL, reply(call("c1", "mail.send_draft", **SEND)), final())
    request, result = await harness.run(LEAD, tainted_brief=True)
    assert result.status is RunStatus.DONE
    (child,) = await harness.child_tasks(request.task_id)
    assert child["tainted"] is True
    assert (await harness.told(EMAIL))[0]["rule"] == "taint.external_effect"
    assert (
        await harness.conn.fetchval(
            "SELECT count(*) FROM approvals WHERE task_id = $1", child["id"]
        )
        == 0
    )


async def test_a_chain_of_delegations_goes_two_levels_deep_and_no_further(
    harness: Harness,
) -> None:
    harness.llm.script(LEAD, reply(delegate("d1", "researcher.personal")), final())
    harness.llm.script(RESEARCH, reply(delegate("d1", "email.personal")), final())
    harness.llm.script(EMAIL, final())
    request, result = await harness.run(LEAD)
    assert result.status is RunStatus.DONE
    (middle,) = await harness.child_tasks(request.task_id)
    (last,) = await harness.child_tasks(middle["id"])
    assert (middle["agent_id"], last["agent_id"]) == ("researcher.personal", "email.personal")
    depths = [
        (await harness.events(task_id))[0][1]["depth"]
        for task_id in (request.task_id, middle["id"], last["id"])
    ]
    assert depths == [0, 1, 2]
    assert result.usage.delegations == 2
    # At depth two the agent is not offered the delegation tool at all.
    assert "runtime.delegate" not in [tool.name for tool in harness.llm.of(EMAIL)[0].tools]


STRICT_LEAD = _spec(LEAD, max_delegation_depth=1)


@pytest.mark.parametrize("specs", [(EMAIL, RESEARCH, STRICT_LEAD)])
async def test_the_limit_of_the_first_agent_binds_the_agents_below_it(harness: Harness) -> None:
    """The orchestrator allows one level. The researcher's own spec allows two, and it is
    still refused when it tries to delegate."""
    harness.llm.script(LEAD, reply(delegate("d1", "researcher.personal")), final())
    harness.llm.script(RESEARCH, reply(delegate("d1", "email.personal")), final())
    request, result = await harness.run(STRICT_LEAD)
    assert result.status is RunStatus.DONE
    (middle,) = await harness.child_tasks(request.task_id)
    assert await harness.child_tasks(middle["id"]) == []
    assert (await harness.told(RESEARCH))[0]["rule"] == "delegation.depth"
    assert harness.llm.of(EMAIL) == []


async def test_a_delegation_to_the_other_space_starts_nothing(harness: Harness) -> None:
    harness.llm.script(LEAD, reply(delegate("d1", "email.synaption")), final())
    request, result = await harness.run(LEAD)
    assert result.status is RunStatus.DONE
    assert (await harness.told(LEAD))[0]["rule"] == "delegation.space"
    assert await harness.child_tasks(request.task_id) == []
    assert result.usage.delegations == 0


async def test_a_worker_refuses_a_task_of_the_other_space(harness: Harness) -> None:
    """A request for the other space that reaches this space's queue is not run: the
    worker serves one space and holds only that space's database role."""
    foreign = RunRequest.model_validate(
        harness.request().model_dump()
        | {"space": Space.SYNAPTION, "agent_id": "email.synaption", "task_id": uuid.uuid4()}
    )
    handle = await harness.start(foreign)
    with pytest.raises(WorkflowFailureError):
        await asyncio.wait_for(handle.result(), timeout=30)
    assert harness.llm.requests == []
    other = await harness.database.connect(Space.SYNAPTION.db_role)
    try:
        assert (
            await other.fetchval("SELECT count(*) FROM tasks WHERE id = $1", foreign.task_id) == 0
        )
    finally:
        await other.close()


async def test_a_delegated_workflow_that_is_ended_from_outside_is_reported_to_the_delegator(
    harness: Harness,
) -> None:
    """Someone ends the delegated workflow in Temporal while it waits for an approval. The
    run that delegated is told the task did not finish, and goes on."""
    harness.llm.script(LEAD, reply(delegate("d1", "email.personal")), final())
    harness.llm.script(EMAIL, reply(call("c1", "mail.purge")))
    request = harness.request(LEAD)
    handle = await harness.start(request)
    child = await harness.until("SELECT id FROM tasks WHERE parent_task_id = $1", request.task_id)
    await harness.pending_approval(child["id"])
    await harness.client.get_workflow_handle(str(child["id"])).terminate("test")
    result = await asyncio.wait_for(handle.result(), timeout=30)
    assert result.status is RunStatus.DONE
    assert (await harness.told(LEAD))[0] == {
        "type": "delegation_failed",
        "reason": "child_workflow_failed",
    }
    assert result.usage.delegations == 0

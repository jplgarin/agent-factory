"""SPEC 6, space isolation at the policy and runtime levels.

Every test here tries to make something of one space act on the other, and every attempt must
fail. The database level is covered by tests/db/test_isolation.py.
"""

import json
from typing import Any

import pytest
from pydantic import ValidationError

from core.domain.agent import AgentInstance
from core.domain.policy import Decision
from core.domain.space import Space
from core.policy.engine import PolicyRequest, decide
from core.runtime.machine import ProtocolError, RuntimeConfigError
from core.runtime.state import CallLLM, CallTool, LLMReplied
from tests.unit.runtime_fakes import (
    MAILBOXES,
    ONLY_IN,
    SPEC,
    Run,
    agent,
    call,
    context,
    registry,
    reply,
    runtime,
    search,
)

SPACES = [(Space.PERSONAL, Space.SYNAPTION), (Space.SYNAPTION, Space.PERSONAL)]
pytestmark = pytest.mark.parametrize(("own", "other"), SPACES)


def _decide(own: Space, **overrides: Any) -> Any:
    data: dict[str, Any] = {
        "space": own,
        "agent": agent(own),
        "registry": registry(own),
        "tool": "mail.search",
        "arguments": {"mailbox_id": MAILBOXES[own][0], "query": "x", "limit": 10},
        "tainted": False,
    }
    return decide(PolicyRequest(**(data | overrides)))


def test_policy_allows_the_call_inside_one_space(own: Space, other: Space) -> None:
    """The control: the same call the other tests break is allowed when nothing crosses."""
    assert _decide(own).decision is Decision.ALLOW


def test_policy_denies_an_agent_of_the_other_space(own: Space, other: Space) -> None:
    decision = _decide(own, agent=agent(other))
    assert (decision.decision, decision.rule) == (Decision.DENY, "space.agent")


def test_policy_denies_the_other_spaces_registry(own: Space, other: Space) -> None:
    decision = _decide(own, registry=registry(other))
    assert (decision.decision, decision.rule) == (Decision.DENY, "space.registry")


def test_policy_denies_a_run_in_the_other_space(own: Space, other: Space) -> None:
    """Agent and registry agree with each other but not with the run."""
    decision = _decide(own, space=other)
    assert (decision.decision, decision.rule) == (Decision.DENY, "space.agent")


def test_policy_denies_a_mailbox_of_the_other_space(own: Space, other: Space) -> None:
    for mailbox in MAILBOXES[other]:
        arguments = {"mailbox_id": mailbox, "query": "x", "limit": 10}
        decision = _decide(own, arguments=arguments)
        assert (decision.decision, decision.rule) == (Decision.DENY, "arguments.limit")


def test_policy_denies_a_tool_registered_only_in_the_other_space(own: Space, other: Space) -> None:
    """The agent's spec lists the tool, because one spec serves both spaces (PLAN G5)."""
    assert ONLY_IN[other] in agent(own).tools
    decision = _decide(own, tool=ONLY_IN[other], arguments={})
    assert (decision.decision, decision.rule) == (Decision.DENY, "tool.unregistered")


def test_an_agent_instance_cannot_claim_another_space(own: Space, other: Space) -> None:
    data = agent(own).model_dump()
    with pytest.raises(ValidationError, match="its own space"):
        AgentInstance.model_validate(data | {"space": other})
    with pytest.raises(ValidationError, match="only inside its own space"):
        AgentInstance.model_validate(data | {"can_delegate_to": (f"orchestrator.{other.value}",)})
    assert SPEC.instantiate(own).space is own


def test_a_runtime_refuses_an_agent_of_the_other_space(own: Space, other: Space) -> None:
    with pytest.raises(RuntimeConfigError, match="agent belongs to another space"):
        runtime(own, agent=agent(other))


def test_a_runtime_refuses_the_other_spaces_registry(own: Space, other: Space) -> None:
    with pytest.raises(RuntimeConfigError, match="registry belongs to another space"):
        runtime(own, registry=registry(other))


def test_a_runtime_refuses_a_context_built_for_the_other_space(own: Space, other: Space) -> None:
    with pytest.raises(RuntimeConfigError, match="another space or agent"):
        Run(runtime(own), context(other))


def test_a_runtime_refuses_the_state_of_a_run_in_the_other_space(own: Space, other: Space) -> None:
    foreign = Run(runtime(other)).state
    with pytest.raises(ProtocolError, match="another run"):
        runtime(own).step(foreign, LLMReplied(response=reply(search())), now=foreign.started_at)


def test_a_run_cannot_reach_a_mailbox_of_the_other_space(own: Space, other: Space) -> None:
    """Whatever the model proposes, no command is issued for the other space's mailbox."""
    run = Run(runtime(own))
    for n, mailbox in enumerate(MAILBOXES[other]):
        command = run.llm(reply(search(f"c{n}", mailbox)))
        assert isinstance(command, CallLLM)
        error = json.loads(command.request.messages[-1].parts[-1].content)["error"]  # type: ignore[union-attr]
        assert (error["type"], error["rule"]) == ("policy_denied", "arguments.limit")
    assert run.state.usage.tool_calls == 0
    assert all(e["decision"] == "deny" for e in run.events("policy_decision"))


def test_a_run_cannot_call_a_tool_that_exists_only_in_the_other_space(
    own: Space, other: Space
) -> None:
    run = Run(runtime(own))
    offered = [t.name for t in run.command.request.tools]
    assert ONLY_IN[own] in offered
    assert ONLY_IN[other] not in offered
    command = run.llm(reply(call("c1", ONLY_IN[other])))
    assert isinstance(command, CallLLM)
    (decision,) = run.events("policy_decision")
    assert (decision["decision"], decision["rule"]) == ("deny", "tool.unregistered")
    assert run.state.usage.tool_calls == 0


def test_every_command_and_audit_event_of_a_run_carries_its_own_space(
    own: Space, other: Space
) -> None:
    run = Run(runtime(own))
    commands = [run.command, run.llm(reply(search("c1", MAILBOXES[own][0])))]
    assert isinstance(commands[-1], CallTool)
    commands.append(run.tool("found"))
    assert {command.space for command in commands} == {own}
    assert {event.space for event in run.audit} == {own}

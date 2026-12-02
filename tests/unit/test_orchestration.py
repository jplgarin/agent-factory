"""The agent registry and the rules for handing a task to another agent (SPEC 4.5)."""

from typing import Any

import pytest
from pydantic import ValidationError

from core.domain.agent import AgentSpec
from core.domain.policy import Decision
from core.domain.space import Space
from core.orchestration.brief import DelegationBrief, TaskBrief
from core.orchestration.registry import AgentRegistry, AgentRegistryError
from core.policy.engine import DelegationRequest, decide_delegation
from tests.unit.runtime_fakes import MAILBOXES, ORCHESTRATOR, RESEARCHER, SPEC, agents, orchestrator


def _spec(base: AgentSpec, **changes: Any) -> AgentSpec:
    return AgentSpec.model_validate(base.model_dump() | changes)


def test_a_registry_holds_one_instance_per_agent_of_its_space() -> None:
    registry = agents(Space.SYNAPTION)
    assert registry.space is Space.SYNAPTION
    assert [agent.id for agent in registry.instances()] == [
        "email.synaption",
        "orchestrator.synaption",
        "researcher.synaption",
    ]
    assert {agent.space for agent in registry.instances()} == {Space.SYNAPTION}
    email = registry.get("email.synaption")
    assert email is not None
    assert email.permissions["mailboxes"] == MAILBOXES[Space.SYNAPTION]
    assert email.description == SPEC.description


def test_a_registry_does_not_know_the_agents_of_the_other_space() -> None:
    registry = agents(Space.PERSONAL)
    assert registry.get("email.synaption") is None
    assert registry.get("email") is None


def test_an_agent_that_does_not_list_the_space_is_left_out() -> None:
    personal_only = _spec(RESEARCHER, spaces=[Space.PERSONAL], can_delegate_to=[])
    assert [a.id for a in AgentRegistry(Space.SYNAPTION, (SPEC, personal_only)).instances()] == [
        "email.synaption"
    ]


def test_delegates_are_listed_in_id_order() -> None:
    registry = agents()
    assert [a.id for a in registry.delegates_of(orchestrator())] == [
        "email.personal",
        "researcher.personal",
    ]
    email = registry.get("email.personal")
    assert email is not None
    assert registry.delegates_of(email) == ()


def test_a_registry_refuses_the_same_agent_twice() -> None:
    with pytest.raises(AgentRegistryError, match="email is defined twice"):
        AgentRegistry(Space.PERSONAL, (SPEC, SPEC))


def test_a_registry_refuses_permissions_for_an_agent_that_does_not_run_here() -> None:
    with pytest.raises(AgentRegistryError, match="do not run here: tracker"):
        AgentRegistry(Space.PERSONAL, (SPEC,), {"tracker": {"mailboxes": ("x",)}})
    personal_only = _spec(SPEC, spaces=[Space.PERSONAL])
    with pytest.raises(AgentRegistryError, match="do not run here: email"):
        AgentRegistry(Space.SYNAPTION, (personal_only,), {"email": {"mailboxes": ("x",)}})


def test_a_registry_refuses_a_delegate_that_does_not_run_in_the_space() -> None:
    """An orchestrator in both spaces cannot name an agent that exists in only one of them."""
    personal_only = _spec(SPEC, spaces=[Space.PERSONAL])
    specs = (personal_only, RESEARCHER, ORCHESTRATOR)
    assert AgentRegistry(Space.PERSONAL, specs).get("orchestrator.personal") is not None
    with pytest.raises(AgentRegistryError, match=r"email\.synaption"):
        AgentRegistry(Space.SYNAPTION, specs)


def test_a_brief_is_typed_and_bounded() -> None:
    brief = DelegationBrief(objective="Find it.", expected_output_schema="triage")
    assert (brief.context, brief.constraints, brief.success_criteria, brief.topic) == (
        "",
        (),
        (),
        None,
    )
    for bad in (
        {"objective": ""},
        {"objective": "x" * 4001},
        {"objective": "x", "constraints": [""]},
        {"objective": "x", "success_criteria": ["y"] * 21},
        {"objective": "x", "topic": "Not A Key"},
        {"objective": "x", "permissions": {"mailboxes": ["a"]}},
    ):
        with pytest.raises(ValidationError):
            TaskBrief.model_validate(bad)
    with pytest.raises(ValidationError):
        DelegationBrief.model_validate({"objective": "x"})


def _decide(**overrides: Any) -> Any:
    data: dict[str, Any] = {
        "space": Space.PERSONAL,
        "agent": orchestrator(),
        "agents": agents(),
        "target": "email.personal",
        "expected_output_schema": "triage",
        "depth": 0,
        "depth_limit": 2,
    }
    return decide_delegation(DelegationRequest(**(data | overrides)))


def test_a_declared_delegation_inside_the_space_is_allowed() -> None:
    decision = _decide()
    assert (decision.decision, decision.rule) == (Decision.ALLOW, "allow")


@pytest.mark.parametrize(
    ("overrides", "rule"),
    [
        ({"agent": orchestrator(Space.SYNAPTION)}, "space.agent"),
        ({"agents": agents(Space.SYNAPTION)}, "space.registry"),
        ({"target": "email"}, "delegation.unknown_agent"),
        ({"target": "email.synaption"}, "delegation.space"),
        ({"target": "tracker.personal"}, "delegation.undeclared"),
        ({"agents": AgentRegistry(Space.PERSONAL, ())}, "delegation.unknown_agent"),
        ({"depth": 2}, "delegation.depth"),
        ({"depth": 1, "depth_limit": 1}, "delegation.depth"),
        ({"depth_limit": 0}, "delegation.depth"),
        ({"expected_output_schema": "report"}, "delegation.output_schema"),
    ],
)
def test_each_delegation_rule_denies(overrides: dict[str, Any], rule: str) -> None:
    decision = _decide(**overrides)
    assert (decision.decision, decision.rule) == (Decision.DENY, rule)


def test_a_delegation_just_inside_the_depth_limit_is_allowed() -> None:
    assert _decide(depth=1, depth_limit=2).decision is Decision.ALLOW


@pytest.mark.parametrize(
    ("overrides", "rule"),
    [
        # Each case breaks two rules; the earlier one decides.
        ({"agent": orchestrator(Space.SYNAPTION), "target": "email.synaption"}, "space.agent"),
        ({"target": "email.synaption", "depth": 5}, "delegation.space"),
        ({"target": "tracker.personal", "depth": 5}, "delegation.undeclared"),
        ({"depth": 5, "expected_output_schema": "report"}, "delegation.depth"),
    ],
)
def test_delegation_rules_apply_in_order(overrides: dict[str, Any], rule: str) -> None:
    assert _decide(**overrides).rule == rule


def test_the_other_spaces_agent_is_denied_even_when_declared() -> None:
    """A spec cannot be made to point across spaces, and the engine checks again anyway."""
    with pytest.raises(ValidationError, match="only inside its own space"):
        orchestrator(can_delegate_to=("email.synaption",))

"""Policy engine (SPEC 4.6): decides whether a tool call the model proposed may run.

`decide` is a pure function. The first rule that applies gives the decision, and its name is
recorded with it. Rules, in order:

1. `space.agent`: deny. The agent instance belongs to another space than the run.
2. `space.registry`: deny. The tool registry belongs to another space than the run.
3. `tool.undeclared`: deny. The agent's spec does not list the tool.
4. `tool.unregistered`: deny. The tool is not registered in this space: it is switched off,
   or it exists only in the other space.
5. `taint.external_effect`: deny. The run has read untrusted text and the tool is
   irreversible or can pass data outside the system (PLAN G7).
6. `arguments.limit`: deny. An argument is outside what the agent's permissions allow.
7. `risk.irreversible`: require approval. The tool is irreversible.
8. `allow`: none of the above.

A denial is an answer the model receives, not an exception: the run goes on without the tool.

`decide_delegation` does the same for handing a task to another agent (SPEC 4.5). Rules, in
order:

1. `space.agent` and `space.registry`: deny. As above, for the agent registry.
2. `delegation.unknown_agent`: deny. The name is not an agent instance ID.
3. `delegation.space`: deny. The named agent belongs to another space.
4. `delegation.undeclared`: deny. The agent's spec does not list the target.
5. `delegation.unknown_agent`: deny. No such agent runs in this space.
6. `delegation.depth`: deny. The chain of delegations is as deep as it may get.
7. `delegation.output_schema`: deny. The output asked for is not the one the target produces.
8. `allow`: none of the above. A delegation never needs approval: the delegated run has its
   own permissions and every tool it calls is decided on its own.
"""

from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, JsonValue

from core.domain.agent import AgentInstance, parse_instance_id
from core.domain.policy import Decision, PolicyDecision
from core.domain.space import Space
from core.domain.tool import ArgumentLimit, LimitMatch, ToolDefinition, ToolRisk
from core.orchestration.registry import AgentRegistry
from core.tools.registry import ToolRegistry


class PolicyRequest(BaseModel):
    """One proposed tool call and everything the decision depends on.

    `arguments` have already been validated against the tool's input model whenever the tool
    is declared and registered. For any other tool the call is denied before they are read.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    space: Space
    agent: AgentInstance
    registry: ToolRegistry
    tool: str
    arguments: Mapping[str, JsonValue]
    tainted: bool


def _deny(rule: str, reason: str) -> PolicyDecision:
    return PolicyDecision(decision=Decision.DENY, rule=rule, reason=reason)


def _values(value: JsonValue) -> list[str] | None:
    """The strings a limit applies to, or None if the value is not text or a list of text."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        return [entry for entry in value if isinstance(entry, str)]
    return None


def _within(limit: ArgumentLimit, value: str, allowed: tuple[str, ...]) -> bool:
    if limit.match is LimitMatch.PREFIX:
        return any(value.startswith(prefix) for prefix in allowed)
    return value in allowed


def _limit_problem(
    limit: ArgumentLimit, arguments: Mapping[str, JsonValue], agent: AgentInstance
) -> str | None:
    value = arguments.get(limit.argument)
    if value is None:
        return None
    allowed = agent.permissions.get(limit.permission)
    if not allowed:
        return f"the agent holds no '{limit.permission}' permission"
    values = _values(value)
    if values is None:
        return f"argument '{limit.argument}' is not text, so its limit cannot be checked"
    if all(_within(limit, entry, allowed) for entry in values):
        return None
    return f"argument '{limit.argument}' is outside the agent's '{limit.permission}' permission"


def _can_reach_outside(tool: ToolDefinition) -> bool:
    return tool.external_effect or tool.risk is ToolRisk.IRREVERSIBLE


def decide(request: PolicyRequest) -> PolicyDecision:
    agent, registry = request.agent, request.registry
    if agent.space is not request.space:
        return _deny("space.agent", "the agent belongs to another space")
    if registry.space is not request.space:
        return _deny("space.registry", "the tool registry belongs to another space")
    if request.tool not in agent.tools:
        return _deny("tool.undeclared", "the agent does not declare this tool")
    tool = registry.get(request.tool)
    if tool is None:
        return _deny("tool.unregistered", "the tool is not registered in this space")
    if request.tainted and _can_reach_outside(tool):
        return _deny(
            "taint.external_effect",
            "the run has read untrusted content and this tool can act outside the system",
        )
    for limit in tool.argument_limits:
        problem = _limit_problem(limit, request.arguments, agent)
        if problem is not None:
            return _deny("arguments.limit", problem)
    if tool.risk is ToolRisk.IRREVERSIBLE:
        return PolicyDecision(
            decision=Decision.REQUIRE_APPROVAL,
            rule="risk.irreversible",
            reason="irreversible actions need the owner's approval",
        )
    return PolicyDecision(decision=Decision.ALLOW, rule="allow", reason="declared and in limits")


class DelegationRequest(BaseModel):
    """One proposed delegation and everything the decision depends on.

    `depth` is how many delegations lie between the owner's task and the run that wants to
    delegate: 0 for a task the owner started. `depth_limit` is the smallest
    `max_delegation_depth` of that run's agent and of every agent above it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    space: Space
    agent: AgentInstance
    agents: AgentRegistry
    target: str
    expected_output_schema: str
    depth: int
    depth_limit: int


def decide_delegation(request: DelegationRequest) -> PolicyDecision:
    agent, agents = request.agent, request.agents
    if agent.space is not request.space:
        return _deny("space.agent", "the agent belongs to another space")
    if agents.space is not request.space:
        return _deny("space.registry", "the agent registry belongs to another space")
    try:
        _, target_space = parse_instance_id(request.target)
    except ValueError:
        return _deny("delegation.unknown_agent", "not the ID of an agent")
    if target_space is not request.space:
        return _deny("delegation.space", "the named agent belongs to another space")
    if request.target not in agent.can_delegate_to:
        return _deny("delegation.undeclared", "the agent may not delegate to this agent")
    target = agents.get(request.target)
    if target is None:
        return _deny("delegation.unknown_agent", "no such agent runs in this space")
    if request.depth >= request.depth_limit:
        return _deny("delegation.depth", "the chain of delegations is as deep as it may get")
    if request.expected_output_schema != target.output_schema:
        return _deny(
            "delegation.output_schema",
            f"the named agent produces {target.output_schema}",
        )
    return PolicyDecision(
        decision=Decision.ALLOW, rule="allow", reason="declared, same space and within depth"
    )

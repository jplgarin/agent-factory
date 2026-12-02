"""Agent registry (SPEC 4.5, PLAN G5): the agents of one space.

A spec may list several spaces. The registry of a space holds one instance per spec that lists
it, bound to that space, with the space's own permissions from the private configuration. An
agent of the other space is simply not in it, so nothing here can name one.
"""

from collections.abc import Iterable, Mapping

from core.domain.agent import AgentInstance, AgentSpec
from core.domain.space import Space

Permissions = Mapping[str, tuple[str, ...]]


class AgentRegistryError(Exception):
    """The specs do not form a consistent set of agents for this space."""


class AgentRegistry:
    def __init__(
        self,
        space: Space,
        specs: Iterable[AgentSpec],
        permissions: Mapping[str, Permissions] | None = None,
    ) -> None:
        """`permissions` maps a spec ID to this space's values for that agent."""
        self._space = space
        self._agents: dict[str, AgentInstance] = {}
        granted = dict(permissions or {})
        seen: set[str] = set()
        for spec in specs:
            if spec.id in seen:
                raise AgentRegistryError(f"agent {spec.id} is defined twice")
            seen.add(spec.id)
            if space in spec.spaces:
                instance = spec.instantiate(space, granted.pop(spec.id, None))
                self._agents[instance.id] = instance
        if granted:
            unknown = ", ".join(sorted(granted))
            raise AgentRegistryError(f"permissions for agents that do not run here: {unknown}")
        for agent in self._agents.values():
            missing = sorted(set(agent.can_delegate_to) - self._agents.keys())
            if missing:
                raise AgentRegistryError(
                    f"{agent.id} may delegate to agents that do not run here: {', '.join(missing)}"
                )

    @property
    def space(self) -> Space:
        return self._space

    def get(self, instance_id: str) -> AgentInstance | None:
        return self._agents.get(instance_id)

    def instances(self) -> tuple[AgentInstance, ...]:
        return tuple(self._agents[name] for name in sorted(self._agents))

    def delegates_of(self, agent: AgentInstance) -> tuple[AgentInstance, ...]:
        """The agents `agent` may hand work to, in ID order."""
        return tuple(
            self._agents[name] for name in sorted(agent.can_delegate_to) if name in self._agents
        )

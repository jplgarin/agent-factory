"""The tools one space can run (SPEC 4.1, ADR 0003).

A registry belongs to exactly one space. Its definitions, with their risk and limits, are
written in this repository next to each integration. A tool that is switched off is simply
not registered, so nothing can call it.
"""

from collections.abc import Iterable

from core.domain.space import Space
from core.domain.tool import ToolDefinition

# Names the runtime answers itself. No integration may register a tool under this prefix.
RESERVED_PREFIX = "runtime."


class ToolRegistryError(Exception):
    pass


class ToolRegistry:
    def __init__(self, space: Space, definitions: Iterable[ToolDefinition] = ()) -> None:
        self._space = space
        self._tools: dict[str, ToolDefinition] = {}
        for definition in definitions:
            self._add(definition)

    def _add(self, definition: ToolDefinition) -> None:
        if definition.name.startswith(RESERVED_PREFIX):
            raise ToolRegistryError(f"{definition.name} uses the reserved prefix {RESERVED_PREFIX}")
        if definition.name in self._tools:
            raise ToolRegistryError(f"tool {definition.name} is registered twice")
        self._tools[definition.name] = definition

    @property
    def space(self) -> Space:
        return self._space

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))

    def select(self, names: Iterable[str]) -> tuple[ToolDefinition, ...]:
        """The definitions of the named tools, in name order. Unregistered names are skipped:
        an agent may declare a tool that is switched off in this space."""
        wanted = set(names)
        return tuple(self._tools[name] for name in sorted(wanted & self._tools.keys()))

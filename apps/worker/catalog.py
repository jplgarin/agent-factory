"""What a worker knows about its space, fixed when the process starts: its agents, its tools,
the output models and the prices.

A workflow reads it through this module, which the workflow sandbox shares with the process
instead of loading again. Only things that cannot travel as data are read from here: tool
definitions and output models are Python types. Everything else a run depends on (the agent,
its budget, its price) is recorded in the workflow's history when the run begins, so a
replay does not depend on the configuration of the day.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import BaseModel

from core.domain.space import Space
from core.llm.pricing import PriceTable
from core.orchestration.registry import AgentRegistry
from core.runtime.machine import RuntimeSettings
from core.tools.registry import ToolRegistry

# Temporal refuses a payload over 2 MB (docs.temporal.io, self-hosted defaults, read
# 2026-12-02). A model request close to that is not sent: the run fails with a reason.
MAX_REQUEST_BYTES = 1_500_000


class CatalogError(Exception):
    pass


@dataclass(frozen=True)
class Catalog:
    space: Space
    agents: AgentRegistry
    tools: ToolRegistry
    # Output models by the name agent specs use for them (`AgentSpec.output_schema`).
    outputs: Mapping[str, type[BaseModel]]
    prices: PriceTable
    settings: RuntimeSettings = field(default_factory=RuntimeSettings)
    max_request_bytes: int = MAX_REQUEST_BYTES

    def __post_init__(self) -> None:
        if self.agents.space is not self.space or self.tools.space is not self.space:
            raise CatalogError("a catalog holds the agents and tools of one space")


_catalogs: dict[Space, Catalog] = {}


def install(catalog: Catalog) -> None:
    """Make `catalog` the catalog of its space in this process."""
    _catalogs[catalog.space] = catalog


def uninstall(space: Space) -> None:
    _catalogs.pop(space, None)


def for_space(space: Space) -> Catalog:
    """The catalog of `space`. A worker installs only its own space's, so a run of the other
    space finds nothing here."""
    try:
        return _catalogs[space]
    except KeyError:
        raise CatalogError(f"this process does not serve space {space.value}") from None

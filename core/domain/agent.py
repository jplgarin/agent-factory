import re
from collections.abc import Mapping
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.brain.models import TOLD_ABOUT_HIM, Area
from core.domain.budget import Budget
from core.domain.space import Space

AGENT_ID_PATTERN = r"^[a-z][a-z0-9_]*$"
_INSTANCE_ID = re.compile(r"^(?P<agent>[a-z][a-z0-9_]*)\.(?P<space>[a-z]+)$")


def instance_id(agent_id: str, space: Space) -> str:
    """The ID of an agent's instance in one space, for example `email.personal`."""
    return f"{agent_id}.{space.value}"


def parse_instance_id(value: str) -> tuple[str, Space]:
    match = _INSTANCE_ID.match(value)
    if match is None:
        raise ValueError(f"not an agent instance ID: {value!r}")
    return match["agent"], Space(match["space"])


class OwnerData(StrEnum):
    """How much an agent is shown about the owner it works for.

    What an agent is never shown it cannot repeat. An agent whose words are meant for
    someone else, such as the writer of a reply, is shown the least.
    """

    # The whole profile of the space, and what the space's memory holds.
    FULL = "full"
    # His name, his languages and his time zone. No role, no facts, no memory.
    NAME = "name"


def _check_brain_areas(areas: tuple[Area, ...], owner_data: OwnerData) -> None:
    """An area takes facts about the owner only if its agents are shown his profile. So
    an agent that is shown his name alone cannot be the agent of such an area."""
    if len(set(areas)) != len(areas):
        raise ValueError("brain_areas must not repeat")
    if owner_data is OwnerData.NAME:
        wrong = sorted(area.value for area in areas if area in TOLD_ABOUT_HIM)
        if wrong:
            raise ValueError(
                f"brain_areas {', '.join(wrong)} take facts about the owner, and an agent"
                " with owner_data name is given none"
            )


class AgentSpec(BaseModel):
    """Declarative agent definition. One spec may run as one instance per listed space."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(pattern=AGENT_ID_PATTERN)
    # What the agent does, in one or two sentences. Agents that may delegate to it read this.
    description: str = Field(min_length=1, max_length=500)
    spaces: tuple[Space, ...] = Field(min_length=1)
    version: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    model: str = Field(min_length=1)
    # Relative to the space's own folder in the configuration directory, so each space has
    # its own prompt and a worker needs only its own space's folder.
    system_prompt_path: str = Field(min_length=1)
    tools: tuple[str, ...] = ()
    # The name of the model the agent's answer must fit. For agents loaded from `agents/`
    # it is `module:Class` of a class in that package.
    output_schema: str = Field(min_length=1)
    budgets: Budget
    permissions: dict[str, tuple[str, ...]] = Field(default_factory=dict[str, tuple[str, ...]])
    can_delegate_to: tuple[str, ...] = ()
    max_delegation_depth: int = Field(default=2, ge=0, le=5)
    owner_data: OwnerData = OwnerData.FULL
    # The work it does, as the owner's brain names it (docs/BRAIN.md). It is given the
    # lines he kept for these areas, and no others. None means it is given none.
    brain_areas: tuple[Area, ...] = ()

    @field_validator("spaces")
    @classmethod
    def _unique_spaces(cls, value: tuple[Space, ...]) -> tuple[Space, ...]:
        if len(set(value)) != len(value):
            raise ValueError("spaces must not repeat")
        return value

    @field_validator("system_prompt_path")
    @classmethod
    def _relative_prompt_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("system_prompt_path must be relative to the space's config folder")
        return value

    @model_validator(mode="after")
    def _no_self_delegation(self) -> Self:
        if self.id in self.can_delegate_to:
            raise ValueError("an agent cannot delegate to itself")
        return self

    @model_validator(mode="after")
    def _areas_fit_what_it_is_shown(self) -> Self:
        _check_brain_areas(self.brain_areas, self.owner_data)
        return self

    def instance_id(self, space: Space) -> str:
        if space not in self.spaces:
            raise ValueError(f"agent {self.id} does not run in space {space.value}")
        return instance_id(self.id, space)

    def instantiate(
        self, space: Space, permissions: Mapping[str, tuple[str, ...]] | None = None
    ) -> "AgentInstance":
        """The agent as it runs in one space (PLAN G5).

        `permissions` are the space's own values from the private configuration, such as its
        mailbox IDs. They replace the spec's value for the same key.
        """
        return AgentInstance(
            id=self.instance_id(space),
            space=space,
            description=self.description,
            version=self.version,
            model=self.model,
            system_prompt_path=self.system_prompt_path,
            tools=self.tools,
            output_schema=self.output_schema,
            permissions={**self.permissions, **(permissions or {})},
            budgets=self.budgets,
            can_delegate_to=tuple(instance_id(agent, space) for agent in self.can_delegate_to),
            max_delegation_depth=self.max_delegation_depth,
            owner_data=self.owner_data,
            brain_areas=self.brain_areas,
        )


class AgentInstance(BaseModel):
    """One agent bound to exactly one space. Policy, budgets and audit key on its ID."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    space: Space
    description: str = Field(min_length=1, max_length=500)
    version: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    model: str = Field(min_length=1)
    system_prompt_path: str = Field(min_length=1)
    tools: tuple[str, ...] = ()
    output_schema: str = Field(min_length=1)
    permissions: dict[str, tuple[str, ...]] = Field(default_factory=dict[str, tuple[str, ...]])
    budgets: Budget
    can_delegate_to: tuple[str, ...] = ()
    max_delegation_depth: int = Field(default=2, ge=0, le=5)
    owner_data: OwnerData = OwnerData.FULL
    brain_areas: tuple[Area, ...] = ()

    @model_validator(mode="after")
    def _one_space(self) -> Self:
        _, own_space = parse_instance_id(self.id)
        if own_space is not self.space:
            raise ValueError("an agent instance ID must end with its own space")
        for other in self.can_delegate_to:
            if parse_instance_id(other)[1] is not self.space:
                raise ValueError("an agent delegates only inside its own space")
        if len(set(self.tools)) != len(self.tools):
            raise ValueError("tools must not repeat")
        _check_brain_areas(self.brain_areas, self.owner_data)
        return self

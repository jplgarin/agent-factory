"""Loads the agents (SPEC 4.5, PLAN G5): the public specs in `agents/`, the output models
they name, and each space's own permissions from the private configuration.

A spec is public and holds no private value. What an agent may touch in one space, such as
its mailbox IDs, is in `spaces/<space>/agents.yaml` of the configuration directory.
"""

import importlib
import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

import agents
from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.agent import AGENT_ID_PATTERN, AgentSpec
from core.domain.space import Space

AGENTS_DIR = Path(agents.__file__).parent
SPEC_FILE = "spec.yaml"
OUTPUT_MODULE_PREFIX = "agents."


class AgentSpecError(Exception):
    """An agent's folder, spec or output model is not usable. Names the agent and the
    problem."""


def _problems(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in problem['loc']) or '(file)'}: {problem['msg']}"
        for problem in error.errors(include_input=False, include_url=False)
    )


def load_agent_specs(agents_dir: Path = AGENTS_DIR) -> tuple[AgentSpec, ...]:
    """Every agent with a `spec.yaml` below `agents_dir`, in ID order. A folder is named
    after its agent."""
    specs: list[AgentSpec] = []
    for file in sorted(agents_dir.glob(f"*/{SPEC_FILE}")):
        name = file.parent.name
        try:
            document = yaml.safe_load(file.read_text(encoding="utf-8"))
        except (yaml.YAMLError, UnicodeDecodeError):
            raise AgentSpecError(f"agent {name}: {SPEC_FILE} is not valid YAML") from None
        if not isinstance(document, dict):
            raise AgentSpecError(f"agent {name}: {SPEC_FILE} must be a YAML mapping")
        try:
            spec = AgentSpec.model_validate(document)
        except ValidationError as error:
            raise AgentSpecError(f"agent {name}: {_problems(error)}") from None
        if spec.id != name:
            raise AgentSpecError(f"agent {name}: its spec is for {spec.id}")
        specs.append(spec)
    return tuple(specs)


def load_output_model(name: str) -> type[BaseModel]:
    """The output model a spec names as `module:Class`. The module is part of the `agents`
    package, so a spec cannot make the process import anything else."""
    module_name, _, class_name = name.partition(":")
    if not module_name.startswith(OUTPUT_MODULE_PREFIX) or not class_name.isidentifier():
        raise AgentSpecError(f"output model {name!r} is not agents.<module>:<Class>")
    try:
        found = getattr(importlib.import_module(module_name), class_name, None)
    except ImportError:
        raise AgentSpecError(f"output model {name!r}: no such module") from None
    if not (isinstance(found, type) and issubclass(found, BaseModel)):
        raise AgentSpecError(f"output model {name!r} is not a pydantic model")
    return found


def load_output_models(specs: tuple[AgentSpec, ...]) -> dict[str, type[BaseModel]]:
    return {name: load_output_model(name) for name in sorted({s.output_schema for s in specs})}


class _AgentSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    permissions: dict[str, tuple[str, ...]] = {}


class _AgentsFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    agents: dict[str, _AgentSettings] = {}


def load_agent_permissions(config_dir: Path, space: Space) -> dict[str, dict[str, tuple[str, ...]]]:
    """What each agent may touch in `space`, by agent ID, from `spaces/<space>/agents.yaml`.
    The file is optional: a space whose agents need no private value has none."""
    relative = f"spaces/{space.value}/agents.yaml"
    if not (config_dir / "spaces" / space.value / "agents.yaml").is_file():
        return {}
    file = read_config_file(config_dir, relative)
    try:
        document = yaml.safe_load(file.data.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError):
        raise ConfigFileError(f"{relative}: not valid YAML") from None
    if not isinstance(document, dict):
        raise ConfigFileError(f"{relative}: must be a YAML mapping")
    try:
        parsed = _AgentsFile.model_validate(document)
    except ValidationError as error:
        raise ConfigFileError(f"{relative}: {_problems(error)}") from None
    for agent_id in parsed.agents:
        if re.fullmatch(AGENT_ID_PATTERN, agent_id) is None:
            raise ConfigFileError(f"{relative}: {agent_id!r} is not an agent ID")
    return {agent_id: dict(entry.permissions) for agent_id, entry in parsed.agents.items()}

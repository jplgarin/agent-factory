"""Reads whether a space has a brain from `spaces/<space>/brain.yaml` of the private
configuration (docs/BRAIN.md).

Without the file there is no brain: nothing is kept and nothing is shown.

Errors name the file and the field, never a value."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.space import Space
from core.domain.tool import validation_problems

FILE = "brain.yaml"


class Brain(BaseModel):
    """What the owner decided about the brain of one space."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: StrictBool = False


OFF = Brain()


def load_brain(config_dir: Path, space: Space) -> Brain:
    """What `brain.yaml` says, or `OFF` when the space has no such file."""
    relative = f"spaces/{space.value}/{FILE}"
    if not (config_dir / "spaces" / space.value / FILE).is_file():
        return OFF
    file = read_config_file(config_dir, relative)
    try:
        document = yaml.safe_load(file.data.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError):
        raise ConfigFileError(f"{relative}: not valid YAML") from None
    if not isinstance(document, dict):
        raise ConfigFileError(f"{relative}: must be a YAML mapping")
    try:
        return Brain.model_validate(document)
    except ValidationError as error:
        raise ConfigFileError(f"{relative}: {'; '.join(validation_problems(error))}") from None

"""Reads whether a space has a trainer from `spaces/<space>/trainer.yaml` of the private
configuration (docs/TRAINER.md).

Without the file there is no trainer. It starts in a shadow mode of its own: what the
owner tells it is read and answered, and nothing is kept. So he can see what it makes of
his sentences before any of it is written down.

Errors name the file and the field, never a value."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.space import Space
from core.domain.tool import validation_problems

FILE = "trainer.yaml"


class Trainer(BaseModel):
    """What the owner decided about the trainer of one space."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: StrictBool = False
    # While it is on, the trainer answers and keeps nothing.
    shadow: StrictBool = True


OFF = Trainer()


def load_trainer(config_dir: Path, space: Space) -> Trainer:
    """What `trainer.yaml` says, or `OFF` when the space has no such file."""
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
        return Trainer.model_validate(document)
    except ValidationError as error:
        raise ConfigFileError(f"{relative}: {'; '.join(validation_problems(error))}") from None

"""Reads whether a space listens to its owner from `spaces/<space>/conversation.yaml` of
the private configuration (docs/CONVERSATION.md).

Without the file nothing that is written to the bot is read. It starts in a shadow mode
of its own, apart from the channel's: what the owner writes is read and the answer is
built and recorded, and not sent.

Who the owner is does not stand here. It is where the space's messages go, which
`messaging.yaml` already says, so that there is one place to get it wrong and not two.
Errors name the file and the field, never a value."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.space import Space
from core.domain.tool import validation_problems

FILE = "conversation.yaml"


class Conversation(BaseModel):
    """What the owner decided about being listened to in one space."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: StrictBool = False
    shadow: StrictBool = True
    # Whether a file may be sent when the owner asks for one. Off until he says so: an
    # answer is a few lines about his day, and a file is the whole of something, on the
    # servers of whoever carries it.
    files: StrictBool = False
    # Whether a sentence that is not one of the words is given to a model to read. Off
    # until he says so: each one costs a little and is sent to the model's provider.
    sentences: StrictBool = False


OFF = Conversation()


def load_conversation(config_dir: Path, space: Space) -> Conversation:
    """What `conversation.yaml` says, or `OFF` when the space has no such file."""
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
        return Conversation.model_validate(document)
    except ValidationError as error:
        raise ConfigFileError(f"{relative}: {'; '.join(validation_problems(error))}") from None

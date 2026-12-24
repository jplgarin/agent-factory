"""Reads how a space talks to its owner from `spaces/<space>/messaging.yaml` of the
private configuration.

Without the file the space says nothing. That is the owner's switch and not a default:
a channel carries what his mail did out of his own machine to somebody else's, so it is
turned on by hand, and it starts in shadow mode like a mailbox does.

Where it goes is in the private configuration and not in the environment, because a chat
id and a telephone number are his and not a secret. The token that opens the channel is
the secret, and that is read from the environment and kept nowhere else.

Errors name the file and the field, never a value.
"""

import re
from datetime import time
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from apps.shared.clock_time import ClockTime
from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.space import Space
from core.domain.tool import validation_problems
from core.messaging.models import Channel

FILE = "messaging.yaml"
# The brief covers a day of mail as the digest counts it, from seven in the morning to
# seven the next morning in London, so the hour it is sent is read in London too
# (docs/MAIL_TRIAGE.md). One zone for both keeps "yesterday" meaning one thing.
ZONE = "Europe/London"
DEFAULT_BRIEF_AT = time(8, 0)
# A Telegram chat id is a whole number, and a group's is negative.
_CHAT_ID = r"^-?[0-9]{1,20}$"
# A telephone number as WhatsApp wants it: the country code and the number, nothing else.
_E164 = r"^\+[1-9][0-9]{7,14}$"


class Messaging(BaseModel):
    """What the owner decided about the channel of one space."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: StrictBool = False
    channel: Channel = Channel.TELEGRAM
    # Where a message goes: a chat id for Telegram, a telephone number for WhatsApp.
    to: str = Field(default="", max_length=40)
    # While this is on, a message is recorded and carried nowhere. Every space starts
    # here, as every mailbox does, and the owner turns it off once he has read a few days
    # of what would have been sent.
    shadow: StrictBool = True
    # Whether the brief says who wrote what is urgent or waits for a reply. Off until the
    # owner says so: it tells whoever carries the message who writes to him.
    senders: StrictBool = False
    # When the morning brief goes, in London.
    brief_at: ClockTime = DEFAULT_BRIEF_AT


OFF = Messaging()


def destination_problem(messaging: Messaging) -> str | None:
    """What is wrong with where the messages would go, in words and without the value.

    Checked here and not in the model because the owner reads this: a rule broken by a
    field of a file he wrote is worth a sentence, and the value itself never belongs in
    one.
    """
    if not messaging.enabled:
        # Nothing is carried while it is off, so there is nothing to reach.
        return None
    if not messaging.to:
        return "to: a destination is needed once the channel is enabled"
    if messaging.channel is Channel.TELEGRAM:
        if not re.match(_CHAT_ID, messaging.to):
            return "to: a Telegram destination is a chat id, which is a whole number"
    elif not re.match(_E164, messaging.to):
        return "to: a WhatsApp destination is a telephone number as +441234567890"
    return None


def load_messaging(config_dir: Path, space: Space) -> Messaging:
    """What `messaging.yaml` says, or `OFF` when the space has no such file."""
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
        read = Messaging.model_validate(document)
    except ValidationError as error:
        raise ConfigFileError(f"{relative}: {'; '.join(validation_problems(error))}") from None
    problem = destination_problem(read)
    if problem:
        raise ConfigFileError(f"{relative}: {problem}")
    return read

"""Reads what the owner wants told to him through the day from `spaces/<space>/facts.yaml`
of the private configuration (docs/FACTS.md).

Without the file nothing is made. Making a fact asks two models and pays for searches, so
it is the owner's to switch on. It starts in a shadow mode of its own, apart from the
channel's: the brief may be leaving for his telephone while the facts are still being
read here. Errors name the file and the field, never a value."""

from datetime import time
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    ValidationError,
)

from apps.shared.clock_time import ClockTime
from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.space import Space
from core.domain.tool import validation_problems
from core.facts.models import MAX_TOPIC_CHARS

FILE = "facts.yaml"
# How many facts a day may be asked for. Each has a price.
MAX_A_DAY = 6
# Late morning, after lunch and the evening, in London: away from the brief at eight.
DEFAULT_AT = (time(10, 30), time(14, 0), time(19, 30))
# Eleven, so that with three a day a subject does not always fall on the same hour.
DEFAULT_TOPICS = (
    "art",
    "motoring and motor sport",
    "cinema",
    "history",
    "science",
    "space",
    "architecture and engineering",
    "music",
    "literature and languages",
    "the brain and how people think",
    "nature and geography",
)


def _in_order(at: tuple[time, ...]) -> tuple[time, ...]:
    if len(set(at)) != len(at):
        raise ValueError("an hour repeats")
    return tuple(sorted(at))


Topic = Annotated[
    str,
    StringConstraints(
        min_length=2, max_length=MAX_TOPIC_CHARS, strip_whitespace=True, pattern=r"^[^\x00-\x1f]+$"
    ),
]


class Facts(BaseModel):
    """What the owner decided about the facts of one space."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: StrictBool = False
    shadow: StrictBool = True
    # When a fact is told, in London, like the brief.
    at: Annotated[
        tuple[ClockTime, ...], Field(min_length=1, max_length=MAX_A_DAY), AfterValidator(_in_order)
    ] = DEFAULT_AT
    topics: tuple[Topic, ...] = Field(default=DEFAULT_TOPICS, min_length=1, max_length=50)


OFF = Facts()


def load_facts(config_dir: Path, space: Space) -> Facts:
    """What `facts.yaml` says, or `OFF` when the space has no such file."""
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
        return Facts.model_validate(document)
    except ValidationError as error:
        raise ConfigFileError(f"{relative}: {'; '.join(validation_problems(error))}") from None

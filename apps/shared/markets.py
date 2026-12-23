"""Reads which markets the owner wants to be told of from `spaces/<space>/markets.yaml` of
the private configuration (docs/MARKETS.md).

Without the file nothing is asked and nothing is told. Where a figure is read from is not
in the file: each has its source and its check in code, because which of them may be
believed is not a setting. It starts in a shadow mode of its own, apart from the
channel's. Errors name the file and the field, never a value."""

from datetime import time
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, ValidationError
from pydantic_core import PydanticCustomError

from apps.shared.clock_time import ClockTime
from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.space import Space
from core.domain.tool import validation_problems
from core.markets.models import Instrument

FILE = "markets.yaml"
# A quarter of an hour after the news, in London.
DEFAULT_AT = time(8, 30)


def _each_once(show: tuple[Instrument, ...]) -> tuple[Instrument, ...]:
    if len(set(show)) != len(show):
        raise PydanticCustomError("market_repeats", "market repeats")
    return show


class Markets(BaseModel):
    """What the owner decided about the markets of one space."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: StrictBool = False
    shadow: StrictBool = True
    # When, in London, like the brief. From Tuesday to Saturday, which is the morning
    # after each day the markets open.
    at: ClockTime = DEFAULT_AT
    # What is told, in this order within each section.
    show: Annotated[
        tuple[Instrument, ...],
        Field(min_length=1, max_length=len(Instrument)),
        AfterValidator(_each_once),
    ] = tuple(Instrument)


OFF = Markets()


def load_markets(config_dir: Path, space: Space) -> Markets:
    """What `markets.yaml` says, or `OFF` when the space has no such file."""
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
        return Markets.model_validate(document)
    except ValidationError as error:
        raise ConfigFileError(f"{relative}: {'; '.join(validation_problems(error))}") from None

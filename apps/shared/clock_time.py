"""An hour of the day as the owner writes it in a YAML file.

YAML reads `10:30` without quotes as a number in base sixty, 630, and a time of the day
made from 630 seconds is ten and a half minutes past midnight. `08:00` is spared because
of its leading zero, which is why nobody noticed. Nothing in the file would look wrong and
nothing would be refused: the message would only come at night. So a whole number is read
back as the hour it was written as."""

from datetime import time
from typing import Annotated

from pydantic import BeforeValidator

_HOUR, _DAY = 60, 24 * 60


def _as_written(value: object) -> object:
    if isinstance(value, int) and not isinstance(value, bool):
        if not 0 <= value < _DAY:
            raise ValueError("not an hour of the day")
        return time(value // _HOUR, value % _HOUR)
    return value


ClockTime = Annotated[time, BeforeValidator(_as_written)]

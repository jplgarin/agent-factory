"""Reads how a space tracks job applications from `spaces/<space>/job_tracker.yaml` of
the private configuration (SPEC 5.4). Without the file nothing is tracked: reading mail
about applications sends it to the model's provider, so it is the owner's to switch on.
Errors name the file and the field, never a value."""

from datetime import date
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.space import Space
from core.domain.tool import validation_problems
from core.jobs.detect import JobRules
from core.jobs.track import NO_RESPONSE_DAYS

FILE = "job_tracker.yaml"


class JobTracking(BaseModel):
    """What the owner decided about the tracker of one space."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: StrictBool = False
    # Mail older than this is not looked at. None: all the mail the copy holds.
    since: date | None = None
    no_response_days: int = Field(default=NO_RESPONSE_DAYS, ge=1, le=365)
    extra_domains: tuple[str, ...] = Field(default=(), max_length=100)
    extra_keywords: tuple[str, ...] = Field(default=(), max_length=100)

    @property
    def rules(self) -> JobRules:
        return JobRules(extra_domains=self.extra_domains, extra_keywords=self.extra_keywords)


OFF = JobTracking()


def load_job_tracking(config_dir: Path, space: Space) -> JobTracking:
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
        return JobTracking.model_validate(document)
    except ValidationError as error:
        raise ConfigFileError(f"{relative}: {'; '.join(validation_problems(error))}") from None

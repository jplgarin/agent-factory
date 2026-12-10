"""Reads what a space does with its sorted mail from `spaces/<space>/mail_rules.yaml` of
the private configuration (SPEC 5.2). The file is optional: without it the space has the
rules this system ships with. Errors name the file and the field, never a value."""

from pathlib import Path

import yaml
from pydantic import ValidationError

from apps.shared.space_config import ConfigFileError, read_config_file
from core.domain.space import Space
from core.domain.tool import validation_problems
from core.mail.rules import DEFAULT_RULES, MailRules


def load_mail_rules(config_dir: Path, space: Space) -> MailRules:
    relative = f"spaces/{space.value}/mail_rules.yaml"
    if not (config_dir / "spaces" / space.value / "mail_rules.yaml").is_file():
        return DEFAULT_RULES[space]
    file = read_config_file(config_dir, relative)
    try:
        document = yaml.safe_load(file.data.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError):
        raise ConfigFileError(f"{relative}: not valid YAML") from None
    if not isinstance(document, dict):
        raise ConfigFileError(f"{relative}: must be a YAML mapping")
    try:
        rules = MailRules.model_validate(document)
    except ValidationError as error:
        raise ConfigFileError(f"{relative}: {'; '.join(validation_problems(error))}") from None
    if not rules.fits(space):
        raise ConfigFileError(f"{relative}: names a category this space does not have")
    return rules

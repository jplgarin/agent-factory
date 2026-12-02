from collections.abc import Mapping
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator


class ToolRisk(StrEnum):
    READ = "read"
    WRITE = "write"
    IRREVERSIBLE = "irreversible"


class LimitMatch(StrEnum):
    EXACT = "exact"
    PREFIX = "prefix"


class ArgumentLimit(BaseModel):
    """Ties one argument of a tool to a permission of the calling agent (SPEC 4.6).

    The argument's value, or every value if it is a list, must be allowed by the values the
    agent instance holds under `permission`: equal to one of them, or starting with one of them
    for `PREFIX`. An agent without that permission cannot call the tool with the argument set.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    argument: str = Field(min_length=1)
    permission: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    match: LimitMatch = LimitMatch.EXACT


class ToolArgumentsError(Exception):
    """Arguments that do not fit a tool's input model. Carries where and why, never the values."""

    def __init__(self, problems: tuple[str, ...]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class ToolSpec(BaseModel):
    """A tool as it is presented to the model."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    description: str
    input_schema: dict[str, JsonValue]


class ToolDefinition(BaseModel):
    """A tool the runtime can execute. Everything here is decided by this repository, never by
    the server that runs the tool (ADR 0003)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
    description: str = Field(min_length=1)
    input_model: type[BaseModel]
    risk: ToolRisk
    # True if the tool can pass data to someone outside the system: sending a message, calling
    # a URL the model chose. A run that has read untrusted text may not call it (PLAN G7).
    external_effect: bool
    # True if the output contains text written by other people: an email, a web page, a file.
    # The output is fenced and the run that reads it becomes tainted.
    returns_untrusted: bool
    timeout_s: float = Field(gt=0, le=600)
    max_output_chars: int = Field(gt=0, le=200_000)
    idempotent: bool
    argument_limits: tuple[ArgumentLimit, ...] = ()

    @model_validator(mode="after")
    def _limits_name_arguments(self) -> Self:
        fields = self.input_model.model_fields
        limited = [limit.argument for limit in self.argument_limits]
        unknown = sorted(set(limited) - set(fields))
        if unknown:
            raise ValueError(f"argument limits name unknown arguments: {', '.join(unknown)}")
        if len(set(limited)) != len(limited):
            raise ValueError("an argument has more than one limit")
        return self

    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            description=self.description,
            input_schema=self.input_model.model_json_schema(),
        )

    def validate_arguments(self, arguments: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        """Check proposed arguments against the input model and return them normalised."""
        try:
            parsed = self.input_model.model_validate(dict(arguments))
        except ValidationError as error:
            raise ToolArgumentsError(validation_problems(error)) from None
        return parsed.model_dump(mode="json")


def validation_problems(error: ValidationError) -> tuple[str, ...]:
    """Where a value failed validation and which rule it broke, without the value itself."""
    return tuple(
        f"{'.'.join(str(part) for part in problem['loc']) or '(root)'}: {problem['type']}"
        for problem in error.errors(include_input=False, include_url=False, include_context=False)
    )

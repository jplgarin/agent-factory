"""Provider-neutral messages for a language model (SPEC 2.10).

Every provider adapter under `integrations/llm/` translates these to and from its own API, so
no agent, runtime or test depends on a vendor.
"""

import hashlib
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from core.audit.chain import canonical_json
from core.domain.tool import ToolSpec


class Role(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


class StopReason(StrEnum):
    END_TURN = "end_turn"
    TOOL_USE = "tool_use"
    MAX_TOKENS = "max_tokens"
    REFUSAL = "refusal"
    CONTEXT_OVERFLOW = "context_overflow"
    OTHER = "other"


class TextPart(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["text"] = "text"
    text: str


class ToolUsePart(BaseModel):
    """A tool call the model proposes. It is a proposal: nothing has run (SPEC 2.1)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["tool_use"] = "tool_use"
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    input: dict[str, JsonValue]


class ToolResultPart(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["tool_result"] = "tool_result"
    tool_use_id: str = Field(min_length=1, max_length=200)
    content: str
    is_error: bool = False


Part = Annotated[TextPart | ToolUsePart | ToolResultPart, Field(discriminator="type")]
AssistantPart = Annotated[TextPart | ToolUsePart, Field(discriminator="type")]


class Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Role
    parts: tuple[Part, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _parts_fit_role(self) -> Self:
        wrong = ToolResultPart if self.role is Role.ASSISTANT else ToolUsePart
        if any(isinstance(part, wrong) for part in self.parts):
            raise ValueError(f"a {self.role.value} message cannot hold a {wrong.__name__}")
        return self

    @classmethod
    def user(cls, text: str) -> "Message":
        return cls(role=Role.USER, parts=(TextPart(text=text),))


class LLMRequest(BaseModel):
    """One call to a model. `system` and `tools` are the stable prefix a provider may cache."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str = Field(min_length=1)
    system: str
    messages: tuple[Message, ...] = Field(min_length=1)
    tools: tuple[ToolSpec, ...] = ()
    max_output_tokens: int = Field(gt=0)
    # JSON Schema the final answer must match. None leaves the answer as free text.
    output_schema: dict[str, JsonValue] | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.messages[0].role is not Role.USER:
            raise ValueError("the first message is the user's")
        names = [tool.name for tool in self.tools]
        if len(set(names)) != len(names):
            raise ValueError("duplicate tool")
        return self

    def sha256(self) -> str:
        """Identifies the exact request in the audit log without storing its content."""
        return hashlib.sha256(canonical_json(self.model_dump(mode="json")).encode()).hexdigest()


class LLMUsage(BaseModel):
    """Tokens of one call as the provider reports them. The four counts do not overlap."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Prompt tokens that were neither read from a cache nor written to one.
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.output_tokens


class LLMResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str = Field(min_length=1)
    parts: tuple[AssistantPart, ...] = ()
    stop_reason: StopReason
    usage: LLMUsage

    @property
    def text(self) -> str:
        return "".join(part.text for part in self.parts if isinstance(part, TextPart))

    @property
    def tool_uses(self) -> tuple[ToolUsePart, ...]:
        return tuple(part for part in self.parts if isinstance(part, ToolUsePart))

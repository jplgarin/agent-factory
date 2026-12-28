"""Anthropic implementation of `LLMProvider` (SPEC 3, PLAN G1).

It translates the provider-neutral request into a Messages API call and back:

- The system prompt and the tool definitions are marked for prompt caching. They are the same
  on every call of a run, so later calls read them from the cache.
- An output schema becomes a JSON schema output format, so the final answer is valid JSON.
- Tool names are sent with `__` in place of `.`, because our names contain dots.
- Errors become `LLMError` with a short kind and whether a retry can help. A used-up spend
  limit arrives as a 429 like a rate limit, but waiting does not fix it, so it is its own
  kind and is not retried. The error keeps the status and the API's error codes and never
  its message, which may repeat prompt text.

The client is created without its own retries. Retrying is the caller's job, so that a
workflow sees and counts every attempt (ADR 0001).

The API compiles an answer form before the model writes a word, and refuses one that is too
large with every request that carries it. `form_fields` counts what a test holds every
agent's form to, and `form_refusal` asks the API itself (`make forms-live`).
"""

from collections.abc import Mapping, Sequence
from typing import Any

import anthropic
from anthropic import AsyncAnthropic, transform_schema
from anthropic.types import Message as ApiMessage
from pydantic import JsonValue, SecretStr

from core.domain.tool import ToolSpec
from core.llm.models import (
    LLMRequest,
    LLMResponse,
    LLMUsage,
    Message,
    StopReason,
    TextPart,
    ToolResultPart,
    ToolUsePart,
)
from core.llm.provider import LLMError

DEFAULT_TIMEOUT_S = 120.0
_CACHE: dict[str, str] = {"type": "ephemeral"}
_STOP_REASONS = {
    "end_turn": StopReason.END_TURN,
    "tool_use": StopReason.TOOL_USE,
    "max_tokens": StopReason.MAX_TOKENS,
    "refusal": StopReason.REFUSAL,
    "model_context_window_exceeded": StopReason.CONTEXT_OVERFLOW,
}
_OVERLOADED = 529
_RATE_LIMITED = 429
_PAYMENT_REQUIRED = 402
_NOT_FOUND = 404
_SPEND_LIMITS = (anthropic.EnforcedSpendLimitReachedError, anthropic.ContractSpendLimitReachedError)
_CALL_ERRORS = (anthropic.APITimeoutError, anthropic.APIConnectionError, anthropic.APIStatusError)

# The most fields a form an agent answers with may have, counted over the whole form as it
# is sent. The API publishes no such limit. On 2026-12-27 it took a form of 35 fields and
# refused the same form with 36 ("The compiled grammar is too large"), whichever field was
# the one added, and nesting them changed nothing (docs/TRAINER.md). What it weighs is not
# only the count, so this is held well under what was seen to pass, and a form that
# changes is shown to the API itself before it is merged (`make forms-live`).
MAX_FORM_FIELDS = 30
# What a form is asked about with. No word of anyone's, so the API's answer repeats none.
_FORM_QUESTION = "Answer with the form, with every field empty."
# The answer is thrown away: what is asked is whether the form is taken.
_FORM_TOKENS = 16
_REASON_CHARS = 300


def wire_name(name: str) -> str:
    """The name a tool is sent under."""
    return name.replace(".", "__")


def _wire_names(request: LLMRequest) -> dict[str, str]:
    """Maps each wire name back to the tool it stands for."""
    names = {wire_name(tool.name): tool.name for tool in request.tools}
    if len(names) != len(request.tools):
        raise LLMError("tool_name_collision", retryable=False)
    return names


def _content(message: Message) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for part in message.parts:
        if isinstance(part, TextPart):
            if part.text:  # the API rejects empty text blocks
                blocks.append({"type": "text", "text": part.text})
        elif isinstance(part, ToolUsePart):
            blocks.append(
                {
                    "type": "tool_use",
                    "id": part.id,
                    "name": wire_name(part.name),
                    "input": part.input,
                }
            )
        else:
            blocks.append(_tool_result(part))
    # Tool results must come before any text in the same message.
    return sorted(blocks, key=lambda block: block["type"] != "tool_result")


def _tool_result(part: ToolResultPart) -> dict[str, Any]:
    return {
        "type": "tool_result",
        "tool_use_id": part.tool_use_id,
        "content": part.content,
        "is_error": part.is_error,
    }


def to_api(request: LLMRequest) -> dict[str, Any]:
    """The keyword arguments of `messages.create` for this request."""
    params: dict[str, Any] = {
        "model": request.model,
        "max_tokens": request.max_output_tokens,
        "messages": [
            {"role": message.role.value, "content": content}
            for message in request.messages
            if (content := _content(message))
        ],
    }
    if request.system:
        params["system"] = [{"type": "text", "text": request.system, "cache_control": _CACHE}]
    if request.tools:
        tools: list[dict[str, Any]] = [
            {
                "name": wire_name(tool.name),
                "description": tool.description,
                "input_schema": tool.input_schema,
            }
            for tool in request.tools
        ]
        tools[-1]["cache_control"] = _CACHE
        params["tools"] = tools
    if request.output_schema is not None:
        schema = sent_form(request.output_schema)
        params["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
    return params


def sent_form(schema: Mapping[str, JsonValue]) -> dict[str, Any]:
    """An answer form as the API is sent it."""
    return transform_schema(dict(schema))


def _fields(node: object) -> int:
    if isinstance(node, list):
        return sum(_fields(one) for one in node)
    if not isinstance(node, dict):
        return 0
    own = node.get("properties")
    return (len(own) if isinstance(own, dict) else 0) + sum(_fields(one) for one in node.values())


def form_fields(schema: Mapping[str, JsonValue]) -> int:
    """How many fields an answer form has as it is sent: every one of every object in it,
    however deep. It is what `MAX_FORM_FIELDS` is a limit of."""
    return _fields(sent_form(schema))


def from_api(message: ApiMessage, names: dict[str, str]) -> LLMResponse:
    parts: list[TextPart | ToolUsePart] = []
    for block in message.content:
        if block.type == "text":
            if block.text:
                parts.append(TextPart(text=block.text))
        elif block.type == "tool_use":
            # A name we did not offer is passed on as it came; the policy engine denies it.
            parts.append(
                ToolUsePart.model_validate(
                    {
                        "id": block.id,
                        "name": names.get(block.name, block.name),
                        "input": block.input if isinstance(block.input, dict) else {},
                    }
                )
            )
    usage = message.usage
    return LLMResponse(
        model=message.model,
        parts=tuple(parts),
        stop_reason=_STOP_REASONS.get(message.stop_reason or "", StopReason.OTHER),
        usage=LLMUsage(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_input_tokens or 0,
            cache_write_tokens=usage.cache_creation_input_tokens or 0,
        ),
    )


def _detail(error: anthropic.APIStatusError) -> str:
    """Status, error type and error code as the API reported them. Never its message."""
    body = error.body
    inner = body.get("error") if isinstance(body, dict) else None
    kind = inner.get("type") if isinstance(inner, dict) else None
    parts = [str(error.status_code), kind, error.error_code]
    return " ".join(part for part in parts if isinstance(part, str))


def _status_error(error: anthropic.APIStatusError) -> LLMError:
    status, detail = error.status_code, _detail(error)
    if isinstance(error, _SPEND_LIMITS):
        # A 429 that no wait can fix: the month's spend limit is used up.
        return LLMError("spend_limit_reached", retryable=False, detail=detail)
    if status == _RATE_LIMITED:
        return LLMError("rate_limited", retryable=True, detail=detail)
    if status == _OVERLOADED:
        return LLMError("overloaded", retryable=True, detail=detail)
    if status >= 500 or status in (408, 409):
        return LLMError("server_error", retryable=True, detail=detail)
    if status in (401, 403):
        return LLMError("unauthorized", retryable=False, detail=detail)
    if status == _PAYMENT_REQUIRED:
        return LLMError("payment_required", retryable=False, detail=detail)
    if status == _NOT_FOUND:
        return LLMError("not_found", retryable=False, detail=detail)
    return LLMError("rejected", retryable=False, detail=detail)


def _call_error(error: anthropic.APIError) -> LLMError:
    # A timeout is a kind of connection error to the SDK, so it is asked about first.
    if isinstance(error, anthropic.APITimeoutError):
        return LLMError("timeout", retryable=True)
    if isinstance(error, anthropic.APIStatusError):
        return _status_error(error)
    return LLMError("connection", retryable=True)


async def create(client: AsyncAnthropic, params: dict[str, Any]) -> ApiMessage:
    """One call to the Messages API, with whatever goes wrong told as an `LLMError`."""
    try:
        return await client.messages.create(**params)
    except _CALL_ERRORS as error:
        raise _call_error(error) from None


def _said(error: anthropic.BadRequestError) -> str:
    body = error.body
    inner = body.get("error") if isinstance(body, dict) else None
    message = inner.get("message") if isinstance(inner, dict) else None
    said = message if isinstance(message, str) and message else error.message
    return " ".join(said.split())[:_REASON_CHARS]


async def form_refusal(
    client: AsyncAnthropic,
    *,
    model: str,
    schema: Mapping[str, JsonValue],
    tools: Sequence[ToolSpec] = (),
) -> str | None:
    """Why the API refuses to hold this model to this form, or None when it takes it.

    It asks with the form and the tools as a run sends them, and with no word of anyone's:
    one fixed sentence in place of a prompt and a brief. So the API's message can repeat
    nothing private, and here, and only here, it is passed on: it is what says why. A
    request the API refuses for another reason, one with no credit behind it for one, is
    refused with the same status, and its message says so.
    """
    asked = LLMRequest(
        model=model,
        system="",
        messages=(Message.user(_FORM_QUESTION),),
        tools=tuple(tools),
        max_output_tokens=_FORM_TOKENS,
        output_schema=dict(schema),
    )
    try:
        await client.messages.create(**to_api(asked))
    except anthropic.BadRequestError as error:
        return _said(error)
    except _CALL_ERRORS as error:
        raise _call_error(error) from None
    return None


def client_for(api_key: SecretStr, *, timeout_s: float) -> AsyncAnthropic:
    """A client that does not retry by itself: the caller counts every attempt."""
    return AsyncAnthropic(api_key=api_key.get_secret_value(), max_retries=0, timeout=timeout_s)


class AnthropicProvider:
    def __init__(self, client: AsyncAnthropic) -> None:
        self._client = client

    @classmethod
    def from_api_key(
        cls, api_key: SecretStr, *, timeout_s: float = DEFAULT_TIMEOUT_S
    ) -> "AnthropicProvider":
        return cls(client_for(api_key, timeout_s=timeout_s))

    async def complete(self, request: LLMRequest) -> LLMResponse:
        names = _wire_names(request)
        return from_api(await create(self._client, to_api(request)), names)

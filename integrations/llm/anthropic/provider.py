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
"""

from typing import Any

import anthropic
from anthropic import AsyncAnthropic, transform_schema
from anthropic.types import Message as ApiMessage
from pydantic import SecretStr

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
        schema = transform_schema(dict(request.output_schema))
        params["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
    return params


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


async def create(client: AsyncAnthropic, params: dict[str, Any]) -> ApiMessage:
    """One call to the Messages API, with whatever goes wrong told as an `LLMError`."""
    try:
        return await client.messages.create(**params)
    except anthropic.APITimeoutError:
        raise LLMError("timeout", retryable=True) from None
    except anthropic.APIConnectionError:
        raise LLMError("connection", retryable=True) from None
    except anthropic.APIStatusError as error:
        raise _status_error(error) from None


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

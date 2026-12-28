"""The Anthropic adapter against a stub HTTP transport: what it sends and how it reads the
reply. No test here reaches the network (SPEC 6)."""

import json
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from anthropic import AsyncAnthropic
from pydantic import SecretStr

from core.domain.tool import ToolSpec
from core.llm.models import (
    LLMRequest,
    LLMUsage,
    Message,
    Role,
    StopReason,
    TextPart,
    ToolResultPart,
    ToolUsePart,
)
from core.llm.provider import LLMError
from integrations.llm.anthropic.pricing import PRICES, SOURCE, VERIFIED_ON
from integrations.llm.anthropic.provider import (
    AnthropicProvider,
    form_refusal,
    sent_form,
    to_api,
    wire_name,
)
from tests.unit.runtime_fakes import SEARCH, STATUS, Triage

MODEL = "claude-sonnet-5-5"
SCHEMA = Triage.model_json_schema()


class Api:
    """A stub Messages API: records each request body and answers from a list."""

    def __init__(self, *replies: tuple[int, dict[str, Any]] | Exception) -> None:
        self._replies = list(replies)
        self.bodies: list[dict[str, Any]] = []
        self.headers: list[httpx2.Headers] = []

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.bodies.append(json.loads(request.content))
        self.headers.append(request.headers)
        reply = self._replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, body = reply
        return httpx2.Response(status, json=body)

    def client(self) -> AsyncAnthropic:
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle))
        return AsyncAnthropic(api_key="test-key", http_client=http, max_retries=0)

    def provider(self) -> AnthropicProvider:
        return AnthropicProvider(self.client())


def _message(
    *content: dict[str, Any], stop: str | None = "end_turn", **usage: int
) -> tuple[int, dict[str, Any]]:
    return 200, {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": list(content),
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5} | usage,
    }


def _error(status: int, kind: str, code: str | None = None) -> tuple[int, dict[str, Any]]:
    error: dict[str, Any] = {"type": kind, "message": "SECRET-BODY-TEXT"}
    if code is not None:
        error["details"] = {"error_code": code}
    return status, {"type": "error", "error": error}


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _request(**overrides: Any) -> LLMRequest:
    data: dict[str, Any] = {
        "model": MODEL,
        "system": "You are the email agent.",
        "messages": (Message.user("Triage the newest message."),),
        "tools": (SEARCH.spec(), STATUS.spec()),
        "max_output_tokens": 512,
        "output_schema": SCHEMA,
    }
    return LLMRequest.model_validate(data | overrides)


async def test_the_request_marks_the_system_prompt_and_the_tools_for_caching() -> None:
    api = Api(_message(_text("{}")))
    await api.provider().complete(_request())
    (body,) = api.bodies
    assert (body["model"], body["max_tokens"]) == (MODEL, 512)
    assert body["system"] == [
        {"type": "text", "text": "You are the email agent.", "cache_control": {"type": "ephemeral"}}
    ]
    assert [tool["name"] for tool in body["tools"]] == ["mail__search", "tracker__get_status"]
    assert body["tools"][0]["input_schema"] == SEARCH.input_model.model_json_schema()
    assert body["tools"][0]["description"] == SEARCH.description
    # One breakpoint after the last tool caches every tool definition.
    assert "cache_control" not in body["tools"][0]
    assert body["tools"][1]["cache_control"] == {"type": "ephemeral"}
    assert body["messages"] == [{"role": "user", "content": [_text("Triage the newest message.")]}]
    assert "stream" not in body


async def test_an_output_schema_becomes_a_json_schema_output_format() -> None:
    api = Api(_message(_text("{}")), _message(_text("free text")))
    provider = api.provider()
    await provider.complete(_request())
    await provider.complete(_request(output_schema=None))
    with_schema, without = api.bodies
    output_format = with_schema["output_config"]["format"]
    assert output_format["type"] == "json_schema"
    schema = output_format["schema"]
    assert schema["additionalProperties"] is False
    assert sorted(schema["required"]) == ["category", "priority"]
    assert set(schema["properties"]) == {"category", "priority"}
    assert "output_config" not in without


async def test_a_request_without_system_or_tools_omits_them() -> None:
    api = Api(_message(_text("summary")))
    await api.provider().complete(_request(system="", tools=(), output_schema=None))
    (body,) = api.bodies
    assert "system" not in body
    assert "tools" not in body


async def test_the_conversation_is_sent_with_wire_names_and_results_first() -> None:
    api = Api(_message(_text("{}")))
    history = (
        Message.user("Triage."),
        Message(
            role=Role.ASSISTANT,
            parts=(
                TextPart(text="Looking."),
                TextPart(text=""),
                ToolUsePart(id="t1", name="mail.search", input={"query": "invoice"}),
            ),
        ),
        Message(
            role=Role.USER,
            parts=(
                TextPart(text="Reply again with only the JSON object."),
                ToolResultPart(tool_use_id="t1", content="Invoice 42", is_error=False),
                ToolResultPart(tool_use_id="t2", content='{"error":{}}', is_error=True),
            ),
        ),
    )
    await api.provider().complete(_request(messages=history))
    _, assistant, user = api.bodies[0]["messages"]
    assert assistant == {
        "role": "assistant",
        "content": [
            _text("Looking."),
            {"type": "tool_use", "id": "t1", "name": "mail__search", "input": {"query": "invoice"}},
        ],
    }
    assert user["content"] == [
        {"type": "tool_result", "tool_use_id": "t1", "content": "Invoice 42", "is_error": False},
        {"type": "tool_result", "tool_use_id": "t2", "content": '{"error":{}}', "is_error": True},
        _text("Reply again with only the JSON object."),
    ]


async def test_a_reply_is_read_into_parts_stop_reason_and_usage() -> None:
    api = Api(
        _message(
            _text("Looking."),
            {"type": "thinking", "thinking": "hidden", "signature": "s"},
            {"type": "tool_use", "id": "t1", "name": "mail__search", "input": {"query": "x"}},
            {"type": "tool_use", "id": "t2", "name": "mail__delete", "input": {}},
            stop="tool_use",
            input_tokens=12,
            output_tokens=34,
            cache_creation_input_tokens=560,
            cache_read_input_tokens=7800,
        )
    )
    response = await api.provider().complete(_request())
    assert response.model == MODEL
    assert response.stop_reason is StopReason.TOOL_USE
    assert response.parts == (
        TextPart(text="Looking."),
        ToolUsePart(id="t1", name="mail.search", input={"query": "x"}),
        # Not a tool we offered: passed on under the name the model used, for policy to deny.
        ToolUsePart(id="t2", name="mail__delete", input={}),
    )
    assert response.usage == LLMUsage(
        input_tokens=12, output_tokens=34, cache_write_tokens=560, cache_read_tokens=7800
    )


async def test_usage_without_cache_fields_counts_them_as_zero() -> None:
    api = Api(_message(_text("{}"), cache_creation_input_tokens=None, cache_read_input_tokens=None))  # type: ignore[arg-type]
    usage = (await api.provider().complete(_request())).usage
    assert (usage.cache_read_tokens, usage.cache_write_tokens) == (0, 0)


@pytest.mark.parametrize(
    ("api_reason", "reason"),
    [
        ("end_turn", StopReason.END_TURN),
        ("tool_use", StopReason.TOOL_USE),
        ("max_tokens", StopReason.MAX_TOKENS),
        ("refusal", StopReason.REFUSAL),
        ("model_context_window_exceeded", StopReason.CONTEXT_OVERFLOW),
        ("stop_sequence", StopReason.OTHER),
        ("pause_turn", StopReason.OTHER),
        (None, StopReason.OTHER),
    ],
)
async def test_stop_reasons_are_translated(api_reason: str | None, reason: StopReason) -> None:
    api = Api(_message(_text("x"), stop=api_reason))
    assert (await api.provider().complete(_request())).stop_reason is reason


@pytest.mark.parametrize(
    ("reply", "kind", "retryable", "detail"),
    [
        (_error(429, "rate_limit_error"), "rate_limited", True, "429 rate_limit_error"),
        (_error(529, "overloaded_error"), "overloaded", True, "529 overloaded_error"),
        (_error(500, "api_error"), "server_error", True, "500 api_error"),
        (_error(503, "api_error"), "server_error", True, "503 api_error"),
        (_error(408, "timeout_error"), "server_error", True, "408 timeout_error"),
        (_error(400, "invalid_request_error"), "rejected", False, "400 invalid_request_error"),
        (_error(413, "request_too_large"), "rejected", False, "413 request_too_large"),
        (_error(404, "not_found_error"), "not_found", False, "404 not_found_error"),
        (_error(402, "billing_error"), "payment_required", False, "402 billing_error"),
        (_error(401, "authentication_error"), "unauthorized", False, "401 authentication_error"),
        (_error(403, "permission_error"), "unauthorized", False, "403 permission_error"),
        (httpx2.ConnectError("refused"), "connection", True, None),
        (httpx2.ReadTimeout("slow"), "timeout", True, None),
    ],
)
async def test_errors_become_a_kind_and_whether_a_retry_can_help(
    reply: Any, kind: str, retryable: bool, detail: str | None
) -> None:
    api = Api(reply)
    with pytest.raises(LLMError) as caught:
        await api.provider().complete(_request())
    error = caught.value
    assert (error.kind, error.retryable, error.detail) == (kind, retryable, detail)
    # The API's message may repeat prompt text: it is not kept, not even as the cause.
    assert "SECRET-BODY-TEXT" not in f"{error} {error.detail}"
    assert error.__cause__ is None
    assert error.__suppress_context__
    # The adapter does not retry by itself.
    assert len(api.bodies) == 1


@pytest.mark.parametrize("code", ["enforced_spend_limit_reached", "contract_spend_limit_reached"])
async def test_a_used_up_spend_limit_is_not_a_rate_limit_to_wait_out(code: str) -> None:
    """Both arrive as HTTP 429. Retrying a spend limit would loop until the month ends."""
    api = Api(_error(429, "rate_limit_error", code))
    with pytest.raises(LLMError) as caught:
        await api.provider().complete(_request())
    error = caught.value
    assert (error.kind, error.retryable) == ("spend_limit_reached", False)
    assert error.detail == f"429 rate_limit_error {code}"


async def test_an_error_whose_body_is_not_the_usual_shape_still_has_a_kind() -> None:
    api = Api((400, {"unexpected": ["SECRET-BODY-TEXT"]}), (502, {"error": "SECRET-BODY-TEXT"}))
    provider = api.provider()
    with pytest.raises(LLMError) as first:
        await provider.complete(_request())
    with pytest.raises(LLMError) as second:
        await provider.complete(_request())
    assert (first.value.kind, first.value.detail) == ("rejected", "400")
    assert (second.value.kind, second.value.detail) == ("server_error", "502")


async def test_two_tools_with_the_same_wire_name_are_refused_before_any_call() -> None:
    dotted = ToolSpec(name="mail.apply_labels", description="x", input_schema={"type": "object"})
    flat = ToolSpec(name="mail__apply_labels", description="x", input_schema={"type": "object"})
    api = Api()
    with pytest.raises(LLMError) as caught:
        await api.provider().complete(_request(tools=(dotted, flat)))
    assert (caught.value.kind, caught.value.retryable) == ("tool_name_collision", False)
    assert api.bodies == []


TOO_LARGE = (
    "The compiled grammar is too large, which would cause performance issues. Simplify your"
    " tool schemas or reduce the number of strict tools."
)


async def test_a_form_the_api_takes_is_asked_about_as_a_run_would_send_it() -> None:
    # The answer is cut short on purpose: only whether the form was taken is asked.
    api = Api(_message({"type": "text", "text": "{"}, stop="max_tokens"))
    assert await form_refusal(api.client(), model=MODEL, schema=SCHEMA) is None
    (body,) = api.bodies
    run = to_api(_request(output_schema=SCHEMA))
    assert body["output_config"] == run["output_config"]
    assert body["output_config"]["format"]["schema"] == sent_form(SCHEMA)
    assert (body["model"], body["max_tokens"]) == (MODEL, 16)
    # One fixed sentence, and nothing else: no system prompt, no word of anyone's.
    assert set(body) == {"model", "max_tokens", "messages", "output_config"}
    (message,) = body["messages"]
    assert message["role"] == "user"
    assert [block["type"] for block in message["content"]] == ["text"]
    # The tools a run carries go with the form when they are given, under their wire names.
    api = Api(_message({"type": "text", "text": "{"}, stop="max_tokens"))
    tools = (SEARCH.spec(), STATUS.spec())
    assert await form_refusal(api.client(), model=MODEL, schema=SCHEMA, tools=tools) is None
    assert api.bodies[0]["tools"] == run["tools"]


async def test_a_form_the_api_refuses_comes_back_with_what_the_api_said() -> None:
    refused = (
        400,
        {"type": "error", "error": {"type": "invalid_request_error", "message": TOO_LARGE}},
    )
    api = Api(refused, (400, {"unexpected": True}))
    client = api.client()
    assert await form_refusal(client, model=MODEL, schema=SCHEMA) == TOO_LARGE
    # A refusal with no words of its own still comes back as one, and as one line.
    said = await form_refusal(client, model=MODEL, schema=SCHEMA)
    assert said is not None
    assert "\n" not in said
    assert len(said) <= 300
    assert len(api.bodies) == 2


@pytest.mark.parametrize(
    ("reply", "kind"),
    [
        (_error(401, "authentication_error"), "unauthorized"),
        (_error(404, "not_found_error"), "not_found"),
        (_error(429, "rate_limit_error"), "rate_limited"),
        (_error(529, "overloaded_error"), "overloaded"),
        (httpx2.ConnectError("refused"), "connection"),
        (httpx2.ReadTimeout("slow"), "timeout"),
    ],
)
async def test_a_form_that_could_not_be_asked_about_is_an_error_and_not_a_verdict(
    reply: Any, kind: str
) -> None:
    api = Api(reply)
    with pytest.raises(LLMError) as caught:
        await form_refusal(api.client(), model=MODEL, schema=SCHEMA)
    assert caught.value.kind == kind
    assert "SECRET-BODY-TEXT" not in f"{caught.value} {caught.value.detail}"
    assert len(api.bodies) == 1


def test_wire_names_have_no_dots() -> None:
    assert wire_name("mail.apply_labels") == "mail__apply_labels"
    assert wire_name("runtime.escalate") == "runtime__escalate"
    assert to_api(_request())["tools"][0]["name"] == "mail__search"


async def test_the_key_is_sent_as_a_header_and_the_client_does_not_retry() -> None:
    provider = AnthropicProvider.from_api_key(SecretStr("sk-test-0000"), timeout_s=7)
    client = provider._client  # pyright: ignore[reportPrivateUsage]
    assert client.max_retries == 0
    assert client.timeout == 7
    assert client.api_key == "sk-test-0000"
    api = Api(_message(_text("{}")))
    await api.provider().complete(_request())
    sent = {name: value for name, value in api.headers[0].items() if "test-key" in value}
    assert set(sent) <= {"authorization", "x-api-key"}
    assert sent
    assert "test-key" not in json.dumps(api.bodies)


def test_the_price_table_covers_the_models_the_spec_names() -> None:
    """SPEC 3 names three models. The figures are the documented prices on VERIFIED_ON."""
    assert set(PRICES.prices) == {"claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"}
    assert SOURCE.startswith("https://platform.claude.com/")
    assert VERIFIED_ON.year >= 2026
    million = LLMUsage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_write_tokens=1_000_000,
        cache_read_tokens=1_000_000,
    )
    assert PRICES.price("claude-sonnet-5-5").cost(million) == Decimal("14.60")
    assert PRICES.price("claude-opus-5-5").cost(million) == Decimal("29.20")
    # Three million prompt tokens are over the threshold, so the long-prompt rates apply.
    assert PRICES.price("claude-haiku-5-5").cost(million) == Decimal("3.675")
    short = LLMUsage(input_tokens=50_000, output_tokens=10_000, cache_read_tokens=50_000)
    assert PRICES.price("claude-haiku-5-5").cost(short) == Decimal("0.0105")
    for price in PRICES.prices.values():
        rates = price.rates
        assert rates.cache_read < rates.input < rates.cache_write < rates.output

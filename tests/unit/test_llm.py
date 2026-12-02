"""The provider-neutral model layer: message rules, pricing arithmetic and the fake."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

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
from core.llm.pricing import ModelPrice, PriceTable, Rates, UnknownModelError
from core.llm.provider import FakeLLMProvider, LLMError
from tests.unit.runtime_fakes import MODEL, PRICES, reply, usage

FLAT = PRICES.price(MODEL)
TIERED = ModelPrice(
    rates=Rates(
        input=Decimal("0.10"),
        output=Decimal("0.50"),
        cache_write=Decimal("0.125"),
        cache_read=Decimal("0.01"),
    ),
    long_prompt_over=100_000,
    long_prompt=Rates(
        input=Decimal("0.50"),
        output=Decimal("2.50"),
        cache_write=Decimal("0.625"),
        cache_read=Decimal("0.05"),
    ),
)


def _request(**overrides: object) -> LLMRequest:
    data: dict[str, object] = {
        "model": MODEL,
        "system": "Be brief.",
        "messages": (Message.user("hello"),),
        "max_output_tokens": 100,
    }
    return LLMRequest.model_validate(data | overrides)


def test_a_message_holds_only_the_parts_its_role_can_write() -> None:
    use = ToolUsePart(id="c1", name="mail.search", input={})
    result = ToolResultPart(tool_use_id="c1", content="ok")
    Message(role=Role.ASSISTANT, parts=(TextPart(text="hi"), use))
    Message(role=Role.USER, parts=(result,))
    with pytest.raises(ValidationError, match="cannot hold"):
        Message(role=Role.USER, parts=(use,))
    with pytest.raises(ValidationError, match="cannot hold"):
        Message(role=Role.ASSISTANT, parts=(result,))
    with pytest.raises(ValidationError):
        Message(role=Role.USER, parts=())


def test_a_request_starts_with_the_user_and_names_each_tool_once() -> None:
    spec = ToolSpec(name="mail.search", description="Search.", input_schema={"type": "object"})
    assert _request(tools=(spec,)).tools == (spec,)
    with pytest.raises(ValidationError, match="first message"):
        _request(messages=(Message(role=Role.ASSISTANT, parts=(TextPart(text="hi"),)),))
    with pytest.raises(ValidationError, match="duplicate tool"):
        _request(tools=(spec, spec))
    with pytest.raises(ValidationError):
        _request(max_output_tokens=0)


def test_the_request_hash_changes_with_any_part_of_the_request() -> None:
    base = _request()
    assert base.sha256() == _request().sha256()
    assert (
        len(
            {
                base.sha256(),
                _request(system="Be long.").sha256(),
                _request(max_output_tokens=101).sha256(),
                _request(messages=(Message.user("bye"),)).sha256(),
            }
        )
        == 4
    )


def test_usage_adds_up_without_counting_a_token_twice() -> None:
    spent = LLMUsage(input_tokens=10, output_tokens=5, cache_read_tokens=100, cache_write_tokens=20)
    assert spent.prompt_tokens == 130
    assert spent.total_tokens == 135
    with pytest.raises(ValidationError):
        LLMUsage(input_tokens=-1)


def test_cost_charges_each_kind_of_token_at_its_own_rate() -> None:
    spent = LLMUsage(
        input_tokens=1_000_000,
        output_tokens=100_000,
        cache_write_tokens=200_000,
        cache_read_tokens=3_000_000,
    )
    # 1.00 input + 1.00 output + 0.25 cache write + 0.30 cache read
    assert FLAT.cost(spent) == Decimal("2.55")
    assert FLAT.cost(LLMUsage()) == Decimal(0)


def test_cost_is_rounded_up_to_a_millionth_of_a_dollar() -> None:
    assert FLAT.cost(LLMUsage(input_tokens=1)) == Decimal("0.000001")
    assert FLAT.cost(LLMUsage(cache_read_tokens=1)) == Decimal("0.000001")


def test_a_long_prompt_moves_the_whole_call_to_the_higher_rates() -> None:
    at_threshold = LLMUsage(input_tokens=40_000, cache_read_tokens=60_000, output_tokens=1000)
    above = LLMUsage(input_tokens=40_001, cache_read_tokens=60_000, output_tokens=1000)
    # 40,000 x 0.10 + 60,000 x 0.01 + 1,000 x 0.50, per million
    assert TIERED.cost(at_threshold) == Decimal("0.005100")
    # Cache reads count towards the length, and every rate changes: 40,001 x 0.50 +
    # 60,000 x 0.05 + 1,000 x 2.50, per million
    assert TIERED.cost(above) == Decimal("0.025501")


def test_a_price_has_both_long_prompt_fields_or_neither() -> None:
    with pytest.raises(ValidationError, match="set together"):
        ModelPrice(rates=FLAT.rates, long_prompt_over=1000)
    with pytest.raises(ValidationError, match="set together"):
        ModelPrice(rates=FLAT.rates, long_prompt=FLAT.rates)


def test_worst_case_is_never_below_the_real_cost() -> None:
    for spent in (
        usage(1000, 500),
        usage(0, 0, cache_write_tokens=5000),
        usage(10, 10, cache_read_tokens=9000),
        LLMUsage(input_tokens=99_990, cache_write_tokens=20, output_tokens=7),
    ):
        for price in (FLAT, TIERED):
            worst = price.worst_case(spent.prompt_tokens, spent.output_tokens)
            assert worst >= price.cost(spent)


def test_max_output_within_is_the_largest_output_that_fits() -> None:
    # 1,000 prompt tokens cost at most 0.00125 (cache write rate); 0.01 is left for output at
    # 10 per million, which buys 875 tokens.
    budget = Decimal("0.01")
    cap = FLAT.max_output_within(1000, budget)
    assert cap == 875
    assert FLAT.worst_case(1000, cap) <= budget < FLAT.worst_case(1000, cap + 1)
    assert FLAT.max_output_within(1000, Decimal("0.00125")) == 0
    assert FLAT.max_output_within(1000, Decimal(0)) == 0
    free_output = ModelPrice(rates=FLAT.rates.model_copy(update={"output": Decimal(0)}))
    assert free_output.max_output_within(1000, budget) > 10**9


def test_a_model_without_a_price_cannot_be_priced() -> None:
    assert PRICES.price(MODEL) is FLAT
    with pytest.raises(UnknownModelError, match="no price"):
        PriceTable(prices={}).price(MODEL)


async def test_the_fake_follows_its_script_and_records_requests() -> None:
    first = reply(TextPart(text="one"))
    fake = FakeLLMProvider([first, LLMError("rate_limited", retryable=True)])
    request = _request()
    assert await fake.complete(request) is first
    assert first.text == "one"
    assert first.stop_reason is StopReason.END_TURN
    with pytest.raises(LLMError) as caught:
        await fake.complete(request)
    assert caught.value.kind == "rate_limited"
    assert caught.value.retryable
    assert fake.requests == [request, request]
    assert fake.remaining == 0
    with pytest.raises(AssertionError, match="more often"):
        await fake.complete(request)


def test_an_error_detail_holds_identifiers_only() -> None:
    kept = LLMError("rejected", retryable=False, detail="400 invalid_request_error")
    assert kept.detail == "400 invalid_request_error"
    assert LLMError("rejected", retryable=False).detail is None
    for prose in (
        "Your credit balance is too low.",
        "400 Invalid_Request",
        "see https://example.com",
        "",
        "x" * 121,
        "line one\nline two",
    ):
        assert LLMError("rejected", retryable=False, detail=prose).detail is None

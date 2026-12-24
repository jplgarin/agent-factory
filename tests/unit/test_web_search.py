"""The web behind the facts (docs/FACTS.md), with the API played by a transport.

What these hold down: only the pages code chose are read, and only from their own sites;
only their text is taken, and never a word the model wrote; every call is in the price;
and what goes out is the sentences and nothing else.
"""

from decimal import Decimal
from typing import Any

import httpx2
import pytest
from anthropic import AsyncAnthropic

from core.facts.models import MAX_QUOTE_CHARS
from core.facts.sources import NOT_SOURCES
from core.llm.provider import LLMError
from integrations.llm.anthropic.pricing import WEB_SEARCH_SOURCE, WEB_SEARCH_USD
from integrations.llm.anthropic.web_search import (
    MAX_SEARCHES,
    PAGES_A_REQUEST,
    AnthropicFactSearch,
)
from tests.unit.test_anthropic_provider import Api

CLAIM = "The first speeding fine in Britain was given in 1896."
A, B = "https://a.example/1", "https://www.b.example/2"
TEXT = "Something else first. The first speeding fine in Britain was given in January 1896."


def said(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text, "citations": None}


def results(*urls: str) -> dict[str, Any]:
    return {
        "type": "web_search_tool_result",
        "tool_use_id": "t1",
        "content": [
            {
                "type": "web_search_result",
                "url": url,
                "title": "A title",
                "encrypted_content": "x",
                "page_age": None,
            }
            for url in urls
        ],
    }


def failed_search(code: str) -> dict[str, Any]:
    error = {"type": "web_search_tool_result_error", "error_code": code}
    return {"type": "web_search_tool_result", "tool_use_id": "t1", "content": error}


def page(url: str, text: str = TEXT, title: str | None = None, **source: Any) -> dict[str, Any]:
    return {
        "type": "web_fetch_tool_result",
        "tool_use_id": "t2",
        "content": {
            "type": "web_fetch_result",
            "url": url,
            "retrieved_at": None,
            "content": {
                "type": "document",
                "title": title,
                "citations": None,
                "source": {"type": "text", "media_type": "text/plain", "data": text} | source,
            },
        },
    }


def failed_page(code: str = "url_not_accessible") -> dict[str, Any]:
    error = {"type": "web_fetch_tool_result_error", "error_code": code}
    return {"type": "web_fetch_tool_result", "tool_use_id": "t2", "content": error}


def answer(*content: dict[str, Any], searches: int = 0, **usage: Any) -> tuple[int, dict[str, Any]]:
    return 200, {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": list(content),
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": 10_000,
            "output_tokens": 200,
            "server_tool_use": {"web_search_requests": searches, "web_fetch_requests": 0},
        }
        | usage,
    }


def search(*replies: Any) -> tuple[AnthropicFactSearch, Api]:
    api = Api(*replies)
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(api._handle))  # pyright: ignore[reportPrivateUsage]
    client = AsyncAnthropic(api_key="test-key", http_client=http, max_retries=0)
    return AnthropicFactSearch(client), api


async def test_the_pages_text_is_what_is_taken_and_not_what_the_model_wrote() -> None:
    web, _ = search(
        answer(said("THE MODEL"), results(A, B), said("THE MODEL"), searches=1),
        answer(said("THE MODEL"), page(A, title="Speeding"), failed_page(), said("THE MODEL")),
    )
    found = await web.look_up([CLAIM])
    assert [(one.url, one.quote) for one in found.passages] == [(A, TEXT), (A, "Speeding")]
    assert "THE MODEL" not in found.model_dump_json()
    assert (found.results, found.pages, found.problem, found.stopped) == (2, 1, None, "end_turn")


async def test_the_sentences_are_all_that_goes_out() -> None:
    web, api = search(answer(results(A), searches=1), answer(page(A)))
    await web.look_up([CLAIM, "A detail.", "Another."])
    sent, _ = api.bodies
    (message,) = sent["messages"]
    assert message["content"].startswith(f"Perform a web search for the query: {CLAIM}\n\n")
    assert message["content"].endswith(": A detail. Another.")
    (tool,) = sent["tools"]
    assert (tool["type"], tool["max_uses"]) == ("web_search_20250305", MAX_SEARCHES)
    assert tool["blocked_domains"] == list(NOT_SOURCES)


async def test_only_the_pages_code_chose_can_be_read_and_only_on_their_sites() -> None:
    web, api = search(
        answer(results(A, "https://www.reddit.com/r/x", B, A), searches=1),
        answer(page(A), page("https://evil.example/", "The first speeding fine in Britain, 1896.")),
    )
    found = await web.look_up([CLAIM])
    _, sent = api.bodies
    assert sent["messages"] == [{"role": "user", "content": f"Fetch these pages:\n{A}\n{B}"}]
    (tool,) = sent["tools"]
    assert (tool["type"], tool["max_uses"]) == ("web_fetch_20250910", 2)
    assert tool["allowed_domains"] == ["a.example", "b.example"]
    # A page that came from anywhere else is not taken, however it got here.
    assert {one.url for one in found.passages} == {A}
    assert found.pages == 1


async def test_both_calls_and_every_search_are_part_of_the_price() -> None:
    web, _ = search(answer(results(A), searches=2), answer(page(A)))
    found = await web.look_up([CLAIM])
    # Twice 10,000 tokens in at 0.10 a million and 200 out at 0.50, and two searches.
    assert found.cost_usd == Decimal("0.0222")
    assert (found.searches, WEB_SEARCH_USD) == (2, Decimal("0.01"))
    assert found.usage.input_tokens == 20_000
    assert WEB_SEARCH_SOURCE.startswith("https://platform.claude.com/")


async def test_each_request_is_priced_by_itself_as_the_provider_bills_it() -> None:
    """A prompt over 100,000 tokens costs five times the rate, all of it. Two requests of
    60,000 are two short prompts. Added up and priced as one they were a long one, and the
    record said a look at the web cost several times what the provider charged for it."""
    web, _ = search(
        answer(results(A), searches=1, input_tokens=60_000),
        answer(page(A), input_tokens=60_000),
    )
    found = await web.look_up([CLAIM])
    # Twice 60,000 in at 0.10 a million and 200 out at 0.50, and one search.
    assert found.cost_usd == Decimal("0.0222")
    assert found.usage.input_tokens == 120_000
    # One request that really is long is priced as one: 0.50 a million in and 2.50 out.
    web, _ = search(answer(results(A), searches=1), answer(page(A), input_tokens=120_000))
    assert (await web.look_up([CLAIM])).cost_usd == Decimal("0.0716")


def site(name: str) -> str:
    return f"https://{name}.example/page"


async def test_pages_are_read_a_few_at_a_time_so_that_no_request_is_a_long_one() -> None:
    seven = [site(name) for name in "cdefghi"]
    web, api = search(
        answer(results(*seven), searches=1),
        answer(*(page(url) for url in seven[:PAGES_A_REQUEST])),
        answer(*(page(url) for url in seven[PAGES_A_REQUEST:])),
    )
    found = await web.look_up([CLAIM])
    _, first, second = api.bodies
    assert first["messages"][0]["content"] == "Fetch these pages:\n" + "\n".join(seven[:5])
    assert second["messages"][0]["content"] == "Fetch these pages:\n" + "\n".join(seven[5:])
    # A request may read only the pages it was given, not those of the other one.
    assert second["tools"][0]["allowed_domains"] == ["h.example", "i.example"]
    assert (found.pages, {one.url for one in found.passages}) == (7, set(seven))


async def test_pages_that_were_read_are_kept_when_the_ones_after_them_cannot_be() -> None:
    seven = [site(name) for name in "cdefghi"]
    body = {"type": "error", "error": {"type": "overloaded_error", "message": "SECRET"}}
    web, _ = search(
        answer(results(*seven), searches=1),
        answer(*(page(url) for url in seven[:PAGES_A_REQUEST])),
        (529, body),
    )
    found = await web.look_up([CLAIM])
    assert (found.pages, found.problem) == (5, None)
    assert {one.url for one in found.passages} == set(seven[:5])


async def test_a_model_that_answers_without_searching_is_asked_once_more() -> None:
    web, api = search(
        answer(said("I know this one.")), answer(results(A), searches=1), answer(page(A))
    )
    found = await web.look_up([CLAIM])
    assert (found.pages, found.problem) == (1, None)
    assert [message["role"] for message in api.bodies[1]["messages"]] == [
        "user",
        "assistant",
        "user",
    ]
    web, api = search(answer(server_tool_use=None), answer(said("done")))
    found = await web.look_up([CLAIM])
    assert (found.problem, found.searches, len(api.bodies)) == ("not_searched", 0, 2)
    assert found.cost_usd == Decimal("0.0022")


@pytest.mark.parametrize(
    ("code", "problem"), [("too_many_requests", "too_many_requests"), ("Not A Word!", "unknown")]
)
async def test_a_search_that_could_not_be_made_says_so_in_a_fixed_word(
    code: str, problem: str
) -> None:
    # The API reports it inside an answer that is a success.
    web, api = search(answer(failed_search(code)))
    found = await web.look_up([CLAIM])
    assert (found.passages, found.problem, len(api.bodies)) == ((), problem, 1)


async def test_a_search_that_found_nothing_is_no_problem_and_no_passage() -> None:
    web, api = search(answer(results(), searches=1))
    found = await web.look_up([CLAIM])
    assert (found.passages, found.problem, found.results, len(api.bodies)) == ((), None, 0, 1)


async def test_pages_that_could_not_be_read_are_a_problem_and_silent_ones_are_not() -> None:
    pdf = page(A, type="base64", media_type="application/pdf")
    web, _ = search(answer(results(A, B), searches=1), answer(failed_page(), pdf))
    assert (await web.look_up([CLAIM])).problem == "nothing_read"
    web, _ = search(answer(results(A), searches=1), answer(page(A, "About gardens.", "Roses")))
    found = await web.look_up([CLAIM])
    assert (found.passages, found.pages, found.problem) == ((), 1, None)


async def test_a_search_that_was_paid_for_is_counted_though_no_page_could_be_asked_for() -> None:
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": "SECRET"}}
    web, _ = search(answer(results(A), searches=1), (400, body))
    found = await web.look_up([CLAIM])
    assert (found.problem, found.cost_usd) == ("fetch_rejected", Decimal("0.0111"))


async def test_a_quote_is_one_visible_line_and_no_longer_than_is_kept() -> None:
    title = "Fined\u200b in\n\x1b[2J 1896" + "x" * 600
    web, _ = search(answer(results(A), searches=1), answer(page(A, title=title)))
    _, quoted = (await web.look_up([CLAIM])).passages
    assert quoted.quote.startswith("Fined in [2J 1896")
    assert quoted.quote.isprintable()
    assert len(quoted.quote) == MAX_QUOTE_CHARS


async def test_a_call_that_fails_is_told_like_any_other_model_call() -> None:
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": "SECRET"}}
    web, _ = search((400, body))
    with pytest.raises(LLMError) as error:
        await web.look_up([CLAIM])
    assert (error.value.kind, error.value.retryable) == ("rejected", False)
    assert "SECRET" not in str(error.value)

"""The web search behind the facts (docs/FACTS.md), with the API played by a transport.

What these hold down: only what the search itself copied from a page is taken, and never
the model's sentences about it; a search is counted in the price; and what goes out is
the claim and nothing else.
"""

from decimal import Decimal
from typing import Any

import httpx2
import pytest
from anthropic import AsyncAnthropic

from core.facts.models import MAX_PASSAGES, MAX_QUOTE_CHARS
from core.facts.sources import NOT_SOURCES
from core.llm.provider import LLMError
from integrations.llm.anthropic.pricing import WEB_SEARCH_SOURCE, WEB_SEARCH_USD
from integrations.llm.anthropic.web_search import MAX_SEARCHES, AnthropicFactSearch
from tests.unit.test_anthropic_provider import Api

CLAIM = "The first speeding fine in Britain was given in 1896."


def cite(url: str, quote: str, title: str | None = None) -> dict[str, Any]:
    return {
        "type": "web_search_result_location",
        "url": url,
        "title": title,
        "encrypted_index": "x",
        "cited_text": quote,
    }


def said(text: str, *citations: dict[str, Any]) -> dict[str, Any]:
    return {"type": "text", "text": text, "citations": list(citations) or None}


def answer(*content: dict[str, Any], searches: int = 1, **usage: Any) -> tuple[int, dict[str, Any]]:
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


async def test_what_is_taken_is_what_the_search_copied_and_not_what_the_model_wrote() -> None:
    web, _ = search(
        answer(
            said("THE MODEL'S OWN WORDS"),
            said("More of them.", cite("https://a.example/1", "Fined in\n 1896.")),
            said(
                "And more.",
                cite("https://a.example/1", "Fined in 1896."),
                cite("https://b.example/2", "The year was 1896."),
            ),
        )
    )
    found = await web.look_up([CLAIM])
    assert [(one.url, one.quote) for one in found.passages] == [
        ("https://a.example/1", "Fined in 1896."),
        ("https://b.example/2", "The year was 1896."),
    ]
    assert "MODEL'S OWN" not in found.model_dump_json()
    assert found.stopped == "end_turn"


async def test_the_title_of_a_quoted_page_is_kept_once_and_after_the_quote() -> None:
    """A quote says "he", and the title says who."""
    title = "Walter Arnold,\n the first speeding driver"
    web, _ = search(
        answer(
            said("x", cite("https://a.example/1", "He was fined in 1896.", title)),
            said("y", cite("https://a.example/1", "He did 8 mph.", title)),
            # A page with nothing quoted from it says nothing, whatever it is called.
            said("z", cite("https://b.example/1", " ", "Fined in 1896")),
        )
    )
    found = await web.look_up([CLAIM])
    assert [one.quote for one in found.passages] == [
        "He was fined in 1896.",
        "Walter Arnold, the first speeding driver",
        "He did 8 mph.",
    ]


async def test_the_sentences_are_all_that_goes_out() -> None:
    web, api = search(answer())
    await web.look_up([CLAIM, "A detail."])
    (sent,) = api.bodies
    asked = f"Sentences:\n1. {CLAIM}\n2. A detail."
    assert sent["messages"] == [{"role": "user", "content": asked}]
    (tool,) = sent["tools"]
    assert (tool["type"], tool["max_uses"]) == ("web_search_20250305", MAX_SEARCHES)
    assert tool["blocked_domains"] == list(NOT_SOURCES)
    assert "allowed_domains" not in tool


async def test_a_search_is_part_of_the_price() -> None:
    web, _ = search(answer(searches=2))
    found = await web.look_up([CLAIM])
    # 10,000 tokens in at 0.10 a million, 200 out at 0.50, and two searches at a cent.
    assert found.cost_usd == Decimal("0.0211")
    assert (found.searches, WEB_SEARCH_USD) == (2, Decimal("0.01"))
    assert WEB_SEARCH_SOURCE.startswith("https://platform.claude.com/")


async def test_an_answer_that_counts_no_search_costs_its_tokens() -> None:
    web, _ = search(answer(server_tool_use=None))
    found = await web.look_up([CLAIM])
    assert (found.searches, found.cost_usd) == (0, Decimal("0.0011"))


@pytest.mark.parametrize(
    ("code", "problem"), [("too_many_requests", "too_many_requests"), ("Not A Word!", "unknown")]
)
async def test_a_search_that_could_not_be_made_says_so_in_a_fixed_word(
    code: str, problem: str
) -> None:
    # The API reports it inside an answer that is a success.
    failed = {
        "type": "web_search_tool_result",
        "tool_use_id": "t1",
        "content": {"type": "web_search_tool_result_error", "error_code": code},
    }
    web, _ = search(answer(failed, searches=0))
    found = await web.look_up([CLAIM])
    assert (found.passages, found.problem) == ((), problem)


async def test_a_search_that_found_pages_and_cited_none_is_no_problem_and_no_passage() -> None:
    results = {"type": "web_search_tool_result", "tool_use_id": "t1", "content": []}
    web, _ = search(answer(results, said("Nothing states it.")))
    found = await web.look_up([CLAIM])
    assert (found.passages, found.problem) == ((), None)


async def test_a_quote_is_one_visible_line_and_no_longer_than_is_kept() -> None:
    hidden = "Fined\u200b in\x1b[2J 1896" + "\U000e0041" + "." + "x" * 500
    long_address = "https://a.example/" + "a" * 600
    web, _ = search(
        answer(
            said("x", cite("https://a.example/1", hidden)),
            said("y", cite(long_address, "Too long an address.")),
            said("z", cite("https://b.example/1", " \n ")),
        )
    )
    (passage,) = (await web.look_up([CLAIM])).passages
    assert passage.quote.startswith("Fined in [2J 1896.")
    assert passage.quote.isprintable()
    assert len(passage.quote) == MAX_QUOTE_CHARS


async def test_only_so_many_passages_are_kept() -> None:
    many = [cite(f"https://s{n}.example/", f"Quote {n}.") for n in range(MAX_PASSAGES + 5)]
    web, _ = search(answer(said("x", *many)))
    assert len((await web.look_up([CLAIM])).passages) == MAX_PASSAGES


async def test_a_call_that_fails_is_told_like_any_other_model_call() -> None:
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": "SECRET"}}
    web, _ = search((400, body))
    with pytest.raises(LLMError) as error:
        await web.look_up([CLAIM])
    assert (error.value.kind, error.value.retryable) == ("rejected", False)
    assert "SECRET" not in str(error.value)

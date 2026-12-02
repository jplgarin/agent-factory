"""The smoke script's task, run against the scripted fake. The live run is manual."""

import json

import pytest

from core.domain.task import RunStatus
from core.llm.models import LLMResponse, TextPart, ToolResultPart, ToolUsePart
from core.llm.provider import FakeLLMProvider
from integrations.llm.anthropic.pricing import PRICES
from scripts import llm_smoke
from tests.unit.runtime_fakes import call, reply


def _reply(*parts: TextPart | ToolUsePart) -> LLMResponse:
    return reply(*parts).model_copy(update={"model": llm_smoke.DEFAULT_MODEL})


async def test_the_task_passes_when_the_model_looks_the_value_up() -> None:
    llm = FakeLLMProvider(
        [
            _reply(call("t1", "smoke.lookup", key="order_number")),
            _reply(TextPart(text='{"order_number": 4711}')),
        ]
    )
    result, tool_calls = await llm_smoke.smoke(llm, llm_smoke.DEFAULT_MODEL, PRICES)
    assert (result.status, result.output, tool_calls) == (
        RunStatus.DONE,
        {"order_number": 4711},
        1,
    )
    assert llm_smoke.passed(result, tool_calls)
    first, second = llm.requests
    assert [tool.name for tool in first.tools] == ["smoke.lookup", "runtime.escalate"]
    assert "order_number = 4711" in second.messages[-1].model_dump_json()
    shown = json.loads(llm_smoke.report(result, tool_calls, llm_smoke.DEFAULT_MODEL))
    assert (shown["passed"], shown["llm_calls"], shown["tool_calls"]) == (True, 2, 1)
    assert shown["cost_usd"] == str(result.usage.cost_usd)


async def test_a_guessed_or_wrong_answer_does_not_pass() -> None:
    guessed = FakeLLMProvider([_reply(TextPart(text='{"order_number": 4711}'))])
    result, tool_calls = await llm_smoke.smoke(guessed, llm_smoke.DEFAULT_MODEL, PRICES)
    assert (result.status, tool_calls) == (RunStatus.DONE, 0)
    assert not llm_smoke.passed(result, tool_calls)

    wrong = FakeLLMProvider(
        [
            _reply(call("t1", "smoke.lookup", key="invoice")),
            _reply(TextPart(text='{"order_number": 1}')),
        ]
    )
    result, tool_calls = await llm_smoke.smoke(wrong, llm_smoke.DEFAULT_MODEL, PRICES)
    (answer,) = wrong.requests[1].messages[-1].parts
    assert isinstance(answer, ToolResultPart)
    assert json.loads(answer.content)["error"]["type"] == "not_found"
    assert not llm_smoke.passed(result, tool_calls)


def test_without_a_key_the_script_explains_and_stops(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AF_ANTHROPIC_API_KEY", raising=False)
    assert llm_smoke.main() == 2
    assert "AF_ANTHROPIC_API_KEY" in capsys.readouterr().err

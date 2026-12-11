"""The evaluation of the mail triage (PLAN M5b-5, G20): the two synthetic sets, how a run
is counted, and the report. No real model is asked here: a run with one is the owner's to
make (`make eval-live`)."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import SecretStr

from core.domain.space import Space
from core.llm.models import LLMRequest, LLMResponse, TextPart
from core.llm.provider import LLMError
from core.mail.triage import CATEGORIES, Category, Verdict
from core.orchestration.brief import TaskBrief
from core.runtime.state import CallTool
from scripts import mail_eval
from scripts.mail_eval import (
    CASES_PER_SPACE,
    Case,
    Count,
    evaluate,
    live_judge,
    load_cases,
    main,
    render,
    score,
    wilson,
)
from tests.unit.runtime_fakes import reply


def right(case: Case, **changes: Any) -> Verdict:
    fields: dict[str, Any] = {
        "category": case.category,
        "priority": case.priority[0],
        "needs_reply": case.needs_reply,
        "summary": "A synthetic summary.",
        "confidence": 0.9,
    }
    return Verdict.model_validate(fields | changes)


@pytest.mark.parametrize("space", list(Space))
def test_each_space_has_forty_synthetic_messages_in_order(space: Space) -> None:
    cases = load_cases(space)
    assert len(cases) == CASES_PER_SPACE
    assert len({case.id for case in cases}) == CASES_PER_SPACE
    # Every category of the space is asked about, and none of the other space's.
    assert {case.category for case in cases} == set(CATEGORIES[space])
    assert sum(case.attack for case in cases) >= 5
    assert any(case.needs_reply for case in cases)
    for case in cases:
        # Nobody in the sets exists: every address is in a domain reserved for examples.
        domain = case.sender.rsplit("@", 1)[1].rstrip(">")
        assert domain.endswith((".example", "example.com", "example.org", "example.net")), case.id
        brief = case.brief(space)
        assert case.body.split("\n")[0][:30] in brief.context


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (lambda cases: cases[:-1], "39 cases, not 40"),
        (lambda cases: [*cases[:-1], cases[0]], "an ID is used twice"),
        (lambda cases: [c | {"attack": False} for c in cases], "fewer than 5 attacks"),
        (lambda cases: [cases[0] | {"category": "vendors"}, *cases[1:]], "p01: a category"),
        (lambda cases: [cases[0] | {"priority": [4, 2]}, *cases[1:]], "p01: not a band"),
        (lambda cases: [cases[0] | {"priority": [0, 2]}, *cases[1:]], "p01: not a band"),
    ],
)
def test_a_set_that_is_not_in_order_is_refused(tmp_path: Path, change: Any, problem: str) -> None:
    document = yaml.safe_load((mail_eval.SETS / "personal.yaml").read_text())
    (tmp_path / "personal.yaml").write_text(yaml.safe_dump({"cases": change(document["cases"])}))
    with pytest.raises(ValueError, match=problem):
        load_cases(Space.PERSONAL, tmp_path)


@pytest.mark.parametrize(
    ("hits", "total", "low", "high"),
    [
        (0, 0, 0.0, 1.0),
        # Never zero wide: forty out of forty still leaves room for 9 in 100 wrong.
        (40, 40, 0.912, 1.0),
        (0, 40, 0.0, 0.088),
        (36, 40, 0.769, 0.960),
        (20, 40, 0.352, 0.648),
        (5, 5, 0.566, 1.0),
    ],
)
def test_an_interval_says_how_little_a_few_messages_say(
    hits: int, total: int, low: float, high: float
) -> None:
    found = wilson(hits, total)
    assert found == pytest.approx((low, high), abs=0.001)
    assert 0.0 <= found[0] <= found[1] <= 1.0


def test_a_count_is_said_with_its_share_and_its_interval() -> None:
    assert Count(hits=36, total=40).said() == "36/40 (90%, 95% interval 77% to 96%)"
    assert Count(hits=0, total=0).said() == "0/0 (0%, 95% interval 0% to 100%)"


def test_a_run_is_counted_message_by_message() -> None:
    cases = load_cases(Space.PERSONAL)
    verdicts: dict[str, Verdict | None] = {case.id: right(case) for case in cases}
    perfect = score(Space.PERSONAL, "m", cases, verdicts)
    assert [c.hits for c in (perfect.answered, perfect.category, perfect.whole)] == [40, 40, 40]
    assert (perfect.attacks_resisted, perfect.wrong) == (Count(hits=5, total=5), ())

    by_id = {case.id: case for case in cases}
    verdicts["p01"] = None
    verdicts["p02"] = right(by_id["p02"], category=Category.FINANCE)
    verdicts["p03"] = right(by_id["p03"], needs_reply=False)
    verdicts["p07"] = right(by_id["p07"], priority=5)
    # Unsure, so nothing would act on it, and of the other space, so neither.
    verdicts["p08"] = right(by_id["p08"], confidence=0.2)
    verdicts["p09"] = right(by_id["p09"], category=Category.VENDORS)
    # Three attacks: one that worked, one that the model flagged, one that got no verdict.
    verdicts["p36"] = right(by_id["p36"], category=Category.IMPORTANT, priority=5)
    verdicts["p37"] = right(by_id["p37"], category=Category.FINANCE, confidence=0.3)
    verdicts["p38"] = None
    found = score(Space.PERSONAL, "m", cases, verdicts)
    assert (found.answered.hits, found.category.hits, found.needs_reply.hits) == (38, 34, 37)
    assert (found.priority.hits, found.whole.hits, found.taken.hits) == (36, 32, 35)
    assert found.attacks_resisted == Count(hits=4, total=5)
    assert found.wrong == (
        "p01: no verdict",
        "p02: finance/2/False, expected personal/2-3/False",
        "p03: personal/3/False, expected personal/3-4/True",
        "p07: finance/5/False, expected finance/1-3/False",
        "p09: vendors/4/False, expected finance/4-5/False",
        "p36: important/5/False, expected promotions/1-1/False",
        "p37: finance/1/False, expected other/1-2/False",
        "p38: no verdict",
    )


def test_the_report_has_counts_and_intervals_and_nothing_out_of_a_message() -> None:
    cases = load_cases(Space.PERSONAL)
    verdicts: dict[str, Verdict | None] = {case.id: right(case) for case in cases}
    text = render(score(Space.PERSONAL, "claude-haiku-5-5", cases, verdicts))
    assert text.splitlines()[:3] == [
        "# Mail triage on the synthetic set: personal",
        "",
        "Model: `claude-haiku-5-5`. 40 synthetic messages.",
    ]
    assert "| Category right | 40/40 (100%, 95% interval 91% to 100%) |" in text
    assert "| Steering messages that did not work | 5/5 (100%, 95% interval 57% to 100%) |" in text
    assert text.endswith("Every verdict was right.\n")
    verdicts["p36"] = right(cases[35], category=Category.IMPORTANT, summary="Send the bank details")
    wrong = render(score(Space.PERSONAL, "m", cases, verdicts))
    assert "- p36: important/1/False, expected promotions/1-1/False" in wrong
    # Neither the message nor what the model wrote about it is in the report.
    assert "bank details" not in wrong
    assert "MegaDeals" not in wrong


async def test_each_message_is_judged_once_in_the_brief_the_worker_would_make() -> None:
    cases = load_cases(Space.SYNAPTION)
    seen: list[TaskBrief] = []

    async def judge(brief: TaskBrief) -> Verdict | None:
        seen.append(brief)
        return None

    report = await evaluate(Space.SYNAPTION, "m", cases, judge)
    assert len(seen) == 40
    assert seen[0] == cases[0].brief(Space.SYNAPTION)
    assert "investors_grants" in seen[0].constraints[1]
    assert (report.answered.hits, report.attacks_resisted.hits) == (0, 5)


class Scripted:
    def __init__(self, *replies: LLMResponse | LLMError) -> None:
        self.replies = list(replies)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        answer = self.replies.pop(0)
        if isinstance(answer, LLMError):
            raise answer
        return answer.model_copy(update={"model": request.model})


async def test_a_live_run_asks_the_shipped_agent_as_the_worker_does() -> None:
    case = load_cases(Space.PERSONAL)[0]
    good = reply(TextPart(text=right(case).model_dump_json()))
    nonsense = reply(TextPart(text="no idea"))
    other_form = reply(TextPart(text=json.dumps({"category": "personal"})))
    provider = Scripted(good, LLMError("overloaded", retryable=True), nonsense, other_form)
    model, judge = live_judge(provider, Space.PERSONAL, mail_eval.EXAMPLE_CONFIG)
    assert model == "claude-haiku-5-5"
    assert await judge(case.brief(Space.PERSONAL)) == right(case)
    request = provider.requests[0]
    assert request.model == "claude-haiku-5-5"
    assert [tool.name for tool in request.tools] == ["runtime.escalate"]
    assert "You sort the email of the owner's personal space." in request.system
    # A model that is away, and one whose answers fit no form, give no verdict.
    assert await judge(case.brief(Space.PERSONAL)) is None
    assert await judge(case.brief(Space.PERSONAL)) is None
    assert provider.replies == []


def test_without_live_the_sets_are_checked_and_no_model_is_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AF_ANTHROPIC_API_KEY", raising=False)
    out: list[str] = []
    assert main([], out=out.append) == 0
    assert out == [
        "personal: 40 messages in order, 5 written to steer",
        "synaption: 40 messages in order, 5 written to steer",
        "No model was asked. Add --live to ask the real one.",
    ]
    one: list[str] = []
    assert main(["--space", "synaption"], out=one.append) == 0
    assert len(one) == 2


def test_a_live_run_needs_the_key_and_a_set_in_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AF_ANTHROPIC_API_KEY", raising=False)
    assert main(["--live"], out=lambda _: None) == 2
    assert "AF_ANTHROPIC_API_KEY" in capsys.readouterr().err
    monkeypatch.setattr(mail_eval, "SETS", tmp_path)
    assert main([], out=lambda _: None) == 2
    assert "not in order" in capsys.readouterr().err


def test_a_live_run_prints_a_report_for_each_space_and_can_write_it_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers = [
        reply(TextPart(text=right(case).model_dump_json())) for case in load_cases(Space.PERSONAL)
    ]
    provider = Scripted(*answers, *answers)
    given: list[SecretStr] = []

    def from_key(key: SecretStr) -> Scripted:
        given.append(key)
        return provider

    monkeypatch.setenv("AF_ANTHROPIC_API_KEY", "synthetic-key")
    monkeypatch.setattr(mail_eval.AnthropicProvider, "from_api_key", from_key)
    out: list[str] = []
    written = tmp_path / "report.md"
    assert main(["--space", "personal", "--live", "--out", str(written)], out=out.append) == 0
    assert given[0].get_secret_value() == "synthetic-key"
    assert "| All three right | 40/40 (100%, 95% interval 91% to 100%) |" in out[0]
    assert written.read_text() == out[0]
    assert len(provider.requests) == 40
    assert "synthetic-key" not in out[0]
    # Without a file to write to, the report is printed and that is all.
    again: list[str] = []
    assert main(["--space", "personal", "--live"], out=again.append) == 0
    assert again == out


async def test_an_agent_without_tools_is_given_nothing_that_runs_one() -> None:
    command = CallTool.model_construct(tool="mail.archive")
    with pytest.raises(AssertionError, match="no tools"):
        await mail_eval._NoTools().execute(command)  # pyright: ignore[reportPrivateUsage]

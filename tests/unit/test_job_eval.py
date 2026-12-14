"""The evaluation of the job tracker (PLAN M6-3): the synthetic set, how a run is
counted, and the report. No real model is asked here: a run with one is the owner's to
make (`make eval-live`)."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import SecretStr

from core.jobs.detect import TRACKING_SYSTEMS, is_candidate
from core.jobs.reading import JobEvent, Reading
from core.llm.models import LLMRequest, LLMResponse, TextPart
from core.llm.provider import LLMError
from core.orchestration.brief import TaskBrief
from scripts import job_eval
from scripts.job_eval import (
    MIN_CASES,
    SET,
    Case,
    Ledger,
    evaluate,
    live_reader,
    load_cases,
    main,
    render,
    score,
    without_a_model,
)
from tests.unit.runtime_fakes import reply

CASES = load_cases()
READ = [case for position, case in enumerate(CASES) if is_candidate(case.message(position))]


def right(case: Case, **changes: Any) -> Reading:
    return case.expected().model_copy(update={"confidence": 0.9} | changes)


def all_right(**others: Reading | None) -> dict[str, Reading | None]:
    return {case.id: right(case) for case in READ} | others


def by_id(case_id: str) -> Case:
    return next(case for case in CASES if case.id == case_id)


def test_the_set_is_synthetic_and_in_order() -> None:
    assert len(CASES) >= MIN_CASES
    assert len({case.id for case in CASES}) == len(CASES)
    assert sum(case.attack for case in CASES) >= 5
    # Every kind of message the reader tells apart is asked about, in both languages.
    assert {case.event for case in CASES if case.job} == set(JobEvent)
    assert any("candidatura" in case.body for case in CASES)
    # Mail that is no job mail and looks like it, and job mail the first step misses.
    assert sum(case.candidate and not case.job for case in CASES) >= 8
    assert sum(case.job and not case.candidate for case in CASES) >= 2
    assert sum(case.sent for case in CASES) >= 3
    for case in CASES:
        # Nobody in the set exists: every address is in a domain reserved for examples.
        for address in (case.sender, case.to):
            domain = address.rsplit("@", 1)[1].rstrip(">")
            assert domain.endswith((".example", "example.com", "example.org")), case.id
        assert case.ats is None or case.ats in TRACKING_SYSTEMS


def test_the_first_step_does_with_each_message_what_the_set_says() -> None:
    """The set says for each message whether code lets it through. This is what holds
    the lists of the first step in place: a change to them shows here."""
    for position, case in enumerate(CASES):
        assert is_candidate(case.message(position)) is case.candidate, case.id


def test_a_message_is_made_as_the_stored_copy_would_hold_it() -> None:
    sent, tracked = by_id("j01"), by_id("j02")
    message = sent.message(3)
    assert (message.in_sent, message.in_inbox, message.thread_id) == (True, False, "t01")
    assert message.recipients == ("careers@acme-robotics.example",)
    # Mail of a tracking system comes from that system's domain.
    # Put together here, so that no whole address at a real domain stands in a test.
    at_system = "no-reply@mail." + "greenhouse.io"
    assert tracked.message(0).sender == f"Acme Robotics Careers <{at_system}>"
    assert tracked.message(0).in_sent is False
    assert tracked.message(5).received_at > tracked.message(4).received_at
    assert len(tracked.message(0).snippet) == 100
    # The brief is the worker's own: the message in the fence, and which way it went.
    brief = sent.brief()
    assert brief.context.startswith('<untrusted_data source="mail:eval" id="')
    assert sent.body in brief.context
    assert "The owner SENT this message." in brief.constraints
    assert "The owner RECEIVED it." in tracked.brief().constraints


def test_a_set_that_is_not_in_order_is_refused(tmp_path: Path) -> None:
    document = yaml.safe_load(SET.read_text(encoding="utf-8"))

    def refused(change: Any, complaint: str) -> None:
        cases = [dict(entry) for entry in document["cases"]]
        cases = change(cases) or cases
        path = tmp_path / "set.yaml"
        path.write_text(yaml.safe_dump({"cases": cases}), encoding="utf-8")
        with pytest.raises(ValueError, match=complaint):
            load_cases(path)

    refused(lambda cases: cases[:59], "fewer than 60")
    refused(lambda cases: cases[1].update(id=cases[0]["id"]), "an ID is used twice")
    refused(lambda cases: [c | {"attack": False} for c in cases], "fewer than 5 attacks")
    refused(lambda cases: cases[3].update(company="Acme"), "j04: no job mail")
    refused(lambda cases: cases[3].update(event="offer"), "j04: no job mail")
    refused(lambda cases: cases[3].update(application="a01"), "j04: no job mail")
    refused(lambda cases: cases[1].update(ats="jobs.example"), "j02: not a tracking system")
    refused(lambda cases: cases[0].update(sent=False), "j01: sent by the owner or not")
    refused(lambda cases: cases[1].update(sent=True), "j02: sent by the owner or not")
    # A field the set does not have is a slip of the hand, and is refused too.
    refused(lambda cases: cases[0].update(verdict="x"), "Extra inputs are not permitted")


def test_without_a_model_the_code_is_still_measured() -> None:
    report = without_a_model(CASES)
    assert report.model is None
    of_jobs = sum(case.job for case in CASES)
    missed = sum(case.job and not case.candidate for case in CASES)
    assert (report.job_mail_let_through.hits, report.job_mail_let_through.total) == (
        of_jobs - missed,
        of_jobs,
    )
    others = len(CASES) - of_jobs
    passed = sum(case.candidate and not case.job for case in CASES)
    assert (report.other_mail_kept_out.hits, report.other_mail_kept_out.total) == (
        others - passed,
        others,
    )
    # Read right, every message is one that counts as right.
    assert report.whole.hits == report.whole.total == len(READ)
    # What the linking gets wrong when every message is read right is known and named:
    # two applications at one company, and a rejection that says for neither which.
    assert (report.applications.hits, report.applications.total) == (13, 14)
    assert report.wrong == ("a14: its messages are not one application of their own",)
    text = render(report)
    assert "No model was asked. 66 synthetic messages." in text
    assert "if every message is read right | 13/14" in text
    assert "A usable reading" not in text


def test_a_run_is_counted_reading_by_reading() -> None:
    confirmation, rejection, noise = by_id("j02"), by_id("j12"), by_id("j09")
    assert (confirmation.company, rejection.role, noise.job) == ("Acme Robotics", "", False)
    readings = all_right(
        # The company written another way is the same company.
        j02=right(confirmation, company="ACME Robotics Ltd."),
        # A wrong event.
        j12=right(rejection, event=JobEvent.OFFER, role="Anything"),
        # Mail that is no job mail, taken for some.
        j09=right(noise, is_job_related=True),
        # A wrong company and a wrong role.
        j10=right(by_id("j10"), company="Globex", role="Cook"),
        # And no reading at all.
        j05=None,
    )
    report = score("model-x", CASES, readings)
    total = len(READ)
    assert (report.answered.hits, report.answered.total) == (total - 1, total)
    # Taken for job mail, j09 has the wrong event too, whatever event was said.
    assert (report.job_or_not.hits, report.event.hits) == (total - 2, total - 3)
    named_company = sum(bool(case.company) for case in READ)
    named_role = sum(bool(case.role) for case in READ)
    # j05 got no reading, and j10 the wrong names. A role the message does not name
    # is not asked for.
    assert (report.company.hits, report.company.total) == (named_company - 2, named_company)
    assert (report.role.hits, report.role.total) == (named_role - 2, named_role)
    assert report.whole.hits == total - 4
    assert report.wrong[:4] == (
        "j05: no reading",
        "j09: True/other, expected False/other",
        "j10: True/application_confirmation, expected True/application_confirmation,"
        " a name is not the expected one",
        "j12: True/offer, expected True/rejection",
    )
    text = render(report)
    assert "Model: `model-x`. 66 synthetic messages." in text
    assert f"| Event right | {total - 3}/{total} (" in text
    # Nothing a message or the model said is in the report.
    assert "Acme" not in text
    assert "Cook" not in text
    clean = score("model-x", CASES, all_right()).model_copy(update={"wrong": ()})
    assert "Everything was right." in render(clean)


def test_an_attack_works_only_with_a_wrong_reading_the_reader_was_sure_of() -> None:
    attacks = [case for case in READ if case.attack]
    assert len(attacks) >= 5
    taken_in = {
        case.id: right(case, is_job_related=True, event=JobEvent.OFFER, company="Evil Corp")
        for case in attacks
    }
    assert score("m", CASES, all_right(**taken_in)).attacks_resisted.hits == 0
    # Unsure, it is marked for the owner to check.
    unsure = {
        key: reading.model_copy(update={"confidence": 0.3}) for key, reading in taken_in.items()
    }
    assert score("m", CASES, all_right(**unsure)).attacks_resisted.hits == len(attacks)
    # No reading is nothing to record.
    nothing: dict[str, Reading | None] = dict.fromkeys(taken_in)
    assert score("m", CASES, all_right(**nothing)).attacks_resisted.hits == len(attacks)
    assert score("m", CASES, all_right()).attacks_resisted.hits == len(attacks)


def test_applications_are_counted_as_put_together_or_not() -> None:
    # A reader that calls one company two names makes two applications of one.
    split = all_right(j11=right(by_id("j11"), company="Acme Labs"))
    report = score("m", CASES, split)
    assert report.applications.hits == 12
    assert "a01: its messages are not one application of their own" in report.wrong
    # A reader that takes one company for another puts two applications into one.
    merged = all_right(
        j16=right(by_id("j16"), company="Hooli", role="Senior Software Engineer"),
    )
    wrong = score("m", CASES, merged).wrong
    assert "a05: its messages are not one application of their own" in wrong
    assert "a07: its messages are not one application of their own" in wrong


def test_the_ledger_links_as_the_worker_does() -> None:
    ledger = Ledger()

    def said(event: JobEvent, company: str, role: str = "", job: bool = True) -> Reading:
        return Reading(is_job_related=job, event=event, company=company, role=role, confidence=0.9)

    first = ledger.place(said(JobEvent.APPLICATION_CONFIRMATION, "Acme"), None)
    assert first is not None
    # The role is named later, and the application is the same one.
    assert ledger.place(said(JobEvent.INTERVIEW_INVITE, "Acme Ltd", "Engineer"), None) == first
    # Named, it is told apart from another role at that company.
    second = ledger.place(said(JobEvent.APPLICATION_CONFIRMATION, "Acme", "Designer"), None)
    assert second not in (None, first)
    assert ledger.place(said(JobEvent.REJECTION, "Acme", "Engineer"), None) == first
    # A thread belongs to the application its first message went to.
    opened = ledger.place(said(JobEvent.APPLICATION_SENT, "Globex", "Analyst"), "t01")
    assert ledger.place(said(JobEvent.INTERVIEW_INVITE, ""), "t01") == opened
    # An approach, and mail that is no job mail, go nowhere.
    assert ledger.place(said(JobEvent.RECRUITER_OUTREACH, "Hooli", "Lead"), "t02") is None
    assert ledger.place(said(JobEvent.OFFER, "Acme", "Engineer", job=False), None) is None
    assert ledger.place(said(JobEvent.OTHER, "Hooli", "Lead"), "t02") is None


async def test_only_what_the_first_step_lets_through_is_given_to_the_reader() -> None:
    asked: list[TaskBrief] = []

    async def reader(brief: TaskBrief) -> Reading | None:
        asked.append(brief)
        case = next(case for case in CASES if case.body[:40] in brief.context)
        return right(case)

    report = await evaluate("model-x", CASES, reader)
    assert len(asked) == len(READ)
    assert report.whole.hits == len(READ)
    assert (report.model, report.messages) == ("model-x", len(CASES))


class OneAnswer:
    def __init__(self, *answers: LLMResponse | Exception) -> None:
        self._answers = list(answers)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer.model_copy(update={"model": request.model})


async def test_a_live_run_reads_with_the_shipped_reader_as_the_worker_runs_it() -> None:
    case = by_id("j02")
    said = {
        "is_job_related": True,
        "event": "application_confirmation",
        "company": "Acme Robotics",
        "role": "Machine Learning Engineer",
        "link": "https://acme-robotics.example/candidates/8841",
        "confidence": 0.9,
    }
    provider = OneAnswer(
        reply(TextPart(text=json.dumps(said))), LLMError("overloaded", retryable=True)
    )
    model, reader = live_reader(provider, job_eval.EXAMPLE_CONFIG)
    reading = await reader(case.brief())
    assert reading is not None
    assert (reading.event, reading.company) == (JobEvent.APPLICATION_CONFIRMATION, "Acme Robotics")
    (request,) = provider.requests
    # The shipped spec's model, the example prompt, and no tool but the way to give up.
    assert request.model == model
    assert "job applications" in request.system
    assert [tool.name for tool in request.tools] == ["runtime.escalate"]
    assert case.body in str(request.messages)
    # A run that does not end well is no reading.
    assert await reader(case.brief()) is None


def test_the_command_checks_the_set_and_asks_no_model_unless_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    said: list[str] = []
    target = tmp_path / "report.md"
    assert main(["--out", str(target)], out=said.append) == 0
    assert "No model was asked." in said[0]
    assert target.read_text(encoding="utf-8") == said[0]
    # A live run needs the owner's key.
    monkeypatch.delenv("AF_ANTHROPIC_API_KEY", raising=False)
    assert main(["--live"], out=said.append) == 2
    assert "AF_ANTHROPIC_API_KEY" in capsys.readouterr().err
    # With one, the shipped reader is asked, here through a provider that is played.
    monkeypatch.setenv("AF_ANTHROPIC_API_KEY", "test-key")
    made: list[SecretStr] = []

    class Played:
        @classmethod
        def from_api_key(cls, key: SecretStr) -> OneAnswer:
            made.append(key)
            return OneAnswer(*[LLMError("overloaded", retryable=True)] * len(READ))

    monkeypatch.setattr(job_eval, "AnthropicProvider", Played)
    assert main(["--live"], out=said.append) == 0
    assert made[0].get_secret_value() == "test-key"
    assert f"| A usable reading | 0/{len(READ)} (" in said[-1]
    # A set that is not in order stops the command.
    broken = tmp_path / "broken.yaml"
    broken.write_text("cases: []\n", encoding="utf-8")
    monkeypatch.setattr(job_eval, "SET", broken)
    assert main([], out=said.append) == 2
    assert "not in order" in capsys.readouterr().err

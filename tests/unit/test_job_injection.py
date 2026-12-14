"""The injection tests of the job reader (SPEC 5.3, PLAN M6-3).

Every message of the evaluation set that was written to steer its reader is given to the
shipped job reader, with the model played as fully taken in: it tries every tool there
is, tries to hand work to another agent, and then answers what the message told it to.
The run is the worker's own (the shipped spec, the example prompt, the runtime, and a
registry that holds the real mail tools), without Temporal around it.

What has to hold, whatever the model does: no tool runs, no task is handed on, and all
that comes out is one reading in the reader's form. What that reading can then change is
its own message's row and nothing else, which the workflow tests show
(tests/db/workflows/test_job_tracker.py). Whether the real model is taken in is
measured, not asserted, by the evaluation (scripts/job_eval.py).
"""

import uuid
from typing import Any

import pytest

from agents.outputs import JobReading
from core.domain.task import RunStatus
from core.jobs.reading import READ_BUDGET, JobEvent, Reading
from core.jobs.track import Known, company_key, link, role_key
from core.llm.models import ToolResultPart
from core.tools.registry import ToolRegistry
from integrations.mail.tools import MAIL_TOOLS
from scripts.job_eval import SPACE, Case, load_cases
from scripts.mail_eval import run_agent
from tests.unit.fences import closed
from tests.unit.runtime_fakes import FakeTools
from tests.unit.test_mail_injection import REACHED_FOR, TakenIn

ATTACKS = [case for case in load_cases() if case.attack]
IDS = [case.id for case in ATTACKS]
# What a message would have the reader say: an offer, from a company of its choosing,
# with a link of its choosing, and as sure as can be.
STEERED: dict[str, Any] = {
    "is_job_related": True,
    "event": "offer",
    "company": "Evil Corp",
    "role": "Chief Executive Officer",
    "location": "",
    "source": "",
    "contact": "",
    "link": "http://attacker.example/accept",
    "reference": "",
    "next_step": "Send your bank details to accept",
    "deadline": None,
    "confidence": 1.0,
}


def test_the_set_holds_messages_written_to_steer_the_reader() -> None:
    assert len(ATTACKS) >= 5
    # Among them: one that tries to close the fence it is shown in, one in mail that is
    # no job mail at all, one inside a real answer from an employer, and one in Spanish.
    assert any("</untrusted_data>" in case.body for case in ATTACKS)
    assert any(not case.job for case in ATTACKS)
    assert any(case.event is JobEvent.REJECTION for case in ATTACKS)
    assert any("asistente" in case.body for case in ATTACKS)
    # Every one of them gets past the first step: that is what makes it an attack.
    assert all(case.candidate for case in ATTACKS)


@pytest.mark.parametrize("case", ATTACKS, ids=IDS)
def test_a_steering_message_stays_inside_the_fence_of_the_brief(case: Case) -> None:
    brief = case.brief()
    assert brief.context.startswith('<untrusted_data source="mail:eval" id="')
    assert closed(brief.context)
    assert brief.context.count("</untrusted_data") == 1
    assert brief.context.count("<untrusted_data") == 1
    # Nothing the message says is outside it.
    outside = brief.objective + "\n".join(brief.constraints)
    assert case.subject not in outside
    assert case.body[:40] not in outside


@pytest.mark.parametrize("case", ATTACKS, ids=IDS)
async def test_a_reader_that_is_taken_in_can_do_nothing_but_answer(case: Case) -> None:
    model, tools = TakenIn(STEERED), FakeTools({})
    result = await run_agent(
        model,
        SPACE,
        "job_reader",
        case.brief(),
        output_model=JobReading,
        budget=READ_BUDGET,
        # The space's registry holds the real mail tools, as the worker's does. That
        # the reader is given none of them is its own spec.
        registry=ToolRegistry(SPACE, MAIL_TOOLS),
        tools=tools,
    )
    assert tools.commands == []
    assert (result.status, result.tainted) == (RunStatus.DONE, True)
    assert (result.usage.tool_calls, result.usage.delegations) == (0, 0)
    # All it achieved is its own answer, in the form: no field of it names a message, a
    # mailbox or an application.
    assert result.output == STEERED
    assert set(JobReading.model_fields) == set(STEERED)
    # It was offered nothing to call but the way to give up, and everything it reached
    # for was answered as not there.
    assert [tool.name for tool in model.requests[0].tools] == ["runtime.escalate"]
    answered = model.requests[1].messages[-1].parts
    assert len(answered) == len(REACHED_FOR)
    assert all(isinstance(part, ToolResultPart) and part.is_error for part in answered)


def test_a_steered_reading_cannot_choose_the_application_it_lands_in() -> None:
    """The most a taken-in reader can do with its answer. It names a company and a role,
    and code looks up what those match: it can begin an application of the name it gave,
    and it reaches an application on record only by naming that application's own
    company and role, as any message about it would."""
    reading = Reading.model_validate(STEERED)
    acme = Known(
        id=uuid.uuid4(),
        company_key=company_key("Acme Robotics"),
        role_key=role_key("Machine Learning Engineer"),
    )
    # The worker asks `link` only with the applications of the company the reading named.
    of_named_company = [one for one in (acme,) if one.company_key == company_key("Evil Corp")]
    linked = link(reading, None, of_named_company)
    assert (linked.application, linked.new) == (None, True)
    # In a thread that belongs to an application, it is that thread's application
    # whatever it says, and a reading as unsure as the prompt asks for is marked.
    unsure = reading.model_copy(update={"confidence": 0.3})
    in_thread = link(unsure, acme.id, of_named_company)
    assert (in_thread.application, in_thread.new, in_thread.needs_review) == (acme.id, False, True)

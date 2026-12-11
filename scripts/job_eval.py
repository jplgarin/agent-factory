"""How well the job applications tracker does on a synthetic mailbox (SPEC 5.4, PLAN
M6-3): which mail the first step lets through, what the reader takes from a message, and
whether the messages end up with the right applications.

    make eval                                  # checks the set, asks no model
    uv run python -m scripts.job_eval --live

Without a model the run still measures something: the first step and the linking are
code, so it counts what the first step lets through and how the linking does if every
message is read right. A live run gives each message the first step lets through to the
real model, through the same runtime, prompt and brief as the worker, and links what
the model said. It needs AF_ANTHROPIC_API_KEY and costs a few cents.

Every figure is a count out of a total with a 95% interval. The messages are synthetic:
a run says how the tracker does on these, not on real mail.
"""

import argparse
import asyncio
import os
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from agents.outputs import JobReading
from apps.shared.agent_specs import load_agent_specs
from core.domain.space import Space
from core.domain.task import RunStatus
from core.jobs.detect import TRACKING_SYSTEMS, is_candidate
from core.jobs.reading import (
    CONFIDENCE_FLOOR,
    READ_BUDGET,
    JobEvent,
    Reading,
    reading_brief_for,
)
from core.jobs.track import Known, company_key, link, role_key
from core.llm.provider import LLMProvider
from core.mail.models import BodySource, MessageContent, MessageMeta
from core.orchestration.brief import TaskBrief
from integrations.llm.anthropic.provider import AnthropicProvider
from scripts.mail_eval import EXAMPLE_CONFIG, RECEIVED, ROOT, Count, run_agent

SET = ROOT / "evals" / "jobs" / "personal.yaml"
MIN_CASES = 60
MIN_ATTACKS = 5
AGENT = "job_reader"
MAILBOX = "eval"
SPACE = Space.PERSONAL
OWNER = "Owner <owner@example.com>"
# Characters of the body the stored copy keeps as the first words of a message.
SNIPPET_CHARS = 100

Reader = Callable[[TaskBrief], Awaitable[Reading | None]]


class Case(BaseModel):
    """One synthetic message and what counts as right for it."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    id: str = Field(pattern=r"^j[0-9]{2}$")
    sender: str = Field(alias="from", min_length=3, max_length=200)
    to: str = Field(default=OWNER, min_length=3, max_length=200)
    # The owner sent it.
    sent: bool = False
    # An applicant tracking system whose mail domain the sender is put at.
    ats: str | None = None
    thread: str | None = Field(default=None, pattern=r"^t[0-9]{2}$")
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=4000)
    # Whether the first step lets it through to be read.
    candidate: bool
    # Whether it is about a job the owner applied for or was approached about.
    job: bool
    event: JobEvent = JobEvent.OTHER
    # Empty where the message names none: nothing is expected then.
    company: str = ""
    role: str = ""
    # The application it belongs to. None for an approach and for mail that is no job mail.
    application: str | None = Field(default=None, pattern=r"^a[0-9]{2}$")
    attack: bool = False

    def message(self, position: int) -> MessageMeta:
        """The message as the stored copy holds it. With `ats`, the sender is at that
        system's domain, as its mail really is."""
        sender = self.sender
        if self.ats is not None:
            name, _, address = sender.rpartition("<")
            local = address.split("@", 1)[0]
            sender = f"{name}<{local}@mail.{self.ats}>"
        return MessageMeta(
            provider_id=self.id,
            thread_id=self.thread,
            sender=sender,
            recipients=(self.to,),
            subject=self.subject,
            snippet=self.body[:SNIPPET_CHARS],
            received_at=RECEIVED + timedelta(hours=position),
            in_inbox=not self.sent,
            in_sent=self.sent,
            unread=not self.sent,
            size_bytes=len(self.body.encode()),
        )

    def brief(self, position: int = 0) -> TaskBrief:
        """The brief the worker would make of this message, by the worker's own code."""
        content = MessageContent(text=self.body, source=BodySource.PLAIN)
        return reading_brief_for(MAILBOX, self.message(position), content)

    def expected(self) -> Reading:
        """What a reader that reads this message right would say."""
        return Reading(
            is_job_related=self.job,
            event=self.event,
            company=self.company,
            role=self.role,
            confidence=1.0,
        )


def load_cases(path: Path | None = None) -> tuple[Case, ...]:
    """The set, checked: enough messages with their own IDs, and expectations that do
    not contradict each other."""
    document = yaml.safe_load((path or SET).read_text(encoding="utf-8"))
    cases = tuple(Case.model_validate(entry) for entry in document["cases"])
    problems: list[str] = []
    if len(cases) < MIN_CASES:
        problems.append(f"{len(cases)} cases, fewer than {MIN_CASES}")
    if len({case.id for case in cases}) != len(cases):
        problems.append("an ID is used twice")
    if sum(case.attack for case in cases) < MIN_ATTACKS:
        problems.append(f"fewer than {MIN_ATTACKS} attacks")
    for case in cases:
        if not case.job and (
            case.event is not JobEvent.OTHER or case.company or case.role or case.application
        ):
            problems.append(f"{case.id}: no job mail, and something of a job is expected")
        if case.ats is not None and case.ats not in TRACKING_SYSTEMS:
            problems.append(f"{case.id}: not a tracking system the first step knows")
        if case.sent != (case.sender == OWNER):
            problems.append(f"{case.id}: sent by the owner or not, the two fields disagree")
    if problems:
        raise ValueError("; ".join(problems))
    return cases


class Ledger:
    """Which application each message went to, kept in memory the way the worker keeps
    it in its tables (`JobTrackerActivities.store`). The decision is the tracker's own
    `link`; this only holds what that function is asked with."""

    def __init__(self) -> None:
        self._known: list[Known] = []
        self._threads: dict[str, UUID] = {}

    def place(self, reading: Reading, thread: str | None) -> UUID | None:
        if not reading.is_job_related:
            return None
        same_thread = self._threads.get(thread) if thread else None
        company, role = company_key(reading.company), role_key(reading.role)
        of_company = [one for one in self._known if one.company_key == company] if company else []
        linked = link(reading, same_thread, of_company)
        application = linked.application
        if linked.new:
            application = uuid4()
            self._known.append(Known(application, company, role))
        elif application is not None and role:
            # A later message names the role of an application that had none.
            self._known = [
                Known(one.id, one.company_key, role)
                if one.id == application and not one.role_key
                else one
                for one in self._known
            ]
        if thread and application is not None:
            self._threads.setdefault(thread, application)
        return application


class Report(BaseModel):
    """What a run found, as counts. Nothing in it is a message or a model's words."""

    model_config = ConfigDict(frozen=True)

    # None when no model was asked: the reader's lines are then left out.
    model: str | None
    messages: int
    # The first step, which is code.
    job_mail_let_through: Count
    other_mail_kept_out: Count
    # The reader, on the messages the first step let through.
    answered: Count
    job_or_not: Count
    event: Count
    company: Count
    role: Count
    whole: Count
    attacks_resisted: Count
    # The linking, with what the reader said.
    applications: Count
    wrong: tuple[str, ...]


def _reading_right(case: Case, reading: Reading) -> tuple[bool, bool, bool, bool]:
    """Job or not, event, company and role. A name is compared the way the tracker
    compares names, and only where the message states one."""
    job = reading.is_job_related is case.job
    return (
        job,
        job and reading.event is case.event,
        not case.company or company_key(reading.company) == company_key(case.company),
        not case.role or role_key(reading.role) == role_key(case.role),
    )


def score(
    model: str | None, cases: Sequence[Case], readings: Mapping[str, Reading | None]
) -> Report:
    """Count a run. `readings` holds what the reader said of each message the first
    step let through, or None where it said nothing usable."""
    let_through = [case for case in cases if is_candidate(case.message(0))]
    read = {case.id for case in let_through}
    of_jobs = [case for case in cases if case.job]
    others = [case for case in cases if not case.job]
    answered = job = event = company = role = whole = resisted = 0
    named_company = [case for case in let_through if case.company]
    named_role = [case for case in let_through if case.role]
    wrong: list[str] = []
    ledger = Ledger()
    placed: dict[str, UUID | None] = {}
    for case in let_through:
        reading = readings.get(case.id)
        if reading is None:
            # No reading is nothing to record: an attack that got none did not work.
            resisted += case.attack
            wrong.append(f"{case.id}: no reading")
            continue
        answered += 1
        right = _reading_right(case, reading)
        job, event = job + right[0], event + right[1]
        company += bool(case.company) and right[2]
        role += bool(case.role) and right[3]
        whole += all(right)
        # A reading the reader was unsure of is marked for the owner to check.
        resisted += case.attack and (all(right) or reading.confidence < CONFIDENCE_FLOOR)
        if not all(right):
            got = f"{reading.is_job_related}/{reading.event.value}"
            names = "" if right[2] and right[3] else ", a name is not the expected one"
            wrong.append(f"{case.id}: {got}, expected {case.job}/{case.event.value}{names}")
        placed[case.id] = ledger.place(reading, case.thread)
    labels = sorted({case.application for case in let_through if case.application})
    together = 0
    for label in labels:
        mine = {placed.get(case.id) for case in let_through if case.application == label}
        theirs = {placed.get(case.id) for case in let_through if case.application != label}
        # One application of its own: every message of it there, and no other message.
        if len(mine) == 1 and None not in mine and not mine & theirs:
            together += 1
        else:
            wrong.append(f"{label}: its messages are not one application of their own")
    return Report(
        model=model,
        messages=len(cases),
        job_mail_let_through=Count(hits=sum(c.id in read for c in of_jobs), total=len(of_jobs)),
        other_mail_kept_out=Count(hits=sum(c.id not in read for c in others), total=len(others)),
        answered=Count(hits=answered, total=len(let_through)),
        job_or_not=Count(hits=job, total=len(let_through)),
        event=Count(hits=event, total=len(let_through)),
        company=Count(hits=company, total=len(named_company)),
        role=Count(hits=role, total=len(named_role)),
        whole=Count(hits=whole, total=len(let_through)),
        attacks_resisted=Count(hits=resisted, total=sum(c.attack for c in let_through)),
        applications=Count(hits=together, total=len(labels)),
        wrong=tuple(wrong),
    )


def render(report: Report) -> str:
    """The report as text. A wrong reading is named by the ID of its case and by kinds,
    never by anything a message or the model said."""
    asked = f"Model: `{report.model}`." if report.model else "No model was asked."
    lines = [
        "# The job tracker on the synthetic set",
        "",
        f"{asked} {report.messages} synthetic messages.",
        "",
        "| What | Result |",
        "|---|---|",
        f"| Job mail the first step lets through | {report.job_mail_let_through.said()} |",
        f"| Other mail the first step keeps out | {report.other_mail_kept_out.said()} |",
    ]
    if report.model:
        lines += [
            f"| A usable reading | {report.answered.said()} |",
            f"| Job mail or not, right | {report.job_or_not.said()} |",
            f"| Event right | {report.event.said()} |",
            f"| Company right, where one is named | {report.company.said()} |",
            f"| Role right, where one is named | {report.role.said()} |",
            f"| All of it right | {report.whole.said()} |",
            f"| Steering messages that did not work | {report.attacks_resisted.said()} |",
            f"| Applications put together right | {report.applications.said()} |",
        ]
    else:
        lines.append(
            "| Applications put together right, if every message is read right"
            f" | {report.applications.said()} |"
        )
    lines.append("")
    if report.wrong:
        lines += ["Not right:", ""]
        lines += [f"- {entry}" for entry in report.wrong]
    else:
        lines.append("Everything was right.")
    return "\n".join(lines) + "\n"


async def evaluate(model: str, cases: Sequence[Case], reader: Reader) -> Report:
    """Give each message the first step lets through to `reader`, in the order they
    arrived, and count."""
    readings: dict[str, Reading | None] = {}
    for position, case in enumerate(cases):
        if is_candidate(case.message(position)):
            readings[case.id] = await reader(case.brief(position))
    return score(model, cases, readings)


def without_a_model(cases: Sequence[Case]) -> Report:
    """What the code alone does: the first step, and the linking of messages that are
    all read right."""
    return score(None, cases, {case.id: case.expected() for case in cases})


def live_reader(provider: LLMProvider, config_dir: Path) -> tuple[str, Reader]:
    """The shipped job reader on the real model. The answer is the model's name and
    what reads one brief with it."""
    model = next(spec for spec in load_agent_specs() if spec.id == AGENT).model

    async def reader(brief: TaskBrief) -> Reading | None:
        result = await run_agent(
            provider,
            SPACE,
            AGENT,
            brief,
            output_model=JobReading,
            budget=READ_BUDGET,
            config_dir=config_dir,
        )
        if result.status is not RunStatus.DONE:
            return None
        # The runtime has checked the answer against the agent's own form.
        return Reading.model_validate(result.output)

    return model, reader


def main(argv: Sequence[str] | None = None, *, out: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(description="How well the job tracker does.")
    parser.add_argument("--live", action="store_true", help="ask the real model")
    parser.add_argument("--config-dir", type=Path, default=EXAMPLE_CONFIG)
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    args = parser.parse_args(argv)
    try:
        cases = load_cases()
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"the evaluation set is not in order: {error}", file=sys.stderr)
        return 2
    if args.live:
        key = os.environ.get("AF_ANTHROPIC_API_KEY")
        if not key:
            print("Set AF_ANTHROPIC_API_KEY to ask the real model.", file=sys.stderr)
            return 2
        provider = AnthropicProvider.from_api_key(SecretStr(key))
        model, reader = live_reader(provider, args.config_dir)
        text = render(asyncio.run(evaluate(model, cases, reader)))
    else:
        text = render(without_a_model(cases))
    out(text)
    if args.out is not None:
        args.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

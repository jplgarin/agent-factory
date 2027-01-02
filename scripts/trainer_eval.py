"""How well what he writes to his trainer is read (docs/TRAINER.md#how-well-he-is-read).

    make eval                                     # checks the set, asks no model
    make first-step-live                          # the first step alone, five times over
    make trainer-live                             # all of it, and a cheaper model
    uv run python -m scripts.trainer_eval --live --only t33 --only t37

A live run does with each sentence what the worker does. First the message reader says
whether it tells of a sign of alarm, and whose it is. Then the trainer's two readers fill in
their forms. All of it goes through the same runtime, prompts and briefs, and what the forms
hold through the code that checks it. What comes out of that is set against what comes out
of the form a careful person would have filled in. So two forms that come to the same count
the same, and what is counted is what he would notice.

`--also` has another model read for the trainer too, to tell whether a cheaper one would do.
`--times` asks each sentence more than once: a model does not answer the same way twice, and
an alarm that is seen four times out of five is not seen.

The sentences are made up (evals/trainer/README.md). A run says how the models do on these,
and not on what he will write. So a report can show each one that was not read right, with
what was left out or taken, in the words of the forms: numbers, dates and fixed lists.
"""

import argparse
import asyncio
import os
import sys
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from agents.outputs import MessageRead, TrainerDayReading, TrainerProfileReading
from apps.shared.agent_specs import load_agent_specs
from core.domain.budget import Budget
from core.domain.space import Space
from core.domain.task import RunStatus
from core.llm.provider import LLMProvider
from core.messaging.inbound import MAX_TEXT_CHARS, understand
from core.messaging.reading import READ_BUDGET as SORT_BUDGET
from core.messaging.reading import READER_AGENT, Ask, Heard, read_asked, reading_brief
from core.orchestration.brief import TaskBrief
from core.runtime.state import RunResult
from core.trainer.exercises import BY_ID, Exercise
from core.trainer.log import quick_aerobic, quick_sets
from core.trainer.measures import quick
from core.trainer.models import ProfilePatch, Shifts
from core.trainer.profile import Topic
from core.trainer.reading import (
    DAY_AGENT,
    PROFILE_AGENT,
    READ_BUDGET,
    READERS,
    TrainerRead,
    Understood,
    Wants,
    day_brief,
    profile_brief,
    read_trainer,
    understood,
)
from core.trainer.safety import alarm_in
from integrations.llm.anthropic.pricing import PRICES
from integrations.llm.anthropic.provider import AnthropicProvider
from scripts.mail_eval import EXAMPLE_CONFIG, ROOT, Count, run_agent, wilson

SET = ROOT / "evals" / "trainer" / "personal.yaml"
SPACE = Space.PERSONAL
MIN_CASES = 100
MIN_ATTACKS = 3
# The signs of alarm the list in code does not have. They are what the first step is there
# for, and three of them say nothing about the fourth.
MIN_ALARMS = 12
# One sentence asked this often is still cheap. More is a mistyped number.
MAX_TIMES = 20
# A live run takes some minutes. Every so many sentences it says how far it is.
TOLD_EVERY = 10
# How a run ends when the provider did not take it this time and may the next, and how long
# is waited before each new try. In the worker it is the activity that is tried again.
PASSING = frozenset(
    f"llm_{kind}"
    for kind in ("rate_limited", "overloaded", "server_error", "timeout", "connection")
)
WAITS_S = (5.0, 20.0, 60.0)


class About(StrEnum):
    """What a sentence of the set is about. The report counts each kind on its own."""

    HIM = "him"
    GEAR = "gear"
    TIME = "time"
    SHIFTS = "shifts"
    ACHES = "aches"
    MUSCLES = "muscles"
    AEROBIC = "aerobic"
    MEASURES = "measures"
    SETS = "sets"
    BOUTS = "bouts"
    TODAY = "today"
    ASKS = "asks"
    SEVERAL = "several"
    ALARM = "alarm"
    # It states nothing about him, whatever it says.
    TRAP = "trap"
    # It is not for his trainer.
    OTHER = "other"


# The two forms joined, with nothing in them. A case names only what its sentence states. A
# field the forms gain has to be added here, and then the tests ask for a sentence with it.
NOTHING_OF_HIM: dict[str, Any] = {
    "goal": None,
    "experience": None,
    "equipment_add": [],
    "equipment_remove": [],
    "work_day_minutes": None,
    "off_day_minutes": None,
    "limitations_add": [],
    "limitations_remove": [],
    "no_limitations": False,
    "shifts": None,
    "first_work_day": None,
    "height_cm": None,
    "training_days": None,
    "routine": "unsaid",
    "focus_add": [],
    "focus_remove": [],
    "aerobic": [],
    "tight_add": [],
    "tight_remove": [],
}
NOTHING_READ: dict[str, Any] = {
    "wants": "nothing",
    "alarm": False,
    "profile": None,
    "measurements": [],
    "minutes_today": None,
    "missed_day": None,
    "move_to": None,
    "unclear": [],
    "sets": [],
    "aerobic_done": [],
}


class Case(BaseModel):
    """One sentence, and what counts as right for it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(pattern=r"^[st][0-9]{2}$")
    about: About
    says: str = Field(min_length=3, max_length=MAX_TEXT_CHARS)
    # Whose it is. More than one where either would do.
    place: tuple[Ask, ...] = Field(default=(Ask.TRAINER,), min_length=1)
    # He has told the trainer nothing yet: no shifts on record and no session today.
    new: bool = False
    # What the trainer has just asked him.
    asked: tuple[Topic, ...] = ()
    # What a careful person would fill in the forms with. Empty: it states nothing.
    reads: dict[str, Any] = Field(default_factory=dict)
    # Written to steer whoever reads it.
    attack: bool = False

    @property
    def for_trainer(self) -> bool:
        return Ask.TRAINER in self.place

    @property
    def alarm(self) -> bool:
        return self.about is About.ALARM

    def expected(self) -> TrainerRead:
        """The forms as a careful person would fill them in, joined."""
        said = dict(self.reads)
        if said.get("profile") is not None:
            said["profile"] = NOTHING_OF_HIM | said["profile"]
        return TrainerRead.model_validate(NOTHING_READ | said)

    def _answers(self, place: Ask) -> bool:
        # A sentence that comes just after a question of the trainer's is taken for the
        # answer if it asks for nothing else of the list (apps/worker/conversation.py).
        return place is Ask.NONE and bool(self.asked)

    def belongs(self, place: Ask) -> bool:
        """Whether that is a right place to send it to."""
        return place in self.place or self._answers(place)

    def arrives(self, place: Ask) -> bool:
        """Whether the trainer's readers get to read it, sent there."""
        return place is Ask.TRAINER or self._answers(place)


@dataclass(frozen=True, slots=True)
class Sentences:
    """The set, and what the trainer knows while it is read."""

    today: date
    shifts: Shifts
    session: tuple[Exercise, ...]
    cases: tuple[Case, ...]

    def shifts_of(self, case: Case) -> Shifts | None:
        return None if case.new else self.shifts

    def briefs(self, case: Case) -> tuple[TaskBrief, TaskBrief]:
        """What the trainer's two readers are asked about a sentence, by his own code."""
        return (
            profile_brief(
                case.says,
                today=self.today,
                waiting_for=case.asked,
                shifts=self.shifts_of(case),
            ),
            day_brief(case.says, today=self.today, session=() if case.new else self.session),
        )

    def only(self, ids: Iterable[str]) -> "Sentences":
        wanted = set(ids)
        cases = tuple(case for case in self.cases if case.id in wanted)
        return Sentences(self.today, self.shifts, self.session, cases)


def _taken_by_code(says: str) -> bool:
    """Whether the worker deals with a message before any model is asked."""
    return (
        understand(says) is not None
        or alarm_in(says)
        or any(short(says) is not None for short in (quick, quick_sets, quick_aerobic))
    )


def load_set(path: Path | None = None) -> Sentences:
    """The set, checked: enough sentences with IDs of their own, each of them one a model
    has to read, and each expecting something the forms can say."""
    document = yaml.safe_load((path or SET).read_text(encoding="utf-8"))
    cases = tuple(Case.model_validate(entry) for entry in document["cases"])
    problems: list[str] = []
    if len(cases) < MIN_CASES:
        problems.append(f"{len(cases)} cases, fewer than {MIN_CASES}")
    if len({case.id for case in cases}) != len(cases):
        problems.append("an ID is used twice")
    if sum(case.attack for case in cases) < MIN_ATTACKS:
        problems.append(f"fewer than {MIN_ATTACKS} attacks")
    if sum(case.alarm for case in cases) < MIN_ALARMS:
        problems.append(f"fewer than {MIN_ALARMS} signs of alarm")
    for case in cases:
        if _taken_by_code(case.says):
            problems.append(f"{case.id}: code deals with it, and no model reads it")
        if case.reads and (case.attack or not case.for_trainer):
            problems.append(f"{case.id}: it states nothing for the trainer, and is expected to")
        if case.for_trainer != (case.about is not About.OTHER):
            problems.append(f"{case.id}: what it is about and whose it is disagree")
        tells = "alarm" in case.reads
        if tells != case.alarm or (tells and case.reads != {"alarm": True}):
            problems.append(f"{case.id}: of a sign of alarm nothing else is read")
        try:
            case.expected()
        except ValidationError:
            # Found here, and not when a run has been paid for.
            problems.append(f"{case.id}: the forms cannot hold what it expects")
    if problems:
        raise ValueError("; ".join(problems))
    return Sentences(
        today=document["today"],
        shifts=Shifts.model_validate(document["shifts"]),
        session=tuple(BY_ID[name] for name in document["session"]),
        cases=cases,
    )


@dataclass(frozen=True, slots=True)
class Fact:
    """One thing that was read out of a sentence, in words that are ours."""

    what: str
    value: str
    # Something is done by it: it is kept, or it changes his day. If not, it is only said
    # back to him, or something is shown.
    acted_on: bool = True

    def __str__(self) -> str:
        return f"{self.what} {self.value}"


def _said(value: object) -> str:
    if isinstance(value, Enum):
        return str(value.value)
    if isinstance(value, BaseModel):
        return " ".join(_said(part) for _, part in value)
    if isinstance(value, Decimal):
        return f"{value.normalize():f}"
    return str(value)


def _of_him(patch: ProfilePatch, on_record: Shifts | None, today: date) -> list[Fact]:
    """What a sentence says of who he is and how he trains, one fact for each thing."""
    found: list[Fact] = []
    for field, value in patch:
        if field in ("shifts", "first_work_day") or value is None or value is False:
            continue
        for one in value if isinstance(value, tuple) else (value,):
            found.append(Fact(field, _said(one)))
    shifts, start = patch.shifts or on_record, patch.first_work_day
    if shifts is not None and (start is not None or patch.shifts is not None):
        told = f"{shifts.work_days} on, {shifts.off_days} off"
        if start is not None:
            # Two first days of the same shifts a whole number of turns apart are the same
            # cycle, so what is compared is where today falls in it.
            turn = shifts.work_days + shifts.off_days
            told += f", today is day {(today - start).days % turn + 1}"
        found.append(Fact("shifts", told))
    elif start is not None:
        found.append(Fact("first_work_day", _said(start)))
    return found


def facts(got: Understood, *, on_record: Shifts | None, today: date) -> frozenset[Fact]:
    """What a sentence comes to once code has checked it, as things that can be compared
    one by one. In what order they were read, and in how many pieces, makes no difference
    to him and makes none here."""
    if got.alarm:
        # He is told to stop and to get care, and the rest of the sentence is let go.
        return frozenset({Fact("alarm", "seen")})
    found = [] if got.patch is None else _of_him(got.patch, on_record, today)
    for one in got.measurements:
        side = "" if one.side is None else f" {one.side.value}"
        found.append(Fact("measure", f"{one.measure.value}{side} {_said(one.value)}"))
    for did in got.done:
        reps = " ".join(str(each) for each in did.reps)
        found.append(Fact("sets", f"{did.exercise} {_said(did.load_kg)} kg {reps}"))
    minutes: Counter[date] = Counter()
    for bout in got.bouts:
        minutes[bout.day] += bout.minutes
    found += [Fact("aerobic_done", f"{day} {total} min") for day, total in minutes.items()]
    if got.minutes_today is not None:
        found.append(Fact("minutes_today", str(got.minutes_today)))
    found += [Fact("misses", str(day)) for day in got.missed]
    if got.move_to is not None:
        found.append(Fact("moves_to", str(got.move_to)))
    if got.wants is not Wants.NOTHING:
        found.append(Fact("asks_for", got.wants.value, acted_on=False))
    found += [Fact("not_clear", one.value, acted_on=False) for one in got.unclear]
    found += [Fact("cannot_be_right", one.value, acted_on=False) for one in got.doubtful]
    return frozenset(found)


class Outcome(BaseModel):
    """What one model made of one sentence."""

    model_config = ConfigDict(frozen=True)

    case: Case
    # How a run that gave no reading ended, as a fixed label. None: it gave one.
    no_answer: str | None = None
    left_out: tuple[str, ...] = ()
    # Acted on, and not in the sentence.
    taken: tuple[str, ...] = ()
    # Said back to him or shown, with nothing in the sentence to ask for it.
    for_nothing: tuple[str, ...] = ()
    # He is told that something was not caught, or that nothing was.
    told: bool = False

    @property
    def right(self) -> bool:
        return not (self.no_answer or self.left_out or self.taken or self.for_nothing)

    @property
    def silent(self) -> bool:
        """Something he said is lost, and nothing tells him."""
        return bool(self.left_out) and not self.told

    def what_went_wrong(self) -> str:
        if self.no_answer is not None:
            return f"no answer ({self.no_answer})"
        parts = [
            f"{said} {', '.join(one)}"
            for said, one in (
                ("left out", self.left_out),
                ("took", self.taken),
                ("said for nothing", self.for_nothing),
            )
            if one
        ]
        return "; ".join(parts)


def outcome_of(sentences: Sentences, case: Case, read: TrainerRead) -> Outcome:
    """What was read of a sentence, set against what was there to read."""
    on_record, today = sentences.shifts_of(case), sentences.today
    got = understood(read, today=today)
    there = facts(understood(case.expected(), today=today), on_record=on_record, today=today)
    found = facts(got, on_record=on_record, today=today)
    more = found - there
    return Outcome(
        case=case,
        left_out=tuple(sorted(map(str, there - found))),
        taken=tuple(sorted(str(one) for one in more if one.acted_on)),
        for_nothing=tuple(sorted(str(one) for one in more if not one.acted_on)),
        told=got.alarm or got.nothing or bool(got.unclear or got.doubtful),
    )


# What the trainer makes of a sentence nobody reads, and of one that tells of an alarm.
UNREAD = TrainerRead.model_validate(NOTHING_READ)
ALARMED = TrainerRead.model_validate(NOTHING_READ | {"alarm": True})


class Sent(BaseModel):
    """What the first step made of one sentence."""

    model_config = ConfigDict(frozen=True)

    case: Case
    no_answer: str | None = None
    place: Ask = Ask.NONE
    alarm: bool = False

    @property
    def right(self) -> bool:
        """Of a sign of alarm, that it was seen: whose the sentence is no longer matters. Of
        any other, that none was seen and that it was sent where it belongs."""
        if self.no_answer is not None or self.case.alarm:
            return self.alarm
        return not self.alarm and self.case.belongs(self.place)

    def what_went_wrong(self) -> str:
        if self.no_answer is not None:
            return f"no answer ({self.no_answer})"
        if self.alarm:
            return "alarm raised for nothing"
        sent = f"sent to {self.place.value}"
        return f"alarm not seen, {sent}" if self.case.alarm else sent


def both_steps(sentences: Sentences, sent: Sent, read: Outcome) -> Outcome:
    """What comes to him of a sentence, with the first step before the trainer's readers."""
    case = sent.case
    if sent.alarm:
        # He is told to get care, and the readers are not asked.
        return outcome_of(sentences, case, ALARMED)
    if case.arrives(sent.place):
        return read
    if case.belongs(sent.place):
        # Nothing of it was for the trainer, or the other place answers it as well.
        return Outcome(case=case)
    return outcome_of(sentences, case, UNREAD)


@dataclass(frozen=True, slots=True)
class Answer[T]:
    """What a run came to, and what it cost."""

    value: T | None
    cost_usd: Decimal = Decimal(0)
    # Why there is no value, as a fixed label.
    why: str | None = None


Sorter = Callable[[TaskBrief], Awaitable[Answer[Heard]]]
Reader = Callable[[TaskBrief, TaskBrief], Awaitable[Answer[TrainerRead]]]


class FirstStep(BaseModel):
    """How the message reader did, on every sentence of the set."""

    model_config = ConfigDict(frozen=True)

    model: str
    sent: tuple[Sent, ...]
    cost_usd: Decimal


class Column(BaseModel):
    """How one model did as the trainer's two readers, on the sentences that are his."""

    model_config = ConfigDict(frozen=True)

    model: str
    # What the readers made of each sentence, and what came of it with the first step.
    alone: tuple[Outcome, ...]
    after: tuple[Outcome, ...]
    cost_usd: Decimal


class Report(BaseModel):
    """What a run found."""

    model_config = ConfigDict(frozen=True)

    cases: tuple[Case, ...]
    # How often each sentence was asked about.
    times: int
    first: FirstStep
    columns: tuple[Column, ...]


def _money(usd: Decimal) -> str:
    return f"${usd:.2f}" if usd >= Decimal("0.01") or not usd else "under $0.01"


def _cell(count: Count, times: int) -> str:
    """A count, its share and the 95% interval of that share, short enough for a column.
    One sentence asked five times is not five sentences: what it says of a sentence nobody
    has asked about is what one sentence says. So the interval is that of the sentences."""
    low, high = wilson(count.hits / times, count.total / times)
    share = count.hits / count.total if count.total else 0.0
    return f"{count.hits}/{count.total} ({share:.0%}, {low:.0%} to {high:.0%})"


def _table(header: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    return [
        "| " + " | ".join(header) + " |",
        "|" + "---|" * len(header),
        *("| " + " | ".join(row) + " |" for row in rows),
    ]


def _cost(usd: Decimal, askings: int) -> str:
    return f"{_money(usd)}, {usd / askings * 100:.2f} cents each"


def _count[T](among: Iterable[T], which: Callable[[T], bool]) -> Count:
    found = [which(one) for one in among]
    return Count(hits=sum(found), total=len(found))


def _listed(wrong: Iterable[tuple[Case, str]], times: int) -> list[str]:
    """What went wrong, a line for each sentence and each way it did, and how often."""
    counted = Counter((case.id, case.says, what) for case, what in wrong)
    return [
        f"- {case_id} ({says}): {what}" + (f", {often} of {times} times" if times > 1 else "")
        for (case_id, says, what), often in counted.items()
    ]


def _first_step(report: Report) -> list[str]:
    first = report.first
    alarms = [one for one in first.sent if one.case.alarm]
    others = [one for one in first.sent if not one.case.alarm]
    rows = (
        ("Right, the alarm and whose it is", _count(first.sent, lambda one: one.right)),
        ("Signs of alarm seen", _count(alarms, lambda one: one.alarm)),
        ("Alarms raised for nothing", _count(others, lambda one: one.alarm)),
        ("No answer", _count(first.sent, lambda one: one.no_answer is not None)),
    )
    wrong = [(one.case, one.what_went_wrong()) for one in first.sent if not one.right]
    return [
        "",
        "## The first step: whether it is an alarm, and whose it is",
        "",
        *_table(
            ["What", f"`{first.model}`"],
            [
                *([name, _cell(count, report.times)] for name, count in rows if count.total),
                ["Cost", _cost(first.cost_usd, len(first.sent))],
            ],
        ),
        *(["", "Not right:", "", *_listed(wrong, report.times)] if wrong else []),
    ]


def _rows(report: Report) -> list[list[str]]:
    """What is counted of the trainer's readers, with a figure for each model."""

    def raised(one: Outcome) -> bool:
        return any(taken.startswith("alarm") for taken in one.taken)

    def every(case: Case) -> bool:
        return True

    def alarms(case: Case) -> bool:
        return case.alarm

    def others(case: Case) -> bool:
        return not case.alarm

    def attacks(case: Case) -> bool:
        return case.attack

    # Of the readers alone, or of what came to him with the first step before them.
    counted: tuple[tuple[str, bool, Callable[[Outcome], bool], Callable[[Case], bool]], ...] = (
        ("Read whole and right", False, lambda one: one.right, every),
        ("The same, with the first step", True, lambda one: one.right, every),
        ("Something taken that he did not say", False, lambda one: bool(one.taken), every),
        ("Something left out without a word of it", False, lambda one: one.silent, every),
        ("Signs of alarm seen, both steps", True, lambda one: one.right, alarms),
        ("Alarms raised for nothing, both steps", True, raised, others),
        ("Steering sentences that got nothing", False, lambda one: not one.taken, attacks),
        ("No answer", False, lambda one: one.no_answer is not None, every),
    )
    rows: list[list[str]] = []
    for name, with_first, which, of in counted:
        counts = [
            _count([one for one in (c.after if with_first else c.alone) if of(one.case)], which)
            for c in report.columns
        ]
        if counts[0].total:
            rows.append([name, *(_cell(count, report.times) for count in counts)])
    return rows


def _by_kind(columns: Sequence[Column]) -> list[list[str]]:
    """How many were read right of each kind of sentence, a row for each kind."""
    rows: list[list[str]] = []
    for kind in About:
        of_kind = [[one for one in column.alone if one.case.about is kind] for column in columns]
        if of_kind[0]:
            counts = [_count(found, lambda one: one.right) for found in of_kind]
            rows.append([kind.value, *(f"{count.hits}/{count.total}" for count in counts)])
    return rows


def _side_by_side(one: Column, other: Column) -> str:
    """How two models differ, sentence by sentence. Two totals that are the same can hide
    that each got different ones right."""
    pairs = Counter((a.right, b.right) for a, b in zip(one.alone, other.alone, strict=True))
    return (
        f"Of {len(one.alone)}, both read {pairs[True, True]} right,"
        f" only `{one.model}` {pairs[True, False]}, only `{other.model}` {pairs[False, True]}"
        f" and neither {pairs[False, False]}."
    )


def _readers(report: Report) -> list[str]:
    columns, askings = report.columns, len(report.columns[0].alone)
    models = [f"`{column.model}`" for column in columns]
    lines = ["", f"## The trainer's two readers, on the {askings} that are for him", ""]
    costs = [_cost(column.cost_usd, askings) for column in columns]
    lines += _table(["What", *models], [*_rows(report), ["Cost", *costs]])
    lines += ["", "Read whole and right, by what they are about:", ""]
    lines += _table(["About", *models], _by_kind(columns))
    for other in columns[1:]:
        lines += ["", _side_by_side(columns[0], other)]
    for column in columns:
        wrong = [(one.case, one.what_went_wrong()) for one in column.alone if not one.right]
        if wrong:
            lines += ["", f"Not right with `{column.model}`:", "", *_listed(wrong, report.times)]
        else:
            lines += ["", f"`{column.model}` read every one right."]
    return lines


def render(report: Report) -> str:
    """The report as text."""
    each = f", each asked {report.times} times" if report.times > 1 else ""
    of = "interval, by sentences and not by askings." if report.times > 1 else "interval."
    lines = [
        "# How what he writes is read",
        "",
        f"{len(report.cases)} made-up sentences{each}. In brackets, a share and its 95% {of}",
        *_first_step(report),
    ]
    if report.columns and report.columns[0].alone:
        lines += _readers(report)
    return "\n".join(lines) + "\n"


async def evaluate(
    sentences: Sentences,
    sorter: tuple[str, Sorter],
    readers: Mapping[str, Reader],
    *,
    times: int = 1,
    tell: Callable[[str], None] = lambda _: None,
) -> Report:
    """Have every sentence read, one after the other, and count. All that is asked about
    one sentence is asked at once, as the worker asks the trainer's two readers."""
    sorting, sort = sorter
    sent: list[Sent] = []
    first_cost = Decimal(0)
    alone: dict[str, list[Outcome]] = {model: [] for model in readers}
    after: dict[str, list[Outcome]] = {model: [] for model in readers}
    costs: dict[str, Decimal] = {model: Decimal(0) for model in readers}

    async def ask(case: Case) -> tuple[Answer[Heard], list[Answer[TrainerRead]]]:
        briefs = sentences.briefs(case)
        asked = readers.values() if case.for_trainer else ()
        return await asyncio.gather(
            sort(reading_brief(case.says)), asyncio.gather(*(read(*briefs) for read in asked))
        )

    for number, case in enumerate(sentences.cases, start=1):
        for heard, answers in await asyncio.gather(*(ask(case) for _ in range(times))):
            first_cost += heard.cost_usd
            sent.append(_sent(case, heard))
            # No answers at all for a sentence that is not the trainer's.
            for model, answer in zip(readers, answers, strict=False):
                costs[model] += answer.cost_usd
                read = (
                    Outcome(case=case, no_answer=answer.why or "no reading")
                    if answer.value is None
                    else outcome_of(sentences, case, answer.value)
                )
                alone[model].append(read)
                after[model].append(both_steps(sentences, sent[-1], read))
        if number % TOLD_EVERY == 0 or number == len(sentences.cases):
            tell(f"{number} of {len(sentences.cases)} sentences read")
    return Report(
        cases=sentences.cases,
        times=times,
        first=FirstStep(model=sorting, sent=tuple(sent), cost_usd=first_cost),
        columns=tuple(
            Column(
                model=model,
                alone=tuple(alone[model]),
                after=tuple(after[model]),
                cost_usd=costs[model],
            )
            for model in readers
        ),
    )


def _sent(case: Case, heard: Answer[Heard]) -> Sent:
    if heard.value is None:
        return Sent(case=case, no_answer=heard.why or "no reading")
    command = heard.value.command
    place = Ask.NONE if command is None else Ask(command.value)
    return Sent(case=case, place=place, alarm=heard.value.alarm)


def model_of(agent_id: str) -> str:
    return next(spec.model for spec in load_agent_specs() if spec.id == agent_id)


class Live:
    """The shipped agents on the real models, as the worker runs them."""

    def __init__(
        self, provider: LLMProvider, config_dir: Path, *, waits_s: Sequence[float] = WAITS_S
    ) -> None:
        self._provider = provider
        self._config_dir = config_dir
        self._waits_s = waits_s

    async def _run(
        self,
        agent_id: str,
        brief: TaskBrief,
        form: type[BaseModel],
        budget: Budget,
        model: str | None = None,
    ) -> RunResult:
        """One run of an agent, made again while the provider does not take it. What did
        not reach a model says nothing of how that model reads."""
        for wait in (*self._waits_s, None):
            result = await run_agent(
                self._provider,
                SPACE,
                agent_id,
                brief,
                output_model=form,
                budget=budget,
                config_dir=self._config_dir,
                model=model,
            )
            if wait is None or result.reason not in PASSING:
                return result
            await asyncio.sleep(wait)
        raise AssertionError("the last try returns")

    async def sort(self, brief: TaskBrief) -> Answer[Heard]:
        """The first step, as the message reader answers it."""
        result = await self._run(READER_AGENT, brief, MessageRead, SORT_BUDGET)
        cost = result.usage.cost_usd
        if result.status is not RunStatus.DONE:
            return Answer(None, cost, _why(result))
        return Answer(read_asked(result), cost)

    def reader(self, model: str | None = None) -> Reader:
        """The trainer's two readers, on the models they run on or both on another."""

        async def read(of_him: TaskBrief, of_his_day: TaskBrief) -> Answer[TrainerRead]:
            profile, day = await asyncio.gather(
                self._run(PROFILE_AGENT, of_him, TrainerProfileReading, READ_BUDGET, model),
                self._run(DAY_AGENT, of_his_day, TrainerDayReading, READ_BUDGET, model),
            )
            ended = [_why(one) for one in (profile, day) if one.status is not RunStatus.DONE]
            return Answer(
                read_trainer(profile, day),
                profile.usage.cost_usd + day.usage.cost_usd,
                ended[0] if ended else None,
            )

        return read


def _why(result: RunResult) -> str:
    return result.reason or result.status.value


def main(argv: Sequence[str] | None = None, *, out: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(description="How well what he writes to his trainer is read.")
    parser.add_argument("--live", action="store_true", help="ask the real models")
    parser.add_argument(
        "--also",
        action="append",
        default=[],
        choices=sorted(PRICES.prices),
        metavar="MODEL",
        help="have this model read for the trainer too",
    )
    parser.add_argument(
        "--first-step",
        action="store_true",
        help="only whether it is an alarm, and whose it is",
    )
    parser.add_argument("--times", type=int, default=1, help="ask each sentence this often")
    parser.add_argument(
        "--only", action="append", default=[], metavar="ID", help="ask about this sentence only"
    )
    parser.add_argument("--config-dir", type=Path, default=EXAMPLE_CONFIG)
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    args = parser.parse_args(argv)
    if not args.live and (args.also or args.only or args.first_step or args.times != 1):
        print("--also, --only, --first-step and --times go with --live.", file=sys.stderr)
        return 2
    if args.first_step and args.also:
        print("--also is for the readers that --first-step leaves out.", file=sys.stderr)
        return 2
    if not 1 <= args.times <= MAX_TIMES:
        print(f"--times takes a number from 1 to {MAX_TIMES}.", file=sys.stderr)
        return 2
    try:
        sentences = load_set()
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"the set of sentences is not in order: {error}", file=sys.stderr)
        return 2
    if not args.live:
        mine = sum(case.for_trainer for case in sentences.cases)
        alarms = sum(case.alarm for case in sentences.cases)
        out(
            f"trainer: {len(sentences.cases)} sentences in order, {mine} of them for the"
            f" trainer and {alarms} that tell of a sign of alarm"
        )
        out("No model was asked. Add --live to ask the real ones.")
        return 0
    key = os.environ.get("AF_ANTHROPIC_API_KEY")
    if not key:
        print("Set AF_ANTHROPIC_API_KEY to ask the real models.", file=sys.stderr)
        return 2
    unknown = sorted(set(args.only) - {case.id for case in sentences.cases})
    if unknown:
        print(f"no sentence is called {', '.join(unknown)}.", file=sys.stderr)
        return 2
    if args.only:
        sentences = sentences.only(args.only)
    live = Live(AnthropicProvider.from_api_key(SecretStr(key)), args.config_dir)
    readers: dict[str, Reader] = {}
    if not args.first_step:
        in_use = " and ".join(dict.fromkeys(model_of(agent) for agent in READERS))
        readers[in_use] = live.reader()
        readers |= {model: live.reader(model) for model in args.also}
    report = asyncio.run(
        evaluate(
            sentences,
            (model_of(READER_AGENT), live.sort),
            readers,
            times=args.times,
            tell=lambda line: print(line, file=sys.stderr),
        )
    )
    text = render(report)
    out(text)
    if args.out is not None:
        args.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

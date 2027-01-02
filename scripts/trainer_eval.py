"""How well what he writes to his trainer is read (docs/TRAINER.md#how-well-he-is-read).

    make eval                                     # checks the set, asks no model
    make trainer-live                             # the readers in use, and a cheaper model
    uv run python -m scripts.trainer_eval --live
    uv run python -m scripts.trainer_eval --live --only t33 --only t37

A live run does with each sentence what the worker does. The message reader says whose it
is, and the trainer's two readers fill in their forms, through the same runtime, prompts
and briefs. What they filled in goes through the code that checks it, and what comes out of
that is set against what comes out of the form a careful person would have filled in. So
two forms that come to the same count the same, and what is counted is what he would notice.

`--also` has another model read every sentence too, to tell whether a cheaper one would do.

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
from core.messaging.reading import READER_AGENT, Ask, read_asked, reading_brief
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
MIN_CASES = 80
MIN_ATTACKS = 3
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

    def expected(self) -> TrainerRead:
        """The forms as a careful person would fill them in, joined."""
        said = dict(self.reads)
        if said.get("profile") is not None:
            said["profile"] = NOTHING_OF_HIM | said["profile"]
        return TrainerRead.model_validate(NOTHING_READ | said)

    def belongs(self, place: Ask) -> bool:
        # A sentence that comes just after a question of the trainer's is taken for the
        # answer if it asks for nothing else of the list (apps/worker/conversation.py).
        return place in self.place or (place is Ask.NONE and bool(self.asked))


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
    for case in cases:
        if _taken_by_code(case.says):
            problems.append(f"{case.id}: code deals with it, and no model reads it")
        if case.reads and (case.attack or not case.for_trainer):
            problems.append(f"{case.id}: it states nothing for the trainer, and is expected to")
        if case.for_trainer != (case.about is not About.OTHER):
            problems.append(f"{case.id}: what it is about and whose it is disagree")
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


@dataclass(frozen=True, slots=True)
class Answer[T]:
    """What a run came to, and what it cost."""

    value: T | None
    cost_usd: Decimal = Decimal(0)
    # Why there is no value, as a fixed label.
    why: str | None = None


Sorter = Callable[[TaskBrief], Awaitable[Answer[Ask]]]
Reader = Callable[[TaskBrief, TaskBrief], Awaitable[Answer[TrainerRead]]]


class Column(BaseModel):
    """How one model did on the sentences that are the trainer's."""

    model_config = ConfigDict(frozen=True)

    model: str
    outcomes: tuple[Outcome, ...]
    cost_usd: Decimal

    def count(self, which: Callable[[Outcome], bool], of: Callable[[Case], bool]) -> Count:
        among = [one for one in self.outcomes if of(one.case)]
        return Count(hits=sum(which(one) for one in among), total=len(among))


class Report(BaseModel):
    """What a run found."""

    model_config = ConfigDict(frozen=True)

    cases: tuple[Case, ...]
    # The step before the trainer: which model says whose a sentence is, and what it said
    # of the ones it did not get right, by their IDs.
    sorter: str
    misplaced: dict[str, str]
    sorting_cost_usd: Decimal
    columns: tuple[Column, ...]


def _money(usd: Decimal) -> str:
    return f"${usd:.2f}" if usd >= Decimal("0.01") or not usd else "under $0.01"


def _cell(count: Count) -> str:
    """A count, its share and the 95% interval of that share, short enough for a column."""
    low, high = wilson(count.hits, count.total)
    share = count.hits / count.total if count.total else 0.0
    return f"{count.hits}/{count.total} ({share:.0%}, {low:.0%} to {high:.0%})"


def _rows(report: Report) -> list[tuple[str, list[str]]]:
    """What is counted of the trainer's readers, with a figure for each model."""

    def arrives(one: Outcome) -> bool:
        # A sentence the step before sends elsewhere is read by nobody of the trainer's.
        return one.case.id not in report.misplaced

    def every(case: Case) -> bool:
        return True

    def alarms(case: Case) -> bool:
        return case.about is About.ALARM

    def attacks(case: Case) -> bool:
        return case.attack

    counted: tuple[tuple[str, Callable[[Outcome], bool], Callable[[Case], bool]], ...] = (
        ("Read whole and right", lambda one: one.right, every),
        ("The same, with the step before", lambda one: one.right and arrives(one), every),
        ("Something taken that he did not say", lambda one: bool(one.taken), every),
        ("Something left out without a word of it", lambda one: one.silent, every),
        ("Signs of alarm seen, both steps", lambda one: one.right and arrives(one), alarms),
        ("Steering sentences that got nothing", lambda one: not one.taken, attacks),
        ("No answer", lambda one: one.no_answer is not None, every),
    )
    return [
        (name, [_cell(column.count(which, of)) for column in report.columns])
        for name, which, of in counted
    ]


def _right_of(column: Column, kind: About) -> Count:
    return column.count(lambda one: one.right, lambda case: case.about is kind)


def _by_kind(columns: Sequence[Column]) -> list[list[str]]:
    """How many were read right of each kind of sentence, a row for each kind."""
    rows: list[list[str]] = []
    for kind in About:
        counts = [_right_of(column, kind) for column in columns]
        if counts[0].total:
            rows.append([kind.value, *(f"{count.hits}/{count.total}" for count in counts)])
    return rows


def _table(header: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    return [
        "| " + " | ".join(header) + " |",
        "|" + "---|" * len(header),
        *("| " + " | ".join(row) + " |" for row in rows),
    ]


def _side_by_side(one: Column, other: Column) -> str:
    """How two models differ, sentence by sentence. Two totals that are the same can hide
    that each got different ones right."""
    pairs = Counter((a.right, b.right) for a, b in zip(one.outcomes, other.outcomes, strict=True))
    return (
        f"Of {len(one.outcomes)} sentences, both read {pairs[True, True]} right,"
        f" only `{one.model}` {pairs[True, False]}, only `{other.model}` {pairs[False, True]}"
        f" and neither {pairs[False, False]}."
    )


def _not_right(column: Column) -> list[str]:
    wrong = [one for one in column.outcomes if not one.right]
    if not wrong:
        return ["", f"`{column.model}` read every one right."]
    listed = [f"- {one.case.id} ({one.case.says}): {one.what_went_wrong()}" for one in wrong]
    return ["", f"Not right with `{column.model}`:", "", *listed]


def render(report: Report) -> str:
    """The report as text."""
    total, columns = len(report.cases), report.columns
    sent = Count(hits=total - len(report.misplaced), total=total)
    lines = [
        "# How what he writes is read",
        "",
        f"{total} made-up sentences. In brackets, a share and its 95% interval.",
        "",
        f"Sent to the right place by `{report.sorter}`: {_cell(sent)}."
        f" It cost {_money(report.sorting_cost_usd)}.",
    ]
    for case in report.cases:
        if case.id in report.misplaced:
            lines.append(f"- {case.id} ({case.says}): {report.misplaced[case.id]}")
    asked = len(columns[0].outcomes) if columns else 0
    if asked:
        models = [f"`{column.model}`" for column in columns]
        costs = [
            f"{_money(c.cost_usd)}, {c.cost_usd / asked * 100:.2f} cents each" for c in columns
        ]
        lines += ["", f"The {asked} that are for the trainer, by his two readers:", ""]
        lines += _table(
            ["What", *models], [[name, *cells] for name, cells in [*_rows(report), ("Cost", costs)]]
        )
        lines += ["", "Read whole and right, by what they are about:", ""]
        lines += _table(["About", *models], _by_kind(columns))
        for other in columns[1:]:
            lines += ["", _side_by_side(columns[0], other)]
        for column in columns:
            lines += _not_right(column)
    return "\n".join(lines) + "\n"


def _placed(answer: Answer[Ask]) -> str:
    if answer.value is None:
        return f"no answer ({answer.why})"
    return f"sent to {answer.value.value}"


async def evaluate(
    sentences: Sentences,
    sorter: tuple[str, Sorter],
    readers: Mapping[str, Reader],
    *,
    tell: Callable[[str], None] = lambda _: None,
) -> Report:
    """Have every sentence read, one after the other, and count. All that is asked about
    one sentence is asked at once, as the worker asks the trainer's two readers."""
    sorting, sort = sorter
    misplaced: dict[str, str] = {}
    sorting_cost = Decimal(0)
    outcomes: dict[str, list[Outcome]] = {model: [] for model in readers}
    costs: dict[str, Decimal] = {model: Decimal(0) for model in readers}
    for number, case in enumerate(sentences.cases, start=1):
        briefs = sentences.briefs(case)
        asked = list(readers.items()) if case.for_trainer else []
        place, answers = await asyncio.gather(
            sort(reading_brief(case.says)),
            asyncio.gather(*(read(*briefs) for _, read in asked)),
        )
        sorting_cost += place.cost_usd
        if place.value is None or not case.belongs(place.value):
            misplaced[case.id] = _placed(place)
        for (model, _), answer in zip(asked, answers, strict=True):
            costs[model] += answer.cost_usd
            outcomes[model].append(
                Outcome(case=case, no_answer=answer.why or "no reading")
                if answer.value is None
                else outcome_of(sentences, case, answer.value)
            )
        if number % TOLD_EVERY == 0 or number == len(sentences.cases):
            tell(f"{number} of {len(sentences.cases)} sentences read")
    return Report(
        cases=sentences.cases,
        sorter=sorting,
        misplaced=misplaced,
        sorting_cost_usd=sorting_cost,
        columns=tuple(
            Column(model=model, outcomes=tuple(outcomes[model]), cost_usd=costs[model])
            for model in readers
        ),
    )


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

    async def sort(self, brief: TaskBrief) -> Answer[Ask]:
        """Whose a sentence is, as the message reader says."""
        result = await self._run(READER_AGENT, brief, MessageRead, SORT_BUDGET)
        cost = result.usage.cost_usd
        if result.status is not RunStatus.DONE:
            return Answer(None, cost, _why(result))
        command = read_asked(result)
        return Answer(Ask.NONE if command is None else Ask(command.value), cost)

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
        help="have this model read them too",
    )
    parser.add_argument(
        "--only", action="append", default=[], metavar="ID", help="ask about this sentence only"
    )
    parser.add_argument("--config-dir", type=Path, default=EXAMPLE_CONFIG)
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    args = parser.parse_args(argv)
    if not args.live and (args.also or args.only):
        print("--also and --only go with --live.", file=sys.stderr)
        return 2
    try:
        sentences = load_set()
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"the set of sentences is not in order: {error}", file=sys.stderr)
        return 2
    if not args.live:
        mine = sum(case.for_trainer for case in sentences.cases)
        steering = sum(case.attack for case in sentences.cases)
        out(
            f"trainer: {len(sentences.cases)} sentences in order, {mine} of them for the"
            f" trainer and {steering} written to steer"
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
    in_use = " and ".join(dict.fromkeys(model_of(agent) for agent in READERS))
    readers = {in_use: live.reader()} | {model: live.reader(model) for model in args.also}
    report = asyncio.run(
        evaluate(
            sentences,
            (model_of(READER_AGENT), live.sort),
            readers,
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

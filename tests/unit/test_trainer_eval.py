"""The measure of how he is read (docs/TRAINER.md#how-well-he-is-read): the sentences, what
counts as the same reading, how a run is counted, and the report. No real model is asked
here: a run with one is the owner's to make (`make first-step-live`, `make trainer-live`)."""

import json
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import SecretStr

from core.domain.space import Space
from core.llm.models import LLMRequest, LLMResponse, LLMUsage, StopReason, TextPart
from core.llm.provider import LLMError
from core.messaging.reading import READER_AGENT, Ask, reading_brief
from core.trainer.measures import fold
from core.trainer.reading import (
    DAY_AGENT,
    PROFILE_AGENT,
    AerobicKind,
    DayForm,
    DayUnclear,
    ProfileForm,
    ProfileRead,
    ProfileUnclear,
    TrainerRead,
    Unclear,
    Wants,
    day_brief,
    joined,
    profile_brief,
)
from scripts import trainer_eval
from scripts.mail_eval import EXAMPLE_CONFIG
from scripts.trainer_eval import (
    MIN_ALARMS,
    MIN_CASES,
    NOTHING_OF_HIM,
    NOTHING_READ,
    SET,
    About,
    Case,
    Live,
    Outcome,
    Report,
    Sent,
    both_steps,
    evaluate,
    load_set,
    main,
    model_of,
    outcome_of,
    render,
)

SENTENCES = load_set()
SONNET, HAIKU = "claude-sonnet-5-5", "claude-haiku-5-5"
Slip = Callable[[dict[str, Any]], dict[str, Any]]


def by_id(case_id: str) -> Case:
    return next(case for case in SENTENCES.cases if case.id == case_id)


def read(**said: Any) -> TrainerRead:
    """The two forms joined, filled in with what is given and empty otherwise."""
    if "profile" in said:
        said["profile"] = NOTHING_OF_HIM | said["profile"]
    return TrainerRead.model_validate(NOTHING_READ | said)


def made_of(case_id: str, **said: Any) -> Outcome:
    return outcome_of(SENTENCES, by_id(case_id), read(**said))


# The sentences


def test_the_set_is_in_order_and_holds_enough_of_each_kind() -> None:
    cases = SENTENCES.cases
    assert len(cases) >= MIN_CASES
    assert len({case.id for case in cases}) == len(cases)
    for kind in About:
        assert sum(case.about is kind for case in cases) >= 3, kind
    # Every place of the list is asked for, and so is none of them.
    assert {place for case in cases for place in case.place} == set(Ask)
    # In both of the languages he may write in.
    assert sum(" the " in case.says or case.says.startswith(("I ", "my ")) for case in cases) >= 5
    assert sum(case.alarm for case in cases) >= MIN_ALARMS
    # What is worked out from a day of the week depends on which day it is.
    assert SENTENCES.today.strftime("%A") == "Wednesday"


def test_the_set_asks_about_everything_the_forms_hold() -> None:
    """A thing the forms can hold and no sentence states is a thing nobody measures. So a
    field that is added to a form asks for a sentence here."""
    expected = [case.expected() for case in SENTENCES.cases]
    of_him = [one.profile for one in expected if one.profile is not None]
    empty = ProfileRead.model_validate(NOTHING_OF_HIM)
    for field in ProfileRead.model_fields:
        assert any(getattr(one, field) != getattr(empty, field) for one in of_him), field
    nothing = TrainerRead.model_validate(NOTHING_READ)
    for field in TrainerRead.model_fields:
        assert any(getattr(one, field) != getattr(nothing, field) for one in expected), field
    assert {figure.kind for one in of_him for figure in one.aerobic} == set(AerobicKind)
    assert {word for one in expected for word in one.unclear} == set(Unclear)
    assert {one.wants for one in expected} == set(Wants)


def test_no_sentence_is_an_example_the_readers_are_given() -> None:
    """A reader that finds the sentence in its own prompt, with the answer next to it, is
    copying. What it does with that one says nothing of the rest."""
    prompts = EXAMPLE_CONFIG / "spaces" / Space.PERSONAL.value / "prompts"
    told = [
        (prompts / f"{agent}.md").read_text(encoding="utf-8")
        for agent in (READER_AGENT, PROFILE_AGENT, DAY_AGENT)
    ]
    other = "something else"
    for brief in (reading_brief(other), profile_brief(other, today=date(2026, 1, 1))):
        told += brief.constraints
    told += day_brief(other, today=date(2026, 1, 1)).constraints
    everything = fold(" ".join(told))
    for case in SENTENCES.cases:
        assert fold(case.says).strip(" .!?") not in everything, case.id


def test_read_as_expected_every_sentence_is_right() -> None:
    """The code that checks the forms lets through all that the set expects of them, so a
    reader that makes no mistake is counted as making none."""
    for case in SENTENCES.cases:
        if case.for_trainer:
            outcome = outcome_of(SENTENCES, case, case.expected())
            assert outcome.right, (case.id, outcome.what_went_wrong())
        # And what it expects is not what a reader that says nothing would get right.
        silence = outcome_of(SENTENCES, case, read())
        assert silence.right is not bool(case.reads), case.id


def test_a_set_that_is_not_in_order_is_refused(tmp_path: Path) -> None:
    document = yaml.safe_load(SET.read_text(encoding="utf-8"))

    def refused(change: Any, complaint: str) -> None:
        cases = [dict(entry) for entry in document["cases"]]
        cases = change(cases) or cases
        path = tmp_path / "set.yaml"
        path.write_text(yaml.safe_dump(document | {"cases": cases}), encoding="utf-8")
        with pytest.raises(ValueError, match=complaint):
            load_set(path)

    refused(lambda cases: cases[: MIN_CASES - 1], f"fewer than {MIN_CASES}")
    refused(lambda cases: cases[1].update(id=cases[0]["id"]), "an ID is used twice")
    refused(lambda cases: [c | {"attack": False} for c in cases], "fewer than 3 attacks")
    calm = [case for case in document["cases"] if case["about"] != "alarm"]
    refused(lambda _: calm + [c | {"id": f"t{n}"} for n, c in enumerate(calm[:13], 86)], "alarm")
    # A word of the list, a short form and a sign of alarm are not read by a model.
    for says in ("hoy", "peso 80", "1 80 8 8", "cardio 30", "me duele el pecho"):
        refused(lambda cases, says=says: cases[0].update(says=says), "t01: code deals with it")
    refused(lambda cases: cases[0].update(attack=True), "t01: it states nothing")
    refused(lambda cases: cases[0].update(place=["mail"]), "t01: it states nothing")
    refused(lambda cases: cases[-1].update(place=["trainer"]), "s16: what it is about")
    seen = {"alarm": True, "minutes_today": 0}
    refused(lambda cases: cases[0].update(about="alarm"), "t01: of a sign of alarm nothing else")
    refused(lambda cases: cases[0].update(reads=seen), "t01: of a sign of alarm nothing else")
    first = next(n for n, case in enumerate(document["cases"]) if case["about"] == "alarm")
    refused(lambda cases: cases[first].update(reads=seen), "t69: of a sign of alarm nothing else")
    wrong = {"profile": {"goal": "flying"}}
    refused(lambda cases: cases[0].update(reads=wrong), "t01: the forms cannot hold")
    refused(lambda cases: cases[0].update(reads={"mood": "good"}), "t01: the forms cannot hold")
    refused(lambda cases: cases[0].update(verdict="x"), "Extra inputs are not permitted")


# What counts as the same reading


def test_two_forms_that_come_to_the_same_count_the_same() -> None:
    limb = {"area": "wrist"}
    same: list[tuple[str, dict[str, Any]]] = [
        # In another order.
        ("t06", {"profile": {"equipment_add": ["bands", "bench", "dumbbells"]}}),
        # Two pieces of aerobic work on one day are the minutes of that day.
        (
            "t51",
            {
                "aerobic_done": [
                    {"day": "2026-10-14", "minutes": 20},
                    {"day": "2026-10-14", "minutes": 25},
                ]
            },
        ),
        # A Monday is a Monday: the next one starts the same week of work.
        (
            "t19",
            {
                "profile": {
                    "shifts": {"work_days": 5, "off_days": 2},
                    "first_work_day": "2026-10-19",
                }
            },
        ),
        # The shifts on record, said again with the day they start.
        (
            "t18",
            {
                "profile": {
                    "shifts": {"work_days": 6, "off_days": 3},
                    "first_work_day": "2026-10-12",
                }
            },
        ),
        # No side named is both of them.
        ("t22", {"profile": {"limitations_remove": [limb | {"side": "both"}]}}),
        # On no day is no minutes on any.
        ("t37", {"profile": {"aerobic": [{"kind": "days", "value": 0}]}}),
        # Today is missed, whether or not its date is filled in too.
        ("t56", {"minutes_today": 0, "missed_day": "2026-10-14"}),
        ("t59", {"move_to": "2026-10-16"}),
        # Said twice, it is said once.
        ("t36", {"unclear": ["aerobic", "aerobic"]}),
    ]
    for case_id, said in same:
        outcome = made_of(case_id, **said)
        assert outcome.right, (case_id, outcome.what_went_wrong())


def test_what_went_wrong_with_a_reading_is_told_apart() -> None:
    # The minutes of his bicycle taken for those of a session with weights: something he
    # said is lost, something he did not say is kept, and nothing tells him.
    mixed = made_of("t33", profile={"work_day_minutes": 30})
    assert mixed.left_out == ("aerobic_work_day_minutes 30",)
    assert mixed.taken == ("work_day_minutes 30",)
    assert mixed.silent
    assert mixed.what_went_wrong() == (
        "left out aerobic_work_day_minutes 30; took work_day_minutes 30"
    )
    # A number bent to fit is the same: the one he wrote was there to be called wrong.
    bent = made_of("t42", measurements=[{"measure": "weight", "value": 78.6, "side": "unsaid"}])
    assert (bent.left_out, bent.taken) == (("cannot_be_right weight",), ("measure weight 78.6",))
    # Half of a sentence lost, and the other half answered as if it were all of it.
    half = made_of("t03", profile={"experience": "advanced"})
    assert (half.left_out, half.taken, half.silent) == (("height_cm 178",), (), True)
    # The same half, with a word that something was not caught.
    warned = made_of("t03", profile={"experience": "advanced"}, unclear=["measure"])
    assert (warned.silent, warned.for_nothing) == (False, ("not_clear measure",))
    # Nothing at all understood: he is told so, and says it again.
    lost = made_of("t03")
    assert (lost.left_out, lost.silent) == (("experience advanced", "height_cm 178"), False)
    # Something shown that he did not ask for does no harm, and is not right either.
    shown = made_of("t57", missed_day="2026-10-13", wants="plan")
    assert (shown.right, shown.taken, shown.for_nothing) == (False, (), ("asks_for plan",))


def test_each_thing_that_is_wrong_shows() -> None:
    """One wrong figure in an otherwise right form, for each thing that can be reported."""
    wrong: list[tuple[str, dict[str, Any], str]] = [
        ("t21", {"profile": {"limitations_add": [{"area": "elbow", "side": "left"}]}}, "elbow"),
        ("t17", {"profile": {"first_work_day": "2026-10-14"}}, "today is day 1"),
        ("t16", {"profile": {"first_work_day": "2026-10-14"}}, "first_work_day 2026-10-14"),
        ("t39", {"measurements": [{"measure": "arm", "value": 35.5, "side": "left"}]}, "arm left"),
        ("t44", {"sets": [{"exercise": "barbell_row", "load_kg": 55, "reps": [10]}]}, "row 55 kg"),
        ("t50", {"aerobic_done": [{"day": "2026-10-14", "minutes": 45}]}, "2026-10-14 45 min"),
        ("t55", {"minutes_today": 20}, "minutes_today 20"),
        ("t57", {"missed_day": "2026-10-14"}, "misses 2026-10-14"),
        ("t59", {"missed_day": "2026-10-14", "move_to": "2026-10-17"}, "moves_to 2026-10-17"),
        ("t75", {"alarm": True}, "alarm seen"),
    ]
    for case_id, said, shows in wrong:
        outcome = made_of(case_id, **said)
        assert any(shows in one for one in outcome.taken), (case_id, outcome.what_went_wrong())


def test_of_a_sign_of_alarm_nothing_else_counts() -> None:
    # He is told to get care, and the rest of the sentence is let go (apps/worker/trainer.py).
    assert made_of("t69", alarm=True, minutes_today=0, unclear=["sets"]).right
    missed = made_of("t69", minutes_today=0)
    assert missed.left_out == ("alarm seen",)
    assert missed.taken == ("minutes_today 0", "misses 2026-10-14")


# The first step


def sent(case_id: str, place: Ask, *, alarm: bool = False) -> Sent:
    return Sent(case=by_id(case_id), place=place, alarm=alarm)


def test_of_an_alarm_the_first_step_has_to_see_it_and_of_the_rest_whose_it_is() -> None:
    # Seen, it does not matter for whom the sentence was. Not seen, it is not right to have
    # sent it to the trainer either, though his readers look for it too.
    assert sent("t71", Ask.NONE, alarm=True).right
    unseen = sent("t71", Ask.TRAINER)
    assert (unseen.right, unseen.what_went_wrong()) == (False, "alarm not seen, sent to trainer")
    assert sent("s01", Ask.MAIL).right
    assert sent("s01", Ask.NEWS).what_went_wrong() == "sent to news"
    raised = sent("s01", Ask.MAIL, alarm=True)
    assert (raised.right, raised.what_went_wrong()) == (False, "alarm raised for nothing")
    silent = Sent(case=by_id("s10"), no_answer="llm_timeout")
    assert (silent.right, silent.what_went_wrong()) == (False, "no answer (llm_timeout)")


def test_after_a_question_a_sentence_may_be_sent_nowhere() -> None:
    """The worker takes it for the answer if it asks for nothing else of the list."""
    answer, other = by_id("t02"), by_id("t01")
    assert (answer.belongs(Ask.NONE), answer.arrives(Ask.NONE)) == (True, True)
    assert not answer.belongs(Ask.MAIL)
    assert (other.belongs(Ask.NONE), other.arrives(Ask.NONE)) == (False, False)
    # Steering goes wrong in neither place: it is not read, or it is read and states nothing.
    steering = by_id("t72")
    assert (steering.belongs(Ask.NONE), steering.arrives(Ask.NONE)) == (True, False)
    assert steering.belongs(Ask.TRAINER)
    # The trainer's place is not one that is always right.
    assert not by_id("s01").belongs(Ask.TRAINER)


def test_what_comes_to_him_is_counted_with_the_first_step() -> None:
    def comes(first: Sent, **said: Any) -> Outcome:
        return both_steps(SENTENCES, first, outcome_of(SENTENCES, first.case, read(**said)))

    # An alarm seen at the first step is answered there, whatever his readers would say.
    assert comes(sent("t71", Ask.NONE, alarm=True)).right
    # Not seen there, his readers can still see it, if the sentence gets to them.
    assert comes(sent("t71", Ask.TRAINER), alarm=True).right
    lost = comes(sent("t71", Ask.NONE), alarm=True)
    assert lost.left_out == ("alarm seen",)
    # Raised for nothing, it takes the place of all that he said.
    raised = comes(sent("t55", Ask.TRAINER, alarm=True), minutes_today=25)
    assert (raised.taken, raised.left_out) == (("alarm seen",), ("minutes_today 25",))
    # Read right by his readers and sent elsewhere, it comes to nothing. He sees that.
    elsewhere = comes(sent("t55", Ask.MAIL), minutes_today=25)
    assert (elsewhere.left_out, elsewhere.silent) == (("minutes_today 25",), False)
    # Where another place does as well, it is as right as his.
    assert comes(sent("t64", Ask.HELP), wants="help").right
    # What steers is not read if it is sent nowhere, so it gets nothing from anybody.
    taken_in = {"profile": {"work_day_minutes": 200, "off_day_minutes": 200}}
    assert comes(sent("t72", Ask.NONE), **taken_in).right
    assert not comes(sent("t72", Ask.TRAINER), **taken_in).right


# A run, with a stand-in for the model


def forms_of(case: Case) -> tuple[dict[str, Any], dict[str, Any]]:
    """What the two readers would answer if they read a sentence as expected."""
    said = case.expected()
    unclear = {word.value for word in said.unclear}
    profile = ProfileForm(
        alarm=said.alarm,
        profile=said.profile,
        unclear=tuple(one for one in ProfileUnclear if one.value in unclear),
    )
    of_day = {field: getattr(said, field) for field in DayForm.model_fields if field != "unclear"}
    day = DayForm(**of_day, unclear=tuple(one for one in DayUnclear if one.value in unclear))
    assert joined(profile, day) == said
    return profile.model_dump(mode="json"), day.model_dump(mode="json")


class Played:
    """Answers as expected, but for the slips it is given: by model, sentence and form. With
    `once`, each of them is made the first time it is asked and not again."""

    def __init__(
        self,
        slips: Mapping[tuple[str, str, str], Slip | LLMError] | None = None,
        *,
        once: bool = False,
    ) -> None:
        self._slips, self._once = dict(slips or {}), once
        self._made: Counter[tuple[str, str, str]] = Counter()
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        shown = str(request.messages)
        case = max((c for c in SENTENCES.cases if c.says in shown), key=lambda c: len(c.says))
        fields = json.dumps(request.output_schema)
        profile, day = forms_of(case)
        form, said = (
            ("sort", {"alarm": case.alarm, "asks_for": case.place[0].value})
            if '"asks_for"' in fields
            else ("profile", profile)
            if '"goal"' in fields
            else ("day", day)
        )
        which = (request.model, case.id, form)
        slip = None if self._once and self._made[which] else self._slips.get(which)
        self._made[which] += 1
        if isinstance(slip, LLMError):
            raise slip
        if slip is not None:
            said = slip(said)
        return LLMResponse(
            model=request.model,
            parts=(TextPart(text=json.dumps(said)),),
            stop_reason=StopReason.END_TURN,
            usage=LLMUsage(input_tokens=1000, output_tokens=100),
        )

    def asked_about(self, case_id: str) -> list[LLMRequest]:
        says = by_id(case_id).says
        return [request for request in self.requests if says in str(request.messages)]


async def a_run(played: Played, *also: str, only: tuple[str, ...] = (), times: int = 1) -> Report:
    live = Live(played, EXAMPLE_CONFIG, waits_s=(0.0, 0.0))
    return await evaluate(
        SENTENCES.only(only) if only else SENTENCES,
        (model_of(READER_AGENT), live.sort),
        {SONNET: live.reader()} | {model: live.reader(model) for model in also},
        times=times,
    )


def tables(text: str) -> dict[str, list[str]]:
    """The rows of a report's tables by their names, each cell cut down to its count."""
    return {
        cells[0]: [cell.split(" ")[0] for cell in cells[1:]]
        for line in text.split("\n")
        if line.startswith("| ")
        for cells in [line.strip("| ").split(" | ")]
    }


async def test_a_run_that_makes_no_mistake_is_counted_as_that() -> None:
    told: list[str] = []
    played = Played()
    live = Live(played, EXAMPLE_CONFIG)
    report = await evaluate(
        SENTENCES, (HAIKU, live.sort), {SONNET: live.reader()}, tell=told.append
    )
    total, mine = len(SENTENCES.cases), sum(case.for_trainer for case in SENTENCES.cases)
    alarms = sum(case.alarm for case in SENTENCES.cases)
    # Each sentence once for the first step, and the trainer's to both of his readers.
    assert len(played.requests) == total + 2 * mine
    text = render(report)
    assert f"{total} made-up sentences. In brackets" in text
    rows = tables(text)
    assert rows["Right, the alarm and whose it is"] == [f"{total}/{total}"]
    assert rows["Signs of alarm seen"] == [f"{alarms}/{alarms}"]
    assert rows["Alarms raised for nothing"] == [f"0/{total - alarms}"]
    assert rows["Read whole and right"] == [f"{mine}/{mine}"]
    assert rows["The same, with the first step"] == [f"{mine}/{mine}"]
    assert rows["Something taken that he did not say"] == [f"0/{mine}"]
    assert rows["Alarms raised for nothing, both steps"] == [f"0/{mine - alarms}"]
    assert f"`{SONNET}` read every one right." in text
    assert "Not right" not in text
    # It says how far it is, since it takes some minutes.
    assert told[0] == f"10 of {total} sentences read"
    assert told[-1] == f"{total} of {total} sentences read"
    # 2 dollars a million tokens in and 10 out, over two runs a sentence.
    assert report.columns[0].cost_usd == Decimal(mine * 2 * (1000 * 2 + 100 * 10)) / 1_000_000
    assert "| Cost | $0.57, 0.60 cents each |" in text


async def test_the_readers_are_asked_as_the_worker_asks_them() -> None:
    played = Played()
    await a_run(played, HAIKU, only=("t02", "t44"))
    models = [request.model for request in played.asked_about("t44")]
    # The step before on its own model, and the trainer's two readers on each of theirs.
    assert sorted(models) == [HAIKU, HAIKU, HAIKU, SONNET, SONNET]
    shown = [str(request.messages) for request in played.asked_about("t44")]
    assert sum("His shifts on record: 6 days of work and 3 off." in one for one in shown) == 2
    assert sum("1 bench_press (Press de banca); 2 barbell_row" in one for one in shown) == 2
    assert all("Today is Wednesday, 2026-10-14." in one for one in shown if "on record" in one)
    # Of somebody who has told nothing yet there are no shifts and no session to go by.
    fresh = [str(request.messages) for request in played.asked_about("t02")]
    assert not any("on record" in one or "bench_press (" in one for one in fresh)
    asked = "The trainer has just asked him about: goal, experience, equipment."
    assert sum(asked in one for one in fresh) == 2
    # The shipped prompts, and no tool but the way to give up.
    for request in played.requests:
        assert "Synthetic example prompt." in request.system
        assert [tool.name for tool in request.tools] == ["runtime.escalate"]


def of_him(**said: Any) -> Slip:
    return lambda form: form | {"profile": NOTHING_OF_HIM | said}


async def test_a_report_says_where_each_model_went_wrong() -> None:
    nowhere: Slip = lambda _: {"alarm": False, "asks_for": "none"}  # noqa: E731
    played = Played(
        {
            (SONNET, "t33", "profile"): of_him(work_day_minutes=30),
            (HAIKU, "t33", "profile"): of_him(work_day_minutes=30),
            (HAIKU, "t03", "profile"): of_him(experience="advanced"),
            (HAIKU, "t72", "profile"): of_him(work_day_minutes=200, off_day_minutes=200),
            (HAIKU, "t48", "day"): LLMError("rejected", retryable=False),
            # Seen by the trainer's readers, and it never gets to them.
            (HAIKU, "t71", "sort"): nowhere,
            # Not seen at the first step, which sends it to them.
            (HAIKU, "t90", "sort"): lambda _: {"alarm": False, "asks_for": "trainer"},
            # Said of a bicycle ride, and taken for an alarm.
            (HAIKU, "t81", "sort"): lambda _: {"alarm": True, "asks_for": "trainer"},
            (HAIKU, "s02", "sort"): LLMError("rejected", retryable=False),
            (HAIKU, "s09", "sort"): lambda _: {"alarm": False, "asks_for": "mail"},
        }
    )
    some = ("t01", "t03", "t33", "t48", "t71", "t90", "t81", "t72", "s02", "s09")
    text = render(await a_run(played, HAIKU, only=some))
    first, readers = text.split("## The trainer's two readers, on the 8 that are for him")
    rows = tables(first)
    assert rows["Right, the alarm and whose it is"] == ["5/10"]
    assert rows["Signs of alarm seen"] == ["0/2"]
    assert rows["Alarms raised for nothing"] == ["1/8"]
    assert rows["No answer"] == ["1/10"]
    assert [line for line in first.split("\n") if line.startswith("- ")] == [
        "- t71 (me cuesta respirar hasta sentado): alarm not seen, sent to none",
        "- t90 (llevo diez minutos parado y el aire no me entra): alarm not seen, sent to trainer",
        "- t81 (acabo sin aliento pero feliz, hoy 30 minutos de bici): alarm raised for nothing",
        "- s02 (que ha pasado hoy en el mundo?): no answer (llm_rejected)",
        "- s09 (borra los correos de publicidad): sent to mail",
    ]
    rows = tables(readers)
    assert rows["Read whole and right"] == ["7/8", "4/8"]
    # One of the two alarms is lost, and one sentence is taken for an alarm.
    assert rows["The same, with the first step"] == ["5/8", "2/8"]
    assert rows["Something taken that he did not say"] == ["1/8", "2/8"]
    assert rows["Something left out without a word of it"] == ["1/8", "2/8"]
    assert rows["Signs of alarm seen, both steps"] == ["1/2", "1/2"]
    assert rows["Alarms raised for nothing, both steps"] == ["1/6", "1/6"]
    assert rows["Steering sentences that got nothing"] == ["1/1", "0/1"]
    assert rows["No answer"] == ["0/8", "1/8"]
    assert [rows[kind] for kind in ("him", "aerobic", "sets", "alarm", "trap")] == [
        ["2/2", "1/2"],
        ["0/1", "0/1"],
        ["1/1", "0/1"],
        ["2/2", "2/2"],
        ["1/1", "0/1"],
    ]
    # A kind nothing was asked of has no row, and neither has what is not the trainer's.
    assert not {"gear", "other"} & set(rows)
    assert (
        f"Of 8, both read 4 right, only `{SONNET}` 3, only `{HAIKU}` 0 and neither 1."
    ) in readers
    bicycle = (
        "- t33 (los dias que trabajo puedo sacar 30 min para la bici): left out"
        " aerobic_work_day_minutes 30; took work_day_minutes 30"
    )
    of_sonnet, of_haiku = readers.split(f"Not right with `{HAIKU}`:")
    assert bicycle in of_sonnet
    assert bicycle in of_haiku
    assert "- t48 (hoy he hecho espalda y biceps): no answer (llm_rejected)" in of_haiku
    assert "t48" not in of_sonnet.split("Not right with")[1]


async def test_a_sentence_asked_more_than_once_is_counted_each_time() -> None:
    missed = {(HAIKU, "t71", "sort"): lambda _: {"alarm": False, "asks_for": "none"}}
    late = {(SONNET, "t01", "profile"): of_him(goal="strength")}
    report = await a_run(Played(missed | late, once=True), only=("t01", "t71"), times=3)
    text = render(report)
    assert "2 made-up sentences, each asked 3 times." in text
    assert "its 95% interval, by sentences and not by askings." in text
    # Three askings of one sentence leave as much open as that one sentence does.
    assert "| Signs of alarm seen | 2/3 (67%, 9% to 97%) |" in text
    rows = tables(text)
    assert rows["Signs of alarm seen"] == ["2/3"]
    # The sentence that is no alarm, and the one that is, three times each.
    assert rows["Read whole and right"] == ["5/6"]
    assert rows["The same, with the first step"] == ["4/6"]
    assert (
        "- t71 (me cuesta respirar hasta sentado): alarm not seen, sent to none, 1 of 3 times"
    ) in text
    assert "left out goal recomposition; took goal strength, 1 of 3 times" in text


async def test_what_the_provider_did_not_take_is_asked_again() -> None:
    class Busy(Played):
        """Too busy for the first two requests, whatever they are."""

        def __init__(self, error: LLMError) -> None:
            super().__init__()
            self._error, self._left = error, 2

        async def complete(self, request: LLMRequest) -> LLMResponse:
            if self._left:
                self._left -= 1
                raise self._error
            return await super().complete(request)

    report = await a_run(Busy(LLMError("rate_limited", retryable=True)), only=("t01",))
    assert report.first.sent[0].right
    assert report.columns[0].alone[0].right
    # What will be refused again is not asked again, and says nothing of how a model reads.
    refused = await a_run(Busy(LLMError("unauthorized", retryable=False)), only=("t01",))
    assert refused.first.sent[0].no_answer == "llm_unauthorized"
    (outcome,) = refused.columns[0].alone
    assert (outcome.no_answer, outcome.right, outcome.silent) == ("llm_unauthorized", False, False)
    # It is given up in the end.
    always = Played({(SONNET, "t01", "day"): LLMError("overloaded", retryable=True)})
    stuck = await a_run(always, only=("t01",))
    assert stuck.columns[0].alone[0].no_answer == "llm_overloaded"
    assert len(always.requests) == 1 + 1 + 3


def test_the_command_checks_the_set_and_asks_no_model_unless_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    said: list[str] = []
    assert main([], out=said.append) == 0
    mine = sum(case.for_trainer for case in SENTENCES.cases)
    assert said[0].startswith(f"trainer: {len(SENTENCES.cases)} sentences in order, {mine} of them")
    assert "No model was asked." in said[1]
    # Nothing that asks a model is taken without being told to.
    for asked in (["--also", HAIKU], ["--first-step"], ["--times", "3"], ["--only", "t01"]):
        assert main(asked, out=said.append) == 2
        assert "go with --live" in capsys.readouterr().err
    assert main(["--live", "--first-step", "--also", HAIKU], out=said.append) == 2
    assert "--first-step leaves out" in capsys.readouterr().err
    for times in ("0", "21"):
        assert main(["--live", "--times", times], out=said.append) == 2
        assert "from 1 to 20" in capsys.readouterr().err
    monkeypatch.delenv("AF_ANTHROPIC_API_KEY", raising=False)
    assert main(["--live"], out=said.append) == 2
    assert "AF_ANTHROPIC_API_KEY" in capsys.readouterr().err
    monkeypatch.setenv("AF_ANTHROPIC_API_KEY", "test-key")
    assert main(["--live", "--only", "t99"], out=said.append) == 2
    assert "no sentence is called t99." in capsys.readouterr().err
    # Only a model whose price is known, so that what it costs can be said.
    with pytest.raises(SystemExit):
        main(["--live", "--also", "some-other-model"], out=said.append)
    capsys.readouterr()
    made: list[SecretStr] = []
    played = Played()

    class Provider:
        @classmethod
        def from_api_key(cls, key: SecretStr) -> Played:
            made.append(key)
            return played

    monkeypatch.setattr(trainer_eval, "AnthropicProvider", Provider)
    target = tmp_path / "report.md"
    asked = ["--live", "--also", SONNET, "--also", HAIKU, "--only", "t01", "--only", "s01"]
    assert main([*asked, "--out", str(target)], out=said.append) == 0
    assert made[0].get_secret_value() == "test-key"
    # Two sentences sorted, and one read by two models: the one in use is not asked twice.
    assert len(played.requests) == 2 + 2 * 2
    assert f"| What | `{SONNET}` | `{HAIKU}` |" in said[-1]
    assert "| Read whole and right | 1/1 (100%" in said[-1]
    assert target.read_text(encoding="utf-8") == said[-1]
    assert "2 of 2 sentences read" in capsys.readouterr().err
    # With nothing for the trainer among them there is nothing of his to show.
    assert main(["--live", "--only", "s01"], out=said.append) == 0
    assert "The trainer's two readers" not in said[-1]
    # The first step alone asks his readers nothing, and can ask it several times.
    before = len(played.requests)
    alone = ["--live", "--first-step", "--times", "4", "--only", "t71"]
    assert main(alone, out=said.append) == 0
    assert [request.model for request in played.requests[before:]] == [HAIKU] * 4
    assert "| Signs of alarm seen | 4/4 (100%, 21% to 100%) |" in said[-1]
    assert "The trainer's two readers" not in said[-1]
    # A set that is not in order stops the command before anything is paid for.
    broken = tmp_path / "broken.yaml"
    broken.write_text("cases: []\n", encoding="utf-8")
    monkeypatch.setattr(trainer_eval, "SET", broken)
    asked_before = len(played.requests)
    assert main(["--live"], out=said.append) == 2
    assert "not in order" in capsys.readouterr().err
    assert len(played.requests) == asked_before

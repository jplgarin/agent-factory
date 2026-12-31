"""`af brain`: what the owner told his agents to keep in mind, for him to read, add to
and take from in a terminal (docs/BRAIN.md). Every line shown is his own."""

import json
from typing import Any

import pytest

from apps.cli.__main__ import FORGET_WORD
from core.brain.models import MAX_ACTIVE_PER_AREA, MAX_TEXT_CHARS
from core.brain.rules import Problem
from tests.unit.test_cli_mail_send import Gateway, Typed, run

TOKEN = "personal-token"
FIRST = "a1b2c3d4-0000-4000-8000-000000000001"
SECOND = "a1b2c3d4-0000-4000-8000-000000000002"
READ_TODAY = (
    "Read today by the agents of: mail, mail_writing."
    " What you keep for the other areas is not read yet."
)


@pytest.fixture(autouse=True)
def _tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)


def entry(number: int = 1, **changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "number": number,
        "id": FIRST,
        "kind": "preference",
        "areas": ["mail_writing"],
        "text": "Firmo siempre como Alex.",
        "why": None,
        "kept_at": "2026-12-31T09:00:00Z",
    }
    return one | changes


KEEP, FORGET = "POST /brain", "POST /brain/forget"


def brain(
    *entries: dict[str, Any],
    state: str = "on",
    kept: dict[str, Any] | None = None,
    forgotten: str | None = None,
) -> Gateway:
    """A gateway that shows these entries, and answers a line or a taking back as told."""
    answers: dict[str, tuple[int, Any]] = {
        "GET /brain": (200, {"state": state, "entries": list(entries)})
    }
    if kept is not None:
        answers[KEEP] = (200, {"number": None, "problems": [], "full": []} | kept)
    if forgotten is not None:
        answers[FORGET] = (200, {"outcome": forgotten})
    return Gateway(answers)


def test_each_entry_is_shown_under_its_number_with_what_it_is_for() -> None:
    about = entry(
        2,
        id=SECOND,
        kind="about",
        areas=["mail", "jobs"],
        text="Trabajo a turnos de doce horas.",
        why="para que nadie espere respuesta en el día",
    )
    code, out, err = run(brain(entry(), about), "brain")
    assert (code, err) == (0, [])
    assert out == [
        "Your brain: 2 entries.",
        READ_TODAY,
        "  1. Firmo siempre como Alex.",
        "     preference; for mail_writing; kept 2026-12-31",
        "  2. Trabajo a turnos de doce horas.",
        "     about; for mail, jobs; kept 2026-12-31",
        "     why: para que nadie espere respuesta en el día",
    ]
    assert run(brain(entry()), "brain")[1][:2] == ["Your brain: 1 entry.", READ_TODAY]


def test_a_line_for_an_area_no_agent_reads_says_so() -> None:
    """Three of the five areas are kept and not given to any agent yet. He is told which
    of his lines that is true of, where he reads them."""
    unread = entry(1, areas=["jobs", "tasks"], kind="about", text="Busco trabajo en Londres.")
    half = entry(2, id=SECOND, areas=["mail", "jobs"], kind="about", text="Trabajo a turnos.")
    _, out, _ = run(brain(unread, half), "brain")
    assert out[3] == "     about; for jobs, tasks; kept 2026-12-31; no agent reads it yet"
    # One of its areas is read, so it is.
    assert out[5] == "     about; for mail, jobs; kept 2026-12-31"


def test_an_empty_brain_says_how_a_line_is_kept() -> None:
    code, out, _ = run(brain(), "brain")
    assert code == 0
    assert out == [
        "Your brain is empty. Keep a line with, for example:",
        '  af --space personal brain add preference "..." --area mail_writing',
    ]


@pytest.mark.parametrize(
    ("state", "said"),
    [
        ("off", "`enabled: true` in brain.yaml"),
        ("no_key", "AF_KEK_PERSONAL"),
        ("not_configured", "docker compose logs worker-personal"),
    ],
)
def test_a_space_without_a_brain_says_what_is_missing(state: str, said: str) -> None:
    code, out, _ = run(brain(state=state), "brain")
    assert code == 0
    assert len(out) == 1
    assert said in out[0]


def test_an_entry_that_does_not_open_is_still_listed() -> None:
    _, out, _ = run(brain(entry(text=None)), "brain")
    assert out[2] == "  1. (it does not open with the keys this worker holds)"


def test_nothing_in_a_line_reaches_the_terminal_as_an_order() -> None:
    """A line is checked before it is kept. What is printed is checked again here: the
    terminal is the last thing that would act on it."""
    _, out, _ = run(brain(entry(text="Firmo\x1b[2J como Alex", why="por\u202eque")), "brain")
    assert out[2] == "  1. Firmo\\u001b[2J como Alex"
    assert out[4] == "     why: por\\u202eque"


def test_a_line_is_sent_with_its_kind_its_areas_and_its_reason() -> None:
    gateway = brain(kept={"outcome": "kept", "number": 4})
    code, out, _ = run(
        gateway,
        "brain",
        "add",
        "about",
        "Trabajo a turnos",
        "--area",
        "mail",
        "--area",
        "jobs",
        "--why",
        "por los horarios",
    )
    assert (code, out) == (
        0,
        [
            "Kept as entry 4. The agents of mail are given it from their next run."
            " No agent reads jobs yet."
        ],
    )
    (request,) = gateway.requests
    assert (request.method, request.url.path) == ("POST", "/brain")
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(request.content) == {
        "kind": "about",
        "areas": ["mail", "jobs"],
        "text": "Trabajo a turnos",
        "why": "por los horarios",
    }
    # With no reason, none is sent.
    _, out, _ = run(gateway, "brain", "add", "preference", "Corto", "--area", "mail")
    assert out == ["Kept as entry 4. The agents of mail are given it from their next run."]
    _, out, _ = run(gateway, "brain", "add", "preference", "Corto", "--area", "facts")
    assert out == ["Kept as entry 4. No agent reads facts yet."]
    run(gateway, "brain", "add", "preference", "Corto", "--area", "mail")
    assert json.loads(gateway.requests[-1].content) == {
        "kind": "preference",
        "areas": ["mail"],
        "text": "Corto",
    }


def test_a_line_that_is_refused_says_every_rule_it_broke() -> None:
    refused = {"outcome": "refused", "problems": [problem.value for problem in Problem]}
    code, out, _ = run(brain(kept=refused), "brain", "add", "about", "x", "--area", "facts")
    assert code == 1
    assert out[0] == "Not kept:"
    assert len(out) == 1 + len(Problem)
    # Each is said in words, and none is left as the name it has in code.
    assert not {f"- {problem.value}" for problem in Problem} & set(out)
    assert f"- it is longer than {MAX_TEXT_CHARS} characters" in out
    assert "- it holds a link. A line is your own words, with no address to follow" in out
    assert any("is kept only for mail, jobs, tasks." in line for line in out)


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (
            {"outcome": "full", "full": ["mail", "jobs"]},
            f"Not kept: mail, jobs already holds {MAX_ACTIVE_PER_AREA} entries",
        ),
        ({"outcome": "not_ordered"}, "Not kept: the worker found no order of yours for it."),
        ({"outcome": "off"}, "Not kept."),
        ({"outcome": "no_key"}, "Not kept."),
    ],
)
def test_a_line_that_was_not_kept_says_why_and_ends_as_a_failure(
    answer: dict[str, Any], said: str
) -> None:
    code, out, _ = run(brain(kept=answer), "brain", "add", "preference", "x", "--area", "mail")
    assert code == 1
    assert out[0].startswith(said)


def test_a_line_needs_a_kind_and_an_area_that_exist() -> None:
    for argv in (
        ("brain", "add", "preference", "x"),
        ("brain", "add", "rule", "x", "--area", "mail"),
        ("brain", "add", "preference", "x", "--area", "everything"),
        ("brain", "add", "preference", "--area", "mail"),
    ):
        with pytest.raises(SystemExit):
            run(brain(), *argv)


def test_forgetting_shows_the_line_and_takes_it_back_once_the_word_is_typed() -> None:
    gateway = brain(entry(), entry(2, id=SECOND, text="Respuestas cortas."), forgotten="forgotten")
    typed = Typed(FORGET_WORD)
    code, out, _ = run(gateway, "brain", "forget", "2", typed=typed)
    assert code == 0
    assert out == [
        "  2. Respuestas cortas.",
        "     preference; for mail_writing; kept 2026-12-31",
        "-" * 60,
        "Taken back, it is in nothing from then on and is deleted for good 30 days later.",
        "Taken back. It is in nothing from now on, and it is deleted for good 30 days from now.",
    ]
    assert typed.asked == [f"Type {FORGET_WORD} to take it back: "]
    looked, asked = gateway.requests
    assert (looked.method, looked.url.path) == ("GET", "/brain")
    # It is asked for by the id of the line he was shown, and not by a number that may
    # have moved since.
    assert (asked.method, asked.url.path) == ("POST", "/brain/forget")
    assert json.loads(asked.content) == {"entry_id": SECOND}


@pytest.mark.parametrize("typed", ["", "yes", "Forget", "forget it", "2"])
def test_anything_but_the_word_leaves_the_entry_as_it_is(typed: str) -> None:
    gateway = brain(entry(), forgotten="forgotten")
    code, out, _ = run(gateway, "brain", "forget", "1", typed=Typed(typed))
    assert code == 0
    assert out[-1] == "not taken back: left as it is"
    assert [request.method for request in gateway.requests] == ["GET"]


def test_a_number_nothing_has_is_said_and_nothing_is_asked() -> None:
    gateway = brain(entry())
    code, out, err = run(gateway, "brain", "forget", "7", typed=Typed())
    assert (code, out) == (1, [])
    assert err == ["No entry has the number 7. `af --space personal brain` lists them."]
    assert len(gateway.requests) == 1
    off = brain(state="off")
    code, _, err = run(off, "brain", "forget", "1", typed=Typed())
    assert code == 1
    assert "switched off" in err[0]


def test_forgetting_is_asked_in_words_and_never_by_a_machine() -> None:
    gateway = brain(entry())
    code, _, err = run(gateway, "--json", "brain", "forget", "1", typed=Typed())
    assert code == 2
    assert err == ["`brain forget` asks you in words, so it has no --json"]
    assert gateway.requests == []


@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        ("not_found", "Not taken back: no entry stands under that number any more."),
        ("not_ordered", "Not taken back: the worker found no order of yours for it. Ask again."),
    ],
)
def test_an_entry_that_was_not_taken_back_says_so_and_ends_as_a_failure(
    outcome: str, said: str
) -> None:
    gateway = brain(entry(), forgotten=outcome)
    code, out, _ = run(gateway, "brain", "forget", "1", typed=Typed(FORGET_WORD))
    assert (code, out[-1]) == (1, said)


def test_a_gateway_that_does_not_answer_is_said_as_it_is() -> None:
    away = Gateway({"GET /brain": (503, {"detail": "the space's worker did not answer"})})
    code, _, err = run(away, "brain")
    assert code == 1
    assert err == ['503: "the space\'s worker did not answer"']
    code, _, err = run(away, "brain", "forget", "1", typed=Typed())
    assert (code, err) == (1, ['503: "the space\'s worker did not answer"'])

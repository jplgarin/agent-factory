from typing import Any

import pytest

from tests.unit.test_cli_mail_send import TOKEN, Gateway, run

LIST = "GET /facts?limit=10"
DETAIL = "Walter Arnold sold Benz cars."
CLAIM = "The first speeding fine in Britain was given in 1896."


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)


def fact(**changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "day": "2026-12-23",
        "slot": 0,
        "topic": "motoring",
        "outcome": "checked",
        "reason": None,
        "claim": CLAIM,
        "statements": [
            {"text": CLAIM, "why": None, "stated_by": ["a.example"], "against": []},
            {"text": DETAIL, "why": None, "stated_by": ["b.example"], "against": []},
            {
                "text": "He was a baker.",
                "why": "contradicted",
                "stated_by": [],
                "against": ["c.example"],
            },
        ],
        "sources": [
            {"site": "a.example", "url": "https://a.example/1", "quotes": ["Fined in 1896."]}
        ],
        "rejected": [],
        "created_at": "2026-12-23T10:30:00Z",
    }
    return one | changes


def answer(*lines: dict[str, Any], **changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "space": "personal",
        "configured": True,
        "shadow": True,
        "at": ["10:30", "14:00", "19:30"],
        "lines": list(lines),
    }
    return one | changes


def test_a_fact_is_shown_sentence_by_sentence_with_who_states_each() -> None:
    code, out, _ = run(Gateway({LIST: (200, answer(fact()))}), "facts")
    assert code == 0
    assert out[0].startswith("Every day at 10:30, 14:00, 19:30, London time. Shadow mode")
    at = out.index(f"  {CLAIM}")
    assert out[at + 1 : at + 8] == [
        "    a.example",
        f"  {DETAIL}",
        "    b.example",
        "  left out: He was a baker.",
        "    a source says otherwise",
        "    state it: none was counted",
        "    say otherwise: c.example",
    ]
    assert not any("Fined in 1896" in line for line in out)
    shown = run(Gateway({LIST: (200, answer(fact()))}), "facts", "--quotes")[1]
    assert "    a.example  https://a.example/1" in shown
    assert '      "Fined in 1896."' in shown


def test_what_was_dropped_is_shown_with_why() -> None:
    dropped = {"claim": "Something else.", "why": "too_few_sources"}
    nothing = fact(outcome="nothing", reason="none_checked", claim=None, rejected=[dropped])
    out = run(Gateway({LIST: (200, answer(nothing))}), "facts")[1]
    assert "  nothing told: none of the claims could be checked" in out
    assert "  dropped: Something else." in out
    assert "    fewer than three independent sources state it" in out


def test_what_was_found_about_a_dropped_claim_is_shown_and_its_words_when_asked() -> None:
    def site(name: str) -> dict[str, Any]:
        return {"site": name, "url": f"https://{name}/1", "quotes": [f"Said by {name}\x1b[2J."]}

    dropped = {
        "claim": "Something else.",
        "why": "contradicted",
        "found": [site("a.example"), site("b.example")],
        "stated_by": ["a.example"],
        "against": ["b.example"],
    }
    none_state_it = dropped | {"stated_by": [], "against": []}
    nothing = fact(
        outcome="nothing", reason="none_checked", claim=None, rejected=[dropped, none_state_it]
    )
    gateway = {LIST: (200, answer(nothing))}
    out = run(Gateway(gateway), "facts")[1]
    assert "    found: a.example, b.example" in out
    assert "    state it: a.example" in out
    assert "    say otherwise: b.example" in out
    assert "    state it: none was counted" in out
    assert not any("Said by" in line for line in out)
    shown = run(Gateway(gateway), "facts", "--quotes")[1]
    assert sum("Said by a.example" in line for line in shown) == 2
    assert not any("\x1b" in line for line in shown)


def test_one_that_was_cut_off_says_so() -> None:
    cut = fact(outcome=None, claim=None)
    out = run(Gateway({LIST: (200, answer(cut))}), "facts")[1]
    assert any("not finished" in line for line in out)


def test_a_reason_without_words_of_its_own_is_shown_as_it_is() -> None:
    odd = fact(outcome="nothing", reason="llm_timeout", claim=None)
    assert "  nothing told: llm_timeout" in run(Gateway({LIST: (200, answer(odd))}), "facts")[1]


def test_switched_off_it_says_where_to_switch_it_on() -> None:
    out = run(Gateway({LIST: (200, answer(configured=False, at=[]))}), "facts")[1]
    assert "switched off" in out[0]
    assert out[-1] == "None yet."


def test_a_page_cannot_make_the_terminal_do_anything() -> None:
    page = {"site": "a.example", "url": "https://a.example/\x1b[2J", "quotes": ["\x1b]0;x\x07"]}
    out = run(Gateway({LIST: (200, answer(fact(sources=[page])))}), "facts", "--quotes")[1]
    assert any("[2J" in line for line in out)
    assert not any("\x1b" in line or "\x07" in line for line in out)


def test_asking_for_one_now_starts_it_and_says_where_to_look() -> None:
    gateway = Gateway({"POST /facts": (202, {"started": True})})
    code, out, _ = run(gateway, "facts", "now")
    assert (code, out[-1]) == (0, "Then: af facts")
    assert [r.method for r in gateway.requests] == ["POST"]


def test_how_many_are_shown_is_the_owners_to_say() -> None:
    gateway = Gateway({"GET /facts?limit=3": (200, answer())})
    assert run(gateway, "facts", "--limit", "3")[0] == 0

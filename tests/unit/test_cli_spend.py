"""`af spend`, the owner's bill on the command line (docs/SPEND.md).

What these hold down is the thing a bill exists for: the figures are the record's own,
nothing is rounded away, and the answer says what it does not count.
"""

import json
from typing import Any

import pytest

from tests.unit.test_cli_mail_send import TOKEN, Gateway, run

DEFAULT = "GET /spend?days=14&months=6"


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)


def amount(**changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "cost_usd": "0.000168",
        "calls": 1,
        "input_tokens": 900,
        "output_tokens": 60,
    }
    return one | changes


def answer(**changes: Any) -> dict[str, Any]:
    one: dict[str, Any] = {
        "space": "personal",
        "zone": "Europe/London",
        "today": "2026-12-22",
        "days": [{"day": "2026-12-22", **amount()}],
        "months": [{"month": "2026-12-01", **amount(cost_usd="0.034512", calls=212)}],
        "agents_today": [{"agent": "email.personal", **amount()}],
        "agents_this_month": [
            {"agent": "email.personal", **amount(cost_usd="0.021", calls=180)},
            {"agent": "email_writer.personal", **amount(cost_usd="0.013512", calls=32)},
        ],
    }
    return one | changes


def test_the_bill_is_asked_for_over_the_period_given() -> None:
    gateway = Gateway({"GET /spend?days=3&months=2": (200, answer())})
    code, _, _ = run(gateway, "spend", "--days", "3", "--months", "2")
    assert code == 0
    assert [r.url.raw_path.decode() for r in gateway.requests] == ["/spend?days=3&months=2"]


def test_asking_for_no_period_asks_for_the_usual_one() -> None:
    gateway = Gateway({DEFAULT: (200, answer())})
    assert run(gateway, "spend")[0] == 0
    assert [r.url.raw_path.decode() for r in gateway.requests] == ["/spend?days=14&months=6"]


def test_a_cost_smaller_than_a_cent_is_shown_as_what_it_is() -> None:
    out = run(Gateway({DEFAULT: (200, answer())}), "spend")[1]
    today = next(line for line in out if "today, 2026-12-22" in line)
    assert "0.000168 USD" in today
    assert "0.00 USD" not in today


def test_today_and_this_month_are_both_there() -> None:
    out = run(Gateway({DEFAULT: (200, answer())}), "spend")[1]
    assert any("today, 2026-12-22" in line for line in out)
    assert any("this month, 2026-12" in line and "0.034512" in line for line in out)


def test_an_agent_is_named_without_the_space_the_command_already_knows() -> None:
    out = run(Gateway({DEFAULT: (200, answer())}), "spend")[1]
    by_agent = [line for line in out if "email_writer" in line]
    assert len(by_agent) == 1
    assert ".personal" not in by_agent[0]


def test_one_call_is_a_call_and_two_are_calls() -> None:
    out = run(Gateway({DEFAULT: (200, answer())}), "spend")[1]
    assert any(line.endswith("1 call") for line in out)
    assert any(line.endswith("212 calls") for line in out)


def test_the_zone_a_day_is_cut_in_is_said_out_loud() -> None:
    out = run(Gateway({DEFAULT: (200, answer())}), "spend")[1]
    assert "Europe/London" in out[0]


def test_what_is_not_counted_is_said() -> None:
    out = run(Gateway({DEFAULT: (200, answer())}), "spend")[1]
    said = " ".join(out)
    assert "llm-smoke" in said
    assert "evaluations" in said


def test_a_day_with_nothing_spent_reads_as_nothing_and_not_as_an_error() -> None:
    nothing = answer(days=[], months=[], agents_today=[], agents_this_month=[])
    code, out, _ = run(Gateway({DEFAULT: (200, nothing)}), "spend")
    assert code == 0
    assert any("Nothing spent in this space" in line for line in out)
    # Today still reads as a figure rather than being missing altogether.
    assert any("today, 2026-12-22" in line and "0.00 USD" in line for line in out)


def test_a_month_with_no_spending_today_still_shows_the_month() -> None:
    quiet = answer(days=[], agents_today=[])
    out = run(Gateway({DEFAULT: (200, quiet)}), "spend")[1]
    assert any("today, 2026-12-22" in line and "0.00 USD" in line for line in out)
    assert any("this month, 2026-12" in line and "0.034512" in line for line in out)


def test_the_whole_answer_is_given_as_it_came_with_json() -> None:
    out = run(Gateway({DEFAULT: (200, answer())}), "--json", "spend")[1]
    assert json.loads("\n".join(out))["months"][0]["cost_usd"] == "0.034512"

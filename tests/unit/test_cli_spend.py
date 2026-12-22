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
    # Nothing today, written to the places the rest of the answer is written to.
    assert any("today, 2026-12-22" in line and " 0.000000 USD" in line for line in out)
    assert any("this month, 2026-12" in line and "0.034512" in line for line in out)


def amounts_of(out: list[str]) -> list[tuple[int, str]]:
    """Where each amount of an answer ends on its line, and the amount."""
    found = []
    for line in out:
        if " USD  " in line:
            before = line.split(" USD  ")[0]
            found.append((len(before), before.split()[-1]))
    return found


def test_every_amount_of_one_answer_is_written_alike_and_under_the_others() -> None:
    out = run(Gateway({DEFAULT: (200, answer())}), "spend")[1]
    amounts = amounts_of(out)
    assert len(amounts) >= 6
    # One column: every amount ends at the same place on its line.
    assert len({ends_at for ends_at, _ in amounts}) == 1
    # And to the same number of decimal places, the most any of them needs.
    assert {len(amount.split(".")[1]) for _, amount in amounts} == {6}
    assert any(amount == "0.021000" for _, amount in amounts)


def test_an_answer_in_whole_cents_is_written_as_money_usually_is() -> None:
    cents = answer(
        days=[{"day": "2026-12-22", **amount(cost_usd="1.50")}],
        months=[{"month": "2026-12-01", **amount(cost_usd="12.34", calls=900)}],
        agents_today=[{"agent": "email.personal", **amount(cost_usd="1.50")}],
        agents_this_month=[{"agent": "email.personal", **amount(cost_usd="12.34", calls=900)}],
    )
    out = run(Gateway({DEFAULT: (200, cents)}), "spend")[1]
    assert {amount for _, amount in amounts_of(out)} == {"1.50", "12.34"}


def test_a_long_agent_name_moves_the_whole_column_and_not_its_own_lines() -> None:
    long = "an_agent_with_a_name_longer_than_the_column_was_made_for"
    named = answer(agents_this_month=[{"agent": f"{long}.personal", **amount()}])
    out = run(Gateway({DEFAULT: (200, named)}), "spend")[1]
    assert any(long in line for line in out)
    assert len({ends_at for ends_at, _ in amounts_of(out)}) == 1


def test_an_agents_name_cannot_make_the_terminal_do_anything() -> None:
    # An id is a name out of the owner's own configuration. It is still text that came
    # over the wire, and a terminal acts on an escape whoever wrote it.
    named = answer(agents_today=[{"agent": "email\x1b[2Jx.personal", **amount()}])
    out = run(Gateway({DEFAULT: (200, named)}), "spend")[1]
    assert not any("\x1b" in line for line in out)
    assert any("email\\u001b[2Jx" in line for line in out)


def test_the_bill_says_it_is_not_the_invoice() -> None:
    out = run(Gateway({DEFAULT: (200, answer())}), "spend")[1]
    said = " ".join(out)
    assert "never got to record" in said
    assert "the provider's own console is the invoice" in said


def test_the_whole_answer_is_given_as_it_came_with_json() -> None:
    out = run(Gateway({DEFAULT: (200, answer())}), "--json", "spend")[1]
    assert json.loads("\n".join(out))["months"][0]["cost_usd"] == "0.034512"

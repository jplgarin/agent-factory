"""SPEC 4.6: every rule of the policy engine, and the order they apply in."""

from typing import Any

import pytest

from core.domain.policy import Decision, PolicyDecision
from core.domain.space import Space
from core.domain.tool import ArgumentLimit, ToolRisk
from core.policy.engine import PolicyRequest, decide
from core.tools.registry import ToolRegistry
from tests.unit.runtime_fakes import (
    FETCH,
    PURGE,
    SEARCH,
    SearchInput,
    agent,
    registry,
    tool,
)

SEARCH_ARGS = {"mailbox_id": "personal_gmail", "query": "invoice", "limit": 10}
LABEL_ARGS = {"mailbox_id": "personal_gmail", "message_id": "m1", "labels": ["AF/finance"]}
SEND_ARGS = {"mailbox_id": "personal_gmail", "to": ["a@example.com"], "body": "hi"}


def _decide(tool_name: str, arguments: dict[str, Any], **overrides: Any) -> PolicyDecision:
    data: dict[str, Any] = {
        "space": Space.PERSONAL,
        "agent": agent(),
        "registry": registry(),
        "tool": tool_name,
        "arguments": arguments,
        "tainted": False,
    }
    return decide(PolicyRequest(**(data | overrides)))


def _denied(decision: PolicyDecision, rule: str) -> None:
    assert (decision.decision, decision.rule) == (Decision.DENY, rule)


def test_a_declared_registered_call_within_limits_is_allowed() -> None:
    for name, arguments in (("mail.search", SEARCH_ARGS), ("mail.apply_labels", LABEL_ARGS)):
        decision = _decide(name, arguments)
        assert (decision.decision, decision.rule) == (Decision.ALLOW, "allow")


def test_a_tool_the_agent_does_not_declare_is_denied() -> None:
    """web.fetch is registered in the space, but the email agent's spec does not list it."""
    assert registry().get("web.fetch") is FETCH
    _denied(_decide("web.fetch", {"url": "https://example.com"}), "tool.undeclared")
    _denied(_decide("mail.delete", {}), "tool.undeclared")
    _denied(_decide("runtime.escalate", {"reason": "x"}), "tool.undeclared")


def test_a_declared_tool_that_is_not_registered_is_denied() -> None:
    """mail.send_draft exists in code but is registered only when its flag is on (ADR 0003)."""
    without_send = ToolRegistry(Space.PERSONAL, (SEARCH,))
    _denied(_decide("mail.send_draft", SEND_ARGS, registry=without_send), "tool.unregistered")


def test_an_agent_of_another_space_is_denied() -> None:
    _denied(_decide("mail.search", SEARCH_ARGS, agent=agent(Space.SYNAPTION)), "space.agent")


def test_a_registry_of_another_space_is_denied() -> None:
    other = registry(Space.SYNAPTION)
    _denied(_decide("mail.search", SEARCH_ARGS, registry=other), "space.registry")


def test_a_mailbox_of_the_other_space_is_outside_the_agents_permission() -> None:
    arguments = SEARCH_ARGS | {"mailbox_id": "synaption_workspace"}
    decision = _decide("mail.search", arguments)
    _denied(decision, "arguments.limit")
    assert "synaption_workspace" not in decision.reason


def test_every_value_of_a_list_argument_must_be_allowed() -> None:
    allowed = LABEL_ARGS | {"labels": ["AF/finance", "AF/review"]}
    assert _decide("mail.apply_labels", allowed).decision is Decision.ALLOW
    mixed = LABEL_ARGS | {"labels": ["AF/finance", "INBOX"]}
    _denied(_decide("mail.apply_labels", mixed), "arguments.limit")


def test_an_agent_without_the_permission_cannot_use_the_argument() -> None:
    no_mailboxes = agent(permissions={"label_prefixes": ("AF/",)})
    _denied(_decide("mail.search", SEARCH_ARGS, agent=no_mailboxes), "arguments.limit")
    empty = agent(permissions={"mailboxes": (), "label_prefixes": ("AF/",)})
    _denied(_decide("mail.search", SEARCH_ARGS, agent=empty), "arguments.limit")


def test_a_limited_argument_that_is_not_text_is_denied() -> None:
    for value in (7, {"id": "personal_gmail"}, ["personal_gmail", 7], True):
        arguments = SEARCH_ARGS | {"mailbox_id": value}
        _denied(_decide("mail.search", arguments), "arguments.limit")


def test_an_optional_limited_argument_that_is_absent_is_not_checked() -> None:
    optional = tool(
        "mail.search",
        SearchInput,
        argument_limits=(ArgumentLimit(argument="limit", permission="limits"),),
    )
    only = ToolRegistry(Space.PERSONAL, (optional,))
    arguments = {"mailbox_id": "personal_gmail", "query": "x"}
    assert _decide("mail.search", arguments, registry=only).decision is Decision.ALLOW


def test_an_irreversible_tool_always_needs_approval() -> None:
    decision = _decide("mail.send_draft", SEND_ARGS)
    assert (decision.decision, decision.rule) == (Decision.REQUIRE_APPROVAL, "risk.irreversible")


def test_a_tainted_run_cannot_call_an_irreversible_tool_even_with_approval() -> None:
    """PLAN G7: the call is denied outright, so no approval is ever requested for it."""
    _denied(_decide("mail.send_draft", SEND_ARGS, tainted=True), "taint.external_effect")


def test_a_tainted_run_cannot_call_an_irreversible_tool_that_stays_inside() -> None:
    """Irreversible is enough: the tool need not send anything out to be denied."""
    assert not PURGE.external_effect
    purging = agent(tools=("mail.purge",))
    only = ToolRegistry(Space.PERSONAL, (PURGE,))
    clean = _decide("mail.purge", {}, agent=purging, registry=only)
    assert clean.decision is Decision.REQUIRE_APPROVAL
    _denied(
        _decide("mail.purge", {}, agent=purging, registry=only, tainted=True),
        "taint.external_effect",
    )


def test_a_tainted_run_cannot_call_a_tool_with_external_effect() -> None:
    """A read that goes to a URL the model chose can carry data out, whatever its risk."""
    browsing = agent(tools=("web.fetch", "mail.search"))
    arguments = {"url": "https://example.com"}
    assert FETCH.risk is ToolRisk.READ
    assert _decide("web.fetch", arguments, agent=browsing).decision is Decision.ALLOW
    _denied(_decide("web.fetch", arguments, agent=browsing, tainted=True), "taint.external_effect")


def test_a_tainted_run_may_still_read_and_label() -> None:
    for name, arguments in (("mail.search", SEARCH_ARGS), ("mail.apply_labels", LABEL_ARGS)):
        assert _decide(name, arguments, tainted=True).decision is Decision.ALLOW


@pytest.mark.parametrize(
    ("overrides", "rule"),
    [
        ({"agent": agent(Space.SYNAPTION), "registry": registry(Space.SYNAPTION)}, "space.agent"),
        ({"registry": registry(Space.SYNAPTION), "tool": "mail.delete"}, "space.registry"),
        ({"tool": "web.fetch", "tainted": True}, "tool.undeclared"),
        (
            {"tainted": True, "arguments": SEND_ARGS | {"mailbox_id": "synaption_workspace"}},
            "taint.external_effect",
        ),
        ({"arguments": SEND_ARGS | {"mailbox_id": "synaption_workspace"}}, "arguments.limit"),
    ],
)
def test_the_first_rule_that_applies_decides(overrides: dict[str, Any], rule: str) -> None:
    data: dict[str, Any] = {"tool_name": "mail.send_draft", "arguments": SEND_ARGS}
    if "tool" in overrides:
        data["tool_name"] = overrides.pop("tool")
    if "arguments" in overrides:
        data["arguments"] = overrides.pop("arguments")
    _denied(_decide(data["tool_name"], data["arguments"], **overrides), rule)

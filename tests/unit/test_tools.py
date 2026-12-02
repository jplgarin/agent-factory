"""Tool definitions and the per-space registry (SPEC 4.1, ADR 0003)."""

import pytest
from pydantic import ValidationError

from core.domain.space import Space
from core.domain.tool import ArgumentLimit, ToolArgumentsError
from core.tools.registry import ToolRegistry, ToolRegistryError
from tests.unit.runtime_fakes import LABEL, MAILBOX, SEARCH, SEND, STATUS, SearchInput, tool


def test_a_definition_states_both_safety_flags() -> None:
    """Neither flag has a default: every tool must say whether it can reach outside and
    whether its output was written by other people."""
    complete = SEARCH.model_dump()
    for flag in ("external_effect", "returns_untrusted"):
        with pytest.raises(ValidationError, match=flag):
            type(SEARCH).model_validate({k: v for k, v in complete.items() if k != flag})


def test_an_argument_limit_must_name_a_real_argument_once() -> None:
    with pytest.raises(ValidationError, match="unknown arguments: mailbox"):
        tool(
            "mail.search",
            SearchInput,
            argument_limits=(ArgumentLimit(argument="mailbox", permission="mailboxes"),),
        )
    with pytest.raises(ValidationError, match="more than one limit"):
        tool("mail.search", SearchInput, argument_limits=(MAILBOX, MAILBOX))


def test_the_spec_shown_to_the_model_carries_no_policy_data() -> None:
    spec = SEND.spec()
    assert set(spec.model_dump()) == {"name", "description", "input_schema"}
    assert spec.input_schema == SEND.input_model.model_json_schema()


def test_arguments_are_validated_and_normalised() -> None:
    assert SEARCH.validate_arguments({"mailbox_id": "m", "query": "invoice"}) == {
        "mailbox_id": "m",
        "query": "invoice",
        "limit": 10,
    }


def test_invalid_arguments_report_where_and_why_but_not_the_value() -> None:
    marker = "MARKER-7f3a"
    with pytest.raises(ToolArgumentsError) as caught:
        SEARCH.validate_arguments({"mailbox_id": "", "query": marker * 40, "extra": marker})
    assert caught.value.problems == (
        "mailbox_id: string_too_short",
        "query: string_too_long",
        "extra: extra_forbidden",
    )
    assert marker not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


def test_a_registry_belongs_to_one_space_and_lists_its_tools() -> None:
    registry = ToolRegistry(Space.SYNAPTION, (SEND, SEARCH))
    assert registry.space is Space.SYNAPTION
    assert registry.names() == ("mail.search", "mail.send_draft")
    assert registry.get("mail.search") is SEARCH
    assert registry.get("mail.apply_labels") is None


def test_select_returns_registered_tools_in_name_order() -> None:
    registry = ToolRegistry(Space.PERSONAL, (STATUS, SEARCH, LABEL))
    selected = registry.select(("tracker.get_status", "mail.search", "mail.send_draft"))
    # mail.send_draft is declared by the agent but switched off here, so it is not offered.
    assert selected == (SEARCH, STATUS)


def test_a_registry_refuses_duplicates_and_reserved_names() -> None:
    with pytest.raises(ToolRegistryError, match="registered twice"):
        ToolRegistry(Space.PERSONAL, (SEARCH, SEARCH))
    with pytest.raises(ToolRegistryError, match="reserved prefix"):
        ToolRegistry(Space.PERSONAL, (tool("runtime.escalate", SearchInput),))

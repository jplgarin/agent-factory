"""The pure parts of the workflow module. The workflow itself is tested against a Temporal
server in tests/db/workflows."""

import pytest
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    RetryState,
    TimeoutError,
    TimeoutType,
)

from apps.worker import catalog as worker_catalog
from apps.worker.catalog import MAX_REQUEST_BYTES, Catalog, CatalogError
from apps.worker.workflows import failure_label, too_large
from core.domain.space import Space
from core.llm.models import LLMRequest, Message
from core.tools.registry import ToolRegistry
from tests.unit.runtime_fakes import PRICES, Triage, agents


def _failed(cause: BaseException | None) -> ActivityError:
    error = ActivityError(
        "activity failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="af.call_llm",
        activity_id="1",
        retry_state=RetryState.MAXIMUM_ATTEMPTS_REACHED,
    )
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("cause", "label"),
    [
        (ApplicationError("x", type="rate_limited"), "rate_limited"),
        (
            ApplicationError("x", type="spend_limit_reached", non_retryable=True),
            "spend_limit_reached",
        ),
        (
            TimeoutError("late", type=TimeoutType.SCHEDULE_TO_CLOSE, last_heartbeat_details=[]),
            "timeout",
        ),
        # Anything that is not a fixed lower-case label is replaced, never passed on.
        (ApplicationError("x", type="Has Spaces"), "fallback"),
        (ApplicationError("x", type="9starts_with_digit"), "fallback"),
        (ApplicationError("x", type="a" * 61), "fallback"),
        (ApplicationError("the prompt was: secret", type=None), "fallback"),
        (ValueError("boom"), "fallback"),
        (None, "fallback"),
    ],
)
def test_an_activity_failure_becomes_a_fixed_label(cause: BaseException | None, label: str) -> None:
    assert failure_label(_failed(cause), "fallback") == label


def _request(chars: int) -> LLMRequest:
    return LLMRequest(
        model="m", system="s", messages=(Message.user("x" * chars),), max_output_tokens=10
    )


def test_a_request_near_temporals_payload_limit_is_not_sent() -> None:
    """Temporal refuses a payload over 2 MB. The workflow stops well before that."""
    assert MAX_REQUEST_BYTES < 2 * 1024 * 1024
    assert _catalog(Space.PERSONAL).max_request_bytes == MAX_REQUEST_BYTES
    assert not too_large(_request(MAX_REQUEST_BYTES - 1000), MAX_REQUEST_BYTES)
    assert too_large(_request(MAX_REQUEST_BYTES), MAX_REQUEST_BYTES)
    # Bytes are what count: a character may take several.
    accented = _request(1).model_copy(update={"system": "é" * 600})
    assert not too_large(accented, 2000)
    assert too_large(accented, 1000)


def _catalog(space: Space, **more: object) -> Catalog:
    data: dict[str, object] = {
        "space": space,
        "agents": agents(space),
        "tools": ToolRegistry(space),
        "outputs": {"triage": Triage},
        "prices": PRICES,
    }
    return Catalog(**(data | more))  # type: ignore[arg-type]


def test_a_process_serves_only_the_spaces_whose_catalog_it_installed() -> None:
    personal = _catalog(Space.PERSONAL)
    worker_catalog.install(personal)
    try:
        assert worker_catalog.for_space(Space.PERSONAL) is personal
        with pytest.raises(CatalogError, match="does not serve space synaption"):
            worker_catalog.for_space(Space.SYNAPTION)
    finally:
        worker_catalog.uninstall(Space.PERSONAL)
    with pytest.raises(CatalogError):
        worker_catalog.for_space(Space.PERSONAL)
    worker_catalog.uninstall(Space.PERSONAL)


@pytest.mark.parametrize("part", ["agents", "tools"])
def test_a_catalog_holds_the_agents_and_tools_of_one_space(part: str) -> None:
    other = {"agents": agents(Space.SYNAPTION), "tools": ToolRegistry(Space.SYNAPTION)}[part]
    with pytest.raises(CatalogError, match="of one space"):
        _catalog(Space.PERSONAL, **{part: other})

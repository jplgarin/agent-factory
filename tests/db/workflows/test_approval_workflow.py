"""Approvals in a running workflow (SPEC 4.6): the run waits for the owner, only a decision
recorded by the gateway lets an irreversible tool run, and an approval nobody answers
expires after 24 hours."""

import asyncio
import json
from datetime import timedelta

import pytest

from core.domain.approval import APPROVAL_TTL
from core.domain.task import RunStatus
from tests.db.workflows.conftest import EMAIL, Harness, output
from tests.unit.runtime_fakes import PURGE, call, final, reply

PURGE_CALL = call("c1", PURGE.name)


async def _approval(harness: Harness, task_id: object) -> dict[str, object]:
    row = await harness.row(
        "SELECT id, status, tool, call_id, payload, decided_by, expires_at - requested_at AS ttl"
        " FROM approvals WHERE task_id = $1",
        task_id,
    )
    return dict(row)


async def test_an_irreversible_tool_waits_for_the_owner_and_runs_once_approved(
    harness: Harness,
) -> None:
    harness.llm.script(EMAIL, reply(PURGE_CALL), final())
    harness.tools.answer(PURGE.name, output("purged"))
    request = harness.request()
    handle = await harness.start(request)
    approval_id = await harness.pending_approval(request.task_id)

    # While the run waits: nothing ran, the task says why, and the owner was told.
    await harness.until(
        "SELECT 1 FROM tasks WHERE id = $1 AND status = 'waiting_approval'", request.task_id
    )
    assert harness.tools.commands == []
    stored = await _approval(harness, request.task_id)
    assert (stored["tool"], stored["call_id"], stored["ttl"]) == (PURGE.name, "c1", APPROVAL_TTL)
    assert json.loads(str(stored["payload"])) == {
        "agent_id": "email.personal",
        "tool": PURGE.name,
        "arguments": {},
    }
    assert [a.id for a in harness.channel.approvals] == [approval_id]

    await harness.decide(request.task_id, approval_id, approved=True)
    result = await asyncio.wait_for(handle.result(), timeout=30)
    assert result.status is RunStatus.DONE
    (command,) = harness.tools.commands
    assert (command.tool, command.approved) == (PURGE.name, True)
    stored = await _approval(harness, request.task_id)
    assert (stored["status"], stored["decided_by"]) == ("approved", "owner")
    statuses = [
        p["status"] for kind, p in await harness.events(request.task_id) if kind == "approval"
    ]
    assert statuses == ["requested", "approved"]
    task = await harness.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "succeeded"
    assert result.usage.approval_wait_s > 0


async def test_a_rejected_call_does_not_run_and_the_model_is_told(harness: Harness) -> None:
    harness.llm.script(EMAIL, reply(PURGE_CALL), final())
    harness.tools.answer(PURGE.name, output("purged"))
    request = harness.request()
    handle = await harness.start(request)
    approval_id = await harness.pending_approval(request.task_id)
    await harness.decide(request.task_id, approval_id, approved=False)
    result = await asyncio.wait_for(handle.result(), timeout=30)
    assert result.status is RunStatus.DONE
    assert harness.tools.commands == []
    assert (await harness.told(EMAIL))[0]["type"] == "approval_rejected"
    assert (await _approval(harness, request.task_id))["status"] == "rejected"


async def test_a_signal_without_the_gateways_decision_runs_nothing(harness: Harness) -> None:
    """Anyone who can reach Temporal can send the signal: a worker can. The approval row
    cannot be written by a worker, and the tool activity believes only the row."""
    harness.llm.script(EMAIL, reply(PURGE_CALL), final())
    harness.tools.answer(PURGE.name, output("purged"))
    request = harness.request()
    handle = await harness.start(request)
    approval_id = await harness.pending_approval(request.task_id)
    await harness.signal(request.task_id, approval_id, approved=True)
    result = await asyncio.wait_for(handle.result(), timeout=30)
    assert harness.tools.commands == []
    assert (await harness.told(EMAIL))[0]["type"] == "policy_denied"
    assert (await _approval(harness, request.task_id))["status"] == "pending"
    refusals = await harness.conn.fetch(
        "SELECT payload FROM audit_events WHERE run_id = (SELECT id FROM runs WHERE task_id = $1)"
        " AND event_type = 'policy_decision' AND payload LIKE '%\"stage\":\"activity\"%'",
        request.task_id,
    )
    (refusal,) = [json.loads(row["payload"]) for row in refusals]
    assert (refusal["decision"], refusal["rule"]) == ("deny", "approval.missing")
    assert result.status is RunStatus.DONE


async def test_a_signal_that_contradicts_the_recorded_decision_runs_nothing(
    harness: Harness,
) -> None:
    harness.llm.script(EMAIL, reply(PURGE_CALL), final())
    harness.tools.answer(PURGE.name, output("purged"))
    request = harness.request()
    handle = await harness.start(request)
    approval_id = await harness.pending_approval(request.task_id)
    # The owner rejected. A signal then claims the opposite.
    gateway = await harness.database.connect(harness.space.gateway_db_role)
    try:
        await gateway.execute("SELECT approval_decide($1, false, 'owner')", approval_id)
    finally:
        await gateway.close()
    await harness.signal(request.task_id, approval_id, approved=True)
    await asyncio.wait_for(handle.result(), timeout=30)
    assert harness.tools.commands == []
    assert (await harness.told(EMAIL))[0]["type"] == "policy_denied"


async def test_a_signal_for_another_approval_is_ignored_and_the_first_decision_stands(
    harness: Harness,
) -> None:
    import uuid

    harness.llm.script(EMAIL, reply(PURGE_CALL), final())
    harness.tools.answer(PURGE.name, output("purged"))
    request = harness.request()
    handle = await harness.start(request)
    approval_id = await harness.pending_approval(request.task_id)
    await harness.signal(request.task_id, uuid.uuid4(), approved=True)
    await asyncio.sleep(0.5)
    assert harness.tools.commands == []
    await harness.decide(request.task_id, approval_id, approved=False)
    # A second signal, the other way, changes nothing.
    await harness.signal(request.task_id, approval_id, approved=True)
    await asyncio.wait_for(handle.result(), timeout=30)
    assert harness.tools.commands == []
    assert (await harness.told(EMAIL))[0]["type"] == "approval_rejected"


async def test_each_irreversible_call_of_a_run_gets_its_own_approval(harness: Harness) -> None:
    harness.llm.script(EMAIL, reply(PURGE_CALL), reply(call("c1", PURGE.name)), final())
    harness.tools.answer(PURGE.name, output("purged"))
    request = harness.request()
    handle = await harness.start(request)
    first = await harness.pending_approval(request.task_id)
    await harness.decide(request.task_id, first, approved=True)
    second = await harness.until(
        "SELECT id FROM approvals WHERE task_id = $1 AND status = 'pending' AND id <> $2",
        request.task_id,
        first,
    )
    await harness.decide(request.task_id, second["id"], approved=False)
    await asyncio.wait_for(handle.result(), timeout=30)
    # The model used the same call ID twice. The first approval did not cover the second.
    assert len(harness.tools.commands) == 1
    assert (await harness.told(EMAIL))[0]["type"] == "approval_rejected"


@pytest.mark.time_skipping
async def test_an_approval_nobody_answers_expires_after_24_hours(harness: Harness) -> None:
    harness.llm.script(EMAIL, reply(PURGE_CALL), final())
    harness.tools.answer(PURGE.name, output("purged"))
    request = harness.request()
    handle = await harness.start(request)
    await harness.pending_approval(request.task_id)
    # Just under 24 hours later the run is still waiting.
    await harness.env.sleep(APPROVAL_TTL - timedelta(minutes=5))
    assert (await _approval(harness, request.task_id))["status"] == "pending"
    # Waiting for the result lets the test server jump over the rest of the wait.
    result = await handle.result()
    assert result.status is RunStatus.DONE
    assert harness.tools.commands == []
    assert (await harness.told(EMAIL))[0]["type"] == "approval_expired"
    stored = await _approval(harness, request.task_id)
    assert (stored["status"], stored["decided_by"]) == ("expired", None)
    # The wait is recorded and was not charged to the run's five minute time budget.
    assert result.usage.approval_wait_s >= APPROVAL_TTL.total_seconds()
    statuses = [
        p["status"] for kind, p in await harness.events(request.task_id) if kind == "approval"
    ]
    assert statuses == ["requested", "expired"]
    # Too late: the gateway can no longer approve it.
    gateway = await harness.database.connect(harness.space.gateway_db_role)
    try:
        with pytest.raises(Exception, match="already expired"):
            await gateway.execute("SELECT approval_decide($1, true, 'owner')", stored["id"])
    finally:
        await gateway.close()

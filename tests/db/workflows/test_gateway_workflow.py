"""The owner's whole path (PLAN M4b): a task goes in through the gateway's API, runs as a
real workflow, waits for an approval that is decided through the API, and is read back as a
timeline. Temporal, the worker and the database are real; the model is scripted."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from apps.gateway.api import SpaceGateway
from apps.gateway.app import create_app
from apps.gateway.auth import TokenAuth
from apps.gateway.runs import TemporalRuns
from core.domain.space import Space
from core.orchestration.registry import AgentRegistry
from db.engine import create_engine
from tests.db.workflows.conftest import EMAIL, SPECS, Harness, output
from tests.unit.runtime_fakes import PURGE, call, final, reply

TOKENS = {Space.PERSONAL: "personal-" + "p" * 32, Space.SYNAPTION: "synaption-" + "s" * 32}
BRIEF = {"objective": "Clear out the old newsletters."}


@pytest.fixture
async def gateway(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    """The gateway as it runs: both spaces served, each with its own role and namespace
    client. The caller holds the token of the harness's space."""
    engines = {space: create_engine(harness.database.gateway_url(space)) for space in Space}
    served = {
        space: SpaceGateway(
            space,
            engines[space],
            # Like the real gateway: which agents exist, with none of their permissions.
            AgentRegistry(space, SPECS),
            TemporalRuns(harness.client, space),
        )
        for space in Space
    }
    auth = TokenAuth({space: SecretStr(token) for space, token in TOKENS.items()})
    transport = httpx.ASGITransport(app=create_app({}, 1.0, served, auth))
    headers = {"Authorization": f"Bearer {TOKENS[harness.space]}"}
    async with httpx.AsyncClient(
        transport=transport, base_url="http://gateway.test", headers=headers
    ) as http:
        yield http
    for engine in engines.values():
        await engine.dispose()


async def _until(http: httpx.AsyncClient, path: str, done: Any, timeout_s: float = 30.0) -> Any:
    """Ask the gateway until `done` finds what it looks for in the answer, and return that."""
    async with asyncio.timeout(timeout_s):
        while True:
            response = await http.get(path)
            assert response.status_code == 200, response.text
            found = done(response.json())
            if found:
                return found
            await asyncio.sleep(0.05)


async def test_a_task_goes_in_waits_for_the_owner_and_is_read_back(
    harness: Harness, gateway: httpx.AsyncClient
) -> None:
    harness.llm.script(EMAIL, reply(call("c1", PURGE.name)), final())
    harness.tools.answer(PURGE.name, output("purged"))

    accepted = await gateway.post("/tasks", json={"agent_id": "email.personal", "brief": BRIEF})
    assert accepted.status_code == 202
    task_id = accepted.json()["task_id"]

    # The run asks for the irreversible tool and waits. The owner sees what it wants to do.
    (waiting,) = await _until(
        gateway, "/approvals", lambda found: [a for a in found if a["task_id"] == task_id]
    )
    assert (waiting["tool"], waiting["status"]) == (PURGE.name, "pending")
    assert waiting["payload"] == {"agent_id": "email.personal", "tool": PURGE.name, "arguments": {}}
    shown = await _until(
        gateway, f"/tasks/{task_id}", lambda task: task["status"] == "waiting_approval" and task
    )
    assert shown["run"]["run_id"] == waiting["run_id"]
    assert harness.tools.commands == []

    decided = await gateway.post(f"/approvals/{waiting['approval_id']}", json={"approved": True})
    assert decided.status_code == 200
    assert decided.json()["delivered"] is True

    done = await _until(
        gateway, f"/tasks/{task_id}", lambda task: task["status"] == "succeeded" and task
    )
    assert done["run"]["result"]["output"] == {"category": "finance", "priority": 2}
    (command,) = harness.tools.commands
    assert (command.tool, command.approved) == (PURGE.name, True)

    timeline = (await gateway.get(f"/runs/{waiting['run_id']}/timeline")).json()
    kinds = [event["event_type"] for event in timeline["events"]]
    assert kinds[0] == "task_created"
    assert kinds[-1] == "result"
    for kind in ("context_assembled", "llm_call", "policy_decision", "approval", "tool_call"):
        assert kind in kinds
    assert [event["seq"] for event in timeline["events"]] == sorted(
        event["seq"] for event in timeline["events"]
    )
    # Who decided is on record, and it was not the run.
    approvals = [e for e in timeline["events"] if e["event_type"] == "approval"]
    by_owner = [e for e in approvals if e["payload"].get("stage") == "gateway"]
    assert [(e["actor"], e["payload"]["status"]) for e in by_owner] == [("owner", "approved")]
    assert approvals[0]["payload"]["status"] == "requested"
    assert approvals.index(by_owner[0]) > 0
    assert [(step["kind"], step["name"], step["model"]) for step in timeline["steps"]] == [
        ("llm", "act", EMAIL.model),
        ("tool", PURGE.name, None),
        ("llm", "act", EMAIL.model),
    ]
    assert (timeline["run"]["status"], timeline["agent_id"]) == ("done", "email.personal")

    # The run has ended. The same decision again is accepted and has nobody left to reach.
    again = await gateway.post(f"/approvals/{waiting['approval_id']}", json={"approved": True})
    assert (again.status_code, again.json()["delivered"]) == (200, False)
    # The same task again is not run a second time.
    body = {"agent_id": "email.personal", "brief": BRIEF, "task_id": task_id}
    assert (await gateway.post("/tasks", json=body)).status_code == 202
    assert (
        await harness.conn.fetchval(
            "SELECT count(*) FROM runs WHERE task_id = $1", uuid.UUID(task_id)
        )
        == 1
    )
    assert len(harness.llm.of(EMAIL)) == 2


async def test_a_rejection_through_the_api_stops_the_call(
    harness: Harness, gateway: httpx.AsyncClient
) -> None:
    harness.llm.script(EMAIL, reply(call("c1", PURGE.name)), final())
    harness.tools.answer(PURGE.name, output("purged"))
    accepted = await gateway.post("/tasks", json={"agent_id": "email.personal", "brief": BRIEF})
    task_id = accepted.json()["task_id"]
    (waiting,) = await _until(
        gateway, "/approvals", lambda found: [a for a in found if a["task_id"] == task_id]
    )
    decided = await gateway.post(f"/approvals/{waiting['approval_id']}", json={"approved": False})
    assert decided.json()["approval"]["status"] == "rejected"
    await _until(gateway, f"/tasks/{task_id}", lambda task: task["status"] == "succeeded" and task)
    assert harness.tools.commands == []
    assert (await harness.told(EMAIL))[0]["type"] == "approval_rejected"


async def test_pausing_through_the_api_stops_a_waiting_run_and_refuses_new_tasks(
    harness: Harness, gateway: httpx.AsyncClient
) -> None:
    harness.llm.script(EMAIL, reply(call("c1", PURGE.name)), final())
    harness.tools.answer(PURGE.name, output("purged"))
    accepted = await gateway.post("/tasks", json={"agent_id": "email.personal", "brief": BRIEF})
    task_id = accepted.json()["task_id"]
    (waiting,) = await _until(
        gateway, "/approvals", lambda found: [a for a in found if a["task_id"] == task_id]
    )

    paused = await gateway.post("/agents/email.personal/pause")
    assert paused.json()["agents"] == ["email.personal"]
    refused = await gateway.post("/tasks", json={"agent_id": "email.personal", "brief": BRIEF})
    assert refused.status_code == 409

    # Approving now does not make the call happen: the run ends at its next step.
    await gateway.post(f"/approvals/{waiting['approval_id']}", json={"approved": True})
    stopped = await _until(
        gateway, f"/tasks/{task_id}", lambda task: task["status"] == "escalated" and task
    )
    assert stopped["run"]["result"]["reason"] == "paused"
    assert harness.tools.commands == []

    assert (await gateway.post("/agents/email.personal/resume")).json()["agents"] == []
    harness.llm.script(EMAIL, final())
    accepted = await gateway.post("/tasks", json={"agent_id": "email.personal", "brief": BRIEF})
    assert accepted.status_code == 202
    await _until(
        gateway,
        f"/tasks/{accepted.json()['task_id']}",
        lambda task: task["status"] == "succeeded" and task,
    )

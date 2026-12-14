"""The durability test (SPEC 6, PLAN M7, docs/DURABILITY.md): a worker is killed in the
middle of a tool call, another one is started, and the run ends once, with nothing done
twice that must not be.

The worker is a process of its own (tests/db/workflows/killed_worker.py) and it is
killed, not stopped: SIGKILL, with no chance to finish or tidy anything. Temporal and
Postgres are real. The tool's effect is a line in a file, so that the test can count how
often it happened across the death of the process.
"""

import asyncio
import os
import signal
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment

from apps.worker.messages import WORKFLOW, RunRequest
from core.audit.chain import verify_chain
from core.domain.space import Space
from core.domain.task import RunStatus, TaskOrigin
from core.orchestration.brief import TaskBrief
from core.runtime.state import RunResult
from db.audit import load_chain
from db.engine import create_engine
from tests.db.conftest import ROOT, Database
from tests.db.workflows.conftest import BUDGET, environment, write_config
from tests.db.workflows.killed_worker import (
    AFTER_RECORD,
    AGAIN,
    BEFORE_ANSWER,
    DIED,
    DURABLE,
    EFFECTS,
    ONCE,
    READY,
    SPACE,
)

# The server gives a tool call its own time limit before it has it tried again: the
# tool's second, and the room around it for the journal.
RETRY_WITHIN_S = 90


@dataclass
class Stage:
    root: Path
    client: Client
    database: Database
    conn: asyncpg.Connection
    env: dict[str, str]
    workers: list[subprocess.Popen[bytes]]

    def start_worker(self, tool: str, die: str = "") -> subprocess.Popen[bytes]:
        (self.root / READY).unlink(missing_ok=True)
        worker = subprocess.Popen(
            [sys.executable, "-m", "tests.db.workflows.killed_worker"],
            cwd=ROOT,
            env=self.env | {"AF_TEST_TOOL": tool, "AF_TEST_DIE": die},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.workers.append(worker)
        return worker

    async def until(self, what: str, done: Any, timeout_s: float = 60) -> None:
        async with asyncio.timeout(timeout_s):
            while not done():  # noqa: ASYNC110  a file and a process, nothing to await
                await asyncio.sleep(0.05)

    def effects(self) -> list[str]:
        file = self.root / EFFECTS
        return file.read_text().splitlines() if file.exists() else []

    async def run_row(self, task_id: uuid.UUID) -> asyncpg.Record:
        row = await self.conn.fetchrow(
            "SELECT id, status, transition_seq FROM runs WHERE task_id = $1", task_id
        )
        assert row is not None
        return row


@pytest.fixture
async def stage(database: Database, tmp_path: Path) -> AsyncIterator[Stage]:
    env: WorkflowEnvironment = await environment(time_skipping=False)
    conn = await database.connect(SPACE.db_role)
    write_config(tmp_path / "config", SPACE, (DURABLE,))
    client = env.client
    made = Stage(
        root=tmp_path,
        client=client,
        database=database,
        conn=conn,
        env=os.environ
        | {
            "PYTHONPATH": str(ROOT),
            "AF_TEST_ROOT": str(tmp_path),
            "AF_TEST_DATABASE_URL": database.space_url(SPACE),
            "AF_TEST_TEMPORAL": client.service_client.config.target_host,
            "AF_TEST_NAMESPACE": client.namespace,
        },
        workers=[],
    )
    try:
        yield made
    finally:
        for worker in made.workers:
            if worker.poll() is None:
                worker.kill()
            worker.wait(timeout=30)
        await conn.close()
        await env.shutdown()


async def killed_and_resumed(
    stage: Stage, tool: str, die: str
) -> tuple[uuid.UUID, RunResult, asyncpg.Record]:
    """Start a run on a worker that will kill itself, see it die, start a second worker,
    and wait for the run to end. The answer is the task, the result and the run's row."""
    first = stage.start_worker(tool, die)
    await stage.until("the first worker is polling", (stage.root / READY).exists)
    request = RunRequest(
        space=SPACE,
        task_id=uuid.uuid4(),
        agent_id=DURABLE.instance_id(SPACE),
        brief=TaskBrief(objective="Note it down."),
        budget=BUDGET,
        origin=TaskOrigin.API,
        requested_by="owner",
    )
    handle = await stage.client.start_workflow(
        WORKFLOW,
        request,
        id=str(request.task_id),
        task_queue=SPACE.task_queue,
        result_type=RunResult,
    )
    await stage.until("the first worker has died", lambda: first.poll() is not None)
    # Killed, not stopped: the process had no say in it.
    assert first.returncode == -signal.SIGKILL
    assert (stage.root / DIED).exists()
    # The tool had acted by then, once, and the run was nowhere near its end.
    assert stage.effects() == [tool]
    assert (await stage.run_row(request.task_id))["status"] == "running"

    second = stage.start_worker(tool)
    result = await asyncio.wait_for(handle.result(), timeout=RETRY_WITHIN_S)
    assert second.poll() is None
    return request.task_id, result, await stage.run_row(request.task_id)


async def recorded(stage: Stage, run_id: uuid.UUID) -> dict[str, Any]:
    steps = await stage.conn.fetch(
        "SELECT step_no, kind, name, output FROM steps WHERE run_id = $1 ORDER BY step_no", run_id
    )
    effects = await stage.conn.fetch(
        "SELECT status, output, is_error, error_type FROM tool_effects WHERE run_id = $1", run_id
    )
    events = await stage.conn.fetch(
        "SELECT event_type FROM audit_events WHERE run_id = $1 ORDER BY seq", run_id
    )
    return {
        "steps": [(s["step_no"], s["kind"], s["name"]) for s in steps],
        "effects": [(e["status"], e["output"], e["is_error"], e["error_type"]) for e in effects],
        "events": [e["event_type"] for e in events],
    }


# The task's own event comes before the run exists, and is not among these.
ONE_OF_EACH = [
    "context_assembled",
    "llm_call",
    "policy_decision",
    "tool_call",
    "llm_call",
    "budget_usage",
    "result",
]


async def chain_holds(stage: Stage) -> bool:
    engine = create_engine(stage.database.space_url(SPACE))
    try:
        async with engine.connect() as conn:
            await conn.execution_options(isolation_level="REPEATABLE READ")
            chain, head = await load_chain(conn, SPACE)
    finally:
        await engine.dispose()
    return verify_chain(SPACE, chain, head).valid


async def test_killed_after_the_answer_was_recorded_the_tool_is_not_run_again(
    stage: Stage,
) -> None:
    """The moment PLAN M7 names: the tool has answered and the answer is in the journal,
    and the worker dies before Temporal hears that the call is done. Temporal has the
    call made again. The second worker finds the answer and hands it on."""
    _, result, run = await killed_and_resumed(stage, ONCE.name, AFTER_RECORD)
    assert result.status is RunStatus.DONE
    assert result.output == {"category": "finance", "priority": 2}
    # The effect happened once, though the call was made twice.
    assert stage.effects() == [ONCE.name]
    assert (result.usage.llm_calls, result.usage.tool_calls) == (2, 1)
    seen = await recorded(stage, run["id"])
    assert seen["steps"] == [(0, "llm", "act"), (1, "tool", ONCE.name), (2, "llm", "act")]
    assert seen["effects"] == [("finished", "noted", False, None)]
    # Every step of the run is in the audit log once, and the log is still a chain.
    assert seen["events"] == ONE_OF_EACH
    assert (run["status"], run["transition_seq"]) == ("done", 4)
    assert await chain_holds(stage)


async def test_killed_before_the_answer_a_tool_that_must_not_repeat_is_not_run_again(
    stage: Stage,
) -> None:
    """The tool has acted and the worker dies before a word of it is recorded. Nobody can
    know whether it acted, so it is not run a second time: the model is told that the
    outcome is not known, and the run goes on from there."""
    _, result, run = await killed_and_resumed(stage, ONCE.name, BEFORE_ANSWER)
    assert result.status is RunStatus.DONE
    assert stage.effects() == [ONCE.name]
    seen = await recorded(stage, run["id"])
    assert len(seen["effects"]) == 1
    status, output, is_error, error_type = seen["effects"][0]
    assert (status, is_error, error_type) == ("finished", True, "outcome_unknown")
    assert "noted" not in output
    assert seen["steps"] == [(0, "llm", "act"), (1, "tool", ONCE.name), (2, "llm", "act")]
    assert seen["events"] == ONE_OF_EACH
    assert (run["status"], run["transition_seq"]) == ("done", 4)
    assert await chain_holds(stage)


async def test_killed_before_the_answer_a_tool_that_may_repeat_is_run_again(
    stage: Stage,
) -> None:
    """A tool that says a second call changes nothing is called again, and its answer is
    the run's. That it ran twice is the price of not losing the call, and is why only a
    tool that can bear it may say so."""
    _, result, run = await killed_and_resumed(stage, AGAIN.name, BEFORE_ANSWER)
    assert result.status is RunStatus.DONE
    assert stage.effects() == [AGAIN.name, AGAIN.name]
    seen = await recorded(stage, run["id"])
    # Run twice, and recorded once: one step, one entry of the journal, one audit event.
    assert seen["effects"] == [("finished", "noted", False, None)]
    assert seen["steps"] == [(0, "llm", "act"), (1, "tool", AGAIN.name), (2, "llm", "act")]
    assert seen["events"] == ONE_OF_EACH
    assert (run["status"], run["transition_seq"]) == ("done", 4)
    assert (result.usage.llm_calls, result.usage.tool_calls) == (2, 1)
    assert await chain_holds(stage)


def test_the_two_tools_differ_only_in_whether_they_may_be_repeated() -> None:
    assert (ONCE.idempotent, AGAIN.idempotent) == (False, True)
    assert ONCE.model_dump(exclude={"name", "idempotent", "description"}) == AGAIN.model_dump(
        exclude={"name", "idempotent", "description"}
    )
    assert DURABLE.tools == (ONCE.name, AGAIN.name)
    assert SPACE is Space.PERSONAL

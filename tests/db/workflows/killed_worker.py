"""A worker of one space in a process of its own, which kills itself at a chosen moment
of a tool call (tests/db/workflows/test_killed_worker.py).

It is the real worker's parts: the run workflow, its activities, the journal of tool
calls, the database. What stands in is the model, which asks for one tool and then
answers, and the tool, whose effect is a line added to a file. The file is how the test
counts how often the effect happened, across the death of the process.

    python -m tests.db.workflows.killed_worker

reads where to connect and when to die from the environment.
"""

import asyncio
import os
import signal
from pathlib import Path
from typing import Any

from temporalio.client import Client
from temporalio.worker import Worker

from apps.worker import activities as worker_activities
from apps.worker import catalog as worker_catalog
from apps.worker.activities import ConfigDirContexts, RunActivities
from apps.worker.catalog import Catalog
from apps.worker.worker import DATA_CONVERTER, WORKFLOWS, workflow_runner
from core.domain.agent import AgentSpec
from core.domain.approval import Approval
from core.domain.space import Space
from core.llm.models import LLMRequest, LLMResponse, ToolResultPart
from core.llm.pricing import PriceTable
from core.memory.embedding import FakeEmbeddingProvider
from core.orchestration.registry import AgentRegistry
from core.runtime.machine import RuntimeSettings
from core.runtime.ports import ToolOutput
from core.runtime.state import CallTool
from core.tools.registry import ToolRegistry
from db.engine import create_engine
from tests.unit.runtime_fakes import PRICES, SPEC, StatusInput, Triage, call, final, reply, tool

SPACE = Space.PERSONAL
# A tool that must not be repeated: nobody can tell whether a second call would do the
# thing a second time. And one that may be.
ONCE = tool("notes.append", StatusInput, idempotent=False, timeout_s=1)
AGAIN = tool("notes.touch", StatusInput, idempotent=True, timeout_s=1)
DURABLE = AgentSpec.model_validate(
    SPEC.model_dump() | {"model": "model-durable", "tools": (ONCE.name, AGAIN.name)}
)

# When the process kills itself, once: the worker started after it lives.
BEFORE_ANSWER = "before_answer"  # the tool has acted, and nothing of it is recorded yet
AFTER_RECORD = "after_record"  # the answer is recorded, and Temporal has not heard of it
EFFECTS, DIED, READY = "effects.log", "died", "ready"


def _write(path: Path, text: str) -> None:
    """Add a line and have it on the disk before anything else happens."""
    with path.open("a", encoding="utf-8") as file:
        file.write(text + "\n")
        file.flush()
        os.fsync(file.fileno())


def _die_once(root: Path) -> None:
    if (root / DIED).exists():
        return
    _write(root / DIED, "killed")
    os.kill(os.getpid(), signal.SIGKILL)


class Model:
    """Asks for the tool it was told to, and answers once it has that tool's result."""

    def __init__(self, tool_name: str) -> None:
        self._tool = tool_name

    async def complete(self, request: LLMRequest) -> LLMResponse:
        told = any(
            isinstance(part, ToolResultPart)
            for message in request.messages
            for part in message.parts
        )
        answer = final() if told else reply(call("c1", self._tool))
        return answer.model_copy(update={"model": request.model})


class Tools:
    def __init__(self, root: Path, die: str) -> None:
        self._root, self._die = root, die

    async def execute(self, command: CallTool) -> ToolOutput:
        _write(self._root / EFFECTS, command.tool)
        if self._die == BEFORE_ANSWER:
            _die_once(self._root)
        return ToolOutput(text="noted")


class Quiet:
    async def announce(self, approval: Approval) -> None:
        return None


def catalog() -> Catalog:
    return Catalog(
        space=SPACE,
        agents=AgentRegistry(SPACE, (DURABLE,), {}),
        tools=ToolRegistry(SPACE, (ONCE, AGAIN)),
        outputs={"triage": Triage},
        prices=PriceTable(prices={DURABLE.model: PRICES.price("test-model")}),
        settings=RuntimeSettings(),
    )


async def main() -> None:
    root = Path(os.environ["AF_TEST_ROOT"])
    die = os.environ.get("AF_TEST_DIE", "")
    made = catalog()
    worker_catalog.install(made)
    if die == AFTER_RECORD:
        # The activity builds its answer right after the transaction that recorded the
        # tool's result was committed. Dying there is dying between the two.
        returned = worker_activities._returned  # pyright: ignore[reportPrivateUsage]

        def die_before_returning(*args: Any) -> Any:
            _die_once(root)
            return returned(*args)

        worker_activities._returned = die_before_returning  # pyright: ignore[reportPrivateUsage]
    client = await Client.connect(
        os.environ["AF_TEST_TEMPORAL"],
        namespace=os.environ["AF_TEST_NAMESPACE"],
        data_converter=DATA_CONVERTER,
    )
    activities = RunActivities(
        catalog=made,
        engine=create_engine(os.environ["AF_TEST_DATABASE_URL"]),
        llm=Model(os.environ["AF_TEST_TOOL"]),
        tools=Tools(root, die),
        contexts=ConfigDirContexts(root / "config"),
        embedder=FakeEmbeddingProvider(),
        channel=Quiet(),
    )
    async with Worker(
        client,
        task_queue=SPACE.task_queue,
        workflows=list(WORKFLOWS),
        activities=activities.all(),
        workflow_runner=workflow_runner(),
    ):
        _write(root / READY, "ready")
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())

"""Runs against the stack started by `make up`."""

import json
import os
import subprocess
import uuid
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from temporalio.api.enums.v1 import TaskQueueType
from temporalio.api.taskqueue.v1 import TaskQueue
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest, DescribeTaskQueueRequest
from temporalio.client import Client

from apps.worker.messages import WORKFLOW, RunRequest
from apps.worker.worker import DATA_CONVERTER
from core.domain.budget import Budget
from core.domain.space import Space
from core.domain.task import RunStatus, TaskOrigin
from core.orchestration.brief import TaskBrief
from core.runtime.state import RunResult
from tests.unit.test_compose_ports import ROOT, port_violations

pytestmark = pytest.mark.integration

GATEWAY = os.environ.get("AF_GATEWAY_URL", "http://127.0.0.1:8000")
TEMPORAL = os.environ.get("AF_TEMPORAL_ADDRESS", "127.0.0.1:7233")


async def test_gateway_ready() -> None:
    async with httpx.AsyncClient() as client:
        response = await client.get(f"{GATEWAY}/readyz", timeout=10)
    assert response.status_code == 200
    checks = {f"database_{space.value}": "ok" for space in Space} | {"temporal": "ok"}
    assert response.json() == {"status": "ready", "checks": checks}


@pytest.mark.parametrize("space", list(Space))
async def test_space_namespace_exists_and_worker_polls(space: Space) -> None:
    client = await Client.connect(TEMPORAL, namespace=space.temporal_namespace)
    await client.workflow_service.describe_namespace(
        DescribeNamespaceRequest(namespace=space.temporal_namespace)
    )
    response = await client.workflow_service.describe_task_queue(
        DescribeTaskQueueRequest(
            namespace=space.temporal_namespace,
            task_queue=TaskQueue(name=space.task_queue),
            task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY,
        )
    )
    assert response.pollers, f"no worker polling {space.task_queue}"
    workflows = await client.workflow_service.describe_task_queue(
        DescribeTaskQueueRequest(
            namespace=space.temporal_namespace,
            task_queue=TaskQueue(name=space.task_queue),
            task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW,
        )
    )
    assert workflows.pollers, f"no worker polling {space.task_queue} for workflows"


@pytest.mark.parametrize("space", list(Space))
async def test_a_task_runs_through_the_stack_up_to_the_model_call(space: Space) -> None:
    """The stack has no model key. A task for the space's orchestrator still goes all the
    way: the worker reads its agents from the image and its prompt from its own folder of
    the configuration, searches memory with the embedding model in the image, records the
    run with its own database role, and fails at the model call with a clear reason."""
    if _env_value(f"AF_ANTHROPIC_API_KEY_{space.value.upper()}"):
        pytest.skip("a model key is configured; this test checks the stack without one")
    client = await Client.connect(
        TEMPORAL, namespace=space.temporal_namespace, data_converter=DATA_CONVERTER
    )
    request = RunRequest(
        space=space,
        task_id=uuid.uuid4(),
        agent_id=f"orchestrator_{space.value}.{space.value}",
        brief=TaskBrief(objective="Say hello."),
        budget=Budget(max_steps=3, max_tokens=5000, max_cost_usd=Decimal("0.01"), timeout_s=60),
        origin=TaskOrigin.API,
        requested_by="stack-test",
    )
    result = await client.execute_workflow(
        WORKFLOW,
        request,
        id=str(request.task_id),
        task_queue=space.task_queue,
        result_type=RunResult,
        execution_timeout=timedelta(seconds=120),
    )
    assert (result.status, result.reason) == (RunStatus.FAILED, "llm_not_configured")
    assert result.usage.llm_calls == 0


def test_rendered_compose_config_binds_loopback() -> None:
    """ADR 0007: checks the config Compose actually uses, including any override files."""
    rendered = subprocess.run(
        ["docker", "compose", "config", "--format", "json"],  # noqa: S607
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    compose = json.loads(rendered)
    assert any(s.get("ports") for s in compose["services"].values())
    assert port_violations(compose) == []


def _env_value(key: str) -> str:
    for line in (ROOT / ".env").read_text().splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1]
    raise KeyError(key)


def test_no_app_container_receives_the_superuser_password() -> None:
    """ADR 0002: checked against the rendered config, so .env and override files count too."""
    rendered = subprocess.run(
        ["docker", "compose", "config", "--format", "json"],  # noqa: S607
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    services = json.loads(rendered)["services"]
    secret = _env_value("POSTGRES_PASSWORD")
    apps = [name for name, s in services.items() if s.get("image") == "agent-factory:dev"]
    assert len(apps) == 4
    leaks = [name for name in apps if secret in json.dumps(services[name])]
    assert leaks == []

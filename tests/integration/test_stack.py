"""Runs against the stack started by `make up`."""

import asyncio
import json
import os
import subprocess
import sys
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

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


def _token(space: Space) -> str:
    return _env_value(f"AF_GATEWAY_TOKEN_{space.value.upper()}")


def _owner(space: Space) -> httpx.AsyncClient:
    """The owner's client for one space: every request carries that space's token."""
    headers = {"Authorization": f"Bearer {_token(space)}"}
    return httpx.AsyncClient(base_url=GATEWAY, headers=headers, timeout=10)


async def _ended(owner: httpx.AsyncClient, task_id: str) -> dict[str, Any]:
    """Ask the gateway about a task until it is no longer on its way."""
    async with asyncio.timeout(120):
        while True:
            task = (await owner.get(f"/tasks/{task_id}")).json()
            if task["status"] not in ("pending", "running", "waiting_approval"):
                return task
            await asyncio.sleep(0.5)


@pytest.mark.parametrize(
    "path", ["/tasks/00000000-0000-0000-0000-000000000000", "/approvals", "/pauses", "/mailboxes"]
)
async def test_the_gateway_answers_nobody_without_a_token(path: str) -> None:
    """ADR 0007: being able to reach the gateway is not authorization."""
    async with httpx.AsyncClient(base_url=GATEWAY, timeout=10) as client:
        assert (await client.get(path)).status_code == 401
        wrong = {"Authorization": "Bearer " + "x" * 40}
        assert (await client.get(path, headers=wrong)).status_code == 401


@pytest.mark.parametrize("space", list(Space))
async def test_a_task_goes_in_through_the_gateway_and_is_read_back(space: Space) -> None:
    """The owner's path through the real stack: the gateway stores the task with its own
    database role and starts it in the space's Temporal namespace, the space's worker runs
    it, and the gateway reads back what happened. With no model key it ends at the model."""
    if _env_value(f"AF_ANTHROPIC_API_KEY_{space.value.upper()}"):
        pytest.skip("a model key is configured; this test checks the stack without one")
    other = next(s for s in Space if s is not space)
    agent_id = f"orchestrator_{space.value}.{space.value}"
    async with _owner(space) as owner, _owner(other) as stranger:
        accepted = await owner.post(
            "/tasks", json={"agent_id": agent_id, "brief": {"objective": "Say hello."}}
        )
        assert accepted.status_code == 202, accepted.text
        task_id = accepted.json()["task_id"]
        task = await _ended(owner, task_id)
        assert task["status"] == "failed"
        run = task["run"]
        assert (run["status"], run["result"]["reason"]) == ("failed", "llm_not_configured")

        timeline = (await owner.get(f"/runs/{run['run_id']}/timeline")).json()
        kinds = [event["event_type"] for event in timeline["events"]]
        assert (kinds[0], kinds[1], kinds[-1]) == ("task_created", "context_assembled", "result")
        assert timeline["events"][0]["actor"] == "owner"

        # The other space's token sees none of it, and cannot use this space's agent.
        assert (await stranger.get(f"/tasks/{task_id}")).status_code == 404
        assert (await stranger.get(f"/runs/{run['run_id']}/timeline")).status_code == 404
        refused = await stranger.post(
            "/tasks", json={"agent_id": agent_id, "brief": {"objective": "Say hello."}}
        )
        assert refused.status_code == 404

        # The kill switch, and back.
        try:
            assert (await owner.post(f"/agents/{agent_id}/pause")).json()["agents"] == [agent_id]
            paused = await owner.post(
                "/tasks", json={"agent_id": agent_id, "brief": {"objective": "Say hello."}}
            )
            assert paused.status_code == 409
            assert (await stranger.get("/pauses")).json()["agents"] == []
        finally:
            resumed = await owner.post(f"/agents/{agent_id}/resume")
        assert resumed.json()["agents"] == []


@pytest.mark.parametrize(
    ("space", "own", "not_own"),
    [
        (Space.PERSONAL, "personal_gmail", "synaption_workspace"),
        (Space.SYNAPTION, "synaption_workspace", "personal_gmail"),
    ],
)
async def test_an_authorisation_is_answered_by_the_worker_of_the_tokens_space(
    space: Space, own: str, not_own: str
) -> None:
    """The owner's request goes gateway, Temporal, worker and back in the real stack. The
    worker reads its own space's mailboxes from its own folder of the configuration, and
    holds its key. The stack has no Google client, so it stops there and says so."""
    if _env_value(f"AF_GOOGLE_CLIENT_ID_{space.value.upper()}"):
        pytest.skip("a Google client is configured; this test checks the stack without one")
    redirect = "http://127.0.0.1:53682"
    async with _owner(space) as owner:
        owner.timeout = httpx.Timeout(60)
        begun = await owner.post(
            "/oauth/google/start", json={"mailbox_id": own, "redirect_uri": redirect}
        )
        assert (begun.status_code, begun.json()["detail"]["outcome"]) == (409, "not_configured")
        # A mailbox of the other space does not exist for this space's worker.
        other = await owner.post(
            "/oauth/google/start", json={"mailbox_id": not_own, "redirect_uri": redirect}
        )
        assert (other.status_code, other.json()["detail"]["outcome"]) == (404, "unknown_mailbox")
        elsewhere = await owner.post(
            "/oauth/google/start",
            json={"mailbox_id": own, "redirect_uri": "https://example.com/callback"},
        )
        assert elsewhere.status_code == 422
        done = await owner.post(
            "/oauth/google/complete", json={"state": "s" * 43, "code": "not-a-code"}
        )
        assert (done.status_code, done.json()["detail"]["outcome"]) == (409, "not_configured")
    async with httpx.AsyncClient(base_url=GATEWAY, timeout=10) as nobody:
        assert (await nobody.post("/oauth/google/start", json={})).status_code == 401


SCHEDULES = ("mail-sync", "mail-triage")
# The personal space has a job tracker as well, which does nothing until it is switched on.
TRACKED = {"personal": (*SCHEDULES, "job-tracker")}


@pytest.mark.parametrize(
    ("space", "google", "icloud"),
    [
        (Space.PERSONAL, ["personal_gmail"], ["personal_icloud"]),
        (Space.SYNAPTION, ["synaption_workspace"], []),
    ],
)
async def test_each_worker_schedules_the_sync_of_its_own_mailboxes(
    space: Space, google: list[str], icloud: list[str]
) -> None:
    """A worker sets up one schedule per mailbox of its space when it starts, in its own
    Temporal namespace, and the first sync is started at once. The stack has no Google
    client and no iCloud password, so each sync ends as `not_configured` without asking
    anybody outside. The owner reads all of it back through the gateway, which asks the
    worker."""
    for given in ("AF_GOOGLE_CLIENT_ID", "AF_ICLOUD_APP_PASSWORD"):
        if _env_value(f"{given}_{space.value.upper()}"):
            pytest.skip("a mailbox is configured; this test checks the stack without one")
    client = await Client.connect(TEMPORAL, namespace=space.temporal_namespace)
    own = [*google, *icloud]
    # One schedule for the sync of each mailbox and one for its triage, which does
    # nothing until the owner switches sorting on for the mailbox.
    kinds = TRACKED.get(space.value, SCHEDULES)
    # And one, whatever the mailboxes, that has runs with no workflow closed.
    wanted = sorted(
        ["lost-runs", *(f"{name}-{mailbox_id}" for mailbox_id in own for name in kinds)]
    )
    async with _owner(space) as owner, asyncio.timeout(120):
        owner.timeout = httpx.Timeout(60)
        while True:
            schedules = sorted([listed.id async for listed in await client.list_schedules()])
            answer = await owner.get("/mailboxes")
            assert answer.status_code == 200, answer.text
            states = {found["mailbox_id"]: found for found in answer.json()["mailboxes"]}
            if schedules == wanted and all(states[m]["last_run_at"] for m in own):
                break
            await asyncio.sleep(1)
        # A check of the iCloud mailbox goes the same way, and has no password to try.
        for mailbox_id in icloud:
            checked = await owner.post(f"/mailboxes/{mailbox_id}/check")
            assert (checked.status_code, checked.json()["outcome"]) == (200, "not_configured")
        missing = await owner.post("/mailboxes/nobody_configured/check")
        assert missing.status_code == 404
    # Its own mailboxes, in the order of its configuration, and none of the other space's.
    assert list(states) == own
    for mailbox_id in own:
        found = states[mailbox_id]
        assert (found["provider"], found["authorised"], found["needs_authorisation"]) == (
            "gmail" if mailbox_id in google else "icloud",
            False,
            False,
        )
        assert (found["last_outcome"], found["last_ok_at"], found["messages"]) == (
            "not_configured",
            None,
            0,
        )
        # As the example configuration has it: in shadow mode, and not sorted by an agent.
        assert (found["shadow"], found["sending"], found["triage"]) == (True, False, False)


def test_the_af_command_talks_to_the_gateway() -> None:
    """The installed command, with the token from the environment, against the stack."""
    af = Path(sys.executable).parent / "af"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "AF_GATEWAY_URL": GATEWAY,
        "AF_GATEWAY_TOKEN_PERSONAL": _token(Space.PERSONAL),
    }
    answer = subprocess.run(  # noqa: S603
        [str(af), "--space", "personal", "pauses"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (answer.returncode, answer.stdout.strip()) == (0, "paused in personal: nothing")
    listed = subprocess.run(  # noqa: S603
        [str(af), "--space", "personal", "approvals", "list"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (listed.returncode, listed.stdout.strip()) == (0, "nothing is waiting for you")
    mailboxes = subprocess.run(  # noqa: S603
        [str(af), "--space", "personal", "mailboxes"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (mailboxes.returncode, mailboxes.stdout.splitlines()) == (
        0,
        ["personal_gmail  gmail  not authorised", "personal_icloud  icloud  no password given"],
    )
    checked = subprocess.run(  # noqa: S603
        [str(af), "--space", "personal", "mailbox", "check", "personal_icloud"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    # The stack has no iCloud password: the worker says so, and the command fails.
    assert checked.returncode == 1, checked.stderr
    assert checked.stdout.splitlines()[0] == "personal_icloud: the worker has no password to try"
    # The drafts of the space's mailboxes: the gateway asks the worker, which reads its
    # record. There are none, and a draft nobody wrote is not found and not sent.
    drafts = subprocess.run(  # noqa: S603
        [str(af), "--space", "personal", "mail", "drafts"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (drafts.returncode, drafts.stdout.strip()) == (
        0,
        "no drafts in the mailboxes of this space",
    )
    unsent = subprocess.run(  # noqa: S603
        [str(af), "--space", "personal", "mail", "send", "0" * 12],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        input="send\n",
        timeout=60,
    )
    assert (unsent.returncode, unsent.stdout, unsent.stderr.strip()) == (
        1,
        "",
        '404: "no such draft"',
    )
    # Without the token of the space asked for, it does not even try.
    refused = subprocess.run(  # noqa: S603
        [str(af), "--space", "synaption", "pauses"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert refused.returncode == 2
    assert "AF_GATEWAY_TOKEN_SYNAPTION" in refused.stderr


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


@pytest.mark.parametrize("space", list(Space))
def test_a_worker_is_ready_only_with_a_configuration_it_can_use(space: Space) -> None:
    """Each worker's readiness, asked inside its own container, includes its space's folder
    of the configuration. A worker whose folder is empty reports itself as not ready, which
    is how a wrong path in `AF_CONFIG_DIR_HOST` shows itself."""
    ask = (
        "import json, urllib.request as u;"
        "print(json.dumps(json.load(u.urlopen('http://127.0.0.1:8081/readyz', timeout=5))))"
    )
    # The service name is made from the enum, not from anything a caller supplies.
    answered = subprocess.run(  # noqa: S603
        ["docker", "compose", "exec", "-T", f"worker-{space.value}", "python", "-c", ask],  # noqa: S607
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    ready = json.loads(answered.stdout)
    assert ready["status"] == "ready"
    assert ready["checks"]["configuration"] == "ok"
    assert set(ready["checks"]) == {"database", "temporal", "worker", "configuration"}


@pytest.mark.parametrize("space", list(Space))
def test_each_worker_starts_with_its_mail_tools(space: Space) -> None:
    """A worker checks its mail server against the tools this repository defines before it
    takes any work, and says at its start which tools it runs."""
    logs = subprocess.run(  # noqa: S603
        ["docker", "compose", "logs", "--no-log-prefix", f"worker-{space.value}"],  # noqa: S607
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    starts = [json.loads(line) for line in logs.stdout.splitlines() if '"worker_starting"' in line]
    assert starts, "the worker never said that it started"
    assert starts[-1]["tools"] == [
        "mail.apply_labels",
        "mail.archive",
        "mail.create_draft",
        "mail.get_message",
        "mail.list_labels",
        "mail.mark_read",
        "mail.search",
    ]


def test_the_read_check_runs_inside_a_workers_container() -> None:
    """The check the owner runs on a real mailbox (docs/MAIL_TOOLS.md). Here the mailbox of
    the example configuration has no access and no copy: the search finds nothing, and the
    labels cannot be asked for. That takes the image, the worker's settings, its database
    role and its mail server, all for real."""
    if _env_value("AF_GOOGLE_CLIENT_ID_PERSONAL"):
        pytest.skip("a Google client is configured; this test checks the stack without one")
    probe = ["python", "-m", "apps.worker.mail_probe", "personal_gmail", "--count", "2"]
    checked = subprocess.run(  # noqa: S603
        ["docker", "compose", "exec", "-T", "worker-personal", *probe],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    lines = checked.stdout.splitlines()
    assert checked.returncode == 1, checked.stderr
    assert lines[0].startswith("mail.search: ")
    assert lines[-1].startswith("mail.list_labels: the mailbox is not connected")
    # Asked to try the changes, it finds no message sent for that, and changes nothing.
    tried = subprocess.run(  # noqa: S603
        ["docker", "compose", "exec", "-T", "worker-personal", *probe[:4], "--change"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert tried.returncode == 1, tried.stderr
    assert tried.stdout.splitlines()[0].startswith('no message with the subject "agent-factory')
    # And the same when it is asked to write a draft.
    drafted = subprocess.run(  # noqa: S603
        ["docker", "compose", "exec", "-T", "worker-personal", *probe[:4], "--draft"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert drafted.returncode == 1, drafted.stderr
    assert drafted.stdout.splitlines()[0].startswith('no message with the subject "agent-factory')


def test_the_personal_worker_can_write_a_report_and_only_there() -> None:
    """The report of the job applications (docs/JOB_TRACKER.md). The worker's own
    filesystem is read-only, and the folder of the reports is the one place the user it
    runs as can write a file."""
    tried = subprocess.run(
        [  # noqa: S607
            "docker",
            "compose",
            "exec",
            "-T",
            "worker-personal",
            "python",
            "-c",
            "import os, pathlib\n"
            "folder = pathlib.Path(os.environ['AF_REPORTS_DIR'])\n"
            "(folder / 'probe.tmp').write_bytes(b'x')\n"
            "(folder / 'probe.tmp').unlink()\n"
            "try:\n"
            "    pathlib.Path('/probe.tmp').write_bytes(b'x')\n"
            "except OSError:\n"
            "    print('written into', folder)\n",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert tried.stdout.strip() == "written into /reports", tried.stderr
    # The other space's worker was given no such folder.
    other = subprocess.run(
        ["docker", "compose", "exec", "-T", "worker-synaption", "printenv", "AF_REPORTS_DIR"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (other.returncode, other.stdout) == (1, "")


async def test_the_report_of_the_job_applications_is_asked_of_the_personal_worker() -> None:
    """The example configuration has the tracker switched off, so nothing is written."""
    async with _owner(Space.PERSONAL) as owner:
        owner.timeout = httpx.Timeout(60)
        answer = await owner.post("/jobs/export")
        assert (answer.status_code, answer.json()) == (200, {"outcome": "off", "applications": 0})
    async with _owner(Space.SYNAPTION) as owner:
        assert (await owner.post("/jobs/export")).status_code == 404


def test_the_retention_job_has_swept_and_its_role_can_do_nothing_else() -> None:
    """docs/RETENTION.md. The job sweeps when it starts, as its own role, in the built
    stack: the role logs in, may call the function, and the function runs."""
    logs = subprocess.run(
        ["docker", "compose", "logs", "--no-log-prefix", "retention"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    swept = [json.loads(line) for line in logs.splitlines() if '"retention_swept"' in line]
    assert swept, logs[-2000:]
    assert set(swept[0]["cleared"]) == {
        "message_content",
        "tasks.input",
        "runs.result",
        "tool_effects.output",
        "approvals.payload",
        "memory_episodes",
        "memory_items",
        "mailbox_auth_flows",
    }
    assert '"retention_failed"' not in logs
    # From inside its own container, with its own password, it can read no table.
    tried = subprocess.run(
        [  # noqa: S607
            "docker",
            "compose",
            "exec",
            "-T",
            "retention",
            "python",
            "-c",
            "import asyncio, os, asyncpg\n"
            "async def main():\n"
            "    conn = await asyncpg.connect(os.environ['AF_RETENTION_DATABASE_URL'])\n"
            "    try:\n"
            "        await conn.fetch('SELECT input FROM tasks')\n"
            "    except asyncpg.InsufficientPrivilegeError:\n"
            "        print('denied')\n"
            "asyncio.run(main())\n",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert tried.stdout.strip() == "denied", tried.stderr


def test_a_backup_is_made_and_restored_into_a_scratch_database(tmp_path: Path) -> None:
    """docs/BACKUP.md, against the built stack with real Docker: the dump leaves the
    Postgres container, is sealed by the app's image with no network, and the drill
    restores it into a scratch database and checks it against the running one."""
    env = os.environ | {"AF_BACKUP_DIR_HOST": str(tmp_path)}

    def script(*arguments: str, **changes: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            ["bash", "scripts/backup.sh", *arguments],  # noqa: S607
            cwd=ROOT,
            env=env | changes,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    made = script("run")
    assert made.returncode == 0, made.stderr
    config, dump = sorted(path.name for path in tmp_path.iterdir() if path.suffix == ".afbk")
    assert (config.endswith("-config.afbk"), dump.endswith("-db.afbk")) == (True, True)
    for name in (config, dump):
        data = (tmp_path / name).read_bytes()
        assert data.startswith(b"AFBK1\n")
        assert b"PGDMP" not in data
        assert b"AF_KEK_PERSONAL" not in data

    drilled = script("drill")
    assert drilled.returncode == 0, drilled.stdout + drilled.stderr
    assert drilled.stdout.rstrip().endswith("drill passed")
    assert "drill: rows restored" in drilled.stdout

    # The backup wrote down where each audit log ends, and the logs still hold that.
    anchors = (tmp_path / "audit-anchors.log").read_text().splitlines()
    assert [line.split()[1] for line in anchors] == ["personal", "synaption"]
    held = script("anchors")
    assert held.returncode == 0, held.stderr
    assert "anchors: 2 written down" in held.stdout

    # Another passphrase opens nothing, and the drill stops before it restores anything.
    wrong = script("drill", AF_BACKUP_PASSWORD="another passphrase, long enough")
    assert wrong.returncode == 1
    assert "refused: wrong passphrase, or the file was changed" in wrong.stderr
    databases = 'psql -X -At -U "$POSTGRES_USER" -d postgres -c "SELECT datname FROM pg_database"'
    listed = subprocess.run(  # noqa: S603
        ["docker", "compose", "exec", "-T", "postgres", "sh", "-c", databases],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "agent_factory" in listed.stdout
    assert "af_restore_drill" not in listed.stdout


async def test_the_owner_has_each_audit_log_recomputed() -> None:
    for space in Space:
        async with _owner(space) as owner:
            owner.timeout = httpx.Timeout(60)
            answer = (await owner.get("/audit/verify")).json()
        assert (answer["valid"], answer["first_invalid_seq"]) == (True, None)
        assert answer["entries"] == answer["head_seq"]
        assert len(answer["head_hash"]) == 64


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
    assert sorted(apps) == [
        "db-migrate",
        "gateway",
        "retention",
        "worker-personal",
        "worker-synaption",
    ]
    leaks = [name for name in apps if secret in json.dumps(services[name])]
    assert leaks == []

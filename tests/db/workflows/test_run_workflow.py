"""One task as a durable workflow (ADR 0001): the state machine of `core.runtime` driven by
Temporal, with every step written to the database."""

import uuid
from typing import Any

from temporalio.worker import Replayer

from apps.worker.worker import DATA_CONVERTER, workflow_runner
from apps.worker.workflows import AgentRunWorkflow
from core.audit.chain import verify_chain
from core.domain.task import RunStatus
from core.llm.provider import LLMError
from core.orchestration.brief import TaskBrief
from core.runtime.ports import ToolUnavailableError
from db.audit import load_chain
from tests.db.workflows.conftest import EMAIL, LEAD, Harness, output
from tests.unit.runtime_fakes import PURGE, call, delegate, final, reply, search


async def _run_row(harness: Harness, task_id: uuid.UUID) -> Any:
    return await harness.row(
        "SELECT id, status, tainted, transition_seq, result, finished_at FROM runs"
        " WHERE task_id = $1",
        task_id,
    )


async def test_a_task_runs_to_its_answer_and_every_step_is_recorded(harness: Harness) -> None:
    harness.llm.script(EMAIL, reply(call("c1", "tracker.get_status")), final())
    harness.tools.answer("tracker.get_status", output("3 applications"))
    request, result = await harness.run()
    assert result.status is RunStatus.DONE
    assert result.output == {"category": "finance", "priority": 2}
    assert (result.usage.llm_calls, result.usage.tool_calls) == (2, 1)

    task = await harness.row("SELECT status, origin FROM tasks WHERE id = $1", request.task_id)
    assert (task["status"], task["origin"]) == ("succeeded", "api")
    run = await _run_row(harness, request.task_id)
    assert (run["status"], run["tainted"]) == ("done", False)
    assert run["finished_at"] is not None
    assert '"priority": 2' in run["result"]
    # start, tool call, model call, finish: one recorded transition each.
    assert run["transition_seq"] == 4

    steps = await harness.conn.fetch(
        "SELECT step_no, kind, name, model, prompt_version, input_tokens, cost_usd FROM steps"
        " WHERE run_id = $1 ORDER BY step_no",
        run["id"],
    )
    assert [(s["step_no"], s["kind"], s["name"]) for s in steps] == [
        (0, "llm", "act"),
        (1, "tool", "tracker.get_status"),
        (2, "llm", "act"),
    ]
    assert steps[0]["model"] == EMAIL.model
    assert steps[0]["prompt_version"] == EMAIL.version
    assert sum(s["cost_usd"] for s in steps) == result.usage.cost_usd

    events = await harness.events(request.task_id)
    assert [kind for kind, _ in events] == [
        "task_created",
        "context_assembled",
        "llm_call",
        "policy_decision",
        "tool_call",
        "llm_call",
        "budget_usage",
        "result",
    ]
    assert events[0][1]["agent_id"] == "email.personal"
    assert events[-1][1]["status"] == "done"
    async with harness.engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        chain, head = await load_chain(conn, harness.space)
    assert verify_chain(harness.space, chain, head).valid


async def test_the_tool_runs_once_with_the_arguments_the_model_gave(harness: Harness) -> None:
    harness.llm.script(EMAIL, reply(search("c1")), final())
    harness.tools.answer("mail.search", output("one message"))
    request, result = await harness.run()
    assert result.status is RunStatus.DONE
    (command,) = harness.tools.commands
    assert command.arguments == {"mailbox_id": "personal_gmail", "query": "invoice", "limit": 10}
    run = await _run_row(harness, request.task_id)
    assert command.idempotency_key == f"{run['id']}:1:mail.search"
    effect = await harness.row(
        "SELECT status, output, untrusted FROM tool_effects WHERE run_id = $1", run["id"]
    )
    assert (effect["status"], effect["output"]) == ("finished", "one message")
    # The model was shown the result fenced as untrusted text.
    last = harness.llm.of(EMAIL)[-1].messages[-1].parts[-1]
    assert '<untrusted_data source="mail.search" id="' in last.content  # type: ignore[union-attr]


async def test_reading_untrusted_text_taints_the_run_in_the_database_at_once(
    harness: Harness,
) -> None:
    """The taint is written with the transition that brought it, before the next command is
    carried out, so the next tool call is decided against it."""
    harness.llm.script(EMAIL, reply(search("c1")), reply(call("c2", "tracker.get_status")), final())
    harness.tools.answer("mail.search", output("an email body"))
    harness.tools.answer("tracker.get_status", output("3 applications"))
    request = harness.request()
    handle = await harness.start(request)
    # The second tool call exists only after the first result was recorded.
    await harness.until(
        "SELECT 1 FROM tool_effects e JOIN runs r ON r.id = e.run_id"
        " WHERE r.task_id = $1 AND e.tool = 'tracker.get_status'",
        request.task_id,
    )
    tainted_then = await harness.conn.fetchval(
        "SELECT tainted FROM runs WHERE task_id = $1", request.task_id
    )
    result = await handle.result()
    assert tainted_then is True
    assert result.tainted is True
    run = await _run_row(harness, request.task_id)
    assert run["tainted"] is True
    episode = await harness.row("SELECT trust FROM memory_episodes WHERE run_id = $1", run["id"])
    assert episode["trust"] == "untrusted"


async def test_a_clean_run_leaves_a_trusted_episode_under_its_topic(harness: Harness) -> None:
    harness.llm.script(EMAIL, final())
    brief = TaskBrief(objective="Summarise the week.", topic="weekly-summary")
    request, result = await harness.run(brief=brief)
    assert result.tainted is False
    run = await _run_row(harness, request.task_id)
    episode = await harness.row(
        "SELECT trust, topic, summary FROM memory_episodes WHERE run_id = $1", run["id"]
    )
    assert (episode["trust"], episode["topic"]) == ("trusted", "weekly-summary")
    assert episode["summary"].startswith("Task: Summarise the week.\nOutcome: done\nAnswer: ")
    # The next run on the same topic is shown that episode.
    harness.llm.script(EMAIL, final())
    await harness.run(brief=brief)
    assert "Earlier related tasks:" in harness.llm.of(EMAIL)[-1].messages[0].parts[0].text  # type: ignore[union-attr]


async def test_a_model_error_that_a_retry_can_fix_is_retried(harness: Harness) -> None:
    harness.llm.script(EMAIL, LLMError("overloaded", retryable=True), final())
    _, result = await harness.run()
    assert result.status is RunStatus.DONE
    assert len(harness.llm.of(EMAIL)) == 2
    assert result.usage.llm_calls == 1


async def test_a_model_error_no_retry_can_fix_fails_the_run_with_its_kind(
    harness: Harness,
) -> None:
    harness.llm.script(EMAIL, LLMError("unauthorized", retryable=False), final())
    request, result = await harness.run()
    assert (result.status, result.reason) == (RunStatus.FAILED, "llm_unauthorized")
    assert len(harness.llm.of(EMAIL)) == 1
    task = await harness.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "failed"
    events = await harness.events(request.task_id)
    assert events[-1][1] == events[-1][1] | {"status": "failed", "reason": "llm_unauthorized"}


async def test_a_tool_that_cannot_be_reached_is_tried_again_then_reported(
    harness: Harness,
) -> None:
    harness.llm.script(EMAIL, reply(call("c1", "tracker.get_status")), final())
    harness.tools.answer("tracker.get_status", ToolUnavailableError("down"))
    _, result = await harness.run()
    assert result.status is RunStatus.DONE
    assert len(harness.tools.commands) == 3
    told = harness.llm.of(EMAIL)[-1].messages[-1].parts[-1]
    assert '"type":"unavailable"' in told.content  # type: ignore[union-attr]


async def test_a_run_over_budget_ends_as_budget_exceeded(harness: Harness) -> None:
    harness.llm.script(EMAIL, *(reply(call(f"c{n}", "tracker.get_status")) for n in range(5)))
    harness.tools.answer("tracker.get_status", output("ok"))
    budget = harness.request().budget.model_copy(update={"max_steps": 3})
    request, result = await harness.run(budget=budget)
    assert result.status is RunStatus.BUDGET_EXCEEDED
    assert result.exceeded is not None
    assert result.exceeded.kind.value == "steps"
    task = await harness.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "budget_exceeded"


async def test_a_recorded_run_replays_against_the_current_code(harness: Harness) -> None:
    """ADR 0001: after a restart Temporal replays a run from its history, and the workflow
    code must reach the same commands. This run has a delegation, a tool call and an
    approval in it."""
    harness.llm.script(LEAD, reply(delegate("d1", "email.personal")), final())
    # The approval comes first: once the search has tainted the run, no irreversible tool
    # may be asked for at all.
    harness.llm.script(EMAIL, reply(call("c1", PURGE.name)), reply(search("c2")), final())
    harness.tools.answer("mail.search", output("one message"))
    harness.tools.answer(PURGE.name, output("purged"))
    request = harness.request(LEAD)
    handle = await harness.start(request)
    child = await harness.until("SELECT id FROM tasks WHERE parent_task_id = $1", request.task_id)
    approval_id = await harness.pending_approval(child["id"])
    await harness.decide(child["id"], approval_id, approved=True)
    result = await handle.result()
    assert result.status is RunStatus.DONE
    replayer = Replayer(
        workflows=[AgentRunWorkflow],
        workflow_runner=workflow_runner(),
        data_converter=DATA_CONVERTER,
    )
    for workflow_id in (str(request.task_id), str(child["id"])):
        history = await harness.client.get_workflow_handle(workflow_id).fetch_history()
        await replayer.replay_workflow(history)


async def test_a_task_that_cannot_begin_ends_as_failed_with_its_reason(harness: Harness) -> None:
    (harness.config_dir / "spaces" / "personal" / "prompts" / "email.md").unlink()
    request, result = await harness.run()
    assert (result.status, result.reason) == (RunStatus.FAILED, "config_error")
    assert harness.llm.requests == []
    task = await harness.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "failed"
    run = await _run_row(harness, request.task_id)
    assert (run["status"], run["transition_seq"]) == ("failed", 1)


async def test_a_model_request_too_big_for_one_payload_is_not_sent(harness: Harness) -> None:
    """Temporal refuses large payloads. The run ends with a reason instead of getting stuck
    on a request it can never schedule."""
    object.__setattr__(harness.catalog, "max_request_bytes", 3000)
    harness.llm.script(EMAIL, reply(call("c1", "tracker.get_status")), final())
    harness.tools.answer("tracker.get_status", output("x" * 2000))
    request, result = await harness.run()
    assert (result.status, result.reason) == (RunStatus.FAILED, "llm_request_too_large")
    # The first request fitted; the second, with the tool's output in it, did not.
    assert len(harness.llm.of(EMAIL)) == 1
    task = await harness.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "failed"

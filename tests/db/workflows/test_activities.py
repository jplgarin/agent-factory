"""The activities called directly, the way Temporal calls them again after a failure
(ADR 0001): nothing is done twice, and an activity checks for itself what it is asked to do.
"""

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from temporalio.exceptions import ApplicationError

from apps.worker.activities import OUTCOME_UNKNOWN, episode_summary
from apps.worker.messages import (
    BeginRun,
    ExpireApproval,
    LLMCall,
    OpenApproval,
    RecordTransition,
    RunPlan,
    RunRequest,
    ToolCall,
)
from core.audit.chain import AuditEventDraft, AuditEventType
from core.context.builder import BlockKind
from core.domain.agent import AgentSpec, OwnerData
from core.domain.approval import ApprovalStatus
from core.domain.space import Space
from core.domain.task import RunStatus
from core.domain.tool import ToolRisk
from core.llm.models import LLMRequest, Message
from core.llm.pricing import PriceTable
from core.llm.provider import LLMError
from core.memory.embedding import FakeEmbeddingProvider
from core.memory.models import MemoryDraft, MemoryKind, MemorySource, SourceKind, Trust
from core.memory.service import MemoryWriter
from core.orchestration.brief import TaskBrief
from core.orchestration.registry import AgentRegistry
from core.runtime.budget import RunUsage
from core.runtime.ports import ToolUnavailableError
from core.runtime.state import CallTool, LLMPurpose, RequestApproval, RunResult
from core.tools.registry import ToolRegistry
from db.memory import EpisodicMemoryStore, SemanticMemoryStore
from tests.db.workflows.conftest import BUDGET, EMAIL, LEAD, RESEARCH, Bench, output
from tests.unit.runtime_fakes import PURGE, final

NOW = datetime.now(UTC)
SEND = {"mailbox_id": "personal_gmail", "to": ["a@example.com"], "body": "hello"}


async def begun(
    bench: Bench, agent: AgentSpec = EMAIL, **overrides: Any
) -> tuple[RunRequest, uuid.UUID, RunPlan]:
    request = bench.request(agent, **overrides)
    run_id = uuid.uuid4()
    plan = await bench.activities.begin_run(
        BeginRun(request=request, run_id=run_id, started_at=NOW)
    )
    return request, run_id, plan


def command(run_id: uuid.UUID, tool: str = "tracker.get_status", **more: Any) -> CallTool:
    data: dict[str, Any] = {
        "space": Space.PERSONAL,
        "run_id": run_id,
        "step_no": 1,
        "call_id": "c1",
        "tool": tool,
        "arguments": {},
        "timeout_s": 10,
    }
    data |= more
    data.setdefault("idempotency_key", f"{run_id}:{data['step_no']}:{tool}")
    return CallTool.model_validate(data)


def _swap(bench: Bench, **fields: Any) -> None:
    """Replace parts of the bench's catalog, which is frozen for everything but a test."""
    for name, value in fields.items():
        object.__setattr__(bench.catalog, name, value)


def _fatal(error: pytest.ExceptionInfo[ApplicationError], kind: str) -> bool:
    return error.value.type == kind and error.value.non_retryable


# Beginning a run


async def test_beginning_a_run_gives_the_plan_it_is_carried_out_with(bench: Bench) -> None:
    request, run_id, plan = await begun(bench)
    assert plan.refused is None
    assert plan.agent is not None
    assert plan.agent.id == "email.personal"
    assert plan.agent.permissions["mailboxes"] == ("personal_gmail", "personal_icloud")
    assert plan.prices is not None
    assert list(plan.prices.prices) == [EMAIL.model]
    assert plan.context is not None
    assert plan.context.sources["system_prompt"].path == "spaces/personal/prompts/email.md"
    offered = [tool.name for tool in plan.context.tools]
    assert "mail.search" in offered
    # A tool of the other space's registry is not offered, declared or not.
    assert "calendar.list_events" not in offered
    kinds = [kind for kind, _ in await bench.events(request.task_id)]
    assert kinds == ["task_created", "context_assembled"]
    task = await bench.row("SELECT status, input FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "running"
    assert "Triage the newest message." in task["input"]
    assert await bench.conn.fetchval("SELECT status FROM runs WHERE id = $1", run_id) == "running"


async def test_a_run_never_gets_more_than_its_agents_own_budget(bench: Bench) -> None:
    generous = BUDGET.model_copy(update={"max_steps": 1000, "timeout_s": 60})
    _, _, plan = await begun(bench, budget=generous)
    assert plan.budget is not None
    assert plan.budget.max_steps == EMAIL.budgets.max_steps
    assert plan.budget.timeout_s == 60


async def test_beginning_the_same_run_twice_stores_it_once(bench: Bench) -> None:
    request = bench.request()
    call = BeginRun(request=request, run_id=uuid.uuid4(), started_at=NOW)
    first = await bench.activities.begin_run(call)
    again = await bench.activities.begin_run(call)
    assert again.context == first.context
    assert (
        await bench.conn.fetchval("SELECT count(*) FROM runs WHERE task_id = $1", request.task_id)
        == 1
    )
    kinds = [kind for kind, _ in await bench.events(request.task_id)]
    # The task is created once. Each assembly of the context is on record.
    assert kinds == ["task_created", "context_assembled", "context_assembled"]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"agent_id": "tracker.personal"}, "unknown_agent"),
        ("missing_prompt", "config_error"),
        ("broken_profile", "config_error"),
        ("unknown_output", "unknown_output_model"),
        ("unknown_price", "unknown_model_price"),
        ({"brief": TaskBrief(objective="   ")}, "context_error"),
    ],
)
async def test_a_run_that_cannot_begin_is_recorded_as_failed_with_its_reason(
    bench: Bench, change: Any, reason: str
) -> None:
    overrides: dict[str, Any] = change if isinstance(change, dict) else {}
    folder = bench.config_dir / "spaces" / "personal"
    if change == "missing_prompt":
        (folder / "prompts" / "email.md").unlink()
    elif change == "broken_profile":
        (folder / "profile.yaml").write_text("name: [not, a, name]\n")
    elif change == "unknown_output":
        _swap(bench, outputs={})
    elif change == "unknown_price":
        _swap(bench, prices=PriceTable(prices={}))
    request, run_id, plan = await begun(bench, **overrides)
    assert (plan.refused, plan.context, plan.agent) == (reason, None, None)
    run = await bench.row("SELECT status, result, transition_seq FROM runs WHERE id = $1", run_id)
    assert (run["status"], run["transition_seq"]) == ("failed", 1)
    assert f'"reason": "{reason}"' in run["result"]
    task = await bench.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "failed"
    events = await bench.events(request.task_id)
    assert events[-1] == ("result", {"status": "failed", "reason": reason, "tainted": False})
    # Refusing twice, as a retry would, records it once.
    await bench.activities.begin_run(BeginRun(request=request, run_id=run_id, started_at=NOW))
    assert [kind for kind, _ in await bench.events(request.task_id)].count("result") == 1


async def test_a_request_for_the_other_space_is_refused_for_good(bench: Bench) -> None:
    foreign = RunRequest.model_validate(
        bench.request().model_dump() | {"space": Space.SYNAPTION, "agent_id": "email.synaption"}
    )
    with pytest.raises(ApplicationError) as error:
        await bench.activities.begin_run(
            BeginRun(request=foreign, run_id=uuid.uuid4(), started_at=NOW)
        )
    assert _fatal(error, "wrong_space")


async def test_a_request_that_names_an_agent_of_the_other_space_is_refused_for_good(
    bench: Bench,
) -> None:
    with pytest.raises(ApplicationError) as error:
        await begun(bench, agent_id="email.synaption")
    assert _fatal(error, "invalid_request")


async def test_a_task_cannot_be_begun_for_another_agent_than_it_was_made_for(bench: Bench) -> None:
    request, _, _ = await begun(bench)
    other = request.model_copy(update={"agent_id": "researcher.personal"})
    with pytest.raises(ApplicationError) as error:
        await bench.activities.begin_run(
            BeginRun(request=other, run_id=uuid.uuid4(), started_at=NOW)
        )
    assert _fatal(error, "task_mismatch")


async def _remember(bench: Bench, content: str, trust: Trust) -> None:
    kind = SourceKind.EMAIL if trust is Trust.UNTRUSTED else SourceKind.OWNER
    async with bench.engine.begin() as conn:
        writer = MemoryWriter(
            bench.space,
            items=SemanticMemoryStore(conn),
            episodes=EpisodicMemoryStore(conn),
            embedder=FakeEmbeddingProvider(),
        )
        await writer.write_item(
            MemoryDraft(
                space=bench.space,
                kind=MemoryKind.FACT,
                content=content,
                source=MemorySource(kind=kind, ref="test"),
                created_by_agent="email.personal",
                confidence=0.9,
                trust=trust,
            ),
            tainted=trust is Trust.UNTRUSTED,
            now=NOW,
        )


async def test_a_clean_run_is_not_shown_untrusted_memory_and_a_tainted_one_is(
    bench: Bench,
) -> None:
    """Reading untrusted memory would taint a clean run. A run that starts tainted loses
    nothing by reading it (PLAN G7)."""
    marker = uuid.uuid4().hex
    await _remember(bench, f"zebra {marker} owner said the invoice is paid", Trust.TRUSTED)
    await _remember(bench, f"zebra {marker} an email claims the invoice is unpaid", Trust.UNTRUSTED)
    brief = TaskBrief(objective=f"zebra {marker} invoice")
    _, _, clean = await begun(bench, brief=brief)
    assert clean.context is not None
    memory = clean.context.block(BlockKind.MEMORY).text
    assert "owner said the invoice is paid" in memory
    assert "unpaid" not in memory
    assert clean.context.contains_untrusted is False
    _, _, tainted = await begun(bench, brief=brief, tainted_brief=True)
    assert tainted.context is not None
    assert "unpaid" in tainted.context.block(BlockKind.MEMORY).text
    assert tainted.context.contains_untrusted is True


async def test_an_agent_shown_only_the_owners_name_is_given_nothing_else_about_him(
    bench: Bench,
) -> None:
    """The writer of a reply is such an agent (agents/email_writer/spec.yaml). Whatever a
    message gets out of it, the profile's facts and the space's memory are not in it."""
    marker = uuid.uuid4().hex
    folder = bench.config_dir / "spaces" / bench.space.value
    (folder / "profile.yaml").write_text(
        "name: Alex Example\nrole: Founder of Example Works\nlanguages: [en]\n"
        "timezone: Europe/Madrid\nfacts:\n  - Lives on Calle de Ejemplo in Madrid.\n"
    )
    await _remember(bench, f"zebra {marker} the owner banks with Example Bank", Trust.TRUSTED)
    await _remember(bench, f"zebra {marker} an email said he moved", Trust.UNTRUSTED)
    brief = TaskBrief(objective=f"zebra {marker} bank", topic="mail")
    whole = _text(await begun(bench, brief=brief, tainted_brief=True))
    assert "Founder of Example Works" in whole
    assert "Calle de Ejemplo" in whole
    assert "Example Bank" in whole

    quiet = AgentSpec.model_validate(EMAIL.model_dump() | {"owner_data": OwnerData.NAME})
    _swap(bench, agents=AgentRegistry(bench.space, (quiet,), {}))
    request, run_id, plan = await begun(bench, brief=brief, tainted_brief=True)
    shown = _text((request, run_id, plan))
    assert "Name: Alex Example" in shown
    assert "Timezone: Europe/Madrid" in shown
    for private in ("Founder", "Example Works", "Calle", "Example Bank", "he moved"):
        assert private not in shown
    assert plan.context is not None
    assert (plan.context.memories, plan.context.episodes) == ((), ())
    event = await bench.row(
        "SELECT payload::jsonb ->> 'owner_data' AS owner_data FROM audit_events"
        " WHERE run_id = $1 AND event_type = 'context_assembled'",
        run_id,
    )
    assert event["owner_data"] == "name"


def _text(begun_run: tuple[RunRequest, uuid.UUID, RunPlan]) -> str:
    context = begun_run[2].context
    assert context is not None
    return "\n".join(block.text for block in context.blocks)


# Recording transitions


def _record(request: RunRequest, run_id: uuid.UUID, seq: int, **more: Any) -> RecordTransition:
    draft = AuditEventDraft(
        space=request.space,
        event_type=AuditEventType.LLM_CALL,
        actor=request.agent_id,
        task_id=request.task_id,
        run_id=run_id,
        payload={"step_no": seq},
    )
    data: dict[str, Any] = {
        "space": request.space,
        "task_id": request.task_id,
        "run_id": run_id,
        "agent_id": request.agent_id,
        "seq": seq,
        "audit": (draft, draft),
        "tainted": False,
        "at": NOW,
    }
    return RecordTransition.model_validate(data | more)


async def test_a_transition_recorded_twice_is_written_once(bench: Bench) -> None:
    request, run_id, _ = await begun(bench)
    record = _record(request, run_id, 1, tainted=True, waiting_approval=True)
    await bench.activities.record_transition(record)
    await bench.activities.record_transition(record)
    events = [kind for kind, _ in await bench.events_of_run(run_id)]
    assert events.count("llm_call") == 2
    run = await bench.row("SELECT tainted, transition_seq FROM runs WHERE id = $1", run_id)
    assert (run["tainted"], run["transition_seq"]) == (True, 1)
    task = await bench.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "waiting_approval"
    await bench.activities.record_transition(_record(request, run_id, 2))
    task = await bench.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "running"


async def test_the_last_transition_finishes_the_run_and_leaves_its_episode(bench: Bench) -> None:
    request, run_id, _ = await begun(bench)
    result = RunResult(
        status=RunStatus.ESCALATED,
        reason="model_escalated",
        detail="needs the owner",
        usage=RunUsage(llm_calls=1),
        tainted=True,
    )
    last = _record(request, run_id, 1, tainted=True, result=result, objective="Do the thing.")
    await bench.activities.record_transition(last)
    await bench.activities.record_transition(last)
    run = await bench.row("SELECT status, finished_at FROM runs WHERE id = $1", run_id)
    assert (run["status"], run["finished_at"]) == ("escalated", NOW)
    task = await bench.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "escalated"
    episodes = await bench.conn.fetch(
        "SELECT trust, summary FROM memory_episodes WHERE run_id = $1", run_id
    )
    assert [(e["trust"], e["summary"]) for e in episodes] == [
        ("untrusted", "Task: Do the thing.\nOutcome: escalated (model_escalated)")
    ]


async def test_recording_a_transition_says_whether_the_agent_is_paused(bench: Bench) -> None:
    request, run_id, _ = await begun(bench)
    first = _record(request, run_id, 1)
    assert (await bench.activities.record_transition(first)).paused is False
    await bench.pause("researcher.personal")
    assert (await bench.activities.record_transition(_record(request, run_id, 2))).paused is False
    await bench.pause("email.personal")
    assert (await bench.activities.record_transition(_record(request, run_id, 3))).paused is True
    # A transition recorded before says so too: the workflow may be asking a second time.
    assert (await bench.activities.record_transition(first)).paused is True
    await bench.pause("email.personal", paused=False)
    assert (await bench.activities.record_transition(_record(request, run_id, 4))).paused is False
    await bench.pause()
    assert (await bench.activities.record_transition(_record(request, run_id, 5))).paused is True
    await bench.pause(paused=False)
    assert (await bench.activities.record_transition(_record(request, run_id, 6))).paused is False
    assert await bench.conn.fetchval("SELECT transition_seq FROM runs WHERE id = $1", run_id) == 6


async def test_the_end_of_a_run_is_recorded_whatever_is_paused(bench: Bench) -> None:
    request, run_id, _ = await begun(bench)
    await bench.pause()
    result = RunResult(status=RunStatus.ESCALATED, reason="paused", usage=RunUsage(), tainted=False)
    last = _record(request, run_id, 1, result=result, objective="Do the thing.")
    # Nothing follows the end of a run, so there is nothing left to stop.
    assert (await bench.activities.record_transition(last)).paused is False
    assert (await bench.activities.record_transition(last)).paused is False
    task = await bench.row("SELECT status FROM tasks WHERE id = $1", request.task_id)
    assert task["status"] == "escalated"


@pytest.mark.parametrize("scope", ["email.personal", None])
async def test_a_paused_agent_begins_no_run(bench: Bench, scope: str | None) -> None:
    await bench.pause(scope)
    request, run_id, plan = await begun(bench)
    assert (plan.refused, plan.agent, plan.context) == ("agent_paused", None, None)
    run = await bench.row("SELECT status, result FROM runs WHERE id = $1", run_id)
    assert run["status"] == "failed"
    assert RunResult.model_validate_json(run["result"]).reason == "agent_paused"
    kinds = [kind for kind, _ in await bench.events(request.task_id)]
    # Its context was never assembled: nothing of the space was read for it.
    assert kinds == ["task_created", "result"]
    # Another agent of the space is stopped only by a pause of the whole space.
    _, _, other = await begun(bench, RESEARCH)
    assert other.refused == (None if scope else "agent_paused")
    await bench.pause(scope, paused=False)
    _, _, again = await begun(bench)
    assert again.refused is None


@pytest.mark.parametrize("seq", [3, 7])
async def test_a_transition_out_of_order_is_refused_for_good(bench: Bench, seq: int) -> None:
    request, run_id, _ = await begun(bench)
    await bench.activities.record_transition(_record(request, run_id, 1))
    with pytest.raises(ApplicationError) as error:
        await bench.activities.record_transition(_record(request, run_id, seq))
    assert _fatal(error, "record_out_of_order")
    assert await bench.conn.fetchval("SELECT transition_seq FROM runs WHERE id = $1", run_id) == 1


async def test_audit_events_of_another_run_are_refused(bench: Bench) -> None:
    request, run_id, _ = await begun(bench)
    _, other_run, _ = await begun(bench)
    foreign = _record(request, other_run, 1).audit
    with pytest.raises(ApplicationError) as error:
        await bench.activities.record_transition(_record(request, run_id, 1, audit=foreign))
    assert _fatal(error, "foreign_audit_event")
    assert await bench.events_of_run(run_id) == [
        event for event in await bench.events_of_run(run_id) if event[0] == "context_assembled"
    ]


def test_the_summary_of_an_episode_names_the_task_and_its_outcome() -> None:
    done = RunResult(
        status=RunStatus.DONE, output={"answer": "x" * 3000}, usage=RunUsage(), tainted=False
    )
    summary = episode_summary("o" * 5000, done)
    assert len(summary) < 2000
    assert summary.startswith("Task: " + "o" * 600 + "\nOutcome: done\nAnswer: ")


# Tool calls: the journal


async def test_a_tool_call_repeated_after_it_answered_returns_the_stored_answer(
    bench: Bench,
) -> None:
    _, run_id, _ = await begun(bench)
    bench.tools.answer("tracker.get_status", output("3 applications"))
    call = ToolCall(command=command(run_id), agent_id="email.personal")
    first = await bench.activities.call_tool(call)
    bench.tools.answer("tracker.get_status", output("something else"))
    again = await bench.activities.call_tool(call)
    assert again == first
    assert first.output == "3 applications"
    assert len(bench.tools.commands) == 1
    steps = await bench.conn.fetch("SELECT kind, name FROM steps WHERE run_id = $1", run_id)
    assert [(s["kind"], s["name"]) for s in steps] == [("tool", "tracker.get_status")]


async def _interrupted(bench: Bench, run_id: uuid.UUID, tool: str, **more: Any) -> ToolCall:
    """A call whose first attempt wrote its intent and then died."""
    call = ToolCall(command=command(run_id, tool, **more), agent_id="email.personal")
    bench.tools.answer(tool, ToolUnavailableError("the worker died"))
    with pytest.raises(ApplicationError) as error:
        await bench.activities.call_tool(call)
    assert error.value.type == "unavailable"
    assert not error.value.non_retryable
    return call


async def test_an_interrupted_call_of_a_repeatable_tool_is_run_again(bench: Bench) -> None:
    _, run_id, _ = await begun(bench)
    call = await _interrupted(bench, run_id, "tracker.get_status")
    bench.tools.answer("tracker.get_status", output("3 applications"))
    result = await bench.activities.call_tool(call)
    assert (result.output, result.is_error) == ("3 applications", False)
    assert len(bench.tools.commands) == 2


async def test_an_interrupted_call_of_a_tool_that_must_not_repeat_is_not_run_again(
    bench: Bench,
) -> None:
    """The tool is marked here as one that must not be repeated. After an attempt that may
    or may not have taken effect, the model is told so and the tool is left alone."""
    once_only = [
        tool.model_copy(update={"idempotent": tool.name != "tracker.get_status"})
        for tool in bench.catalog.tools.select(bench.catalog.tools.names())
    ]
    _swap(bench, tools=ToolRegistry(bench.space, once_only))
    _, run_id, _ = await begun(bench)
    call = await _interrupted(bench, run_id, "tracker.get_status")
    bench.tools.answer("tracker.get_status", output("ran a second time"))
    result = await bench.activities.call_tool(call)
    assert (result.output, result.is_error, result.error_type) == (
        OUTCOME_UNKNOWN,
        True,
        "outcome_unknown",
    )
    assert len(bench.tools.commands) == 1
    # And that answer is now the stored one.
    assert await bench.activities.call_tool(call) == result
    assert len(bench.tools.commands) == 1


async def test_a_large_output_is_cut_before_it_leaves_the_activity(bench: Bench) -> None:
    _, run_id, _ = await begun(bench)
    whole = "x" * 5000
    bench.tools.answer("tracker.get_status", output(whole))
    result = await bench.activities.call_tool(
        ToolCall(command=command(run_id), agent_id="email.personal")
    )
    assert result.output == "x" * 2000
    assert result.full_chars == 5000
    assert result.full_sha256 == hashlib.sha256(whole.encode()).hexdigest()
    stored = await bench.row(
        "SELECT output, full_chars FROM tool_effects WHERE run_id = $1", run_id
    )
    assert (len(stored["output"]), stored["full_chars"]) == (2000, 5000)


async def test_a_failed_tool_is_an_answer_and_is_journalled(bench: Bench) -> None:
    _, run_id, _ = await begun(bench)
    bench.tools.answer(
        "tracker.get_status", output("no such tracker", is_error=True, error_type="not_found")
    )
    call = ToolCall(command=command(run_id), agent_id="email.personal")
    result = await bench.activities.call_tool(call)
    assert (result.is_error, result.error_type) == (True, "not_found")
    assert await bench.activities.call_tool(call) == result
    step = await bench.row("SELECT output FROM steps WHERE run_id = $1", run_id)
    assert '"outcome": "not_found"' in step["output"]


# Tool calls: the policy is decided again


async def _refused(bench: Bench, call: ToolCall, rule: str) -> None:
    before = len(bench.tools.commands)
    result = await bench.activities.call_tool(call)
    assert (result.is_error, result.error_type) == (True, "policy_denied")
    assert len(bench.tools.commands) == before
    events = await bench.events_of_run(call.command.run_id)
    kind, payload = events[-1]
    assert kind == "policy_decision"
    assert (payload["stage"], payload["decision"], payload["rule"]) == ("activity", "deny", rule)
    assert (
        await bench.conn.fetchval(
            "SELECT count(*) FROM tool_effects WHERE idempotency_key = $1",
            call.command.idempotency_key,
        )
        == 0
    )


@pytest.mark.parametrize(
    ("agent_id", "tool", "arguments", "rule"),
    [
        ("email.personal", "web.fetch", {"url": "https://example.com"}, "tool.undeclared"),
        ("email.personal", "calendar.list_events", {}, "tool.unregistered"),
        (
            "email.personal",
            "mail.search",
            {"mailbox_id": "synaption_workspace", "query": "x", "limit": 10},
            "arguments.limit",
        ),
        ("researcher.personal", "tracker.get_status", {}, "tool.undeclared"),
        ("tracker.personal", "tracker.get_status", {}, "agent.unknown"),
        ("email.personal", PURGE.name, {}, "approval.missing"),
    ],
)
async def test_a_command_the_policy_would_not_allow_is_refused_where_it_would_run(
    bench: Bench, agent_id: str, tool: str, arguments: dict[str, Any], rule: str
) -> None:
    """The state machine never issues these. If one arrives all the same, the activity
    does not run it."""
    _, run_id, _ = await begun(bench)
    bench.tools.answer(tool, output("ran"))
    call = ToolCall(command=command(run_id, tool, arguments=arguments), agent_id=agent_id)
    await _refused(bench, call, rule)


@pytest.mark.parametrize("scope", ["email.personal", None])
async def test_a_tool_call_that_arrives_after_a_pause_does_not_run(
    bench: Bench, scope: str | None
) -> None:
    """A call can wait a long time between the workflow's decision and a worker: the
    worker was away, for example. If the owner paused in between, it is not run, whether
    the policy allows it or the owner approved it."""
    request, run_id, _ = await begun(bench)
    bench.tools.answer("tracker.get_status", output("ran"))
    bench.tools.answer(PURGE.name, output("purged"))
    approval_id = await _opened(bench, request, run_id)
    await bench.approve(approval_id)
    await bench.pause(scope)
    allowed = ToolCall(command=command(run_id), agent_id="email.personal")
    await _refused(bench, allowed, "agent.paused")
    purge = command(run_id, PURGE.name, approved=True, step_no=2)
    approved = ToolCall(command=purge, agent_id="email.personal", approval_id=approval_id)
    await _refused(bench, approved, "agent.paused")
    await bench.pause(scope, paused=False)
    assert (await bench.activities.call_tool(allowed)).output == "ran"
    assert (await bench.activities.call_tool(approved)).output == "purged"


async def test_taint_is_read_from_the_database_and_not_taken_from_the_workflow(
    bench: Bench,
) -> None:
    """The run is tainted in the database. A command for a tool that can act outside is
    refused, although the command itself says nothing about taint."""
    _, run_id, _ = await begun(bench, tainted_brief=True)
    bench.tools.answer("mail.send_draft", output("sent"))
    send = command(run_id, "mail.send_draft", arguments=SEND, approved=True)
    await _refused(
        bench, ToolCall(command=send, agent_id="email.personal"), "taint.external_effect"
    )


async def _opened(
    bench: Bench, request: RunRequest, run_id: uuid.UUID, **payload: Any
) -> uuid.UUID:
    approval_id = uuid.uuid4()
    shown = {"agent_id": request.agent_id, "tool": PURGE.name, "arguments": {}} | payload
    await bench.activities.open_approval(
        OpenApproval(
            request=RequestApproval(
                space=request.space,
                task_id=request.task_id,
                run_id=run_id,
                call_id="c1",
                tool=str(shown["tool"]),
                payload=shown,
            ),
            approval_id=approval_id,
            requested_at=NOW,
        )
    )
    return approval_id


async def test_an_approved_call_runs_only_against_the_owners_recorded_approval(
    bench: Bench,
) -> None:
    request, run_id, _ = await begun(bench)
    bench.tools.answer(PURGE.name, output("purged"))
    approved = command(run_id, PURGE.name, approved=True)
    approval_id = await _opened(bench, request, run_id)
    pending = ToolCall(command=approved, agent_id="email.personal", approval_id=approval_id)
    await _refused(bench, pending, "approval.missing")
    await bench.approve(approval_id)
    # The flag alone, without naming the approval, is not enough either.
    await _refused(bench, ToolCall(command=approved, agent_id="email.personal"), "approval.missing")
    unflagged = command(run_id, PURGE.name)
    await _refused(
        bench,
        ToolCall(command=unflagged, agent_id="email.personal", approval_id=approval_id),
        "approval.missing",
    )
    result = await bench.activities.call_tool(pending)
    assert (result.output, result.is_error) == ("purged", False)
    assert len(bench.tools.commands) == 1


@pytest.mark.parametrize("how", ["rejected", "expired", "other_run", "other_call", "other_tool"])
async def test_an_approval_covers_only_the_call_it_was_given_for(bench: Bench, how: str) -> None:
    request, run_id, _ = await begun(bench)
    bench.tools.answer(PURGE.name, output("purged"))
    approval_id = await _opened(bench, request, run_id)
    target = command(run_id, PURGE.name, approved=True)
    if how == "rejected":
        await bench.approve(approval_id, approved=False)
    elif how == "expired":
        status = await bench.activities.expire_approval(
            ExpireApproval(space=bench.space, approval_id=approval_id)
        )
        assert status is ApprovalStatus.EXPIRED
    else:
        await bench.approve(approval_id)
    if how == "other_run":
        _, other_run, _ = await begun(bench)
        target = command(other_run, PURGE.name, approved=True)
    elif how == "other_call":
        target = command(run_id, PURGE.name, approved=True, call_id="c2")
    elif how == "other_tool":
        # Another irreversible tool, called with the same (empty) arguments and under the
        # same call ID. Only the tool's name tells the two apart.
        other = [
            tool.model_copy(update={"risk": ToolRisk.IRREVERSIBLE})
            if tool.name == "tracker.get_status"
            else tool
            for tool in bench.catalog.tools.select(bench.catalog.tools.names())
        ]
        _swap(bench, tools=ToolRegistry(bench.space, other))
        target = command(run_id, "tracker.get_status", approved=True)
        bench.tools.answer("tracker.get_status", output("ran"))
    call = ToolCall(command=target, agent_id="email.personal", approval_id=approval_id)
    await _refused(bench, call, "approval.missing")


async def test_an_approval_does_not_cover_other_arguments_than_the_owner_saw(
    bench: Bench,
) -> None:
    """The owner approved sending one message. A command to send another is not that."""
    request, run_id, _ = await begun(bench)
    bench.tools.answer("mail.send_draft", output("sent"))
    approval_id = await _opened(bench, request, run_id, tool="mail.send_draft", arguments=SEND)
    await bench.approve(approval_id)
    changed = SEND | {"to": ["someone.else@example.com"]}
    call = ToolCall(
        command=command(run_id, "mail.send_draft", arguments=changed, approved=True),
        agent_id="email.personal",
        approval_id=approval_id,
    )
    await _refused(bench, call, "approval.missing")
    exact = call.model_copy(
        update={"command": command(run_id, "mail.send_draft", arguments=SEND, approved=True)}
    )
    assert (await bench.activities.call_tool(exact)).output == "sent"


async def test_a_tool_command_of_the_other_space_is_refused_for_good(bench: Bench) -> None:
    foreign = command(uuid.uuid4(), space=Space.SYNAPTION)
    with pytest.raises(ApplicationError) as error:
        await bench.activities.call_tool(ToolCall(command=foreign, agent_id="email.synaption"))
    assert _fatal(error, "wrong_space")
    assert bench.tools.commands == []


# Approvals


async def test_opening_an_approval_twice_stores_it_once_and_announces_it(bench: Bench) -> None:
    request, run_id, _ = await begun(bench)
    approval_id = await _opened(bench, request, run_id)
    row = await bench.row(
        "SELECT status, expires_at - requested_at AS ttl FROM approvals WHERE id = $1", approval_id
    )
    assert (row["status"], row["ttl"]) == ("pending", timedelta(hours=24))
    assert [a.id for a in bench.channel.approvals] == [approval_id]


async def test_a_channel_that_fails_does_not_lose_the_approval(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(approval: Any) -> None:
        raise ConnectionError("the messaging service is down")

    monkeypatch.setattr(bench.channel, "announce", broken)
    request, run_id, _ = await begun(bench)
    approval_id = await _opened(bench, request, run_id)
    assert (
        await bench.conn.fetchval("SELECT status FROM approvals WHERE id = $1", approval_id)
        == "pending"
    )


# Model calls


def _llm_call(run_id: uuid.UUID, model: str = EMAIL.model) -> LLMCall:
    return LLMCall(
        space=Space.PERSONAL,
        run_id=run_id,
        agent_id="email.personal",
        agent_version="1.0.0",
        step_no=0,
        purpose=LLMPurpose.ACT,
        request=LLMRequest(
            model=model, system="s", messages=(Message.user("hello"),), max_output_tokens=100
        ),
    )


async def test_a_model_call_is_stored_as_a_step_with_its_cost(bench: Bench) -> None:
    _, run_id, _ = await begun(bench)
    bench.llm.script(EMAIL, final(), final())
    response = await bench.activities.call_llm(_llm_call(run_id))
    await bench.activities.call_llm(_llm_call(run_id))
    assert response.model == EMAIL.model
    steps = await bench.conn.fetch(
        "SELECT kind, name, model, prompt_version, input_tokens, output_tokens, cost_usd, input"
        " FROM steps WHERE run_id = $1",
        run_id,
    )
    (step,) = steps
    assert (step["kind"], step["name"], step["model"]) == ("llm", "act", EMAIL.model)
    assert (step["input_tokens"], step["output_tokens"]) == (100, 20)
    assert str(step["cost_usd"]) == "0.000300"
    # What was said is not stored: only its hash and its size.
    assert "hello" not in step["input"]
    assert "request_sha256" in step["input"]


@pytest.mark.parametrize(("retryable", "kind"), [(True, "overloaded"), (False, "unauthorized")])
async def test_a_model_error_keeps_its_kind_and_whether_a_retry_can_help(
    bench: Bench, retryable: bool, kind: str
) -> None:
    _, run_id, _ = await begun(bench)
    bench.llm.script(EMAIL, LLMError(kind, retryable=retryable, detail="secret prompt text"))
    with pytest.raises(ApplicationError) as error:
        await bench.activities.call_llm(_llm_call(run_id))
    assert (error.value.type, error.value.non_retryable) == (kind, not retryable)
    assert "secret" not in str(error.value)


async def test_a_reply_of_a_model_without_a_price_is_refused_for_good(bench: Bench) -> None:
    _, run_id, _ = await begun(bench)
    bench.llm.scripts["model-unknown"] = [final()]
    with pytest.raises(ApplicationError) as error:
        await bench.activities.call_llm(_llm_call(run_id, "model-unknown"))
    assert _fatal(error, "unknown_model_price")


@pytest.mark.parametrize("specs", [(EMAIL, RESEARCH, LEAD)])
async def test_every_activity_refuses_the_other_space(bench: Bench) -> None:
    request, run_id, _ = await begun(bench)
    other = Space.SYNAPTION
    foreign_request = RequestApproval(
        space=other, task_id=request.task_id, run_id=run_id, call_id="c1", tool="x.y", payload={}
    )
    calls = [
        bench.activities.record_transition(
            _record(request, run_id, 1).model_copy(update={"space": other, "audit": ()})
        ),
        bench.activities.call_llm(_llm_call(run_id).model_copy(update={"space": other})),
        bench.activities.open_approval(
            OpenApproval(request=foreign_request, approval_id=uuid.uuid4(), requested_at=NOW)
        ),
        bench.activities.expire_approval(ExpireApproval(space=other, approval_id=uuid.uuid4())),
    ]
    for call in calls:
        with pytest.raises(ApplicationError) as error:
            await call
        assert _fatal(error, "wrong_space")
    assert len(bench.activities.all()) == 6

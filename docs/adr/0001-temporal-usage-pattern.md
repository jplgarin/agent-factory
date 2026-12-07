# ADR 0001: Temporal usage pattern

Status: accepted (2026-11-23)

## Context

SPEC 2.7 requires that a restart mid-task loses and duplicates nothing. SPEC 3 and 4.2 make Temporal the orchestrator, with every LLM call and tool call as an activity. SPEC 9.5 keeps `core/` free of framework imports, and Temporal workflow code must be deterministic.

## Decision

1. **Core is a pure state machine.** `core/runtime` exposes a step function: given the run state and the last observation, it returns the next command (`CallLLM`, `CallTool`, `Delegate`, `RequestApproval`, `Finish`, `Escalate`, `Fail`). It does no I/O and imports nothing from Temporal. It is unit-tested without Temporal.
2. **Workflows drive the state machine.** `apps/worker` contains one generic `AgentRunWorkflow`. It loops: call the step function, turn the command into an activity, child workflow or signal wait, feed the result back. Budgets are checked before every command using recorded usage and `workflow.now()`, never the host clock.
3. **Activities do all I/O**: LLM calls, policy-checked tool calls, DB writes, audit appends. Each has a start-to-close timeout, exponential-backoff retries, and non-retryable error types for policy denials and validation errors.
4. **Idempotency.** Each side-effecting activity receives a key `(workflow_id, step_no, tool)`. A `tool_effects` table records intent before the provider call and the result after. On retry, a recorded result is returned without calling the provider again. Operations that are not naturally idempotent carry the key to the provider where possible (for example, an `X-AF-Idempotency-Key` header on drafts, searched for before creating).
5. **Small history.** Email bodies and large tool outputs are stored in Postgres (`message_content`, keyed by hash) and passed through workflow history as references only.
6. **Delegation** is a child workflow in the same namespace, started with a budget no greater than the parent's remaining budget and the child agent's own permissions. Independent briefs run in parallel and are awaited together.
7. **Approvals** are a signal on the waiting workflow, with a 24 hour timer; expiry resolves the approval as `expired` and the action does not run.
8. **Schedules**: per-mailbox sync every 5 minutes with overlap policy "skip" and a fixed workflow id per mailbox, so two syncs of one mailbox never run at once; daily digest at 07:00 Europe/London; daily retention job.
9. **One Temporal namespace and task queue per space**, polled by that space's worker only (see ADR 0002). A workflow in one space cannot start a child in the other because the other namespace's worker does not exist in its process.
10. **Code changes to workflows** use Temporal's patching API so in-flight runs replay safely.

## Amendments from M2

M2 implemented decision 1 in `core/runtime` ([RUNTIME.md](../RUNTIME.md)). Differences from the
text above:

1. **Commands.** The machine issues `CallLLM`, `CallTool`, `RequestApproval` and `Finish`.
   `Escalate` and `Fail` are not separate commands: `Finish` carries a result whose status is
   done, escalated, failed or budget exceeded, so a driver has one way to end a run. `Delegate`
   arrives with delegation in M4.
2. **The policy check is inside the step function**, not in the activity. A `CallTool` command
   can only be created after the engine allowed the call. The activity repeats the check in M4.
3. **Time waiting for an approval is not charged** to the run's time budget. Decision 7 gives an
   approval its own 24 hour limit.
4. **An in-process driver** (`core/runtime/local.py`) carries out the same commands for tests,
   evals and the smoke test. It is not used for real tasks.
5. **The idempotency key** of decision 4 is `<run id>:<step number>:<tool>`.

## Amendments from M4a

M4a implemented decisions 2 to 7 and 9 ([ORCHESTRATION.md](../ORCHESTRATION.md)). Differences
from the text above:

1. **Decision 4, the journal.** The key is `<run id>:<step number>:<tool>`, as M2 set it. A
   repeated call whose first attempt left the intent and no answer is run again only if the
   tool is declared `idempotent`. For any other tool it is not run, and the model is told
   that the outcome of the earlier attempt is unknown.
2. **Decision 5, large outputs.** A tool output is cut to the tool's limit inside the activity,
   before it enters the history, and the size and hash of the whole go along. Nothing is
   stored by reference: the part that was cut off is not needed again. Email bodies are stored
   in `message_content` by the mail server in M5a, as decided.
3. **Decision 6, budgets of parallel tasks.** Tasks started together each get an equal part of
   what the delegating run has left, so together they cannot pass it. What a delegated task
   spends is counted as spent by the run that delegated.
4. **Decision 7, approvals.** The signal alone runs nothing. The tool activity runs an approved
   call only against the approval row, which only the gateway's database role can set to
   approved (ADR 0002, amendment). The workflow never reads the row to find a decision.
5. **A transition is recorded before its command is carried out, and once.** One activity per
   transition writes its audit events, guarded by a counter on the run.
6. **What a workflow reads from its process.** The agent, budget and price of a run are stored
   in the history when the run begins. Tool definitions and output models are Python types and
   are read from the worker's catalog.

Read in M4a, as "Unverified" below asked: Temporal's self-hosted defaults are 2 MB per payload
(warning at 512 KB), 50 MB and 51,200 events per history (warnings at 10 MB and 10,240), from
docs.temporal.io on 2026-12-02. How a run stays under them is in
[ORCHESTRATION.md](../ORCHESTRATION.md#limits).

Not done in M4a: the durability test that kills a worker mid-call is M7. The journal it will exercise is tested by calling the
activity again.

Added with the mail sync in M5a (decision 8):

1. **The worker sets up its space's schedules when it starts**, from its space's
   configuration. No other process knows the mailboxes of a space.
2. **The workflow ID of a sync is the schedule's ID with the time of the start added by
   Temporal**, not one fixed ID. What keeps two syncs of a mailbox apart is the schedule's
   overlap policy "skip".
3. **A schedule's workflow makes a few bounded runs and ends.** It does not continue as new
   and does not wait: the schedule is what repeats.

The daily digest and the retention job get their schedules with M5b and M7.

## Alternatives considered

- *Agent loop entirely inside one activity*: simple, but a crash repeats every LLM and tool call in the loop, which breaks SPEC 2.7.
- *Temporal imports in `core/`*: violates SPEC 9.5 and makes the runtime untestable without Temporal.

## Consequences

- Every new tool must declare whether it is idempotent (SPEC 4.1 `ToolDefinition.idempotent`); non-idempotent tools need a dedupe mechanism before they can be registered.
- Workflow determinism is enforced by Temporal's sandbox and replay tests in CI.

## How it will be verified

- Unit tests of the state machine (no Temporal). Done: `tests/unit/test_runtime.py`.
- Durability test (SPEC 6): kill the worker after the provider call returns but before the activity completes; restart; assert the run finishes once and the side effect exists once.
- Budget tests: each budget type produces a clean `BudgetExceeded` result. Done: `tests/unit/test_runtime_budgets.py`.
- Replay test of recorded histories against the current workflow code. Done:
  `tests/db/workflows/test_run_workflow.py`.

"""The owner's way in (SPEC 4.6, 4.7, 7): hand a task to an agent, see what it did, decide
approvals, and pause agents.

Every route needs the bearer token of a space and acts in that space only. Something of the
other space is answered like something that does not exist.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID, uuid4

import structlog
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.gateway.auth import TokenAuth
from apps.gateway.runs import Runs
from apps.worker.messages import ApprovalDecision, RunRequest
from core.domain.approval import ApprovalStatus
from core.domain.budget import Budget
from core.domain.space import Space
from core.domain.task import Task, TaskOrigin, TaskStatus
from core.orchestration.brief import TaskBrief
from core.orchestration.registry import AgentRegistry
from db.approvals import ApprovalConflictError, ApprovalNotFoundError
from db.gateway import (
    OWNER,
    ApprovalView,
    PauseView,
    TaskConflictError,
    TaskView,
    Timeline,
    change_pause,
    get_pauses,
    get_task,
    list_approvals,
    record_decision,
    run_timeline,
    take_in_task,
)
from db.pauses import ALL_AGENTS, is_paused

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class SpaceGateway:
    """What the gateway holds for one space: its database role, its agents and its runs."""

    space: Space
    engine: AsyncEngine
    agents: AgentRegistry
    runs: Runs


class _Body(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TaskIn(_Body):
    agent_id: str
    brief: TaskBrief
    # The most the task may spend. Never more than the agent's own budget.
    budget: Budget | None = None
    # Chosen by the caller to make the request safe to repeat. One is made up if absent.
    task_id: UUID | None = None


class TaskAccepted(_Body):
    task_id: UUID
    status: TaskStatus


class DecisionIn(_Body):
    approved: bool


class DecisionOut(_Body):
    approval: ApprovalView
    # False when no run was there to hear the decision: it had ended already.
    delivered: bool


def _not_found(what: str) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, f"no such {what}")


def install(app: FastAPI, gateways: Mapping[Space, SpaceGateway], auth: TokenAuth) -> None:
    """Mount the routes on `app`, serving these spaces to callers `auth` recognises."""
    if set(gateways) != set(Space) or any(g.space is not s for s, g in gateways.items()):
        raise ValueError("the gateway serves every space, each with its own things")
    app.state.gateways = dict(gateways)
    app.state.auth = auth
    app.include_router(router)


def caller(request: Request, authorization: Annotated[str | None, Header()] = None) -> SpaceGateway:
    """The space the request acts in: the one whose token it carries."""
    auth: TokenAuth = request.app.state.auth
    gateways: dict[Space, SpaceGateway] = request.app.state.gateways
    space = auth.space_of(authorization)
    if space is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "a bearer token of a space is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return gateways[space]


Caller = Annotated[SpaceGateway, Depends(caller)]
# The token is asked for here, for every route of the router, and not route by route: a route
# added later cannot be left open by forgetting it.
router = APIRouter(dependencies=[Depends(caller)])


@router.post("/tasks", status_code=status.HTTP_202_ACCEPTED)
async def submit_task(body: TaskIn, gateway: Caller) -> TaskAccepted:
    agent = gateway.agents.get(body.agent_id)
    if agent is None:
        raise _not_found("agent")
    budget = agent.budgets if body.budget is None else body.budget.within(agent.budgets)
    task = Task(
        id=body.task_id or uuid4(),
        space=gateway.space,
        origin=TaskOrigin.API,
        requested_by=OWNER,
        agent_id=agent.id,
        input=body.brief.model_dump(mode="json"),
        budget=budget,
        created_at=datetime.now(UTC),
    )
    async with gateway.engine.begin() as conn:
        if await is_paused(conn, gateway.space, agent.id):
            raise HTTPException(status.HTTP_409_CONFLICT, "the agent is paused")
        try:
            await take_in_task(conn, task)
        except TaskConflictError:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "this task ID belongs to another task"
            ) from None
    request = RunRequest(
        space=gateway.space,
        task_id=task.id,
        agent_id=agent.id,
        brief=body.brief,
        budget=budget,
        origin=TaskOrigin.API,
        requested_by=OWNER,
    )
    try:
        await gateway.runs.start(request)
    except Exception as error:
        # The task is stored. Sending the same request again, with this ID, starts it.
        log.warning("task_not_started", task_id=str(task.id), error_type=type(error).__name__)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            {"message": "stored but not started; send it again", "task_id": str(task.id)},
        ) from None
    return TaskAccepted(task_id=task.id, status=TaskStatus.PENDING)


@router.get("/tasks/{task_id}")
async def show_task(task_id: UUID, gateway: Caller) -> TaskView:
    async with gateway.engine.connect() as conn:
        task = await get_task(conn, gateway.space, task_id)
    if task is None:
        raise _not_found("task")
    return task


@router.get("/runs/{run_id}/timeline")
async def timeline(run_id: UUID, gateway: Caller) -> Timeline:
    async with gateway.engine.connect() as conn:
        found = await run_timeline(conn, gateway.space, run_id)
    if found is None:
        raise _not_found("run")
    return found


@router.get("/approvals")
async def approvals(gateway: Caller, all: bool = False) -> list[ApprovalView]:
    async with gateway.engine.connect() as conn:
        return await list_approvals(conn, gateway.space, pending_only=not all)


@router.post("/approvals/{approval_id}")
async def decide(approval_id: UUID, body: DecisionIn, gateway: Caller) -> DecisionOut:
    """Record the owner's decision, then tell the waiting run. Sending the same decision
    again is harmless and tells the run again."""
    try:
        async with gateway.engine.begin() as conn:
            approval = await record_decision(
                conn, gateway.space, approval_id, approved=body.approved, decided_by=OWNER
            )
    except ApprovalNotFoundError:
        raise _not_found("approval") from None
    except ApprovalConflictError as conflict:
        raise HTTPException(status.HTTP_409_CONFLICT, str(conflict)) from None
    decision = ApprovalDecision(
        approval_id=approval_id, approved=approval.status is ApprovalStatus.APPROVED
    )
    try:
        delivered = await gateway.runs.decide(approval.task_id, decision)
    except Exception as error:
        log.warning("decision_not_delivered", error_type=type(error).__name__)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "recorded but not delivered; send it again"
        ) from None
    return DecisionOut(approval=approval, delivered=delivered)


async def _pause(gateway: SpaceGateway, scope: str, paused: bool) -> PauseView:
    async with gateway.engine.begin() as conn:
        return await change_pause(conn, gateway.space, scope=scope, paused=paused, changed_by=OWNER)


def _agent_scope(gateway: SpaceGateway, agent_id: str) -> str:
    agent = gateway.agents.get(agent_id)
    if agent is None:
        raise _not_found("agent")
    return agent.id


@router.post("/agents/{agent_id}/pause")
async def pause_agent(agent_id: str, gateway: Caller) -> PauseView:
    return await _pause(gateway, _agent_scope(gateway, agent_id), True)


@router.post("/agents/{agent_id}/resume")
async def resume_agent(agent_id: str, gateway: Caller) -> PauseView:
    return await _pause(gateway, _agent_scope(gateway, agent_id), False)


@router.post("/pause")
async def pause_space(gateway: Caller) -> PauseView:
    """Pause every agent of the token's space. Pausing everything is this call once per
    space (ADR 0002)."""
    return await _pause(gateway, ALL_AGENTS, True)


@router.post("/resume")
async def resume_space(gateway: Caller) -> PauseView:
    return await _pause(gateway, ALL_AGENTS, False)


@router.get("/pauses")
async def pauses(gateway: Caller) -> PauseView:
    async with gateway.engine.connect() as conn:
        return await get_pauses(conn, gateway.space)

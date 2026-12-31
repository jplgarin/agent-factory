"""The owner's way in (SPEC 4.6, 4.7, 7): hand a task to an agent, see what it did, decide
approvals, and pause agents.

Every route needs the bearer token of a space and acts in that space only. Something of the
other space is answered like something that does not exist.
"""

import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID, uuid4

import structlog
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Path, Query, Request, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.gateway.auth import TokenAuth
from apps.gateway.runs import Runs
from apps.worker.brain_messages import (
    MAX_SENT_CHARS,
    BrainShown,
    EntryForgotten,
    EntryKept,
    ForgetEntry,
    KeepEntry,
    ShowBrain,
    seal_of,
)
from apps.worker.facts_messages import FACT_SPACES, SEARCH_AGENT, FactsListed, ListFacts, MakeFact
from apps.worker.facts_messages import MAX_LISTED as MAX_LISTED_FACTS
from apps.worker.jobs_messages import (
    ID_PREFIX_CHARS,
    TRACKED_SPACES,
    ApplicationsMerged,
    JobsListed,
    JobStatusSet,
    ListJobs,
    MergeApplications,
    ReportWritten,
    SetJobStatus,
)
from apps.worker.mail_digest_messages import (
    MAX_SHADOW_LINES,
    DigestRequest,
    MailDigest,
    ShadowRecord,
    ShadowRequest,
)
from apps.worker.mail_messages import (
    CheckMailbox,
    MailboxChecked,
    MailboxState,
    MailboxStatusRequest,
    SyncOutcome,
)
from apps.worker.mail_send_messages import (
    DRAFT_ID,
    DRAFT_ID_START,
    DraftSent,
    DraftShown,
    DraftsListed,
    ListDrafts,
    SendDraft,
    SendOutcome,
    ShowDraft,
)
from apps.worker.mail_triage_messages import MAX_LISTED, ListTriage, TriageListed
from apps.worker.mailbox_messages import AuthOutcome, BeginMailboxAuth, CompleteMailboxAuth
from apps.worker.markets_messages import MAX_LISTED as MAX_LISTED_MARKETS
from apps.worker.markets_messages import ListMarkets, MarketsListed, TellMarkets
from apps.worker.messages import ApprovalDecision, RunRequest
from apps.worker.messaging_messages import (
    MAX_SHOWN,
    BriefSent,
    RecentMessages,
    SendBrief,
    WhatWasSaid,
)
from apps.worker.news_messages import MAX_LISTED as MAX_LISTED_NEWS
from apps.worker.news_messages import FeedsRead, ListNews, MakeNews, NewsListed, ReadFeeds
from apps.worker.spend_messages import SpendRead, SpendRequest
from core.audit.chain import verify_chain
from core.brain.models import Area, Kind
from core.domain.agent import instance_id
from core.domain.approval import ApprovalStatus
from core.domain.budget import Budget
from core.domain.mail import MAILBOX_ID_PATTERN
from core.domain.space import Space
from core.domain.task import Task, TaskOrigin, TaskStatus
from core.jobs.track import Status
from core.orchestration.brief import TaskBrief
from core.orchestration.registry import AgentRegistry
from core.spend.models import DEFAULT_DAYS, DEFAULT_MONTHS, MAX_DAYS, MAX_MONTHS
from db.approvals import ApprovalConflictError, ApprovalNotFoundError
from db.audit import load_chain
from db.brain import FORGET, KEEP, order_change
from db.gateway import (
    OWNER,
    ApprovalView,
    PauseView,
    SpaceStatus,
    TaskConflictError,
    TaskView,
    Timeline,
    change_pause,
    get_pauses,
    get_task,
    list_approvals,
    record_decision,
    run_timeline,
    space_status,
    take_in_task,
)
from db.mail import order_send
from db.pauses import ALL_AGENTS, is_paused
from integrations.google.oauth import loopback_redirect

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


class SetJobStatusBody(_Body):
    """What the owner says one of his applications is. The id is the start of the
    application's id, as `af jobs` prints it; no status at all clears what he said and
    hands the application back to its mail."""

    id_prefix: str = Field(min_length=ID_PREFIX_CHARS, max_length=36, pattern=r"^[0-9a-fA-F-]+$")
    status: Status | None = None


class KeepIn(_Body):
    """One line the owner gives his brain: what kind of thing it is, which work it is
    for, and his own words. Longer than a line may be is let through here, so that the
    answer can say which rule it broke."""

    kind: Kind
    areas: tuple[Area, ...] = Field(min_length=1, max_length=len(Area))
    text: str = Field(min_length=1, max_length=MAX_SENT_CHARS)
    why: str | None = Field(default=None, max_length=MAX_SENT_CHARS)


class ForgetIn(_Body):
    # The entry's whole id, as the answer of `GET /brain` gives it.
    entry_id: UUID


class MailboxAuthStartIn(_Body):
    mailbox_id: str = Field(pattern=MAILBOX_ID_PATTERN)
    # Where Google sends the owner's browser back to. Only this machine is accepted.
    redirect_uri: str = Field(max_length=200)

    @field_validator("redirect_uri")
    @classmethod
    def _loopback_only(cls, value: str) -> str:
        return loopback_redirect(value)


class MailboxAuthStartOut(_Body):
    state: str
    authorization_url: str
    expires_at: AwareDatetime


class MailboxAuthCompleteIn(_Body):
    state: str = Field(min_length=20, max_length=200)
    code: str = Field(min_length=1, max_length=2048)


class MailboxAuthCompleteOut(_Body):
    mailbox_id: str
    outcome: AuthOutcome


class SendIn(_Body):
    # The word the owner was shown the draft under (`GET /mail/drafts/{draft_id}`).
    seal: str = Field(pattern=DRAFT_ID)


class MailboxesOut(_Body):
    mailboxes: tuple[MailboxState, ...]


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


class AuditCheck(BaseModel):
    """Whether a space's audit log is the chain it should be, and where it ends."""

    model_config = ConfigDict(frozen=True)

    valid: bool
    entries: int
    first_invalid_seq: int | None = None
    reason: str | None = None
    # The end of the log as the database states it: what an anchor outside is compared
    # with (docs/AUDIT.md).
    head_seq: int
    head_hash: str


@router.get("/audit/verify")
async def verify_audit(gateway: Caller) -> AuditCheck:
    """Recompute the whole audit log of the token's space, entry by entry, and say
    whether every entry follows from the one before and the log ends where the database
    says it ends. It reads the log and changes nothing."""
    async with gateway.engine.connect() as conn:
        # One snapshot, so that an entry added meanwhile cannot make the two disagree.
        await conn.execution_options(isolation_level="REPEATABLE READ")
        events, head = await load_chain(conn, gateway.space)
    checked = verify_chain(gateway.space, events, head)
    return AuditCheck(
        valid=checked.valid,
        entries=checked.events_checked,
        first_invalid_seq=checked.first_invalid_seq,
        reason=checked.reason,
        head_seq=head.seq,
        head_hash=head.hash.hex(),
    )


MAX_STATUS_HOURS = 24 * 30


@router.get("/status")
async def space_state(
    gateway: Caller, hours: Annotated[int, Query(ge=1, le=MAX_STATUS_HOURS)] = 24
) -> SpaceStatus:
    """How the token's space has been doing in the last hours, in numbers: runs by how
    they ended and why, what is under way, what waits for the owner, and what was spent.
    Nothing in the answer comes out of a message."""
    since = datetime.now(UTC) - timedelta(hours=hours)
    async with gateway.engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        return await space_status(conn, gateway.space, since)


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


def _made_by_code(space: Space) -> frozenset[str]:
    """What may be paused besides the space's agents: the web search of the facts, which
    code makes and which has a name of its own (docs/FACTS.md)."""
    return frozenset({instance_id(SEARCH_AGENT, space)} if space in FACT_SPACES else ())


def _agent_scope(gateway: SpaceGateway, agent_id: str) -> str:
    if agent_id in _made_by_code(gateway.space):
        return agent_id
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


# Authorising a mailbox (ADR 0007)

_AUTH_STATUS = {
    AuthOutcome.UNKNOWN_MAILBOX: status.HTTP_404_NOT_FOUND,
    AuthOutcome.UNKNOWN_FLOW: status.HTTP_404_NOT_FOUND,
    AuthOutcome.GOOGLE_UNREACHABLE: status.HTTP_502_BAD_GATEWAY,
}


def _auth_refused(outcome: AuthOutcome, mailbox_id: str | None) -> HTTPException:
    """Why an authorisation did not go through. The outcome is a fixed word, never a
    message from Google or anything about the account."""
    code = _AUTH_STATUS.get(outcome, status.HTTP_409_CONFLICT)
    return HTTPException(code, {"outcome": outcome.value, "mailbox_id": mailbox_id})


def _worker_silent(space: Space, step: str) -> HTTPException:
    log.exception("mailbox_auth_unanswered", space=space.value, step=step)
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer; start again"
    )


@router.post("/oauth/google/start")
async def start_mailbox_auth(body: MailboxAuthStartIn, gateway: Caller) -> MailboxAuthStartOut:
    """Open an authorisation of a Google mailbox of the token's space. The answer is the
    address of Google's consent page. The gateway does not know the space's mailboxes: its
    worker does, and refuses one that is not its own."""
    request = BeginMailboxAuth(
        space=gateway.space,
        mailbox_id=body.mailbox_id,
        redirect_uri=body.redirect_uri,
        requested_by=OWNER,
    )
    try:
        begun = await gateway.runs.begin_mailbox_auth(request)
    except Exception:
        raise _worker_silent(gateway.space, "start") from None
    if begun.refused is not None:
        raise _auth_refused(begun.refused, body.mailbox_id)
    if begun.state is None or begun.authorization_url is None or begun.expires_at is None:
        raise _worker_silent(gateway.space, "start")
    return MailboxAuthStartOut(
        state=begun.state, authorization_url=begun.authorization_url, expires_at=begun.expires_at
    )


@router.post("/oauth/google/complete")
async def complete_mailbox_auth(
    body: MailboxAuthCompleteIn, gateway: Caller
) -> MailboxAuthCompleteOut:
    """Hand over the code Google gave the owner's browser. The space's worker exchanges it,
    checks who gave consent and for what, and keeps the token. The gateway sees the code
    pass and never a token."""
    request = CompleteMailboxAuth(
        space=gateway.space, state=body.state, code=body.code, requested_by=OWNER
    )
    try:
        result = await gateway.runs.complete_mailbox_auth(request)
    except Exception:
        raise _worker_silent(gateway.space, "complete") from None
    if result.outcome is not AuthOutcome.AUTHORISED:
        raise _auth_refused(result.outcome, result.mailbox_id)
    if result.mailbox_id is None:
        raise _worker_silent(gateway.space, "complete")
    return MailboxAuthCompleteOut(mailbox_id=result.mailbox_id, outcome=result.outcome)


@router.get("/mailboxes")
async def mailboxes(gateway: Caller) -> MailboxesOut:
    """How each mailbox of the token's space is doing: whether it is authorised, when it
    was last synced and how that went. The gateway knows none of this itself. It asks the
    space's worker, and the answer holds no address and nothing out of a message."""
    try:
        states = await gateway.runs.mailbox_status(MailboxStatusRequest(space=gateway.space))
    except Exception:
        log.exception("mailbox_status_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None
    if not states.configured:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, {"outcome": AuthOutcome.NOT_CONFIGURED.value}
        )
    return MailboxesOut(mailboxes=states.mailboxes)


@router.post("/mailboxes/{mailbox_id}/check")
async def check_mailbox(
    mailbox_id: Annotated[str, Path(pattern=MAILBOX_ID_PATTERN)], gateway: Caller
) -> MailboxChecked:
    """Have the space's worker log in to an iCloud mailbox's server once, and say what the
    server answered. This is the one way a password that was refused is tried again. The
    password itself is the worker's: the gateway never sees it."""
    request = CheckMailbox(space=gateway.space, mailbox_id=mailbox_id, requested_by=OWNER)
    try:
        checked = await gateway.runs.check_mailbox(request)
    except Exception:
        log.exception("mailbox_check_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None
    if checked.outcome is SyncOutcome.UNKNOWN_MAILBOX:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, {"outcome": checked.outcome.value, "mailbox_id": mailbox_id}
        )
    # Every other ending is an answer to the question that was asked.
    return checked


def _drafts_unanswered(space: Space, step: str) -> HTTPException:
    log.exception("mail_drafts_unanswered", space=space.value, step=step)
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer")


@router.get("/mail/drafts")
async def mail_drafts(gateway: Caller) -> DraftsListed:
    """The drafts the mailboxes of the token's space were given, newest first. This is
    the owner's own mail: who each draft goes to and what it is called. The gateway
    holds none of it. It asks the space's worker."""
    try:
        listed = await gateway.runs.list_drafts(ListDrafts(space=gateway.space))
    except Exception:
        raise _drafts_unanswered(gateway.space, "list") from None
    if not listed.configured:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, {"outcome": SendOutcome.NOT_CONFIGURED.value}
        )
    return listed


@router.get("/mail/triage")
async def mail_triage(
    gateway: Caller, limit: Annotated[int, Query(ge=1, le=MAX_LISTED)] = 30
) -> TriageListed:
    """What the email agent said about the latest messages of the token's space: for each
    its category, priority, whether it wants a reply, and a summary. This is the owner's
    own mail. The gateway holds none of it. It asks the space's worker."""
    try:
        return await gateway.runs.list_triage(ListTriage(space=gateway.space, limit=limit))
    except Exception:
        log.exception("mail_triage_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.get("/jobs")
async def jobs(gateway: Caller) -> JobsListed:
    """The job applications the worker of the token's space has on record, each with
    how it stands today, and how many messages wait to be read. `404` in a space that
    has no job tracker."""
    if gateway.space not in TRACKED_SPACES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this space has no job tracker")
    try:
        return await gateway.runs.list_jobs(ListJobs(space=gateway.space))
    except Exception:
        log.exception("jobs_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.post("/jobs/export")
async def export_jobs(gateway: Caller) -> ReportWritten:
    """Have the worker of the token's space write the report of the job applications
    into the owner's folder now. The answer says how that went, and holds nothing of
    the report. `404` in a space that has no job tracker."""
    if gateway.space not in TRACKED_SPACES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this space has no job tracker")
    try:
        return await gateway.runs.write_job_report(ListJobs(space=gateway.space))
    except Exception:
        log.exception("job_report_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.post("/jobs/status")
async def set_job_status(gateway: Caller, request: SetJobStatusBody) -> JobStatusSet:
    """Write the status the owner gives one of his applications, which wins over what
    its mail says, or clear it with no status at all. The application is named by the
    start of its id, as `af jobs` prints it. The answer says whether exactly one
    application begins with that. `404` in a space that has no job tracker."""
    if gateway.space not in TRACKED_SPACES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this space has no job tracker")
    try:
        return await gateway.runs.set_job_status(
            SetJobStatus(space=gateway.space, id_prefix=request.id_prefix, status=request.status)
        )
    except Exception:
        log.exception("job_status_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.post("/jobs/merge")
async def merge_job_applications(gateway: Caller, apply: bool = False) -> ApplicationsMerged:
    """Join the job applications that are read as one employer and one job today, which
    happens when the same employer was written in more than one way
    ([JOB_TRACKER.md](JOB_TRACKER.md)). Without `apply` nothing is changed and the answer
    says what would be joined. `404` in a space that has no job tracker."""
    if gateway.space not in TRACKED_SPACES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this space has no job tracker")
    try:
        return await gateway.runs.merge_job_applications(
            MergeApplications(space=gateway.space, apply=apply)
        )
    except Exception:
        log.exception("job_merge_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.get("/mail/digest")
async def mail_digest(gateway: Caller, now: bool = False) -> MailDigest:
    """One day of the mail of the token's space, as its worker has it on record: what
    waits for the owner's reply, what is urgent, what the agent was unsure of, what was
    filed, and which mailbox needs him. The last whole day, from seven to seven by the
    owner's clock, or with `now` the day that is still going."""
    try:
        digest = await gateway.runs.mail_digest(DigestRequest(space=gateway.space, until_now=now))
    except Exception:
        log.exception("mail_digest_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None
    if not digest.configured:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, {"outcome": SendOutcome.NOT_CONFIGURED.value}
        )
    return digest


@router.post("/brief")
async def owner_brief(gateway: Caller, dry_run: bool = False) -> BriefSent:
    """Say the owner's brief of the last whole day through the channel his space has
    switched on, which is what the morning schedule does.

    With `dry_run` the brief is built and given back and nothing is recorded or carried:
    looking at it is not saying it. Without it, four things still stand in the way and
    the answer says which one: the channel switched off, shadow mode, a day that already
    had its brief, and the day's limit. Nothing here can send a second brief for a day.
    """
    try:
        return await gateway.runs.send_brief(SendBrief(space=gateway.space, dry_run=dry_run))
    except Exception:
        log.exception("brief_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.get("/brief")
async def owner_messages(
    gateway: Caller, limit: Annotated[int, Query(ge=1, le=MAX_SHOWN)] = MAX_SHOWN
) -> WhatWasSaid:
    """What the channel to the owner has done in this space, the latest first: the day
    each message was about, how the attempt ended, and the message as it was built.

    It is what shadow mode is read with: while a space is in shadow mode every brief is
    here and none of them was carried anywhere."""
    try:
        return await gateway.runs.what_was_said(RecentMessages(space=gateway.space, limit=limit))
    except Exception:
        log.exception("messages_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.get("/facts")
async def owner_facts(
    gateway: Caller, limit: Annotated[int, Query(ge=1, le=MAX_LISTED_FACTS)] = 10
) -> FactsListed:
    """The facts told to this space's owner, the latest first: each with the sites that
    state it, the page of each and its words, and the claims that were proposed on the way
    and turned down, with why (docs/FACTS.md).

    It is what their shadow mode is read with."""
    try:
        return await gateway.runs.list_facts(ListFacts(space=gateway.space, limit=limit))
    except Exception:
        log.exception("facts_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.post("/facts", status_code=status.HTTP_202_ACCEPTED)
async def make_owner_fact(gateway: Caller) -> dict[str, bool]:
    """Make one fact now, besides the day's own. It goes the way every fact goes: looked
    up, checked, and told only where neither shadow mode is on. It takes a minute or two,
    so this starts it and does not wait; `GET /facts` shows what came of it."""
    try:
        now = await gateway.runs.list_facts(ListFacts(space=gateway.space, limit=1))
        if not now.configured:
            raise HTTPException(status.HTTP_409_CONFLICT, "facts are switched off")
        started = await gateway.runs.make_fact(MakeFact(space=gateway.space))
    except HTTPException:
        raise
    except Exception:
        log.exception("fact_not_started", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None
    if not started:
        raise HTTPException(status.HTTP_409_CONFLICT, "a fact is being made already")
    return {"started": True}


@router.get("/news")
async def owner_news(
    gateway: Caller, limit: Annotated[int, Query(ge=1, le=MAX_LISTED_NEWS)] = 3
) -> NewsListed:
    """The news told to this space's owner, the latest first: each story with the outlets
    that report it and every item that was grouped into it, and how each feed answered
    (docs/NEWS.md). It is what the news' shadow mode is read with."""
    try:
        return await gateway.runs.list_news(ListNews(space=gateway.space, limit=limit))
    except Exception:
        log.exception("news_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.post("/news", status_code=status.HTTP_202_ACCEPTED)
async def make_owner_news(gateway: Caller) -> dict[str, bool]:
    """Tell the news now, besides the day's own. It goes the way the scheduled one goes,
    and is carried only where neither shadow mode is on. It takes a minute or two, so this
    starts it and does not wait; `GET /news` shows what came of it."""
    try:
        now = await gateway.runs.list_news(ListNews(space=gateway.space, limit=1))
        if not now.configured:
            raise HTTPException(status.HTTP_409_CONFLICT, "the news is switched off")
        started = await gateway.runs.make_news(MakeNews(space=gateway.space))
    except HTTPException:
        raise
    except Exception:
        log.exception("news_not_started", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None
    if not started:
        raise HTTPException(status.HTTP_409_CONFLICT, "the news is being told already")
    return {"started": True}


@router.get("/news/feeds")
async def owner_news_feeds(gateway: Caller) -> FeedsRead:
    """How each feed of the owner's `news.yaml` answers now: read, or the fixed word for
    why not, how many of its items are new enough to be news, and when its newest was
    published. Nothing is told and nothing is written down."""
    try:
        return await gateway.runs.read_feeds(ReadFeeds(space=gateway.space))
    except Exception:
        log.exception("feeds_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.get("/markets")
async def owner_markets(
    gateway: Caller, limit: Annotated[int, Query(ge=1, le=MAX_LISTED_MARKETS)] = 1
) -> MarketsListed:
    """How the markets closed as it was told to this space's owner, the latest first: each
    figure with its day, its source and its check, what was left out and why, and how each
    source answered (docs/MARKETS.md). It is what their shadow mode is read with."""
    try:
        return await gateway.runs.list_markets(ListMarkets(space=gateway.space, limit=limit))
    except Exception:
        log.exception("markets_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.post("/markets", status_code=status.HTTP_202_ACCEPTED)
async def tell_owner_markets(gateway: Caller) -> dict[str, bool]:
    """Tell how the markets closed now, besides the day's own. It goes the way the
    scheduled one goes, and is carried only where neither shadow mode is on. This starts
    it and does not wait; `GET /markets` shows what came of it."""
    try:
        now = await gateway.runs.list_markets(ListMarkets(space=gateway.space, limit=1))
        if not now.configured:
            raise HTTPException(status.HTTP_409_CONFLICT, "the markets are switched off")
        started = await gateway.runs.tell_markets(TellMarkets(space=gateway.space))
    except HTTPException:
        raise
    except Exception:
        log.exception("markets_not_started", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None
    if not started:
        raise HTTPException(status.HTTP_409_CONFLICT, "the markets are being told already")
    return {"started": True}


@router.get("/spend")
async def owner_spend(
    gateway: Caller,
    days: Annotated[int, Query(ge=1, le=MAX_DAYS)] = DEFAULT_DAYS,
    months: Annotated[int, Query(ge=1, le=MAX_MONTHS)] = DEFAULT_MONTHS,
) -> SpendRead:
    """What this space's agents have cost: by the day, by the month, and by agent for
    today and for this month.

    Read back from the steps every model call already wrote, so it describes what was
    actually spent and not what a budget allowed. It counts what agents spent inside a
    run; the live smoke test and the evaluations are run by hand and write no step, so
    they are not in these figures. It is what this system recorded and not the
    provider's invoice: a call that was answered and never recorded is billed and is not
    here (docs/SPEND.md)."""
    try:
        return await gateway.runs.read_spend(
            SpendRequest(space=gateway.space, days=days, months=months)
        )
    except Exception:
        log.exception("spend_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.get("/mail/shadow")
async def mail_shadow(
    gateway: Caller, limit: Annotated[int, Query(ge=1, le=MAX_SHADOW_LINES)] = 30
) -> ShadowRecord:
    """What the worker of the token's space recorded in shadow mode and did not do: for
    each message the changes, and the text of a drafted reply. It is what the owner's
    decision to switch shadow mode off rests on."""
    try:
        return await gateway.runs.mail_shadow(ShadowRequest(space=gateway.space, limit=limit))
    except Exception:
        log.exception("mail_shadow_unanswered", space=gateway.space.value)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer"
        ) from None


@router.get("/mail/drafts/{draft_id}")
async def mail_draft(
    draft_id: Annotated[str, Path(pattern=DRAFT_ID_START)], gateway: Caller
) -> DraftShown:
    """One draft as its recipient would get it, and the seal a send of it is asked for
    under. `draft_id` may be the beginning of a draft's ID, if only one begins so."""
    try:
        shown = await gateway.runs.show_draft(ShowDraft(space=gateway.space, draft_id=draft_id))
    except Exception:
        raise _drafts_unanswered(gateway.space, "show") from None
    if shown.outcome is SendOutcome.NO_SUCH_DRAFT:
        raise _not_found("draft")
    if shown.outcome is SendOutcome.AMBIGUOUS:
        raise HTTPException(status.HTTP_409_CONFLICT, {"outcome": shown.outcome.value})
    return shown


@router.post("/mail/drafts/{draft_id}/send")
async def send_mail_draft(
    draft_id: Annotated[str, Path(pattern=DRAFT_ID)], body: SendIn, gateway: Caller
) -> DraftSent:
    """Send one draft, because the owner says so. The request carries the seal he was
    shown the draft under, and the worker sends nothing that does not have that seal.
    No agent can make this request: it needs the space's token, which no agent holds."""
    request = SendDraft(space=gateway.space, draft_id=draft_id, seal=body.seal, requested_by=OWNER)
    # The owner's order, written with this gateway's own role before the worker is asked.
    # It is what the worker goes by: a workflow that says "send" is believed by nobody,
    # because anything that reaches Temporal can start one (docs/MAIL_SENDING.md).
    async with gateway.engine.begin() as conn:
        await order_send(conn, gateway.space, draft_id, seal=body.seal, asked_by=OWNER)
    try:
        sent = await gateway.runs.send_draft(request)
    except Exception:
        # The worker may have sent it all the same. Asking again tells: a draft is
        # never sent twice.
        raise _drafts_unanswered(gateway.space, "send") from None
    if sent.outcome is SendOutcome.NO_SUCH_DRAFT:
        raise _not_found("draft")
    # Every other ending is an answer to the question that was asked.
    return sent


def _brain_unanswered(space: Space, what: str, error: Exception) -> HTTPException:
    # Only that it failed and what kind of thing went wrong. A line of the owner's is in
    # the request, and the log is no place for it.
    log.error("brain_unanswered", space=space.value, what=what, error=type(error).__name__)
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "the space's worker did not answer")


@router.get("/brain")
async def brain(gateway: Caller) -> BrainShown:
    """What the owner told the agents of the token's space to keep in mind: every entry
    that stands, in his own words, under the number he calls it by. The answer says
    whether the space has a brain at all."""
    try:
        return await gateway.runs.show_brain(ShowBrain(space=gateway.space))
    except Exception as error:
        raise _brain_unanswered(gateway.space, "show", error) from None


@router.post("/brain")
async def keep_in_brain(body: KeepIn, gateway: Caller) -> EntryKept:
    """Give the brain one line to keep, because the owner says so. The answer says
    whether it was kept and, if not, which rule it broke. No agent can make this
    request: it needs the space's token, which no agent holds."""
    request = KeepEntry(
        space=gateway.space,
        entry_id=uuid4(),
        kind=body.kind,
        areas=body.areas,
        text=body.text,
        why=body.why,
        requested_by=OWNER,
        nonce=secrets.token_hex(32),
    )
    # The owner's order, written with this gateway's own role before the worker is asked.
    # It is what the worker goes by: a workflow that says "keep this" is believed by
    # nobody, because anything that reaches Temporal can start one (docs/BRAIN.md).
    async with gateway.engine.begin() as conn:
        await order_change(
            conn,
            gateway.space,
            entry_id=request.entry_id,
            action=KEEP,
            seal=seal_of(request),
            asked_by=OWNER,
        )
    try:
        return await gateway.runs.keep_in_brain(request)
    except Exception as error:
        # The worker may have kept it all the same. Looking at the brain tells.
        raise _brain_unanswered(gateway.space, "keep", error) from None


@router.post("/brain/forget")
async def forget_from_brain(body: ForgetIn, gateway: Caller) -> EntryForgotten:
    """Take one entry of the brain back, because the owner says so. It is in nothing
    from then on, and is deleted 30 days later. Like keeping, it is done under an order
    this gateway writes first."""
    request = ForgetEntry(
        space=gateway.space,
        entry_id=body.entry_id,
        requested_by=OWNER,
        nonce=secrets.token_hex(32),
    )
    async with gateway.engine.begin() as conn:
        await order_change(
            conn,
            gateway.space,
            entry_id=request.entry_id,
            action=FORGET,
            seal=seal_of(request),
            asked_by=OWNER,
        )
    try:
        return await gateway.runs.forget_from_brain(request)
    except Exception as error:
        raise _brain_unanswered(gateway.space, "forget", error) from None

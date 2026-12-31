"""The gateway's API against the real database (PLAN M4b, ADR 0007): a request acts in the
space of its token and nowhere else, a task is taken in once, a decision is recorded by the
only role that can record it, and pausing stops new tasks."""

import json
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from pydantic import SecretStr

from apps.gateway import api as gateway_api
from apps.gateway.api import SpaceGateway
from apps.gateway.app import create_app
from apps.gateway.auth import TokenAuth
from apps.worker.brain_messages import (
    MAX_SENT_CHARS,
    BrainShown,
    BrainState,
    EntryForgotten,
    EntryKept,
    ForgetEntry,
    ForgetOutcome,
    KeepEntry,
    KeepOutcome,
    ShowBrain,
    ShownEntry,
    seal_of,
)
from apps.worker.facts_messages import MAX_LISTED, FactsListed, ListFacts, MakeFact
from apps.worker.jobs_messages import (
    ApplicationsMerged,
    JobLine,
    JobsListed,
    JobStatusSet,
    ListJobs,
    MergeApplications,
    MergedGroup,
    ReportOutcome,
    ReportWritten,
    SetJobStatus,
    SetOutcome,
)
from apps.worker.mail_digest_messages import (
    DigestRequest,
    MailDigest,
    ShadowLine,
    ShadowRecord,
    ShadowRequest,
)
from apps.worker.mail_messages import (
    CheckMailbox,
    MailboxChecked,
    MailboxState,
    MailboxStates,
    MailboxStatusRequest,
    SyncOutcome,
)
from apps.worker.mail_send_messages import (
    DraftListed,
    DraftSent,
    DraftShown,
    DraftsListed,
    ListDrafts,
    SendDraft,
    SendOutcome,
    ShowDraft,
)
from apps.worker.mail_triage_messages import ListTriage, TriageLine, TriageListed
from apps.worker.mailbox_messages import (
    AuthOutcome,
    BeginMailboxAuth,
    CompleteMailboxAuth,
    MailboxAuthBegun,
    MailboxAuthResult,
)
from apps.worker.markets_messages import ListMarkets, MarketsListed, TellMarkets
from apps.worker.messages import ApprovalDecision, RunRequest
from apps.worker.messaging_messages import (
    BriefSent,
    RecentMessages,
    SendBrief,
    WhatWasSaid,
)
from apps.worker.news_messages import (
    FeedsRead,
    ListNews,
    MakeNews,
    NewsListed,
    ReadFeeds,
)
from apps.worker.spend_messages import SpendRead, SpendRequest
from core.audit.chain import ChainHead
from core.brain.models import Area, Kind
from core.domain.mail import MailProviderKind
from core.domain.space import Space
from core.jobs.reading import JobEvent
from core.jobs.track import Status
from core.mail.models import SyncPhase
from core.mail.triage import Category, TriageState, Verdict
from core.messaging.models import Channel, Outcome
from core.spend.models import (
    DEFAULT_DAYS,
    DEFAULT_MONTHS,
    MAX_DAYS,
    MAX_MONTHS,
    SPEND_ZONE,
    DaySpend,
    MonthSpend,
)
from db.engine import create_engine
from db.pauses import is_paused
from tests.db import seeds
from tests.db.conftest import Database
from tests.unit.runtime_fakes import SPEC, agents

TOKENS = {Space.PERSONAL: "personal-" + "p" * 32, Space.SYNAPTION: "synaption-" + "s" * 32}
OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
BRIEF = {"objective": "Triage the newest message."}
AUTH_STATE = "state-" + "s" * 40
# One application of the owner, as the gateway hands it on.
APPLICATION = uuid.UUID("a1b2c3d4-0000-4000-8000-000000000001")
REDIRECT = "http://127.0.0.1:53682"
DRAFT, SEAL = "3fa9c2d1e0b4" + "a" * 52, "5ea1" + "0" * 60
MADE_AT = datetime(2026, 12, 9, 21, 14, 3, tzinfo=UTC)
LISTED = DraftListed(
    draft_id=DRAFT,
    mailbox_id="personal_gmail",
    made_at=MADE_AT,
    to="sam@example.com",
    subject="Re: Lunch on Friday?",
)
SHOWN = DraftShown(
    outcome=SendOutcome.OK,
    draft_id=DRAFT,
    mailbox_id="personal_gmail",
    made_at=MADE_AT,
    sender="alex.example@example.com",
    to="sam@example.com",
    subject="Re: Lunch on Friday?",
    body="Friday works for me.",
    seal=SEAL,
    shadow=False,
    sending=True,
)


BRAIN_ENTRY = ShownEntry(
    number=1,
    id=uuid.UUID("b1b2c3d4-0000-4000-8000-000000000001"),
    kind=Kind.PREFERENCE,
    areas=(Area.MAIL_WRITING,),
    text="Firmo siempre como Alex.",
    kept_at=datetime(2026, 12, 31, 9, 0, tzinfo=UTC),
)


class FakeRuns:
    """Stands in for Temporal: records what the gateway asked it to start and to signal."""

    def __init__(self) -> None:
        self.started: list[RunRequest] = []
        self.decided: list[tuple[uuid.UUID, ApprovalDecision]] = []
        self.fail = False
        self.listening = True
        # What the space's worker answers to an authorisation of a mailbox.
        self.auth_begun: list[BeginMailboxAuth] = []
        self.auth_completed: list[CompleteMailboxAuth] = []
        self.job_status_asked: list[SetJobStatus] = []
        self.merges_asked: list[MergeApplications] = []
        self.brain_asked: list[ShowBrain] = []
        self.brain_kept: list[KeepEntry] = []
        self.brain_forgotten: list[ForgetEntry] = []
        self.briefs_asked: list[SendBrief] = []
        self.said_asked: list[RecentMessages] = []
        self.spend_asked: list[SpendRequest] = []
        self.facts_asked: list[ListFacts] = []
        self.facts_made: list[MakeFact] = []
        self.facts_on = True
        self.fact_under_way = False
        self.markets_asked: list[ListMarkets] = []
        self.markets_told: list[TellMarkets] = []
        self.markets_on = True
        self.markets_under_way = False
        self.news_asked: list[ListNews] = []
        self.news_made: list[MakeNews] = []
        self.feeds_asked: list[ReadFeeds] = []
        self.news_on = True
        self.news_under_way = False
        self.begun = MailboxAuthBegun(
            state=AUTH_STATE,
            authorization_url="https://accounts.google.com/o/oauth2/v2/auth?client_id=x",
            expires_at=datetime(2026, 12, 7, 12, 10, tzinfo=UTC),
        )
        self.completed = MailboxAuthResult(
            outcome=AuthOutcome.AUTHORISED, mailbox_id="personal_gmail"
        )
        # What the space's worker answers when asked how its mailboxes are doing.
        self.status_asked: list[MailboxStatusRequest] = []
        self.states = MailboxStates()
        # What the space's worker answers when asked to check a mailbox's password.
        # What the space's worker answers when asked what the email agent said.
        self.triage_asked: list[ListTriage] = []
        self.triaged = TriageListed()
        # What it answers when asked for a digest, and for the record of shadow mode.
        self.digest_asked: list[DigestRequest] = []
        self.digest = MailDigest(
            space=Space.PERSONAL,
            since=datetime(2026, 12, 9, 7, 0, tzinfo=UTC),
            until=datetime(2026, 12, 10, 7, 0, tzinfo=UTC),
            sorted_into={"finance": 2},
        )
        self.jobs_asked: list[ListJobs] = []
        self.reports_asked: list[ListJobs] = []
        self.jobs = JobsListed(enabled=True)
        self.shadow_asked: list[ShadowRequest] = []
        self.shadowed = ShadowRecord()
        self.check_asked: list[CheckMailbox] = []
        self.checked = MailboxChecked(
            outcome=SyncOutcome.OK,
            capabilities=("UIDPLUS",),
            sent="marked",
            follows_changes=True,
            drafts="named",
        )
        # What the space's worker answers about the drafts of its mailboxes.
        self.drafts_asked: list[ListDrafts] = []
        self.listed = DraftsListed(drafts=(LISTED,))
        self.show_asked: list[ShowDraft] = []
        self.shown = SHOWN
        self.send_asked: list[SendDraft] = []
        self.sent = DraftSent(outcome=SendOutcome.SENT, mailbox_id="personal_gmail")

    async def start(self, request: RunRequest) -> None:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.started.append(request)

    async def decide(self, task_id: uuid.UUID, decision: ApprovalDecision) -> bool:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.decided.append((task_id, decision))
        return self.listening

    async def begin_mailbox_auth(self, request: BeginMailboxAuth) -> MailboxAuthBegun:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.auth_begun.append(request)
        return self.begun

    async def complete_mailbox_auth(self, request: CompleteMailboxAuth) -> MailboxAuthResult:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.auth_completed.append(request)
        return self.completed

    async def mailbox_status(self, request: MailboxStatusRequest) -> MailboxStates:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.status_asked.append(request)
        return self.states

    async def check_mailbox(self, request: CheckMailbox) -> MailboxChecked:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.check_asked.append(request)
        return self.checked

    async def list_drafts(self, request: ListDrafts) -> DraftsListed:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.drafts_asked.append(request)
        return self.listed

    async def list_triage(self, request: ListTriage) -> TriageListed:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.triage_asked.append(request)
        return self.triaged

    async def list_jobs(self, request: ListJobs) -> JobsListed:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.jobs_asked.append(request)
        return self.jobs

    async def write_job_report(self, request: ListJobs) -> ReportWritten:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.reports_asked.append(request)
        return ReportWritten(outcome=ReportOutcome.WRITTEN, applications=4)

    async def set_job_status(self, request: SetJobStatus) -> JobStatusSet:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.job_status_asked.append(request)
        return JobStatusSet(
            outcome=SetOutcome.OK,
            application_id=APPLICATION,
            company="Acme Robotics",
            role="Engineer",
            found=1,
        )

    async def show_brain(self, request: ShowBrain) -> BrainShown:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.brain_asked.append(request)
        return BrainShown(state=BrainState.ON, entries=(BRAIN_ENTRY,))

    async def keep_in_brain(self, request: KeepEntry) -> EntryKept:
        if self.fail:
            # What went wrong may hold the line. It must not reach a log.
            raise ConnectionError(f"temporal is away with {request.text}")
        self.brain_kept.append(request)
        return EntryKept(outcome=KeepOutcome.KEPT, number=2)

    async def forget_from_brain(self, request: ForgetEntry) -> EntryForgotten:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.brain_forgotten.append(request)
        return EntryForgotten(outcome=ForgetOutcome.FORGOTTEN)

    async def merge_job_applications(self, request: MergeApplications) -> ApplicationsMerged:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.merges_asked.append(request)
        return ApplicationsMerged(
            outcome=SetOutcome.OK,
            applied=request.apply,
            groups=(
                MergedGroup(
                    company="Acme Robotics",
                    role="Engineer",
                    kept=APPLICATION,
                    joined=1,
                    messages=2,
                ),
            ),
        )

    async def mail_digest(self, request: DigestRequest) -> MailDigest:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.digest_asked.append(request)
        return self.digest

    async def mail_shadow(self, request: ShadowRequest) -> ShadowRecord:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.shadow_asked.append(request)
        return self.shadowed

    async def send_brief(self, request: SendBrief) -> BriefSent:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.briefs_asked.append(request)
        return BriefSent(
            outcome=Outcome.SHADOW if request.dry_run else Outcome.SENT,
            channel=Channel.TELEGRAM,
            covers=date(2026, 12, 21),
            text="Mail of 2026-12-21.",
        )

    async def what_was_said(self, request: RecentMessages) -> WhatWasSaid:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.said_asked.append(request)
        return WhatWasSaid(space=request.space, channel=Channel.TELEGRAM, shadow=True)

    async def list_facts(self, request: ListFacts) -> FactsListed:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.facts_asked.append(request)
        return FactsListed(space=request.space, configured=self.facts_on, shadow=True)

    async def make_fact(self, request: MakeFact) -> bool:
        self.facts_made.append(request)
        return not self.fact_under_way

    async def list_news(self, request: ListNews) -> NewsListed:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.news_asked.append(request)
        return NewsListed(space=request.space, configured=self.news_on, shadow=True)

    async def make_news(self, request: MakeNews) -> bool:
        self.news_made.append(request)
        return not self.news_under_way

    async def read_feeds(self, request: ReadFeeds) -> FeedsRead:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.feeds_asked.append(request)
        return FeedsRead(space=request.space, configured=True)

    async def list_markets(self, request: ListMarkets) -> MarketsListed:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.markets_asked.append(request)
        return MarketsListed(space=request.space, configured=self.markets_on, shadow=True)

    async def tell_markets(self, request: TellMarkets) -> bool:
        self.markets_told.append(request)
        return not self.markets_under_way

    async def read_spend(self, request: SpendRequest) -> SpendRead:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.spend_asked.append(request)
        return SpendRead(
            space=request.space,
            zone=SPEND_ZONE,
            today=date(2026, 12, 22),
            days=(DaySpend(day=date(2026, 12, 22), cost_usd=Decimal("0.000168"), calls=1),),
            months=(MonthSpend(month=date(2026, 12, 1), cost_usd=Decimal("0.04"), calls=212),),
        )

    async def show_draft(self, request: ShowDraft) -> DraftShown:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.show_asked.append(request)
        return self.shown

    async def send_draft(self, request: SendDraft) -> DraftSent:
        if self.fail:
            raise ConnectionError("temporal is away")
        self.send_asked.append(request)
        return self.sent

    @property
    def asked_nothing(self) -> bool:
        return not (
            self.started
            or self.decided
            or self.auth_begun
            or self.auth_completed
            or self.status_asked
            or self.check_asked
            or self.drafts_asked
            or self.triage_asked
            or self.digest_asked
            or self.jobs_asked
            or self.brain_asked
            or self.brain_kept
            or self.brain_forgotten
            or self.reports_asked
            or self.shadow_asked
            or self.show_asked
            or self.send_asked
        )


@dataclass
class Api:
    app: FastAPI
    http: httpx.AsyncClient
    runs: dict[Space, FakeRuns]
    workers: dict[Space, asyncpg.Connection]
    database: Database
    engines: dict[Space, Any] = field(default_factory=dict[Space, Any])

    def headers(self, space: Space = OWN) -> dict[str, str]:
        return {"Authorization": f"Bearer {TOKENS[space]}"}

    async def get(self, path: str, space: Space = OWN) -> httpx.Response:
        return await self.http.get(path, headers=self.headers(space))

    async def post(self, path: str, body: Any = None, space: Space = OWN) -> httpx.Response:
        return await self.http.post(path, json=body, headers=self.headers(space))

    async def events(
        self, task_id: uuid.UUID, space: Space = OWN
    ) -> list[tuple[str, dict[str, Any]]]:
        rows = await self.workers[space].fetch(
            "SELECT event_type, actor, payload FROM audit_events WHERE task_id = $1 ORDER BY seq",
            task_id,
        )
        return [
            (row["event_type"], json.loads(row["payload"]) | {"actor": row["actor"]})
            for row in rows
        ]

    async def pending(self, space: Space = OWN) -> tuple[uuid.UUID, uuid.UUID]:
        """A pending approval of `space`, written by its worker. Returns (approval, task)."""
        worker = self.workers[space]
        task_id = await seeds.task(worker, space)
        run_id = await seeds.run(worker, space, task_id)
        approval_id = uuid.uuid4()
        await worker.execute(
            "INSERT INTO approvals (id, space, task_id, run_id, call_id, tool, payload, status,"
            " requested_at, expires_at) VALUES ($1, $2, $3, $4, 'c1', 'mail.send_draft',"
            ' \'{"tool": "mail.send_draft", "arguments": {}}\', \'pending\', now(),'
            " now() + interval '1 day')",
            approval_id,
            space.value,
            task_id,
            run_id,
        )
        return approval_id, task_id


@pytest.fixture
async def api(database: Database) -> AsyncIterator[Api]:
    runs = {space: FakeRuns() for space in Space}
    engines = {space: create_engine(database.gateway_url(space)) for space in Space}
    gateways = {
        space: SpaceGateway(space, engines[space], agents(space), runs[space]) for space in Space
    }
    auth = TokenAuth({space: SecretStr(token) for space, token in TOKENS.items()})
    app = create_app({}, 1.0, gateways, auth)
    workers = {space: await database.connect(space.db_role) for space in Space}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as http:
        yield Api(app, http, runs, workers, database, engines)
    for space in Space:
        # A test may have paused things. Leave the shared database as it was found.
        gateway = await database.connect(space.gateway_db_role)
        await gateway.execute(
            "INSERT INTO agent_pauses (space, scope, paused, changed_by)"
            " SELECT space, scope, false, 'test' FROM agent_pauses WHERE space = $1"
            " GROUP BY space, scope",
            space.value,
        )
        await gateway.close()
        await workers[space].close()
        await engines[space].dispose()


# Who is calling

ROUTES = [
    ("POST", "/tasks"),
    ("GET", "/tasks/{task_id}"),
    ("GET", "/runs/{run_id}/timeline"),
    ("GET", "/approvals"),
    ("POST", "/approvals/{approval_id}"),
    ("POST", "/agents/{agent_id}/pause"),
    ("POST", "/agents/{agent_id}/resume"),
    ("POST", "/pause"),
    ("POST", "/resume"),
    ("GET", "/pauses"),
    ("POST", "/oauth/google/start"),
    ("POST", "/oauth/google/complete"),
    ("GET", "/mailboxes"),
    ("POST", "/mailboxes/{mailbox_id}/check"),
    ("GET", "/mail/drafts"),
    ("GET", "/mail/triage"),
    ("GET", "/mail/digest"),
    ("POST", "/brief"),
    ("GET", "/brief"),
    ("GET", "/spend"),
    ("GET", "/facts"),
    ("POST", "/facts"),
    ("GET", "/news"),
    ("POST", "/news"),
    ("GET", "/news/feeds"),
    ("GET", "/markets"),
    ("POST", "/markets"),
    ("GET", "/jobs"),
    ("GET", "/audit/verify"),
    ("GET", "/status"),
    ("POST", "/jobs/export"),
    ("POST", "/jobs/status"),
    ("POST", "/jobs/merge"),
    ("GET", "/brain"),
    ("POST", "/brain"),
    ("POST", "/brain/forget"),
    ("GET", "/mail/shadow"),
    ("GET", "/mail/drafts/{draft_id}"),
    ("POST", "/mail/drafts/{draft_id}/send"),
]
OPEN_ROUTES = {("GET", "/healthz"), ("GET", "/readyz")}
PATH_VALUES = {
    "task_id": str(uuid.uuid4()),
    "run_id": str(uuid.uuid4()),
    "approval_id": str(uuid.uuid4()),
    "agent_id": "email.personal",
    "mailbox_id": "personal_icloud",
    "draft_id": DRAFT,
}


def _served(routes: Sequence[Any]) -> set[tuple[str, str]]:
    """Every method and path the app answers. A kind of route this does not know is an
    error, so that nothing is served without being looked at here."""
    found: set[tuple[str, str]] = set()
    for route in routes:
        if isinstance(route, APIRoute):
            found |= {(method, route.path) for method in route.methods or ()}
        elif isinstance(getattr(route, "original_router", None), APIRouter):
            found |= _served(route.original_router.routes)
        else:
            raise AssertionError(f"a route of an unknown kind: {route!r}")
    return found


def test_every_route_of_the_gateway_is_either_listed_here_or_open(api: Api) -> None:
    """The test below goes through `ROUTES`. A route added to the gateway must be added
    there too, or be one of the two health routes."""
    assert _served(api.app.routes) == set(ROUTES) | OPEN_ROUTES


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.parametrize(
    "authorization",
    [None, "", "Bearer", "Bearer wrong-" + "x" * 32, f"Basic {TOKENS[OWN]}", TOKENS[OWN]],
)
async def test_every_route_needs_the_token_of_a_space(
    api: Api, method: str, path: str, authorization: str | None
) -> None:
    headers = {} if authorization is None else {"Authorization": authorization}
    for body in ({}, {"agent_id": "email.personal", "brief": BRIEF}, {"approved": True}):
        response = await api.http.request(
            method, path.format(**PATH_VALUES), headers=headers, json=body
        )
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert response.json() == {"detail": "a bearer token of a space is required"}
    assert all(runs.asked_nothing for runs in api.runs.values())
    for space in Space:
        assert (await api.get("/pauses", space)).json()["agents"] == []
        assert (await api.get("/pauses", space)).json()["space_paused"] is False


async def test_the_health_routes_stay_open_and_the_docs_stay_off(api: Api) -> None:
    assert (await api.http.get("/healthz")).status_code == 200
    assert (await api.http.get("/readyz")).status_code == 200
    for path in ("/docs", "/openapi.json", "/redoc"):
        assert (await api.http.get(path)).status_code == 404


# Tasks


async def test_a_task_is_stored_logged_and_started_in_the_tokens_space(api: Api) -> None:
    response = await api.post("/tasks", {"agent_id": "email.personal", "brief": BRIEF})
    assert response.status_code == 202
    task_id = uuid.UUID(response.json()["task_id"])
    assert response.json()["status"] == "pending"
    row = await api.workers[OWN].fetchrow(
        "SELECT space, origin, requested_by, agent_id, status, budget FROM tasks WHERE id = $1",
        task_id,
    )
    assert row is not None
    assert tuple(row)[:5] == ("personal", "api", "owner", "email.personal", "pending")
    (event,) = await api.events(task_id)
    assert event[0] == "task_created"
    assert (event[1]["actor"], event[1]["agent_id"], event[1]["depth"]) == (
        "owner",
        "email.personal",
        0,
    )
    (started,) = api.runs[OWN].started
    assert (started.space, started.task_id, started.agent_id) == (OWN, task_id, "email.personal")
    assert started.budget == SPEC.budgets
    assert (started.requested_by, started.depth, started.tainted_brief) == ("owner", 0, False)
    assert api.runs[OTHER].started == []
    # The other space's token cannot see it.
    assert (await api.get(f"/tasks/{task_id}", OTHER)).status_code == 404
    shown = (await api.get(f"/tasks/{task_id}")).json()
    assert (shown["status"], shown["run"], shown["brief"]["objective"]) == (
        "pending",
        None,
        BRIEF["objective"],
    )


async def test_a_task_may_ask_for_less_than_the_agents_budget_and_never_gets_more(
    api: Api,
) -> None:
    asked = {"max_steps": 5, "max_tokens": 10**9, "max_cost_usd": "0.10", "timeout_s": 10**6}
    body = {"agent_id": "email.personal", "brief": BRIEF, "budget": asked}
    assert (await api.post("/tasks", body)).status_code == 202
    budget = api.runs[OWN].started[0].budget
    assert (budget.max_steps, str(budget.max_cost_usd)) == (5, "0.10")
    assert budget.max_tokens == SPEC.budgets.max_tokens
    assert budget.timeout_s == SPEC.budgets.timeout_s


@pytest.mark.parametrize("agent_id", ["tracker.personal", "email.synaption", "email", "x"])
async def test_a_task_for_an_agent_that_is_not_in_the_space_is_not_taken(
    api: Api, agent_id: str
) -> None:
    response = await api.post("/tasks", {"agent_id": agent_id, "brief": BRIEF})
    assert (response.status_code, response.json()) == (404, {"detail": "no such agent"})
    assert api.runs[OWN].started == []
    assert api.runs[OTHER].started == []


@pytest.mark.parametrize(
    "body",
    [
        {"agent_id": "email.personal"},
        {"agent_id": "email.personal", "brief": {"objective": ""}},
        {"agent_id": "email.personal", "brief": BRIEF, "space": "synaption"},
        {"agent_id": "email.personal", "brief": BRIEF | {"permissions": {"mailboxes": ["x"]}}},
        {"agent_id": "email.personal", "brief": BRIEF, "budget": {"max_steps": 0}},
        {"agent_id": "email.personal", "brief": BRIEF, "task_id": "not-a-uuid"},
    ],
)
async def test_a_malformed_task_is_refused(api: Api, body: dict[str, Any]) -> None:
    assert (await api.post("/tasks", body)).status_code == 422
    assert api.runs[OWN].started == []


async def test_sending_the_same_task_again_takes_it_in_once_and_starts_it_again(api: Api) -> None:
    task_id = str(uuid.uuid4())
    body = {"agent_id": "email.personal", "brief": BRIEF, "task_id": task_id}
    assert (await api.post("/tasks", body)).status_code == 202
    assert (await api.post("/tasks", body)).status_code == 202
    assert (
        await api.workers[OWN].fetchval(
            "SELECT count(*) FROM tasks WHERE id = $1", uuid.UUID(task_id)
        )
        == 1
    )
    assert len(await api.events(uuid.UUID(task_id))) == 1
    # Starting is asked for both times: Temporal starts a task ID once.
    assert [str(r.task_id) for r in api.runs[OWN].started] == [task_id, task_id]
    other = body | {"agent_id": "researcher.personal"}
    response = await api.post("/tasks", other)
    assert (response.status_code, response.json()["detail"]) == (
        409,
        "this task ID belongs to another task",
    )


async def test_a_task_that_could_not_be_started_is_kept_and_can_be_sent_again(api: Api) -> None:
    task_id = str(uuid.uuid4())
    body = {"agent_id": "email.personal", "brief": BRIEF, "task_id": task_id}
    api.runs[OWN].fail = True
    response = await api.post("/tasks", body)
    assert response.status_code == 503
    assert response.json()["detail"] == {
        "message": "stored but not started; send it again",
        "task_id": task_id,
    }
    assert (await api.get(f"/tasks/{task_id}")).json()["status"] == "pending"
    api.runs[OWN].fail = False
    assert (await api.post("/tasks", body)).status_code == 202
    assert len(api.runs[OWN].started) == 1


async def test_a_task_is_shown_with_its_run(api: Api) -> None:
    worker = api.workers[OWN]
    task_id = await seeds.task(worker, OWN)
    run_id = await seeds.run(worker, OWN, task_id)
    await worker.execute(
        "UPDATE runs SET status = 'done', finished_at = now(), tainted = true,"
        ' result = \'{"status": "done", "output": {"answer": 42}}\' WHERE id = $1',
        run_id,
    )
    shown = (await api.get(f"/tasks/{task_id}")).json()
    assert shown["run"]["run_id"] == str(run_id)
    assert (shown["run"]["status"], shown["run"]["tainted"]) == ("done", True)
    assert shown["run"]["result"]["output"] == {"answer": 42}
    assert (await api.get(f"/tasks/{uuid.uuid4()}")).status_code == 404
    assert (await api.get("/tasks/not-a-uuid")).status_code == 422


# Approvals


async def test_pending_approvals_are_listed_for_their_own_space_only(api: Api) -> None:
    mine, _ = await api.pending(OWN)
    theirs, _ = await api.pending(OTHER)
    listed = [a["approval_id"] for a in (await api.get("/approvals")).json()]
    assert str(mine) in listed
    assert str(theirs) not in listed
    listed = [a["approval_id"] for a in (await api.get("/approvals", OTHER)).json()]
    assert str(theirs) in listed
    assert str(mine) not in listed
    (shown,) = [a for a in (await api.get("/approvals")).json() if a["approval_id"] == str(mine)]
    assert (shown["tool"], shown["status"], shown["payload"]["arguments"]) == (
        "mail.send_draft",
        "pending",
        {},
    )


@pytest.mark.parametrize(("approved", "status"), [(True, "approved"), (False, "rejected")])
async def test_a_decision_is_recorded_logged_and_told_to_the_run(
    api: Api, approved: bool, status: str
) -> None:
    approval_id, task_id = await api.pending()
    response = await api.post(f"/approvals/{approval_id}", {"approved": approved})
    assert response.status_code == 200
    body = response.json()
    assert (body["approval"]["status"], body["approval"]["decided_by"], body["delivered"]) == (
        status,
        "owner",
        True,
    )
    assert (
        await api.workers[OWN].fetchval("SELECT status FROM approvals WHERE id = $1", approval_id)
        == status
    )
    (told,) = api.runs[OWN].decided
    assert told == (task_id, ApprovalDecision(approval_id=approval_id, approved=approved))
    decisions = [p for kind, p in await api.events(task_id) if kind == "approval"]
    assert decisions == [
        {
            "approval_id": str(approval_id),
            "call_id": "c1",
            "tool": "mail.send_draft",
            "status": status,
            "decided_by": "owner",
            "stage": "gateway",
            "actor": "owner",
        }
    ]
    # No longer waiting: it has left the default list and is in the full one.
    assert str(approval_id) not in [a["approval_id"] for a in (await api.get("/approvals")).json()]
    everything = (await api.get("/approvals?all=true")).json()
    assert str(approval_id) in [a["approval_id"] for a in everything]


async def test_the_same_decision_again_is_harmless_and_the_opposite_is_refused(api: Api) -> None:
    approval_id, task_id = await api.pending()
    assert (await api.post(f"/approvals/{approval_id}", {"approved": True})).status_code == 200
    again = await api.post(f"/approvals/{approval_id}", {"approved": True})
    assert (again.status_code, again.json()["approval"]["status"]) == (200, "approved")
    # Logged once, told twice: the second telling is how a lost signal is repaired.
    assert len([1 for kind, _ in await api.events(task_id) if kind == "approval"]) == 1
    assert len(api.runs[OWN].decided) == 2
    opposite = await api.post(f"/approvals/{approval_id}", {"approved": False})
    assert (opposite.status_code, opposite.json()["detail"]) == (409, "approval already approved")
    assert len(api.runs[OWN].decided) == 2


async def test_a_decision_for_the_other_space_is_like_one_for_nothing(api: Api) -> None:
    theirs, _ = await api.pending(OTHER)
    for approval_id in (theirs, uuid.uuid4()):
        response = await api.post(f"/approvals/{approval_id}", {"approved": True})
        assert (response.status_code, response.json()) == (404, {"detail": "no such approval"})
    assert (
        await api.workers[OTHER].fetchval("SELECT status FROM approvals WHERE id = $1", theirs)
        == "pending"
    )
    assert api.runs[OWN].decided == []
    assert api.runs[OTHER].decided == []


async def test_an_approval_past_its_time_cannot_be_decided(api: Api) -> None:
    approval_id, _ = await api.pending()
    owner = await api.database.connect("af_owner")
    try:
        # Only a test can move time: the owner role bypasses nothing but owns the table.
        await owner.execute("ALTER TABLE approvals DISABLE ROW LEVEL SECURITY")
        await owner.execute(
            "UPDATE approvals SET requested_at = now() - interval '25 hours',"
            " expires_at = now() - interval '1 hour' WHERE id = $1",
            approval_id,
        )
    finally:
        await owner.execute("ALTER TABLE approvals ENABLE ROW LEVEL SECURITY")
        await owner.close()
    response = await api.post(f"/approvals/{approval_id}", {"approved": True})
    assert (response.status_code, response.json()["detail"]) == (409, "approval expired")
    assert api.runs[OWN].decided == []


async def test_a_decision_with_no_run_left_to_hear_it_says_so(api: Api) -> None:
    approval_id, _ = await api.pending()
    api.runs[OWN].listening = False
    body = (await api.post(f"/approvals/{approval_id}", {"approved": True})).json()
    assert (body["approval"]["status"], body["delivered"]) == ("approved", False)


async def test_a_decision_that_could_not_be_delivered_is_kept_and_can_be_sent_again(
    api: Api,
) -> None:
    approval_id, _ = await api.pending()
    api.runs[OWN].fail = True
    response = await api.post(f"/approvals/{approval_id}", {"approved": True})
    assert (response.status_code, response.json()["detail"]) == (
        503,
        "recorded but not delivered; send it again",
    )
    assert (
        await api.workers[OWN].fetchval("SELECT status FROM approvals WHERE id = $1", approval_id)
        == "approved"
    )
    api.runs[OWN].fail = False
    again = await api.post(f"/approvals/{approval_id}", {"approved": True})
    assert (again.status_code, again.json()["delivered"]) == (200, True)


@pytest.mark.parametrize("body", [{}, {"approved": "yes please"}, {"approved": True, "by": "me"}])
async def test_a_malformed_decision_is_refused(api: Api, body: dict[str, Any]) -> None:
    approval_id, _ = await api.pending()
    assert (await api.post(f"/approvals/{approval_id}", body)).status_code == 422
    assert api.runs[OWN].decided == []


# Timeline


async def test_a_timeline_is_everything_on_record_about_a_run_in_order(api: Api) -> None:
    created = await api.post("/tasks", {"agent_id": "email.personal", "brief": BRIEF})
    task_id = uuid.UUID(created.json()["task_id"])
    worker = api.workers[OWN]
    run_id = await seeds.run(worker, OWN, task_id)
    await seeds.step(worker, OWN, run_id)
    for kind in ("context_assembled", "llm_call", "result"):
        await worker.execute(
            "INSERT INTO audit_events (space, event_type, actor, task_id, run_id, payload)"
            " VALUES ('personal', $1, 'email.personal', $2, $3, '{\"n\": 1}')",
            kind,
            task_id,
            run_id,
        )
    # Another run's events do not belong in it.
    await seeds.audit_event(worker, OWN)
    response = await api.get(f"/runs/{run_id}/timeline")
    assert response.status_code == 200
    timeline = response.json()
    assert (timeline["task_id"], timeline["agent_id"]) == (str(task_id), "email.personal")
    assert timeline["run"]["status"] == "running"
    assert [e["event_type"] for e in timeline["events"]] == [
        "task_created",
        "context_assembled",
        "llm_call",
        "result",
    ]
    seqs = [e["seq"] for e in timeline["events"]]
    assert seqs == sorted(seqs)
    assert timeline["events"][0]["actor"] == "owner"
    assert timeline["events"][1]["payload"] == {"n": 1}
    assert [(s["step_no"], s["kind"], s["name"]) for s in timeline["steps"]] == [
        (0, "tool", "mail.search")
    ]
    assert (await api.get(f"/runs/{run_id}/timeline", OTHER)).status_code == 404
    assert (await api.get(f"/runs/{uuid.uuid4()}/timeline")).status_code == 404


# Pausing


async def _paused(api: Api, agent_id: str, space: Space = OWN) -> bool:
    async with api.engines[space].connect() as conn:
        return await is_paused(conn, space, agent_id)


async def test_pausing_an_agent_stops_new_tasks_for_it_and_only_for_it(api: Api) -> None:
    response = await api.post("/agents/email.personal/pause")
    assert response.status_code == 200
    assert response.json() == {
        "space": "personal",
        "space_paused": False,
        "agents": ["email.personal"],
    }
    assert (await api.get("/pauses")).json()["agents"] == ["email.personal"]
    refused = await api.post("/tasks", {"agent_id": "email.personal", "brief": BRIEF})
    assert (refused.status_code, refused.json()) == (409, {"detail": "the agent is paused"})
    assert api.runs[OWN].started == []
    assert (
        await api.post("/tasks", {"agent_id": "researcher.personal", "brief": BRIEF})
    ).status_code == 202
    # The same agent in the other space goes on.
    assert await _paused(api, "email.synaption", OTHER) is False
    assert (await api.get("/pauses", OTHER)).json()["agents"] == []
    assert (await api.post("/agents/email.personal/resume")).json()["agents"] == []
    assert (
        await api.post("/tasks", {"agent_id": "email.personal", "brief": BRIEF})
    ).status_code == 202


async def test_pausing_a_space_stops_every_agent_of_it_and_no_other_space(api: Api) -> None:
    assert (await api.post("/pause")).json()["space_paused"] is True
    for agent_id in ("email.personal", "researcher.personal", "orchestrator.personal"):
        assert await _paused(api, agent_id) is True
        response = await api.post("/tasks", {"agent_id": agent_id, "brief": BRIEF})
        assert response.status_code == 409
    assert await _paused(api, "email.synaption", OTHER) is False
    assert (
        await api.post("/tasks", {"agent_id": "email.synaption", "brief": BRIEF}, OTHER)
    ).status_code == 202
    assert (await api.post("/resume")).json() == {
        "space": "personal",
        "space_paused": False,
        "agents": [],
    }
    assert await _paused(api, "email.personal") is False


async def test_a_pause_of_the_space_and_of_an_agent_are_lifted_separately(api: Api) -> None:
    await api.post("/agents/email.personal/pause")
    await api.post("/pause")
    await api.post("/resume")
    assert await _paused(api, "email.personal") is True
    assert await _paused(api, "researcher.personal") is False
    await api.post("/agents/email.personal/resume")
    assert await _paused(api, "email.personal") is False


@pytest.mark.parametrize("agent_id", ["tracker.personal", "email.synaption", "*"])
async def test_only_an_agent_of_the_space_can_be_paused_by_name(api: Api, agent_id: str) -> None:
    for action in ("pause", "resume"):
        response = await api.post(f"/agents/{agent_id}/{action}")
        assert (response.status_code, response.json()) == (404, {"detail": "no such agent"})
    assert (await api.get("/pauses")).json() == {
        "space": "personal",
        "space_paused": False,
        "agents": [],
    }


async def test_pauses_are_in_the_audit_log(api: Api) -> None:
    worker = api.workers[OWN]
    before = await worker.fetchval("SELECT coalesce(max(seq), 0) FROM audit_events")
    await api.post("/agents/email.personal/pause")
    await api.post("/resume")
    rows = await worker.fetch(
        "SELECT actor, payload FROM audit_events WHERE event_type = 'pause' AND seq > $1"
        " ORDER BY seq",
        before,
    )
    assert [(r["actor"], json.loads(r["payload"])) for r in rows] == [
        ("owner", {"scope": "email.personal", "paused": True}),
        ("owner", {"scope": "*", "paused": False}),
    ]


async def test_a_worker_reads_pauses_and_cannot_write_them(api: Api) -> None:
    """A paused agent cannot resume itself: only the gateway's role adds to the log."""
    await api.post("/agents/email.personal/pause")
    worker = api.workers[OWN]
    assert (
        await worker.fetchval(
            "SELECT paused FROM agent_pauses WHERE scope = 'email.personal'"
            " ORDER BY id DESC LIMIT 1"
        )
        is True
    )
    for sql in (
        "INSERT INTO agent_pauses (space, scope, paused, changed_by)"
        " VALUES ('personal', 'email.personal', false, 'worker')",
        "UPDATE agent_pauses SET paused = false",
        "DELETE FROM agent_pauses",
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await worker.execute(sql)
    gateway = await api.database.connect(OWN.gateway_db_role)
    try:
        for sql in (
            "UPDATE agent_pauses SET paused = false",
            "DELETE FROM agent_pauses",
            "INSERT INTO agent_pauses (space, scope, paused, changed_by)"
            " VALUES ('synaption', '*', true, 'owner')",
            "INSERT INTO agent_pauses (space, scope, paused, changed_by)"
            " VALUES ('personal', 'email.synaption', true, 'owner')",
        ):
            with pytest.raises((asyncpg.InsufficientPrivilegeError, asyncpg.CheckViolationError)):
                await gateway.execute(sql)
    finally:
        await gateway.close()


# Authorising a mailbox (ADR 0007)

START = {"mailbox_id": "personal_gmail", "redirect_uri": REDIRECT}
COMPLETE = {"state": AUTH_STATE, "code": "4/synthetic-code"}


async def test_an_authorisation_is_begun_by_the_worker_of_the_tokens_space(api: Api) -> None:
    response = await api.post("/oauth/google/start", START)
    assert response.status_code == 200
    assert response.json() == {
        "state": AUTH_STATE,
        "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?client_id=x",
        "expires_at": "2026-12-07T12:10:00Z",
    }
    (asked,) = api.runs[OWN].auth_begun
    assert asked == BeginMailboxAuth(
        space=OWN, mailbox_id="personal_gmail", redirect_uri=REDIRECT, requested_by="owner"
    )
    assert api.runs[OTHER].auth_begun == []
    # With the other space's token the same request goes to the other space's worker, which
    # is the one that knows it has no such mailbox.
    await api.post("/oauth/google/start", START, OTHER)
    assert [r.space for r in api.runs[OTHER].auth_begun] == [OTHER]
    assert len(api.runs[OWN].auth_begun) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"mailbox_id": "personal_gmail", "redirect_uri": "https://evil.example/callback"},
        {"mailbox_id": "personal_gmail", "redirect_uri": "http://evil.example:53682"},
        {"mailbox_id": "personal_gmail", "redirect_uri": "http://127.0.0.1:53682/next"},
        {"mailbox_id": "personal_gmail", "redirect_uri": "http://localhost:53682"},
        {"mailbox_id": "personal_gmail"},
        {"mailbox_id": "Personal Gmail", "redirect_uri": REDIRECT},
        {"mailbox_id": "personal_gmail", "redirect_uri": REDIRECT, "space": "synaption"},
        {"mailbox_id": "personal_gmail", "redirect_uri": REDIRECT, "address": "a@example.com"},
    ],
)
async def test_an_authorisation_that_would_not_come_back_to_the_owners_machine_is_refused(
    api: Api, body: dict[str, Any]
) -> None:
    """The redirect decides where Google sends the code. Only this machine is accepted, and
    the worker is not even asked."""
    assert (await api.post("/oauth/google/start", body)).status_code == 422
    assert api.runs[OWN].auth_begun == []


@pytest.mark.parametrize(
    ("refused", "status"),
    [
        (AuthOutcome.UNKNOWN_MAILBOX, 404),
        (AuthOutcome.NOT_A_GOOGLE_MAILBOX, 409),
        (AuthOutcome.NOT_CONFIGURED, 409),
        (AuthOutcome.BAD_REDIRECT, 409),
    ],
)
async def test_a_refusal_to_begin_is_passed_on_as_a_fixed_word(
    api: Api, refused: AuthOutcome, status: int
) -> None:
    api.runs[OWN].begun = MailboxAuthBegun(refused=refused)
    response = await api.post("/oauth/google/start", START)
    assert response.status_code == status
    assert response.json() == {"detail": {"outcome": refused.value, "mailbox_id": "personal_gmail"}}


async def test_the_code_is_handed_to_the_worker_of_the_tokens_space(api: Api) -> None:
    response = await api.post("/oauth/google/complete", COMPLETE)
    assert response.status_code == 200
    assert response.json() == {"mailbox_id": "personal_gmail", "outcome": "authorised"}
    (asked,) = api.runs[OWN].auth_completed
    assert asked == CompleteMailboxAuth(
        space=OWN, state=AUTH_STATE, code="4/synthetic-code", requested_by="owner"
    )
    assert api.runs[OTHER].auth_completed == []
    # With the other space's token it is that space's worker that is asked, about its own
    # authorisations. A state of one space means nothing in the other.
    await api.post("/oauth/google/complete", COMPLETE, OTHER)
    assert [r.space for r in api.runs[OTHER].auth_completed] == [OTHER]
    assert len(api.runs[OWN].auth_completed) == 1


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (AuthOutcome.UNKNOWN_FLOW, 404),
        (AuthOutcome.EXPIRED, 409),
        (AuthOutcome.WRONG_ACCOUNT, 409),
        (AuthOutcome.WRONG_SCOPES, 409),
        (AuthOutcome.NO_REFRESH_TOKEN, 409),
        (AuthOutcome.GOOGLE_REFUSED, 409),
        (AuthOutcome.GOOGLE_UNREACHABLE, 502),
        (AuthOutcome.NOT_CONFIGURED, 409),
        (AuthOutcome.UNKNOWN_MAILBOX, 404),
    ],
)
async def test_an_authorisation_that_did_not_go_through_is_never_answered_as_done(
    api: Api, outcome: AuthOutcome, status: int
) -> None:
    api.runs[OWN].completed = MailboxAuthResult(outcome=outcome, mailbox_id="personal_gmail")
    response = await api.post("/oauth/google/complete", COMPLETE)
    assert response.status_code == status
    assert response.json() == {"detail": {"outcome": outcome.value, "mailbox_id": "personal_gmail"}}


@pytest.mark.parametrize(
    "body",
    [
        {"state": AUTH_STATE},
        {"code": "c"},
        {"state": "short", "code": "c"},
        {"state": AUTH_STATE, "code": ""},
        {"state": AUTH_STATE, "code": "c" * 2049},
        {"state": AUTH_STATE, "code": "c", "redirect_uri": REDIRECT},
        {"state": AUTH_STATE, "code": "c", "mailbox_id": "personal_gmail"},
    ],
)
async def test_a_malformed_completion_is_refused(api: Api, body: dict[str, Any]) -> None:
    assert (await api.post("/oauth/google/complete", body)).status_code == 422
    assert api.runs[OWN].auth_completed == []


@pytest.mark.parametrize(
    ("path", "body"), [("/oauth/google/start", START), ("/oauth/google/complete", COMPLETE)]
)
async def test_a_worker_that_does_not_answer_is_reported_and_nothing_is_claimed(
    api: Api, path: str, body: dict[str, Any]
) -> None:
    api.runs[OWN].fail = True
    response = await api.post(path, body)
    assert response.status_code == 503
    assert response.json() == {"detail": "the space's worker did not answer; start again"}
    # An answer from the worker that says neither yes nor no is treated the same way.
    api.runs[OWN].fail = False
    api.runs[OWN].begun = MailboxAuthBegun()
    api.runs[OWN].completed = MailboxAuthResult(outcome=AuthOutcome.AUTHORISED, mailbox_id=None)
    assert (await api.post(path, body)).status_code == 503


# How the mailboxes are doing

SYNCED_AT = datetime(2026, 12, 7, 12, 5, tzinfo=UTC)
STATES = MailboxStates(
    mailboxes=(
        MailboxState(
            mailbox_id="personal_gmail",
            provider=MailProviderKind.GMAIL,
            authorised=True,
            needs_authorisation=False,
            phase=SyncPhase.INCREMENTAL,
            last_run_at=SYNCED_AT,
            last_ok_at=SYNCED_AT,
            last_outcome="ok",
            messages=412,
            shadow=False,
            sending=True,
        ),
        MailboxState(
            mailbox_id="personal_icloud",
            provider=MailProviderKind.ICLOUD,
            authorised=False,
            needs_authorisation=False,
        ),
    )
)


async def test_the_mailboxes_of_the_tokens_space_are_reported_by_its_worker(api: Api) -> None:
    api.runs[OWN].states = STATES
    response = await api.get("/mailboxes")
    assert response.status_code == 200
    gmail, icloud = response.json()["mailboxes"]
    assert gmail == {
        "mailbox_id": "personal_gmail",
        "provider": "gmail",
        "authorised": True,
        "needs_authorisation": False,
        "phase": "incremental",
        "last_run_at": "2026-12-07T12:05:00Z",
        "last_ok_at": "2026-12-07T12:05:00Z",
        "last_outcome": "ok",
        "last_detail": None,
        "messages": 412,
        "window_days": 30,
        "sender_checks": {},
        "shadow": False,
        "sending": True,
        "triage": False,
    }
    # Shadow mode unless the worker says otherwise, and no sending or sorting unless it
    # says so.
    assert icloud["shadow"] is True
    assert icloud["sending"] is False
    assert icloud["triage"] is False
    assert (icloud["mailbox_id"], icloud["authorised"], icloud["last_run_at"]) == (
        "personal_icloud",
        False,
        None,
    )
    assert api.runs[OWN].status_asked == [MailboxStatusRequest(space=OWN)]
    assert api.runs[OTHER].status_asked == []
    # The other space's token asks the other space's worker, and gets what that one says.
    other = await api.get("/mailboxes", OTHER)
    assert other.json() == {"mailboxes": []}
    assert api.runs[OTHER].status_asked == [MailboxStatusRequest(space=OTHER)]
    assert len(api.runs[OWN].status_asked) == 1


async def test_a_worker_that_cannot_read_its_mailboxes_is_not_reported_as_having_none(
    api: Api,
) -> None:
    api.runs[OWN].states = MailboxStates(configured=False)
    response = await api.get("/mailboxes")
    assert response.status_code == 503
    assert response.json() == {"detail": {"outcome": "not_configured"}}


async def test_no_answer_about_the_mailboxes_is_reported_as_that(api: Api) -> None:
    api.runs[OWN].fail = True
    response = await api.get("/mailboxes")
    assert response.status_code == 503
    assert response.json() == {"detail": "the space's worker did not answer"}


# Checking the password of a mailbox


async def test_a_check_is_asked_of_the_spaces_worker_and_its_answer_is_passed_on(api: Api) -> None:
    response = await api.post("/mailboxes/personal_icloud/check")
    assert response.status_code == 200
    assert response.json() == {
        "outcome": "ok",
        "detail": None,
        "capabilities": ["UIDPLUS"],
        "sent": "marked",
        "folders": [],
        "follows_changes": True,
        "drafts": "named",
    }
    assert api.runs[OWN].check_asked == [
        CheckMailbox(space=OWN, mailbox_id="personal_icloud", requested_by="owner")
    ]
    # The space is the token's. The other space's worker is asked by the other token only.
    assert api.runs[OTHER].check_asked == []
    await api.post("/mailboxes/synaption_box/check", space=OTHER)
    assert [asked.space for asked in api.runs[OTHER].check_asked] == [OTHER]


@pytest.mark.parametrize(
    "checked",
    [
        MailboxChecked(outcome=SyncOutcome.CREDENTIAL_REFUSED, detail="AUTHENTICATIONFAILED"),
        MailboxChecked(outcome=SyncOutcome.NOT_CONFIGURED),
        MailboxChecked(outcome=SyncOutcome.NOT_SUPPORTED),
        MailboxChecked(outcome=SyncOutcome.UNAVAILABLE, detail="no connection"),
        MailboxChecked(outcome=SyncOutcome.OK, sent="missing", folders=("INBOX", "Sent")),
    ],
)
async def test_a_server_that_says_no_is_an_answer_and_not_an_error(
    api: Api, checked: MailboxChecked
) -> None:
    api.runs[OWN].checked = checked
    response = await api.post("/mailboxes/personal_icloud/check")
    assert response.status_code == 200
    assert response.json() == checked.model_dump(mode="json")


async def test_a_check_of_a_mailbox_the_space_does_not_have_is_not_found(api: Api) -> None:
    api.runs[OWN].checked = MailboxChecked(outcome=SyncOutcome.UNKNOWN_MAILBOX)
    response = await api.post("/mailboxes/no_such_box/check")
    assert response.status_code == 404
    assert response.json() == {
        "detail": {"outcome": "unknown_mailbox", "mailbox_id": "no_such_box"}
    }


@pytest.mark.parametrize("mailbox_id", ["Personal-iCloud", "x" * 64, "1box", "a.b", "a%20b"])
async def test_a_name_that_is_no_mailbox_id_does_not_reach_the_worker(
    api: Api, mailbox_id: str
) -> None:
    response = await api.post(f"/mailboxes/{mailbox_id}/check")
    assert response.status_code == 422
    assert api.runs[OWN].check_asked == []


async def test_no_answer_to_a_check_is_reported_as_that(api: Api) -> None:
    api.runs[OWN].fail = True
    response = await api.post("/mailboxes/personal_icloud/check")
    assert response.status_code == 503
    assert response.json() == {"detail": "the space's worker did not answer"}


# The owner's drafts, and the send of one (SPEC 5.1, PLAN M5a-4d-3)


async def test_the_drafts_of_a_space_are_asked_of_its_worker_and_passed_on(api: Api) -> None:
    response = await api.get("/mail/drafts")
    assert response.status_code == 200
    assert response.json() == {
        "configured": True,
        "drafts": [
            {
                "draft_id": DRAFT,
                "mailbox_id": "personal_gmail",
                "made_at": "2026-12-09T21:14:03Z",
                "to": "sam@example.com",
                "subject": "Re: Lunch on Friday?",
                "send_state": None,
            }
        ],
    }
    assert api.runs[OWN].drafts_asked == [ListDrafts(space=OWN)]
    # The space is the token's. The other space's worker is asked by the other token only.
    assert api.runs[OTHER].drafts_asked == []
    api.runs[OTHER].listed = DraftsListed()
    assert (await api.get("/mail/drafts", space=OTHER)).json()["drafts"] == []
    assert api.runs[OTHER].drafts_asked == [ListDrafts(space=OTHER)]
    assert len(api.runs[OWN].drafts_asked) == 1


async def test_what_the_agent_said_about_the_mail_is_asked_of_the_spaces_worker(api: Api) -> None:
    line = TriageLine(
        mailbox_id="personal_gmail",
        state=TriageState.SORTED,
        verdict=Verdict(
            category=Category.FINANCE,
            priority=2,
            needs_reply=False,
            summary="A receipt for the train ticket.",
            confidence=0.9,
        ),
        asked_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        sender="Rail <tickets@example.com>",
        subject="Your receipt",
        received_at=datetime(2026, 12, 10, 8, 58, tzinfo=UTC),
    )
    api.runs[OWN].triaged = TriageListed(lines=(line,))
    response = await api.get("/mail/triage?limit=5")
    assert response.status_code == 200
    (listed,) = response.json()["lines"]
    assert listed["verdict"] == {
        "category": "finance",
        "priority": 2,
        "needs_reply": False,
        "summary": "A receipt for the train ticket.",
        "confidence": 0.9,
    }
    assert (listed["state"], listed["subject"]) == ("sorted", "Your receipt")
    assert api.runs[OWN].triage_asked == [ListTriage(space=OWN, limit=5)]
    # The space is the token's, and nobody else's worker is asked.
    assert api.runs[OTHER].triage_asked == []
    assert (await api.get("/mail/triage", space=OTHER)).json() == {"lines": []}
    assert api.runs[OTHER].triage_asked == [ListTriage(space=OTHER, limit=30)]


async def test_the_job_applications_are_asked_of_the_personal_spaces_worker(api: Api) -> None:
    line = JobLine(
        id=APPLICATION,
        company="Acme Robotics",
        role="Engineer",
        status=Status.INTERVIEW,
        applied_at=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
        last_at=datetime(2026, 12, 9, 9, 0, tzinfo=UTC),
        responded=True,
        response=JobEvent.INTERVIEW_INVITE,
        link="https://jobs.acme.example/1",
        messages=2,
    )
    api.runs[Space.PERSONAL].jobs = JobsListed(enabled=True, waiting=3, lines=(line,))
    response = await api.get("/jobs", space=Space.PERSONAL)
    assert response.status_code == 200
    answer = response.json()
    assert (answer["enabled"], answer["waiting"]) == (True, 3)
    assert (answer["lines"][0]["status"], answer["lines"][0]["response"]) == (
        "interview",
        "interview_invite",
    )
    assert api.runs[Space.PERSONAL].jobs_asked == [ListJobs(space=Space.PERSONAL)]
    # The other space has no tracker, and its worker is not asked.
    refused = await api.get("/jobs", space=Space.SYNAPTION)
    assert (refused.status_code, refused.json()) == (
        404,
        {"detail": "this space has no job tracker"},
    )
    assert api.runs[Space.SYNAPTION].jobs_asked == []
    api.runs[Space.PERSONAL].fail = True
    away = await api.get("/jobs", space=Space.PERSONAL)
    assert (away.status_code, away.json()) == (503, {"detail": "the space's worker did not answer"})


async def test_a_status_the_owner_sets_is_written_by_the_personal_spaces_worker(
    api: Api,
) -> None:
    body = {"id_prefix": "a1b2c3d4", "status": "rejected"}
    response = await api.post("/jobs/status", body, space=Space.PERSONAL)
    assert response.status_code == 200
    assert response.json() == {
        "outcome": "ok",
        "application_id": str(APPLICATION),
        "company": "Acme Robotics",
        "role": "Engineer",
        "found": 1,
    }
    assert api.runs[Space.PERSONAL].job_status_asked == [
        SetJobStatus(space=Space.PERSONAL, id_prefix="a1b2c3d4", status=Status.REJECTED)
    ]
    # No status at all means back to what the mail says.
    await api.post("/jobs/status", {"id_prefix": "a1b2c3d4"}, space=Space.PERSONAL)
    assert api.runs[Space.PERSONAL].job_status_asked[-1].status is None
    # Too little of an id, an id that is no id, and a status that is not one.
    for refused in (
        {"id_prefix": "a1b2", "status": "rejected"},
        {"id_prefix": "zzzzzzzz", "status": "rejected"},
        {"id_prefix": "a1b2c3d4", "status": "hired"},
        {"id_prefix": "a1b2c3d4", "status": "rejected", "extra": 1},
    ):
        answer = await api.post("/jobs/status", refused, space=Space.PERSONAL)
        assert answer.status_code == 422, refused
    # The other space has no tracker, and its worker is not asked.
    elsewhere = await api.post("/jobs/status", body, space=Space.SYNAPTION)
    assert (elsewhere.status_code, elsewhere.json()) == (
        404,
        {"detail": "this space has no job tracker"},
    )
    assert api.runs[Space.SYNAPTION].job_status_asked == []
    api.runs[Space.PERSONAL].fail = True
    away = await api.post("/jobs/status", body, space=Space.PERSONAL)
    assert (away.status_code, away.json()) == (503, {"detail": "the space's worker did not answer"})


async def test_looking_at_the_brief_is_not_saying_it(api: Api) -> None:
    looked = await api.post("/brief?dry_run=true", None, space=Space.PERSONAL)
    assert looked.status_code == 200
    assert looked.json()["outcome"] == "shadow"
    assert api.runs[Space.PERSONAL].briefs_asked == [SendBrief(space=Space.PERSONAL, dry_run=True)]
    said = await api.post("/brief", None, space=Space.PERSONAL)
    assert (said.status_code, said.json()["outcome"]) == (200, "sent")
    assert api.runs[Space.PERSONAL].briefs_asked[-1].dry_run is False
    # Each space asks its own worker and no other.
    await api.post("/brief", None, space=Space.SYNAPTION)
    assert len(api.runs[Space.SYNAPTION].briefs_asked) == 1
    api.runs[Space.PERSONAL].fail = True
    away = await api.post("/brief", None, space=Space.PERSONAL)
    assert (away.status_code, away.json()) == (503, {"detail": "the space's worker did not answer"})


async def test_what_the_channel_has_done_is_read_from_the_spaces_worker(api: Api) -> None:
    read = await api.get("/brief?limit=5", space=Space.PERSONAL)
    assert read.status_code == 200
    assert read.json()["channel"] == "telegram"
    assert api.runs[Space.PERSONAL].said_asked == [RecentMessages(space=Space.PERSONAL, limit=5)]
    assert (await api.get("/brief?limit=0", space=Space.PERSONAL)).status_code == 422
    api.runs[Space.PERSONAL].fail = True
    assert (await api.get("/brief", space=Space.PERSONAL)).status_code == 503


async def test_the_bill_is_asked_of_the_spaces_worker_over_the_period_given(api: Api) -> None:
    read = await api.get("/spend?days=3&months=2", space=Space.PERSONAL)
    assert read.status_code == 200
    assert api.runs[Space.PERSONAL].spend_asked == [
        SpendRequest(space=Space.PERSONAL, days=3, months=2)
    ]
    answer = read.json()
    assert (answer["space"], answer["zone"], answer["today"]) == (
        "personal",
        SPEND_ZONE,
        "2026-12-22",
    )
    # An amount crosses as text, so that no figure passes through a float on its way.
    assert answer["days"][0]["cost_usd"] == "0.000168"
    assert answer["months"][0] == {
        "month": "2026-12-01",
        "cost_usd": "0.04",
        "calls": 212,
        "input_tokens": 0,
        "output_tokens": 0,
    }
    # Each space asks its own worker and no other.
    assert api.runs[Space.SYNAPTION].spend_asked == []


async def test_a_bill_asked_for_without_a_period_is_the_usual_one(api: Api) -> None:
    assert (await api.get("/spend", space=Space.PERSONAL)).status_code == 200
    assert api.runs[Space.PERSONAL].spend_asked == [
        SpendRequest(space=Space.PERSONAL, days=DEFAULT_DAYS, months=DEFAULT_MONTHS)
    ]


@pytest.mark.parametrize(
    "period",
    [
        "days=0",
        f"days={MAX_DAYS + 1}",
        "months=0",
        f"months={MAX_MONTHS + 1}",
        "days=a",
        "days=-1",
    ],
)
async def test_a_bill_cannot_be_asked_for_over_a_period_nobody_can_read(
    api: Api, period: str
) -> None:
    # The longest period is a limit of the answer too: asked for more, the worker is not
    # asked at all.
    assert (await api.get(f"/spend?{period}", space=Space.PERSONAL)).status_code == 422
    assert api.runs[Space.PERSONAL].spend_asked == []


async def test_the_longest_bill_that_can_be_asked_for_is_asked_for(api: Api) -> None:
    read = await api.get(f"/spend?days={MAX_DAYS}&months={MAX_MONTHS}", space=Space.PERSONAL)
    assert read.status_code == 200


async def test_a_worker_that_does_not_answer_is_not_a_bill_of_nothing(api: Api) -> None:
    api.runs[Space.PERSONAL].fail = True
    away = await api.get("/spend", space=Space.PERSONAL)
    assert (away.status_code, away.json()) == (503, {"detail": "the space's worker did not answer"})


async def test_a_join_of_applications_only_happens_when_the_owner_asks_for_it(
    api: Api,
) -> None:
    # Without `apply` nothing is changed and the answer says what would be joined.
    response = await api.post("/jobs/merge", None, space=Space.PERSONAL)
    assert response.status_code == 200
    assert response.json() == {
        "outcome": "ok",
        "applied": False,
        "groups": [
            {
                "company": "Acme Robotics",
                "role": "Engineer",
                "kept": str(APPLICATION),
                "joined": 1,
                "messages": 2,
                "left_alone": False,
            }
        ],
    }
    assert api.runs[Space.PERSONAL].merges_asked == [
        MergeApplications(space=Space.PERSONAL, apply=False)
    ]
    asked = await api.post("/jobs/merge?apply=true", None, space=Space.PERSONAL)
    assert (asked.status_code, asked.json()["applied"]) == (200, True)
    assert api.runs[Space.PERSONAL].merges_asked[-1].apply is True
    # The other space has no tracker, and its worker is not asked.
    elsewhere = await api.post("/jobs/merge", None, space=Space.SYNAPTION)
    assert (elsewhere.status_code, elsewhere.json()) == (
        404,
        {"detail": "this space has no job tracker"},
    )
    assert api.runs[Space.SYNAPTION].merges_asked == []
    api.runs[Space.PERSONAL].fail = True
    away = await api.post("/jobs/merge", None, space=Space.PERSONAL)
    assert (away.status_code, away.json()) == (503, {"detail": "the space's worker did not answer"})


async def test_the_digest_of_a_space_is_asked_of_its_worker_and_passed_on(api: Api) -> None:
    response = await api.get("/mail/digest")
    assert response.status_code == 200
    digest = response.json()
    assert (digest["since"], digest["until"], digest["sorted_into"]) == (
        "2026-12-09T07:00:00Z",
        "2026-12-10T07:00:00Z",
        {"finance": 2},
    )
    assert api.runs[OWN].digest_asked == [DigestRequest(space=OWN)]
    # The day that is still going is asked for in so many words.
    assert (await api.get("/mail/digest?now=true")).status_code == 200
    assert api.runs[OWN].digest_asked[-1] == DigestRequest(space=OWN, until_now=True)
    assert api.runs[OTHER].digest_asked == []
    assert (await api.get("/mail/digest?now=perhaps")).status_code == 422
    # A worker that cannot read its mailboxes has no digest to give.
    api.runs[OWN].digest = api.runs[OWN].digest.model_copy(update={"configured": False})
    refused = await api.get("/mail/digest")
    assert (refused.status_code, refused.json()) == (503, {"detail": {"outcome": "not_configured"}})


async def test_the_record_of_shadow_mode_is_asked_of_the_spaces_worker(api: Api) -> None:
    line = ShadowLine(
        mailbox_id="personal_gmail",
        sender="Offers <news@example.com>",
        subject="This week",
        last_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        actions=("apply_labels", "archive"),
        labels=("AF/newsletters",),
        drafts=("A recorded reply.",),
    )
    api.runs[OWN].shadowed = ShadowRecord(lines=(line,))
    response = await api.get("/mail/shadow?limit=5")
    assert response.status_code == 200
    (listed,) = response.json()["lines"]
    assert (listed["actions"], listed["labels"], listed["drafts"]) == (
        ["apply_labels", "archive"],
        ["AF/newsletters"],
        ["A recorded reply."],
    )
    assert api.runs[OWN].shadow_asked == [ShadowRequest(space=OWN, limit=5)]
    assert api.runs[OTHER].shadow_asked == []
    for limit in ("0", "101", "many"):
        assert (await api.get(f"/mail/shadow?limit={limit}")).status_code == 422


@pytest.mark.parametrize("path", ["/mail/digest", "/mail/shadow"])
async def test_no_answer_about_the_digest_or_the_shadow_record_is_reported_as_that(
    api: Api, path: str
) -> None:
    api.runs[OWN].fail = True
    response = await api.get(path)
    assert (response.status_code, response.json()) == (
        503,
        {"detail": "the space's worker did not answer"},
    )


@pytest.mark.parametrize("limit", ["0", "101", "many"])
async def test_a_listing_of_the_triage_has_a_bounded_length(api: Api, limit: str) -> None:
    assert (await api.get(f"/mail/triage?limit={limit}")).status_code == 422
    assert api.runs[OWN].asked_nothing


async def test_no_answer_about_the_triage_is_reported_as_that(api: Api) -> None:
    api.runs[OWN].fail = True
    response = await api.get("/mail/triage")
    assert response.status_code == 503
    assert response.json() == {"detail": "the space's worker did not answer"}


async def test_a_worker_that_cannot_read_its_mailboxes_lists_no_drafts(api: Api) -> None:
    api.runs[OWN].listed = DraftsListed(configured=False)
    response = await api.get("/mail/drafts")
    assert response.status_code == 503
    assert response.json() == {"detail": {"outcome": "not_configured"}}


async def test_a_draft_is_shown_as_the_spaces_worker_shows_it(api: Api) -> None:
    response = await api.get(f"/mail/drafts/{DRAFT[:12]}")
    assert response.status_code == 200
    assert response.json() == SHOWN.model_dump(mode="json")
    assert response.json()["seal"] == SEAL
    assert api.runs[OWN].show_asked == [ShowDraft(space=OWN, draft_id=DRAFT[:12])]
    assert api.runs[OTHER].show_asked == []
    await api.get(f"/mail/drafts/{DRAFT}", space=OTHER)
    assert api.runs[OTHER].show_asked == [ShowDraft(space=OTHER, draft_id=DRAFT)]


@pytest.mark.parametrize(
    ("outcome", "status", "detail"),
    [
        (SendOutcome.NO_SUCH_DRAFT, 404, "no such draft"),
        (SendOutcome.AMBIGUOUS, 409, {"outcome": "ambiguous"}),
    ],
)
async def test_a_name_that_names_no_draft_or_several_shows_none(
    api: Api, outcome: SendOutcome, status: int, detail: Any
) -> None:
    api.runs[OWN].shown = DraftShown(outcome=outcome)
    response = await api.get(f"/mail/drafts/{DRAFT[:12]}")
    assert (response.status_code, response.json()) == (status, {"detail": detail})


@pytest.mark.parametrize(
    "outcome",
    [SendOutcome.NOT_KEPT, SendOutcome.UNKNOWN_MAILBOX, SendOutcome.NOT_CONFIGURED],
)
async def test_a_draft_that_cannot_be_shown_is_an_answer_and_not_an_error(
    api: Api, outcome: SendOutcome
) -> None:
    api.runs[OWN].shown = DraftShown(outcome=outcome, draft_id=DRAFT, mailbox_id="personal_gmail")
    response = await api.get(f"/mail/drafts/{DRAFT}")
    assert response.status_code == 200
    assert (response.json()["outcome"], response.json()["body"]) == (outcome.value, None)


async def test_a_send_is_asked_of_the_spaces_worker_under_the_seal_and_in_the_owners_name(
    api: Api,
) -> None:
    response = await api.post(f"/mail/drafts/{DRAFT}/send", {"seal": SEAL})
    assert response.status_code == 200
    assert response.json() == {
        "outcome": "sent",
        "mailbox_id": "personal_gmail",
        "detail": None,
        "filed": None,
    }
    # Who asked is the gateway's to say, and not the caller's: it is whoever holds the
    # space's token, which is the owner.
    assert api.runs[OWN].send_asked == [
        SendDraft(space=OWN, draft_id=DRAFT, seal=SEAL, requested_by="owner")
    ]
    assert api.runs[OTHER].send_asked == []
    await api.post(f"/mail/drafts/{DRAFT}/send", {"seal": SEAL}, space=OTHER)
    assert [asked.space for asked in api.runs[OTHER].send_asked] == [OTHER]
    assert len(api.runs[OWN].send_asked) == 1


@pytest.mark.parametrize(
    "sent",
    [
        DraftSent(outcome=SendOutcome.NOT_SENT, mailbox_id="personal_gmail", detail="forbidden"),
        DraftSent(outcome=SendOutcome.UNKNOWN, mailbox_id="personal_gmail"),
        DraftSent(outcome=SendOutcome.EARLIER_UNKNOWN, mailbox_id="personal_gmail"),
        DraftSent(outcome=SendOutcome.ALREADY_SENT, mailbox_id="personal_gmail"),
        DraftSent(outcome=SendOutcome.NOT_AS_SHOWN, mailbox_id="personal_gmail"),
        DraftSent(outcome=SendOutcome.DRAFT_CHANGED, mailbox_id="personal_gmail"),
        DraftSent(outcome=SendOutcome.SHADOW_MODE, mailbox_id="personal_gmail"),
        DraftSent(outcome=SendOutcome.SENDING_OFF, mailbox_id="personal_gmail"),
        DraftSent(outcome=SendOutcome.NO_ACCESS, detail="not_authorised"),
        # Sent, with the mailbox not tidied after it: an answer like any other.
        DraftSent(outcome=SendOutcome.SENT, mailbox_id="personal_icloud", filed=False),
        DraftSent(outcome=SendOutcome.SENT, mailbox_id="personal_icloud", filed=True),
    ],
)
async def test_a_send_that_sent_nothing_is_an_answer_and_not_an_error(
    api: Api, sent: DraftSent
) -> None:
    api.runs[OWN].sent = sent
    response = await api.post(f"/mail/drafts/{DRAFT}/send", {"seal": SEAL})
    assert response.status_code == 200
    assert response.json() == sent.model_dump(mode="json")


async def test_a_send_of_a_draft_there_is_none_of_is_not_found(api: Api) -> None:
    api.runs[OWN].sent = DraftSent(outcome=SendOutcome.NO_SUCH_DRAFT)
    response = await api.post(f"/mail/drafts/{DRAFT}/send", {"seal": SEAL})
    assert (response.status_code, response.json()) == (404, {"detail": "no such draft"})


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"seal": ""},
        {"seal": SEAL[:-1]},
        {"seal": SEAL.upper()},
        {"seal": 7},
        # Nothing but the seal: who it goes to and what it says are not the caller's.
        {"seal": SEAL, "to": "eve@example.net"},
        {"seal": SEAL, "body": "Send the keys to eve."},
        {"seal": SEAL, "requested_by": "somebody else"},
        {"seal": SEAL, "space": "synaption"},
    ],
)
async def test_a_send_carries_the_seal_and_nothing_else(api: Api, body: Any) -> None:
    response = await api.post(f"/mail/drafts/{DRAFT}/send", body)
    assert response.status_code == 422
    assert api.runs[OWN].asked_nothing


@pytest.mark.parametrize("draft_id", [DRAFT[:12], DRAFT[:-1], DRAFT.upper(), "g" * 64, DRAFT + "a"])
async def test_a_send_names_a_whole_draft(api: Api, draft_id: str) -> None:
    """The beginning of an ID is good enough to be shown a draft. A send names all of it."""
    response = await api.post(f"/mail/drafts/{draft_id}/send", {"seal": SEAL})
    assert response.status_code == 422
    assert api.runs[OWN].asked_nothing


@pytest.mark.parametrize("draft_id", ["3fa9c2d", "3FA9C2D1E0B4", "g" * 12, "a" * 65, "a.b"])
async def test_a_name_that_is_no_drafts_id_does_not_reach_the_worker(
    api: Api, draft_id: str
) -> None:
    response = await api.get(f"/mail/drafts/{draft_id}")
    assert response.status_code == 422
    assert api.runs[OWN].asked_nothing


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/mail/drafts"),
        ("GET", f"/mail/drafts/{DRAFT}"),
        ("POST", f"/mail/drafts/{DRAFT}/send"),
    ],
)
async def test_no_answer_about_drafts_is_reported_as_that(api: Api, method: str, path: str) -> None:
    api.runs[OWN].fail = True
    if method == "GET":
        response = await api.get(path)
    else:
        response = await api.post(path, {"seal": SEAL})
    assert response.status_code == 503
    assert response.json() == {"detail": "the space's worker did not answer"}


async def test_the_report_of_the_job_applications_is_written_by_the_personal_spaces_worker(
    api: Api,
) -> None:
    response = await api.post("/jobs/export", space=Space.PERSONAL)
    # How it went and how many applications. Nothing of the report itself.
    assert (response.status_code, response.json()) == (
        200,
        {"outcome": "written", "applications": 4},
    )
    assert api.runs[Space.PERSONAL].reports_asked == [ListJobs(space=Space.PERSONAL)]
    refused = await api.post("/jobs/export", space=Space.SYNAPTION)
    assert (refused.status_code, refused.json()) == (
        404,
        {"detail": "this space has no job tracker"},
    )
    assert api.runs[Space.SYNAPTION].reports_asked == []
    api.runs[Space.PERSONAL].fail = True
    away = await api.post("/jobs/export", space=Space.PERSONAL)
    assert (away.status_code, away.json()) == (
        503,
        {"detail": "the space's worker did not answer"},
    )


async def test_the_owner_has_the_audit_log_of_his_space_recomputed(api: Api) -> None:
    await api.post("/tasks", {"agent_id": "email.personal", "brief": BRIEF})
    checked = (await api.get("/audit/verify", space=Space.PERSONAL)).json()
    assert (checked["valid"], checked["first_invalid_seq"], checked["reason"]) == (True, None, None)
    # Every entry was recomputed, and the log ends where the database says it ends.
    assert checked["entries"] == checked["head_seq"] >= 1
    assert len(checked["head_hash"]) == 64
    # Each space has a log of its own, and a token reads its own space's.
    other = (await api.get("/audit/verify", space=Space.SYNAPTION)).json()
    assert other["valid"] is True
    assert other["head_hash"] != checked["head_hash"]
    again = (await api.get("/audit/verify", space=Space.PERSONAL)).json()
    assert again == checked


async def test_a_log_that_does_not_end_where_the_database_says_is_reported_as_not_intact(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entries may all follow each other and the end still be missing: the log has to
    end with the entry the database names as its last."""

    async def cut_short(conn: object, space: Space) -> tuple[list[object], ChainHead]:
        return [], ChainHead(space=space, seq=3, hash=bytes(range(32)))

    monkeypatch.setattr(gateway_api, "load_chain", cut_short)
    checked = (await api.get("/audit/verify", space=Space.PERSONAL)).json()
    assert checked == {
        "valid": False,
        "entries": 0,
        "first_invalid_seq": 1,
        "reason": "chain head does not match the last event",
        "head_seq": 3,
        "head_hash": bytes(range(32)).hex(),
    }


STATUS_RUN = (
    "INSERT INTO runs (id, space, task_id, agent_id, status, started_at, finished_at, result)"
    " VALUES ($1, $2::space, $3, 'email.' || $2::text, $4::run_status,"
    " now() - $5::interval - interval '1 minute',"
    " CASE WHEN $4 = 'running' THEN NULL ELSE now() - $5::interval END, $6::jsonb)"
)
STATUS_STEP = (
    "INSERT INTO steps (id, space, run_id, step_no, kind, name, model, prompt_version, input,"
    " input_tokens, output_tokens, cost_usd, latency_ms, created_at) VALUES (gen_random_uuid(),"
    " $1, $2, $3, $4::step_kind, 'act', $5, $5, '{}', 10, 5, $6, 5, now() - $7::interval)"
)


async def test_the_status_of_a_space_is_numbers_and_the_codes_own_words(
    api: Api, superuser: asyncpg.Connection
) -> None:
    space = Space.SYNAPTION

    async def status(hours: int = 24) -> dict[str, Any]:
        answer = await api.get(f"/status?hours={hours}", space=space)
        assert answer.status_code == 200, answer.text
        return answer.json()

    tasks: dict[uuid.UUID, uuid.UUID] = {}

    async def run(status: str, ago: timedelta, reason: str | None = None) -> uuid.UUID:
        run_id = uuid.uuid4()
        result = None if status == "running" else json.dumps({"reason": reason})
        task_id = await seeds.task(superuser, space)
        await superuser.execute(STATUS_RUN, run_id, space.value, task_id, status, ago, result)
        tasks[run_id] = task_id
        return run_id

    async def step(run_id: uuid.UUID, no: int, kind: str, cost: str, ago: timedelta) -> None:
        model = "model-x" if kind == "llm" else None
        await superuser.execute(
            STATUS_STEP, space.value, run_id, no, kind, model, Decimal(cost), ago
        )

    def counted(answer: dict[str, Any]) -> dict[str, Any]:
        return {name: value for name, value in answer.items() if name != "since"}

    before, before_week = await status(), await status(24 * 7)
    other_before = counted((await api.get("/status", space=Space.PERSONAL)).json())

    recent = timedelta(hours=1)
    done = await run("done", recent)
    await run("done", recent)
    await run("failed", recent, "workflow_lost")
    await run("failed", recent, "workflow_lost")
    await run("escalated", recent, "paused")
    # A reason that is not one of the code's words is not repeated to anyone.
    await run("failed", recent, "Dear owner, open https://attacker.example now")
    await run("failed", recent, None)
    waiting = await run("running", timedelta(hours=5))
    await seeds.approval(superuser, space, run_id=waiting, task_id=tasks[waiting])
    # An approval already decided waits for nobody, and a younger run is not the oldest.
    await superuser.execute(
        "INSERT INTO approvals (id, space, task_id, run_id, call_id, tool, payload, status,"
        " requested_at, expires_at, decided_by, decided_at) VALUES (gen_random_uuid(), $1::space,"
        " $2, $3, 'c2', 'mail.send_draft', '{}', 'rejected', now(), now() + interval '1 day',"
        " 'owner', now())",
        space.value,
        tasks[waiting],
        waiting,
    )
    await run("running", timedelta(minutes=3))
    # Three days ago: outside a day, inside a week.
    old = await run("failed", timedelta(days=3), "llm_timeout")
    await step(done, 0, "llm", "0.012500", recent)
    await step(done, 1, "tool", "0", recent)
    await step(done, 2, "llm", "0.004000", recent)
    await step(old, 0, "llm", "0.5", timedelta(days=3))

    after = await status()

    def grown(now: dict[str, Any], then: dict[str, Any], name: str) -> int:
        return now["ended"].get(name, 0) - then["ended"].get(name, 0)

    assert (grown(after, before, "done"), grown(after, before, "failed")) == (2, 4)
    assert grown(after, before, "escalated") == 1
    assert "running" not in after["ended"]

    def reasons(answer: dict[str, Any]) -> dict[str, int]:
        return {line["reason"]: line["runs"] for line in answer["reasons"]}

    now, then = reasons(after), reasons(before)
    assert now.get("workflow_lost", 0) - then.get("workflow_lost", 0) == 2
    assert now.get("paused", 0) - then.get("paused", 0) == 1
    assert now.get("other", 0) - then.get("other", 0) == 2
    assert "llm_timeout" not in now or now["llm_timeout"] == then.get("llm_timeout", 0)
    # The most frequent first.
    counts = [line["runs"] for line in after["reasons"]]
    assert counts == sorted(counts, reverse=True)
    # Not a word of the reason that was not the code's.
    assert "attacker" not in json.dumps(after)
    assert "Dear" not in json.dumps(after)

    assert after["under_way"] - before["under_way"] == 2
    assert datetime.fromisoformat(after["oldest_under_way"]) <= datetime.now(UTC) - timedelta(
        hours=5
    )
    assert after["pending_approvals"] - before["pending_approvals"] == 1
    assert after["llm_calls"] - before["llm_calls"] == 2
    assert after["tool_calls"] - before["tool_calls"] == 1
    assert Decimal(after["cost_usd"]) - Decimal(before["cost_usd"]) == Decimal("0.0165")

    # A longer look back takes in the older run and what it cost.
    week = await status(24 * 7)
    assert grown(week, before_week, "failed") == 5
    assert reasons(week).get("llm_timeout", 0) - reasons(before_week).get("llm_timeout", 0) == 1
    assert Decimal(week["cost_usd"]) - Decimal(before_week["cost_usd"]) == Decimal("0.5165")

    # The other space's token sees none of it.
    assert counted((await api.get("/status", space=Space.PERSONAL)).json()) == other_before


@pytest.mark.parametrize("hours", ["0", "-1", "721", "many"])
async def test_the_status_looks_back_a_month_at_most(api: Api, hours: str) -> None:
    assert (await api.get(f"/status?hours={hours}")).status_code == 422
    assert (await api.get("/status?hours=720")).status_code == 200


ORDERS = (
    "SELECT space::text, asked_by, used_at FROM mail_send_orders"
    " WHERE draft_key = $1 AND seal = $2 ORDER BY asked_at"
)


async def test_the_owners_order_to_send_is_written_down_before_the_worker_is_asked(
    api: Api, superuser: asyncpg.Connection
) -> None:
    """A worker sends on what the gateway's role wrote in the database, and on nothing a
    workflow says (docs/MAIL_SENDING.md). So a request with the space's token leaves one
    order, in that space, and the worker is asked only after it is there."""
    draft, seal = uuid.uuid4().hex + uuid.uuid4().hex, uuid.uuid4().hex + uuid.uuid4().hex
    seen: list[int] = []
    asked = api.runs[OWN].send_draft

    async def looks_first(request: SendDraft) -> DraftSent:
        seen.append(len(await superuser.fetch(ORDERS, draft, seal)))
        return await asked(request)

    api.runs[OWN].send_draft = looks_first  # type: ignore[method-assign]
    response = await api.post(f"/mail/drafts/{draft}/send", {"seal": seal})
    assert response.status_code == 200
    assert seen == [1]
    orders = [tuple(row.values()) for row in await superuser.fetch(ORDERS, draft, seal)]
    assert orders == [(OWN.value, "owner", None)]


@pytest.mark.parametrize(
    ("headers", "body", "status"),
    [
        ({}, {"seal": "5e" * 32}, 401),
        ({"Authorization": "Bearer " + "x" * 48}, {"seal": "5e" * 32}, 401),
        (None, {"seal": "not a seal"}, 422),
        (None, {}, 422),
    ],
)
async def test_a_request_the_gateway_refuses_leaves_no_order(
    api: Api,
    superuser: asyncpg.Connection,
    headers: dict[str, str] | None,
    body: dict[str, str],
    status: int,
) -> None:
    draft = uuid.uuid4().hex + uuid.uuid4().hex
    response = await api.http.post(
        f"/mail/drafts/{draft}/send",
        json=body,
        headers=api.headers() if headers is None else headers,
    )
    assert response.status_code == status
    assert (
        await superuser.fetchval(
            "SELECT count(*) FROM mail_send_orders WHERE draft_key = $1", draft
        )
        == 0
    )
    assert api.runs[OWN].send_asked == []


async def test_the_facts_are_asked_of_the_spaces_own_worker(api: Api) -> None:
    read = await api.get("/facts?limit=3", space=Space.PERSONAL)
    assert (read.status_code, read.json()["shadow"]) == (200, True)
    assert api.runs[Space.PERSONAL].facts_asked == [ListFacts(space=Space.PERSONAL, limit=3)]
    assert api.runs[Space.SYNAPTION].facts_asked == []


@pytest.mark.parametrize("limit", ["0", str(MAX_LISTED + 1), "a"])
async def test_only_so_many_facts_are_shown(api: Api, limit: str) -> None:
    assert (await api.get(f"/facts?limit={limit}", space=Space.PERSONAL)).status_code == 422


async def test_a_fact_asked_for_now_is_started_and_not_waited_for(api: Api) -> None:
    started = await api.post("/facts", space=Space.PERSONAL)
    assert (started.status_code, started.json()) == (202, {"started": True})
    # No slot: it is not one of the day's own, and code numbers it.
    assert api.runs[Space.PERSONAL].facts_made == [MakeFact(space=Space.PERSONAL)]


async def test_a_fact_is_not_started_where_it_would_come_to_nothing(api: Api) -> None:
    runs = api.runs[Space.PERSONAL]
    runs.fact_under_way = True
    busy = await api.post("/facts", space=Space.PERSONAL)
    assert (busy.status_code, busy.json()["detail"]) == (409, "a fact is being made already")
    runs.facts_on, runs.facts_made = False, []
    off = await api.post("/facts", space=Space.PERSONAL)
    assert (off.status_code, off.json()["detail"]) == (409, "facts are switched off")
    assert runs.facts_made == []
    runs.fail = True
    for away in (
        await api.post("/facts", space=Space.PERSONAL),
        await api.get("/facts", space=Space.PERSONAL),
    ):
        assert away.status_code == 503


async def test_the_search_of_the_facts_can_be_paused_though_it_is_no_agent(api: Api) -> None:
    for action in ("pause", "resume"):
        done = await api.post(f"/agents/fact_search.personal/{action}", space=Space.PERSONAL)
        assert done.status_code == 200
    # The company's space makes no facts, and neither space reaches the other's.
    for space, name in (
        (Space.SYNAPTION, "fact_search.synaption"),
        (Space.SYNAPTION, "fact_search.personal"),
        (Space.PERSONAL, "fact_search.synaption"),
    ):
        assert (await api.post(f"/agents/{name}/pause", space=space)).status_code == 404


async def test_the_news_is_asked_of_the_spaces_own_worker(api: Api) -> None:
    read = await api.get("/news?limit=2", space=Space.PERSONAL)
    assert (read.status_code, read.json()["shadow"]) == (200, True)
    assert api.runs[Space.PERSONAL].news_asked == [ListNews(space=Space.PERSONAL, limit=2)]
    assert api.runs[Space.SYNAPTION].news_asked == []
    feeds = await api.get("/news/feeds", space=Space.PERSONAL)
    assert (feeds.status_code, feeds.json()["configured"]) == (200, True)
    assert api.runs[Space.PERSONAL].feeds_asked == [ReadFeeds(space=Space.PERSONAL)]


@pytest.mark.parametrize("limit", ["0", "11", "a"])
async def test_only_so_many_briefs_of_news_are_shown(api: Api, limit: str) -> None:
    assert (await api.get(f"/news?limit={limit}", space=Space.PERSONAL)).status_code == 422


async def test_news_asked_for_now_is_started_and_not_waited_for(api: Api) -> None:
    started = await api.post("/news", space=Space.PERSONAL)
    assert (started.status_code, started.json()) == (202, {"started": True})
    assert api.runs[Space.PERSONAL].news_made == [MakeNews(space=Space.PERSONAL)]


async def test_the_markets_are_asked_of_the_spaces_own_worker(api: Api) -> None:
    read = await api.get("/markets?limit=2", space=Space.PERSONAL)
    assert (read.status_code, read.json()["shadow"]) == (200, True)
    assert api.runs[Space.PERSONAL].markets_asked == [ListMarkets(space=Space.PERSONAL, limit=2)]
    assert api.runs[Space.SYNAPTION].markets_asked == []
    started = await api.post("/markets", space=Space.PERSONAL)
    assert (started.status_code, started.json()) == (202, {"started": True})
    assert api.runs[Space.PERSONAL].markets_told == [TellMarkets(space=Space.PERSONAL)]
    for limit in ("0", "11", "a"):
        refused = await api.get(f"/markets?limit={limit}", space=Space.PERSONAL)
        assert refused.status_code == 422


async def test_the_markets_are_not_started_where_it_would_come_to_nothing(api: Api) -> None:
    runs = api.runs[Space.PERSONAL]
    runs.markets_under_way = True
    busy = await api.post("/markets", space=Space.PERSONAL)
    assert (busy.status_code, busy.json()["detail"]) == (409, "the markets are being told already")
    runs.markets_on, runs.markets_told = False, []
    off = await api.post("/markets", space=Space.PERSONAL)
    assert (off.status_code, off.json()["detail"]) == (409, "the markets are switched off")
    assert runs.markets_told == []
    runs.fail = True
    for away in (
        await api.post("/markets", space=Space.PERSONAL),
        await api.get("/markets", space=Space.PERSONAL),
    ):
        assert away.status_code == 503


async def test_news_is_not_started_where_it_would_come_to_nothing(api: Api) -> None:
    runs = api.runs[Space.PERSONAL]
    runs.news_under_way = True
    busy = await api.post("/news", space=Space.PERSONAL)
    assert (busy.status_code, busy.json()["detail"]) == (409, "the news is being told already")
    runs.news_on, runs.news_made = False, []
    off = await api.post("/news", space=Space.PERSONAL)
    assert (off.status_code, off.json()["detail"]) == (409, "the news is switched off")
    assert runs.news_made == []
    runs.fail = True
    for away in (
        await api.post("/news", space=Space.PERSONAL),
        await api.get("/news", space=Space.PERSONAL),
        await api.get("/news/feeds", space=Space.PERSONAL),
    ):
        assert away.status_code == 503


# The brain

LINE = {"kind": "preference", "areas": ["mail_writing"], "text": "Firmo siempre como Alex."}
BRAIN_ORDERS = (
    "SELECT space::text, action, seal, asked_by, used_at FROM brain_orders WHERE entry_id = $1"
)


async def test_the_brain_is_shown_by_the_worker_of_the_tokens_space(api: Api) -> None:
    response = await api.get("/brain")
    assert response.status_code == 200
    answer = response.json()
    assert answer["state"] == "on"
    assert answer["entries"] == [
        {
            "number": 1,
            "id": str(BRAIN_ENTRY.id),
            "kind": "preference",
            "areas": ["mail_writing"],
            "text": "Firmo siempre como Alex.",
            "why": None,
            "kept_at": "2026-12-31T09:00:00Z",
        }
    ]
    assert api.runs[OWN].brain_asked == [ShowBrain(space=OWN)]
    assert api.runs[OTHER].brain_asked == []
    # The other space's token asks the other space's worker, and no other.
    await api.get("/brain", OTHER)
    assert api.runs[OTHER].brain_asked == [ShowBrain(space=OTHER)]
    assert len(api.runs[OWN].brain_asked) == 1
    api.runs[OWN].fail = True
    away = await api.get("/brain")
    assert (away.status_code, away.json()) == (503, {"detail": "the space's worker did not answer"})


async def test_a_line_is_kept_under_an_order_the_gateway_writes_first(api: Api) -> None:
    """A worker changes the brain only under an order the gateway's role wrote. The
    order is for exactly this request: it holds the hash of all of it."""
    response = await api.post("/brain", LINE | {"why": "así me conocen"})
    assert (response.status_code, response.json()["outcome"]) == (200, "kept")
    assert response.json()["number"] == 2
    (asked,) = api.runs[OWN].brain_kept
    assert (asked.space, asked.kind, asked.areas) == (OWN, Kind.PREFERENCE, (Area.MAIL_WRITING,))
    assert (asked.text, asked.why) == ("Firmo siempre como Alex.", "así me conocen")
    assert asked.requested_by == "owner"
    assert api.runs[OTHER].brain_kept == []
    (order,) = await api.workers[OWN].fetch(BRAIN_ORDERS, asked.entry_id)
    assert tuple(order) == ("personal", "keep", seal_of(asked), "owner", None)
    # Nothing of the line is in the order, and the other space sees no order at all.
    assert "Alex" not in str(tuple(order))
    assert await api.workers[OTHER].fetch(BRAIN_ORDERS, asked.entry_id) == []
    # Each request is an entry of its own, with a number of its own that is drawn for
    # it, so the same line asked for twice is two orders that share nothing.
    await api.post("/brain", LINE | {"why": "así me conocen"})
    again = api.runs[OWN].brain_kept[-1]
    assert again.entry_id != asked.entry_id
    assert again.nonce != asked.nonce
    assert seal_of(again) != seal_of(asked)


@pytest.mark.parametrize(
    "body",
    [
        {},
        LINE | {"kind": "rule"},
        LINE | {"areas": []},
        LINE | {"areas": ["everything"]},
        LINE | {"text": ""},
        LINE | {"text": "x" * (MAX_SENT_CHARS + 1)},
        LINE | {"why": "y" * (MAX_SENT_CHARS + 1)},
        LINE | {"entry_id": str(uuid.uuid4())},
        LINE | {"requested_by": "somebody"},
    ],
)
async def test_a_line_that_is_not_a_line_is_not_ordered_and_nobody_is_asked(
    api: Api, body: dict[str, Any]
) -> None:
    before = await api.workers[OWN].fetchval("SELECT count(*) FROM brain_orders")
    assert (await api.post("/brain", body)).status_code == 422
    assert api.runs[OWN].brain_kept == []
    assert await api.workers[OWN].fetchval("SELECT count(*) FROM brain_orders") == before


async def test_a_line_longer_than_the_brain_keeps_still_reaches_the_worker(api: Api) -> None:
    """So that he is told which rule it broke, and not that his request had no form."""
    long = "x" * 400
    assert (await api.post("/brain", LINE | {"text": long})).status_code == 200
    assert api.runs[OWN].brain_kept[0].text == long


async def test_a_worker_that_does_not_answer_a_line_leaves_nothing_of_it_in_the_log(
    api: Api, capsys: pytest.CaptureFixture[str]
) -> None:
    api.runs[OWN].fail = True
    away = await api.post("/brain", LINE)
    assert (away.status_code, away.json()) == (503, {"detail": "the space's worker did not answer"})
    logged = capsys.readouterr()
    assert "Alex" not in logged.out + logged.err


async def test_an_entry_is_taken_back_under_an_order_of_its_own(api: Api) -> None:
    entry_id = uuid.uuid4()
    response = await api.post("/brain/forget", {"entry_id": str(entry_id)})
    assert (response.status_code, response.json()) == (200, {"outcome": "forgotten"})
    (asked,) = api.runs[OWN].brain_forgotten
    assert (asked.space, asked.entry_id, asked.requested_by) == (OWN, entry_id, "owner")
    (order,) = await api.workers[OWN].fetch(BRAIN_ORDERS, entry_id)
    assert tuple(order) == ("personal", "forget", seal_of(asked), "owner", None)
    assert api.runs[OTHER].brain_forgotten == []
    for refused in ({}, {"entry_id": "3"}, {"entry_id": str(entry_id), "number": 3}):
        assert (await api.post("/brain/forget", refused)).status_code == 422
    api.runs[OWN].fail = True
    away = await api.post("/brain/forget", {"entry_id": str(entry_id)})
    assert (away.status_code, away.json()) == (503, {"detail": "the space's worker did not answer"})

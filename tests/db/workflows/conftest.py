"""Runs real workflows: a Temporal server, a worker in this process, the test database, and
a scripted model in place of the real one (SPEC 6).

Most tests use the Temporal development server, where time passes normally. Tests marked
`time_skipping` use the test server that jumps over waits, to check the 24 hour limit of an
approval. Both are downloaded on first use. Where that is not possible the tests are
skipped, except on CI, where a missing server is a failure.
"""

import asyncio
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio.client import Client, WorkflowHandle
from temporalio.testing import WorkflowEnvironment

import agents.outputs
from apps.gateway.api import SpaceGateway
from apps.gateway.app import create_app
from apps.gateway.auth import TokenAuth
from apps.gateway.runs import TemporalRuns
from apps.shared.brain import Brain
from apps.shared.facts import Facts
from apps.shared.job_tracker import JobTracking
from apps.shared.markets import Markets
from apps.shared.messaging import Messaging
from apps.shared.news import News
from apps.worker import catalog as worker_catalog
from apps.worker.activities import ConfigDirContexts, RunActivities
from apps.worker.brain import BrainActivities
from apps.worker.catalog import Catalog
from apps.worker.facts import FactActivities
from apps.worker.jobs import JobTrackerActivities
from apps.worker.lost_runs import LostRunActivities
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.mail_sending import MailSendActivities
from apps.worker.mail_sync import GoogleAccess, ImapAccess, MailReach, MailSyncActivities
from apps.worker.mail_tools import MailTools
from apps.worker.mail_triage import MailTriageActivities
from apps.worker.mailbox_auth import MailboxAuthActivities
from apps.worker.markets import MarketsActivities
from apps.worker.messages import APPROVAL_SIGNAL, WORKFLOW, ApprovalDecision, RunRequest
from apps.worker.messaging import MessagingActivities
from apps.worker.news import NewsActivities
from apps.worker.spend import SpendActivities
from apps.worker.worker import DATA_CONVERTER, build_worker
from core.domain.agent import AgentSpec
from core.domain.approval import Approval
from core.domain.budget import Budget
from core.domain.mail import Mailbox, MailProviderKind
from core.domain.space import Space
from core.domain.task import TaskOrigin
from core.facts.search import Found
from core.llm.models import LLMRequest, LLMResponse
from core.llm.pricing import PriceTable
from core.llm.provider import LLMError
from core.mail.rules import DEFAULT_RULES, MailRules
from core.markets.models import Doc
from core.memory.embedding import FakeEmbeddingProvider
from core.messaging.channel import (
    ChannelRefusedError,
    ChannelUnknownError,
    ChannelUnreachableError,
)
from core.messaging.models import Channel, Message
from core.news.feeds import Fetched
from core.orchestration.brief import TaskBrief
from core.orchestration.registry import AgentRegistry
from core.runtime.machine import RuntimeSettings
from core.runtime.ports import ToolOutput
from core.runtime.state import RunResult
from core.tools.registry import ToolRegistry
from db.approvals import decide_approval
from db.engine import create_engine
from db.mailbox_credentials import CREDENTIALS_TABLE, GOOGLE_REFRESH_TOKEN, store_credential
from db.pauses import ALL_AGENTS, pause_states, set_pause
from integrations.crypto.envelope import KeyRing
from integrations.google.oauth import GMAIL_MODIFY, GoogleOAuth
from integrations.mail.imap import ICLOUD, ImapServer
from integrations.mail.smtp import SmtpServer
from tests.db.conftest import Database
from tests.fixtures import gmail_fake, imap_fake, smtp_fake
from tests.fixtures.gmail_fake import FakeGmail
from tests.fixtures.google_fake import CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, FakeGoogle
from tests.fixtures.imap_fake import FakeImap
from tests.fixtures.smtp_fake import FakeSmtp
from tests.unit.market_docs import TODAY
from tests.unit.runtime_fakes import (
    MAILBOXES,
    ORCHESTRATOR,
    PERSONAL_TOOLS,
    PRICES,
    PURGE,
    RESEARCHER,
    SPEC,
    SYNAPTION_TOOLS,
    FakeTools,
    Triage,
)

ON_CI = bool(os.environ.get("CI"))
# A Temporal CLI binary already on this machine, for places that cannot download one.
DEV_SERVER = os.environ.get("AF_TEMPORAL_DEV_SERVER")
PROMPT = "You are a synthetic agent used in tests.\n"
BUDGET = Budget(max_steps=20, max_tokens=50_000, max_cost_usd=Decimal("1"), timeout_s=300)

Scripted = LLMResponse | LLMError | Callable[[LLMRequest], LLMResponse]


def _with_model(spec: AgentSpec, **changes: Any) -> AgentSpec:
    return AgentSpec.model_validate(spec.model_dump() | changes)


# Each synthetic agent talks to its own model name, so a test can script each agent's
# replies apart, whatever order parallel runs call the model in.
EMAIL = _with_model(SPEC, model="model-email", tools=(*SPEC.tools, PURGE.name))
RESEARCH = _with_model(RESEARCHER, model="model-researcher", tools=("mail.search",))
LEAD = _with_model(ORCHESTRATOR, model="model-orchestrator")
SPECS = (EMAIL, RESEARCH, LEAD)
MODEL_PRICES = PriceTable(prices={spec.model: PRICES.price("test-model") for spec in SPECS})


class ScriptedLLM:
    """Answers each agent's model calls from that agent's own script."""

    def __init__(self) -> None:
        self.scripts: dict[str, list[Scripted]] = {}
        self.requests: list[LLMRequest] = []

    def script(self, agent: AgentSpec, *replies: Scripted) -> None:
        self.scripts.setdefault(agent.model, []).extend(replies)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        script = self.scripts.get(request.model) or []
        if not script:
            raise LLMError("script_exhausted", retryable=False)
        reply = script.pop(0)
        if isinstance(reply, LLMError):
            raise reply
        if callable(reply):
            reply = reply(request)
        return reply.model_copy(update={"model": request.model})

    def of(self, agent: AgentSpec) -> list[LLMRequest]:
        return [request for request in self.requests if request.model == agent.model]


class Announced:
    def __init__(self) -> None:
        self.approvals: list[Approval] = []

    async def announce(self, approval: Approval) -> None:
        self.approvals.append(approval)


def write_config(root: Path, space: Space, specs: tuple[AgentSpec, ...] = SPECS) -> Path:
    """A synthetic configuration directory for one space."""
    folder = root / "spaces" / space.value
    (folder / "prompts").mkdir(parents=True, exist_ok=True)
    (folder / "profile.yaml").write_text(
        "name: Alex Example\nlanguages: [en]\ntimezone: Europe/Madrid\n"
    )
    (folder / "preferences.yaml").write_text("rules:\n  - Be brief.\n")
    for spec in specs:
        (folder / spec.system_prompt_path).write_text(PROMPT)
    return root


def build_catalog(space: Space, specs: tuple[AgentSpec, ...] = SPECS) -> Catalog:
    tools = PERSONAL_TOOLS if space is Space.PERSONAL else SYNAPTION_TOOLS
    permissions = {"email": {"mailboxes": MAILBOXES[space], "label_prefixes": ("AF/",)}}
    return Catalog(
        space=space,
        agents=AgentRegistry(space, specs, permissions),
        tools=ToolRegistry(space, (*tools, PURGE)),
        # The synthetic agents' form, and the shipped email agent's own.
        outputs={
            "triage": Triage,
            "agents.outputs:Triage": agents.outputs.Triage,
            "agents.outputs:Reply": agents.outputs.Reply,
            "agents.outputs:JobReading": agents.outputs.JobReading,
            "agents.outputs:FactProposal": agents.outputs.FactProposal,
            "agents.outputs:FactCheck": agents.outputs.FactCheck,
            "agents.outputs:NewsGrouping": agents.outputs.NewsGrouping,
            "agents.outputs:MessageRead": agents.outputs.MessageRead,
            "agents.outputs:TrainerProfileReading": agents.outputs.TrainerProfileReading,
            "agents.outputs:TrainerDayReading": agents.outputs.TrainerDayReading,
        },
        prices=MODEL_PRICES,
        settings=RuntimeSettings(),
    )


@dataclass
class Bench:
    """The activities of one space with the test database and fakes behind them. Enough to
    call an activity directly, the way a retry would."""

    database: Database
    space: Space
    catalog: Catalog
    llm: ScriptedLLM
    tools: FakeTools
    channel: Announced
    activities: RunActivities
    engine: AsyncEngine
    conn: asyncpg.Connection
    config_dir: Path

    def request(self, agent: AgentSpec = EMAIL, **overrides: Any) -> RunRequest:
        data: dict[str, Any] = {
            "space": self.space,
            "task_id": uuid.uuid4(),
            "agent_id": agent.instance_id(self.space),
            "brief": TaskBrief(objective="Triage the newest message."),
            "budget": BUDGET,
            "origin": TaskOrigin.API,
            "requested_by": "owner",
        }
        return RunRequest.model_validate(data | overrides)

    async def told(self, agent: AgentSpec) -> list[dict[str, Any]]:
        """The tool results in the latest request to `agent`'s model, parsed where they are
        JSON and wrapped as {"text": ...} where they are not."""
        results: list[dict[str, Any]] = []
        for part in self.llm.of(agent)[-1].messages[-1].parts:
            content = getattr(part, "content", None)
            if content is None:
                continue
            try:
                parsed = json.loads(content)
            except ValueError:
                parsed = {"text": content}
            results.append(parsed.get("error", parsed) if isinstance(parsed, dict) else parsed)
        return results

    async def child_tasks(self, parent: uuid.UUID) -> list[asyncpg.Record]:
        return await self.conn.fetch(
            "SELECT t.id, t.agent_id, t.origin, t.requested_by, t.status, t.budget, r.tainted,"
            " r.result FROM tasks t JOIN runs r ON r.task_id = t.id"
            " WHERE t.parent_task_id = $1 ORDER BY t.agent_id",
            parent,
        )

    async def events(self, task_id: uuid.UUID) -> list[tuple[str, dict[str, Any]]]:
        """The audit events of a task, oldest first, as (type, payload)."""
        rows = await self.conn.fetch(
            "SELECT event_type, payload FROM audit_events WHERE task_id = $1 ORDER BY seq",
            task_id,
        )
        return [(row["event_type"], json.loads(row["payload"])) for row in rows]

    async def row(self, sql: str, *args: object) -> asyncpg.Record:
        found = await self.conn.fetchrow(sql, *args)
        assert found is not None, sql
        return found

    async def until(self, sql: str, *args: object, timeout_s: float = 30.0) -> asyncpg.Record:
        """Wait until `sql` returns a row."""
        async with asyncio.timeout(timeout_s):
            while True:
                found = await self.conn.fetchrow(sql, *args)
                if found is not None:
                    return found
                await asyncio.sleep(0.05)

    async def events_of_run(self, run_id: uuid.UUID) -> list[tuple[str, dict[str, Any]]]:
        rows = await self.conn.fetch(
            "SELECT event_type, payload FROM audit_events WHERE run_id = $1 ORDER BY seq", run_id
        )
        return [(row["event_type"], json.loads(row["payload"])) for row in rows]

    async def approve(self, approval_id: uuid.UUID, *, approved: bool = True) -> None:
        """Record the owner's decision the only way it can be recorded: as the gateway."""
        gateway = create_engine(self.database.gateway_url(self.space))
        try:
            async with gateway.begin() as conn:
                await decide_approval(conn, approval_id, approved=approved, decided_by="owner")
        finally:
            await gateway.dispose()

    async def pause(self, agent_id: str | None = None, *, paused: bool = True) -> None:
        """Pause or resume an agent, or with no agent the whole space, the only way it can
        be done: as the gateway."""
        gateway = create_engine(self.database.gateway_url(self.space))
        try:
            async with gateway.begin() as conn:
                await set_pause(
                    conn,
                    space=self.space,
                    scope=agent_id or ALL_AGENTS,
                    paused=paused,
                    changed_by="owner",
                )
        finally:
            await gateway.dispose()

    async def resume_everything(self) -> None:
        """Lift whatever a test paused: the tests share one database."""
        async with self.engine.connect() as conn:
            states = await pause_states(conn, self.space)
        for scope, on in states.items():
            if on:
                await self.pause(scope, paused=False)


@dataclass
class Harness(Bench):
    """A bench with a Temporal server and a worker of the space running on it."""

    env: WorkflowEnvironment
    client: Client
    task_ids: list[uuid.UUID] = field(default_factory=list[uuid.UUID])

    async def start(self, request: RunRequest) -> WorkflowHandle[Any, RunResult]:
        self.task_ids.append(request.task_id)
        return await self.client.start_workflow(
            WORKFLOW,
            request,
            id=str(request.task_id),
            task_queue=self.space.task_queue,
            result_type=RunResult,
        )

    async def run(self, agent: AgentSpec = EMAIL, **overrides: Any) -> tuple[RunRequest, RunResult]:
        request = self.request(agent, **overrides)
        handle = await self.start(request)
        return request, await asyncio.wait_for(handle.result(), timeout=60)

    async def pending_approval(self, task_id: uuid.UUID) -> uuid.UUID:
        row = await self.until(
            "SELECT id FROM approvals WHERE task_id = $1 AND status = 'pending'", task_id
        )
        return row["id"]

    async def decide(self, task_id: uuid.UUID, approval_id: uuid.UUID, *, approved: bool) -> None:
        """What the gateway does with the owner's decision: record it with the gateway's
        role, then signal the workflow."""
        await self.approve(approval_id, approved=approved)
        await self.signal(task_id, approval_id, approved=approved)

    async def signal(self, task_id: uuid.UUID, approval_id: uuid.UUID, *, approved: bool) -> None:
        handle = self.client.get_workflow_handle(str(task_id))
        await handle.signal(
            APPROVAL_SIGNAL, ApprovalDecision(approval_id=approval_id, approved=approved)
        )


async def environment(time_skipping: bool) -> WorkflowEnvironment:
    try:
        if time_skipping:
            return await WorkflowEnvironment.start_time_skipping(data_converter=DATA_CONVERTER)
        return await WorkflowEnvironment.start_local(
            data_converter=DATA_CONVERTER, dev_server_existing_path=DEV_SERVER
        )
    except Exception as error:
        if ON_CI:
            raise
        kind = "time-skipping test" if time_skipping else "development"
        pytest.skip(f"no Temporal {kind} server here: {type(error).__name__}")


@pytest.fixture
def space() -> Space:
    return Space.PERSONAL


@pytest.fixture
def specs() -> tuple[AgentSpec, ...]:
    """The agents of the test. A test that needs others parametrizes `specs`."""
    return SPECS


@pytest.fixture
async def bench(
    database: Database, tmp_path: Path, space: Space, specs: tuple[AgentSpec, ...]
) -> AsyncIterator[Bench]:
    catalog = build_catalog(space, specs)
    worker_catalog.install(catalog)
    engine = create_engine(database.space_url(space))
    conn = await database.connect(space.db_role)
    llm, tools, channel = ScriptedLLM(), FakeTools({}), Announced()
    activities = RunActivities(
        catalog=catalog,
        engine=engine,
        llm=llm,
        tools=tools,
        contexts=ConfigDirContexts(write_config(tmp_path, space, specs)),
        embedder=FakeEmbeddingProvider(),
        channel=channel,
    )
    bench = Bench(database, space, catalog, llm, tools, channel, activities, engine, conn, tmp_path)
    try:
        yield bench
    finally:
        await bench.resume_everything()
        worker_catalog.uninstall(space)
        await conn.close()
        await engine.dispose()


SPACE_MAILBOXES = {
    Space.PERSONAL: (
        ("personal_gmail", MailProviderKind.GMAIL, "alex.example@example.com"),
        ("personal_icloud", MailProviderKind.ICLOUD, "alex.example@example.org"),
    ),
    Space.SYNAPTION: (("synaption_workspace", MailProviderKind.GMAIL, "alex@company.example"),),
}


class FakeWeb:
    """A web search that answers from a script, in order, and remembers what was asked."""

    def __init__(self) -> None:
        self.script: list[Found | LLMError] = []
        self.asked: list[tuple[str, ...]] = []

    async def look_up(self, statements: Sequence[str]) -> Found:
        self.asked.append(tuple(statements))
        if not self.script:
            raise LLMError("script_exhausted", retryable=False)
        answer = self.script.pop(0)
        if isinstance(answer, LLMError):
            raise answer
        return answer


class FakeFeeds:
    """The web the news is read from: a document for each address a test puts in, or the
    word for why there is none. A list is what an address answers one time after another.
    It remembers what was asked for."""

    def __init__(self) -> None:
        self.documents: dict[str, bytes | str | list[bytes | str]] = {}
        self.asked: list[str] = []

    async def read(self, url: str) -> Fetched:
        self.asked.append(url)
        answer = self.documents.get(url, "http_404")
        if isinstance(answer, list):
            answer = answer.pop(0)
        return Fetched(problem=answer) if isinstance(answer, str) else Fetched(body=answer)


class FakeMarkets:
    """The sources of the markets: a document for each a test puts in, or the word for why
    there is none. A list is what it answers one time after another."""

    def __init__(self) -> None:
        self.documents: dict[Doc, bytes | str | list[bytes | str]] = {}
        self.asked: list[Doc] = []

    async def read(self, doc: Doc) -> Fetched:
        self.asked.append(doc)
        answer = self.documents.get(doc, "http_404")
        if isinstance(answer, list):
            answer = answer.pop(0)
        return Fetched(problem=answer) if isinstance(answer, str) else Fetched(body=answer)


@dataclass
class MailAuth:
    """What authorises and syncs mailboxes in the bench's space, with Google, Gmail and an
    IMAP server played by fakes. Gmail accepts the access tokens the fake Google has
    issued, and the worker was given the password the IMAP server takes. A test changes
    `mailboxes` to change what the space's configuration says."""

    space: Space
    engine: AsyncEngine
    google: FakeGoogle
    gmail: FakeGmail
    imap: FakeImap
    # The server an iCloud mailbox's drafts are sent through.
    smtp: FakeSmtp
    keys: KeyRing
    mailboxes: list[Mailbox]
    activities: MailboxAuthActivities
    access: GoogleAccess
    sync: MailSyncActivities
    http: httpx.AsyncClient
    gmail_http: httpx.AsyncClient
    # The worker's access to the IMAP server, and what does the work of its mail tools
    # with the same access as its sync.
    reached: ImapAccess
    tools: MailTools
    # What shows the owner the space's drafts and sends the one he approves.
    sending: MailSendActivities
    # What hands new mail to the email agent and keeps what it said.
    triage: MailTriageActivities
    # What the space does with its sorted mail, as its configuration has it now. A
    # test changes the one entry to change the rules.
    rules: list[MailRules]
    # What reads the record for the owner's digest.
    digest: MailDigestActivities
    # The job tracker, and what the owner decided about it. A test changes the one
    # entry to switch it on.
    jobs: JobTrackerActivities
    tracking: list[JobTracking]
    # What tells the owner things, and what he decided about the channel. A test changes
    # the one entry to switch it on or to leave shadow mode. `carried` holds what the
    # channel was asked to carry, and `refuse` makes the next send fail.
    messaging: MessagingActivities
    channel_settings: list[Messaging]
    carried: list[Message]
    # What makes the owner's facts, what he decided about them, and the web they are
    # looked up on. A test changes the one entry of `fact_settings`.
    facts: FactActivities
    fact_settings: list[Facts]
    web: FakeWeb
    # What tells the owner's news, what he decided about it, and the feeds it is read
    # from. A test changes the one entry of `news_settings`.
    news: NewsActivities
    news_settings: list[News]
    feeds: FakeFeeds
    # What tells him how the markets closed, on the morning the invented figures are of.
    markets: MarketsActivities
    market_settings: list[Markets]
    sources: FakeMarkets
    # What keeps the lines the owner gives his brain, and what he decided about it. It
    # is off, as it is without a file. A test changes the one entry of `brain_settings`.
    brain: BrainActivities
    brain_settings: list[Brain]
    # The day of the fake mailboxes, which the sync goes by.
    clock: Callable[[], datetime]
    # Where the tracker writes its report. The folder is not there until a test makes it.
    reports_dir: Path | None = None
    # The database, where a test has it, to log in to as the space's gateway role: the
    # only role that can write the owner's order to send a draft.
    database: Database | None = None

    async def order_send(self, draft_id: str, seal: str, asked_by: str = "owner") -> None:
        """What the gateway does when the owner asks for a send, before it asks the
        worker: write his order down, with its own role."""
        assert self.database is not None, "this bench has no database to log in to"
        gateway = await self.database.connect(self.space.gateway_db_role)
        try:
            await gateway.execute(
                "INSERT INTO mail_send_orders (id, space, draft_key, seal, asked_by)"
                " VALUES (gen_random_uuid(), $1::space, $2, $3, $4)",
                self.space.value,
                draft_id,
                seal,
                asked_by,
            )
        finally:
            await gateway.close()

    def reach(self, **changes: Any) -> MailReach:
        """How the worker reaches its mailboxes, with something about it changed."""
        settings: dict[str, Any] = {
            "space": self.space,
            "engine": self.engine,
            "mailboxes": lambda: self.mailboxes,
            "access": self.access,
            "http": self.gmail_http,
            "imap": self.reached,
        }
        return MailReach(**(settings | changes))

    def add_mailbox(
        self, provider: MailProviderKind = MailProviderKind.GMAIL, *, shadow: bool = True
    ) -> str:
        """A mailbox no other test has touched: the tests share one database, and a worker
        cannot delete what it synced. In shadow mode, as a mailbox is unless its owner
        says otherwise."""
        mailbox_id = f"box_{uuid.uuid4().hex[:12]}"
        address = f"{mailbox_id}@example.com"
        # An iCloud mailbox logs in with the name the fake IMAP server knows.
        login = imap_fake.LOGIN if provider is MailProviderKind.ICLOUD else None
        self.mailboxes.append(
            Mailbox(
                id=mailbox_id,
                space=self.space,
                provider=provider,
                address=address,
                login=login,
                shadow=shadow,
            )
        )
        return mailbox_id

    def set_shadow(self, mailbox_id: str, shadow: bool) -> None:
        """What the owner does by changing `shadow:` in the space's configuration."""
        self.change(mailbox_id, shadow=shadow)

    def set_sending(self, mailbox_id: str, sending: bool) -> None:
        """What the owner does by changing `sending:` in the space's configuration."""
        self.change(mailbox_id, sending=sending)

    def change(self, mailbox_id: str, **settings: Any) -> None:
        """What the owner does by changing anything about a mailbox in the configuration."""
        at = next(i for i, mailbox in enumerate(self.mailboxes) if mailbox.id == mailbox_id)
        changed = self.mailboxes[at].model_dump() | settings
        self.mailboxes[at] = Mailbox.model_validate(changed)

    async def authorise(self, mailbox_id: str, refresh_token: str = REFRESH_TOKEN) -> None:
        """Store a refresh token for the mailbox, the way a completed authorisation does."""
        envelope = self.keys.seal(
            refresh_token.encode(), table=CREDENTIALS_TABLE, record_id=mailbox_id
        )
        async with self.engine.begin() as conn:
            await store_credential(
                conn,
                space=self.space,
                mailbox_id=mailbox_id,
                kind=GOOGLE_REFRESH_TOKEN,
                scopes=frozenset({GMAIL_MODIFY}),
                envelope=envelope,
            )


class FakeChannel:
    """A channel that carries nothing and remembers what it was given.

    `refuse`, `away` and `unknown` make the next send fail the three ways a real one
    can, and `breaks` makes it fail a way no adapter foresaw. `meanwhile` is run once
    while a send is out, which is how a test asks for the same brief at the moment it is
    being carried.
    """

    def __init__(self, carried: list[Message]) -> None:
        self.carried = carried
        self.refuse: str | None = None
        self.away: str | None = None
        self.unknown: str | None = None
        self.breaks: Exception | None = None
        self.meanwhile: Callable[[], Awaitable[None]] | None = None

    async def send(self, message: Message, *, to: str) -> str:
        if self.refuse is not None:
            raise ChannelRefusedError(self.refuse)
        if self.away is not None:
            raise ChannelUnreachableError(self.away)
        if self.unknown is not None:
            raise ChannelUnknownError(self.unknown)
        if self.breaks is not None:
            raise self.breaks
        if self.meanwhile is not None:
            asked, self.meanwhile = self.meanwhile, None
            await asked()
        self.carried.append(message)
        return f"message-{len(self.carried)}"


# How long Temporal is given to show a schedule that was just made or deleted.
SCHEDULES_SETTLE_S = 30.0


async def schedule_ids(client: Client) -> list[str]:
    """The ids of the namespace's schedules as Temporal lists them now, sorted."""
    return sorted([found.id async for found in await client.list_schedules()])


async def schedules_settle(
    client: Client,
    settled: Callable[[list[str]], bool],
    *,
    timeout_s: float = SCHEDULES_SETTLE_S,
) -> list[str]:
    """The ids of the namespace's schedules, once the listing is what was expected.

    Temporal answers a listing from its visibility store, which hears of a schedule a
    moment after it was made or deleted. Asked straight after the change, the listing
    can be one behind: a test that compared it at once failed now and then with nothing
    wrong, in both directions, a schedule not yet shown and one not yet gone.

    `settled` says what the caller expects. The listing is read again until it says yes
    or the time is up, and what it last was is given back for the caller to compare, so
    a real difference still fails and shows what the difference is.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        ids = await schedule_ids(client)
        if settled(ids) or time.monotonic() >= deadline:
            return ids
        await asyncio.sleep(0.1)


def mailboxes_of(space: Space) -> list[Mailbox]:
    return [
        Mailbox(id=mailbox_id, space=space, provider=provider, address=address)
        for mailbox_id, provider, address in SPACE_MAILBOXES[space]
    ]


def mail_auth_for(
    space: Space,
    engine: AsyncEngine,
    imap: FakeImap,
    smtp: FakeSmtp,
    reports_dir: Path | None = None,
) -> MailAuth:
    """`imap` and `smtp` must be running: the worker is told where they listen."""
    google = FakeGoogle(account=SPACE_MAILBOXES[space][0][2])
    gmail = FakeGmail(valid_tokens=google.live_access_tokens)
    reached = ImapAccess(
        imap_fake.PASSWORD,
        server=ImapServer("127.0.0.1", imap.port, ICLOUD.results_written_by),
        connect=imap_fake.plain_connect(),
        smtp_server=SmtpServer("127.0.0.1", smtp.port),
        smtp_connect=smtp_fake.plain_connect(),
    )
    keys = KeyRing(space, {1: os.urandom(32)})
    mailboxes, http, gmail_http = mailboxes_of(space), google.client(), gmail.client()
    oauth = GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http)
    activities = MailboxAuthActivities(
        space=space, engine=engine, mailboxes=lambda: mailboxes, keys=keys, google=oauth
    )
    access = GoogleAccess(space=space, engine=engine, keys=keys, google=oauth)
    clock = gmail_fake.clock()
    sync = MailSyncActivities(
        space=space,
        engine=engine,
        mailboxes=lambda: mailboxes,
        access=access,
        http=gmail_http,
        imap=reached,
        now=clock,
    )
    reach = MailReach(
        space=space,
        engine=engine,
        mailboxes=lambda: mailboxes,
        access=access,
        http=gmail_http,
        imap=reached,
    )
    rules = [DEFAULT_RULES[space]]
    tracking = [JobTracking()]
    channel_settings = [Messaging()]
    carried: list[Message] = []
    fact_settings, web = [Facts()], FakeWeb()
    news_settings, feeds = [News()], FakeFeeds()
    market_settings, sources = [Markets()], FakeMarkets()
    brain_settings = [Brain()]
    digests = MailDigestActivities(space=space, engine=engine, sync=sync)
    return MailAuth(
        space,
        engine,
        google,
        gmail,
        imap,
        smtp,
        keys,
        mailboxes,
        activities,
        access,
        sync,
        http,
        gmail_http,
        reached,
        MailTools(space=space, engine=engine, reach=reach),
        MailSendActivities(space=space, engine=engine, reach=reach),
        # The fake mailboxes date their mail from their own fixed day.
        MailTriageActivities(
            space=space,
            engine=engine,
            reach=reach,
            rules=lambda: rules[0],
            now=lambda: gmail_fake.NOW,
        ),
        rules,
        digests,
        JobTrackerActivities(
            space=space,
            engine=engine,
            reach=reach,
            tracking=lambda: tracking[0],
            reports_dir=reports_dir,
            now=lambda: gmail_fake.NOW,
        ),
        tracking,
        MessagingActivities(
            space=space,
            engine=engine,
            digests=digests,
            channels={Channel.TELEGRAM: FakeChannel(carried)},
            messaging=lambda: channel_settings[0],
            now=lambda: gmail_fake.NOW,
        ),
        channel_settings,
        carried,
        FactActivities(space=space, engine=engine, facts=lambda: fact_settings[0], search=web),
        fact_settings,
        web,
        NewsActivities(
            space=space, engine=engine, news=lambda: news_settings[0], feeds=feeds, pause_s=0
        ),
        news_settings,
        feeds,
        MarketsActivities(
            space=space,
            engine=engine,
            markets=lambda: market_settings[0],
            reader=sources,
            now=lambda: datetime(TODAY.year, TODAY.month, TODAY.day, 8, 30, tzinfo=UTC),
            pause_s=0,
        ),
        market_settings,
        sources,
        BrainActivities(space=space, engine=engine, keys=keys, settings=lambda: brain_settings[0]),
        brain_settings,
        clock,
        reports_dir,
    )


@pytest.fixture
async def mail_auth(bench: Bench, tmp_path: Path) -> AsyncIterator[MailAuth]:
    with FakeImap() as imap, FakeSmtp() as smtp:
        auth = mail_auth_for(bench.space, bench.engine, imap, smtp, tmp_path / "reports")
        auth.database = bench.database
        yield auth
        await auth.http.aclose()
        await auth.gmail_http.aclose()


@pytest.fixture
async def harness(
    request: pytest.FixtureRequest, bench: Bench, mail_auth: MailAuth
) -> AsyncIterator[Harness]:
    time_skipping = request.node.get_closest_marker("time_skipping") is not None
    env = await environment(time_skipping)
    try:
        async with build_worker(
            env.client,
            bench.space,
            bench.activities,
            mail_auth.activities,
            mail_auth.sync,
            mail_auth.sending,
            mail_auth.triage,
            mail_auth.digest,
            mail_auth.jobs,
            LostRunActivities(space=bench.space, engine=bench.engine, client=env.client),
            mail_auth.messaging,
            SpendActivities(space=bench.space, engine=bench.engine),
            mail_auth.facts,
            mail_auth.news,
            mail_auth.markets,
            mail_auth.brain,
        ):
            yield Harness(**vars(bench), env=env, client=env.client)
    finally:
        await env.shutdown()


def output(text: str = "ok", **more: Any) -> ToolOutput:
    return ToolOutput(text=text, **more)


GATEWAY_TOKENS = {
    Space.PERSONAL: "personal-" + "p" * 32,
    Space.SYNAPTION: "synaption-" + "s" * 32,
}


@pytest.fixture
async def gateway(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    """The gateway as it runs: both spaces served, each with its own role and namespace
    client. The caller holds the token of the harness's space."""
    engines = {space: create_engine(harness.database.gateway_url(space)) for space in Space}
    served = {
        space: SpaceGateway(
            space,
            engines[space],
            # Like the real gateway: which agents exist, with none of their permissions.
            AgentRegistry(space, SPECS),
            TemporalRuns(harness.client, space),
        )
        for space in Space
    }
    auth = TokenAuth({space: SecretStr(token) for space, token in GATEWAY_TOKENS.items()})
    transport = httpx.ASGITransport(app=create_app({}, 1.0, served, auth))
    headers = {"Authorization": f"Bearer {GATEWAY_TOKENS[harness.space]}"}
    async with httpx.AsyncClient(
        transport=transport, base_url="http://gateway.test", headers=headers
    ) as http:
        yield http
    for engine in engines.values():
        await engine.dispose()

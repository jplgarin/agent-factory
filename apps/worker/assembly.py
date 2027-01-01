"""Builds what one space's worker runs with, from its settings and the configuration.

A worker holds only its own space's things: its database role, its Anthropic key, its
folder of the private configuration, its access to its mailboxes and its MCP servers
(ADR 0002, 0003).
"""

import threading
from collections.abc import Callable, Iterable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio.client import Client

from apps.shared.agent_specs import load_agent_permissions, load_agent_specs, load_output_models
from apps.shared.brain import load_brain
from apps.shared.conversation import Conversation, load_conversation
from apps.shared.facts import load_facts
from apps.shared.job_tracker import load_job_tracking
from apps.shared.mail_rules import load_mail_rules
from apps.shared.mailboxes import load_mailboxes
from apps.shared.markets import load_markets
from apps.shared.messaging import Messaging, load_messaging
from apps.shared.news import load_news
from apps.shared.settings import WorkerSettings
from apps.shared.trainer import load_trainer
from apps.worker.activities import ConfigDirContexts, RunActivities
from apps.worker.brain import BrainActivities
from apps.worker.catalog import Catalog
from apps.worker.conversation import Answers, Listening, ModelReading
from apps.worker.facts import FactActivities
from apps.worker.jobs import JobTrackerActivities
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.mail_sending import MailSendActivities
from apps.worker.mail_sync import (
    GoogleAccess,
    ImapAccess,
    Mailboxes,
    MailReach,
    MailSyncActivities,
)
from apps.worker.mail_tools import MailTools
from apps.worker.mail_triage import MailTriageActivities
from apps.worker.mailbox_auth import MailboxAuthActivities
from apps.worker.markets import MarketsActivities
from apps.worker.messaging import MessagingActivities
from apps.worker.news import NewsActivities
from apps.worker.spend import SpendActivities
from apps.worker.trainer import ModelTrainerReading, TrainerDesk
from core.domain.agent import AgentSpec
from core.domain.space import Space
from core.domain.tool import ToolDefinition
from core.llm.models import LLMRequest, LLMResponse
from core.llm.provider import LLMError, LLMProvider
from core.mail.sync import SyncLimits
from core.markets.models import Source
from core.memory.embedding import EmbeddingProvider
from core.messaging.channel import Channel as ChannelPort
from core.messaging.channel import Listener
from core.messaging.models import Channel
from core.orchestration.registry import AgentRegistry
from core.runtime.ports import ToolExecutor
from core.tools.registry import ToolRegistry
from db.engine import create_engine
from integrations.crypto.envelope import KeyRing
from integrations.embeddings.fastembed_provider import FastembedProvider
from integrations.embeddings.models import DEFAULT_MODEL, EmbeddingModel
from integrations.google.oauth import GoogleOAuth
from integrations.llm.anthropic.pricing import PRICES
from integrations.llm.anthropic.provider import AnthropicProvider, client_for
from integrations.llm.anthropic.web_search import AnthropicFactSearch
from integrations.mail.server import SERVER_NAME, mail_server
from integrations.mail.tools import MAIL_TOOLS
from integrations.markets.sources import TIMEOUT_S as MARKETS_TIMEOUT_S
from integrations.markets.sources import HttpMarkets
from integrations.mcp_client.client import McpToolExecutor, McpToolServer
from integrations.messaging.telegram import TIMEOUT_S as TELEGRAM_TIMEOUT_S
from integrations.messaging.telegram import TelegramChannel
from integrations.news.http_feeds import TIMEOUT_S as FEED_TIMEOUT_S
from integrations.news.http_feeds import HttpFeeds

# One attempt at a model call, a little under what the workflow allows an attempt.
LLM_TIMEOUT_S = 280.0
# One of the calls of a look at the web. All of them together have a limit of their own
# (apps/worker/facts.py).
SEARCH_TIMEOUT_S = 60.0
DB_POOL_SIZE = 5


class MissingModel:
    """Stands in for the model in a worker that was given no API key. Every run then fails
    at its first model call with `llm_not_configured`, and nothing else is affected."""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        raise LLMError("not_configured", retryable=False)


class LazyEmbeddings:
    """The embedding model, loaded when it is first used. Loading takes seconds and memory,
    and a worker should be ready before its first task needs it."""

    def __init__(self, model: EmbeddingModel, load: Callable[[], EmbeddingProvider]) -> None:
        self._model = model
        self._load = load
        self._provider: EmbeddingProvider | None = None
        self._lock = threading.Lock()

    @property
    def model_id(self) -> str:
        return self._model.model_id

    @property
    def dim(self) -> int:
        return self._model.dim

    def _loaded(self) -> EmbeddingProvider:
        # Embedding runs in worker threads, so two first uses may arrive together.
        with self._lock:
            if self._provider is None:
                self._provider = self._load()
            return self._provider

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self._loaded().embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        return self._loaded().embed_query(text)


def build_catalog(
    space: Space,
    config_dir: Path,
    specs: tuple[AgentSpec, ...] | None = None,
    tools: Iterable[ToolDefinition] = (),
) -> Catalog:
    """The agents and tools of one space. `tools` are the definitions of the tools its
    MCP servers run, once those servers have been checked against them."""
    known = load_agent_specs() if specs is None else specs
    own = tuple(spec for spec in known if space in spec.spaces)
    return Catalog(
        space=space,
        agents=AgentRegistry(space, known, load_agent_permissions(config_dir, space)),
        tools=ToolRegistry(space, tools),
        outputs=load_output_models(own),
        prices=PRICES,
    )


def build_llm(settings: WorkerSettings) -> LLMProvider:
    key = settings.anthropic_api_key
    if key is None:
        return MissingModel()
    return AnthropicProvider.from_api_key(key, timeout_s=LLM_TIMEOUT_S)


def build_engine(settings: WorkerSettings) -> AsyncEngine:
    return create_engine(
        settings.database_url.get_secret_value(),
        pool_size=DB_POOL_SIZE,
        max_overflow=DB_POOL_SIZE,
        pool_pre_ping=True,
    )


# One request to Google, well under what the workflow allows the whole authorisation.
GOOGLE_TIMEOUT_S = 10.0


def build_keys(settings: WorkerSettings) -> KeyRing | None:
    """This space's key ring, or none if the worker was given no key."""
    if settings.kek is None:
        return None
    return KeyRing.parse(settings.space, settings.kek.get_secret_value())


def build_google(settings: WorkerSettings, http: httpx.AsyncClient) -> GoogleOAuth | None:
    """This space's Google client, or none if the worker was given no client ID and secret."""
    if settings.google_client_id is None or settings.google_client_secret is None:
        return None
    return GoogleOAuth(
        settings.google_client_id, settings.google_client_secret.get_secret_value(), http
    )


def build_imap(settings: WorkerSettings) -> ImapAccess | None:
    """Access to this space's iCloud mailbox, or none if the worker was given no
    app-specific password."""
    if settings.icloud_app_password is None:
        return None
    return ImapAccess(settings.icloud_app_password.get_secret_value().strip())


def build_mailbox_auth(
    settings: WorkerSettings, engine: AsyncEngine, http: httpx.AsyncClient
) -> MailboxAuthActivities:
    """What authorises this space's Google mailboxes. Without a key or a Google client the
    worker still starts, and an authorisation is refused as `not_configured`."""
    config_dir, space = settings.config_dir, settings.space
    return MailboxAuthActivities(
        space=space,
        engine=engine,
        mailboxes=lambda: load_mailboxes(config_dir, space),
        keys=build_keys(settings),
        google=build_google(settings, http),
    )


@dataclass(frozen=True)
class MailParts:
    """What reaching this space's mailboxes takes. Built once and shared by the sync and
    the mail tools, so the worker has one cache of access tokens and one holder of the
    iCloud password."""

    mailboxes: Mailboxes
    access: GoogleAccess | None
    http: httpx.AsyncClient
    imap: ImapAccess | None


def build_mail_parts(
    settings: WorkerSettings, engine: AsyncEngine, http: httpx.AsyncClient
) -> MailParts:
    """Without a key or a Google client the worker still starts, and a Google mailbox is
    `not_configured`. The same goes for an iCloud mailbox without its password."""
    config_dir, space = settings.config_dir, settings.space
    keys, google = build_keys(settings), build_google(settings, http)
    access = None
    if keys is not None and google is not None:
        access = GoogleAccess(space=space, engine=engine, keys=keys, google=google)
    return MailParts(
        mailboxes=lambda: load_mailboxes(config_dir, space),
        access=access,
        http=http,
        imap=build_imap(settings),
    )


def build_mail_sync(
    settings: WorkerSettings,
    engine: AsyncEngine,
    http: httpx.AsyncClient,
    parts: MailParts | None = None,
) -> MailSyncActivities:
    """What keeps the copies of this space's mailboxes up to date."""
    parts = parts or build_mail_parts(settings, engine, http)
    return MailSyncActivities(
        space=settings.space,
        engine=engine,
        mailboxes=parts.mailboxes,
        access=parts.access,
        http=parts.http,
        imap=parts.imap,
        limits=SyncLimits(window=timedelta(days=settings.mail_window_days)),
    )


def build_mail_tools(settings: WorkerSettings, engine: AsyncEngine, parts: MailParts) -> MailTools:
    """What does the work of this space's mail tools, with the same access to its
    mailboxes as its sync."""
    reach = MailReach(
        space=settings.space,
        engine=engine,
        mailboxes=parts.mailboxes,
        access=parts.access,
        http=parts.http,
        imap=parts.imap,
    )
    return MailTools(space=settings.space, engine=engine, reach=reach)


def build_mail_sending(
    settings: WorkerSettings, engine: AsyncEngine, parts: MailParts
) -> MailSendActivities:
    """What shows the owner this space's drafts and sends the one he approves, with the
    same access to its mailboxes as its sync. No tool server is given this."""
    reach = MailReach(
        space=settings.space,
        engine=engine,
        mailboxes=parts.mailboxes,
        access=parts.access,
        http=parts.http,
        imap=parts.imap,
    )
    return MailSendActivities(space=settings.space, engine=engine, reach=reach)


def build_mail_triage(
    settings: WorkerSettings, engine: AsyncEngine, parts: MailParts
) -> MailTriageActivities:
    """What hands this space's new mail to the email agent, keeps what it said, and
    applies the space's rules to what was sorted, through the same code as the mail
    tools: in shadow mode that records the changes and makes none."""
    reach = MailReach(
        space=settings.space,
        engine=engine,
        mailboxes=parts.mailboxes,
        access=parts.access,
        http=parts.http,
        imap=parts.imap,
    )
    return MailTriageActivities(
        space=settings.space,
        engine=engine,
        reach=reach,
        rules=lambda: load_mail_rules(settings.config_dir, settings.space),
    )


def build_job_tracker(
    settings: WorkerSettings, engine: AsyncEngine, parts: MailParts
) -> JobTrackerActivities:
    """What finds this space's mail about job applications and has it read. It reads a
    message with the same access as the sync, and changes no mailbox."""
    reach = MailReach(
        space=settings.space,
        engine=engine,
        mailboxes=parts.mailboxes,
        access=parts.access,
        http=parts.http,
        imap=parts.imap,
    )
    return JobTrackerActivities(
        space=settings.space,
        engine=engine,
        reach=reach,
        tracking=lambda: load_job_tracking(settings.config_dir, settings.space),
        reports_dir=settings.reports_dir,
    )


def build_tool_servers(
    settings: WorkerSettings, engine: AsyncEngine, parts: MailParts
) -> tuple[McpToolServer, ...]:
    """This space's MCP servers, not yet checked. The mail server runs inside the worker:
    it needs the access to the mailboxes that the worker holds for the sync, and a child
    process would only hold a second copy of it (ADR 0003, amendment of 2026-12-08)."""
    mail = mail_server(build_mail_tools(settings, engine, parts))
    return (McpToolServer.in_process(settings.space, SERVER_NAME, MAIL_TOOLS, mail),)


async def open_tools(
    stack: AsyncExitStack, space: Space, servers: Sequence[McpToolServer]
) -> McpToolExecutor:
    """Check each server against the definitions of its tools and return what runs the
    space's tool calls on them. The servers stay open until `stack` is closed."""
    opened = [await stack.enter_async_context(server) for server in servers]
    return McpToolExecutor(space, opened)


def build_activities(
    settings: WorkerSettings,
    catalog: Catalog,
    engine: AsyncEngine,
    tools: ToolExecutor | None = None,
    brain: BrainActivities | None = None,
) -> RunActivities:
    models_dir = settings.embedding_models_dir
    return RunActivities(
        catalog=catalog,
        engine=engine,
        llm=build_llm(settings),
        tools=tools or McpToolExecutor(settings.space, []),
        contexts=ConfigDirContexts(settings.config_dir),
        embedder=LazyEmbeddings(
            DEFAULT_MODEL, lambda: FastembedProvider(DEFAULT_MODEL, models_dir=models_dir)
        ),
        brain=brain,
    )


def build_facts(settings: WorkerSettings, engine: AsyncEngine) -> FactActivities:
    """What makes the owner's facts. The search uses the same key as the agents. Without a
    key there is no search, and nothing is made."""
    key = settings.anthropic_api_key
    return FactActivities(
        space=settings.space,
        engine=engine,
        facts=lambda: load_facts(settings.config_dir, settings.space),
        search=None
        if key is None
        else AnthropicFactSearch(client_for(key, timeout_s=SEARCH_TIMEOUT_S)),
    )


def build_news(settings: WorkerSettings, engine: AsyncEngine) -> NewsActivities:
    """What tells the owner's news. The feeds are read with a client of their own, which
    carries no credential of anything: there is nothing in it for an outlet to be sent."""
    return NewsActivities(
        space=settings.space,
        engine=engine,
        news=lambda: load_news(settings.config_dir, settings.space),
        feeds=HttpFeeds(httpx.AsyncClient(timeout=FEED_TIMEOUT_S)),
    )


def build_markets(settings: WorkerSettings, engine: AsyncEngine) -> MarketsActivities:
    """What tells the owner how the markets closed. Its keys open price lists and nothing
    of his, and a source whose key is not there is left out and said to be."""
    return MarketsActivities(
        space=settings.space,
        engine=engine,
        markets=lambda: load_markets(settings.config_dir, settings.space),
        reader=HttpMarkets(
            httpx.AsyncClient(timeout=MARKETS_TIMEOUT_S),
            {
                Source.EODHD: settings.eodhd_api_key,
                Source.FRED: settings.fred_api_key,
                Source.EIA: settings.eia_api_key,
            },
        ),
    )


def build_brain(settings: WorkerSettings, engine: AsyncEngine) -> BrainActivities:
    """What keeps and shows the lines the owner told this space's agents to keep in mind
    (docs/BRAIN.md). Every line is sealed with the space's key. Without one it says so
    and keeps nothing."""
    return BrainActivities(
        space=settings.space,
        engine=engine,
        keys=build_keys(settings),
        settings=lambda: load_brain(settings.config_dir, settings.space),
    )


def build_listening(
    settings: WorkerSettings,
    engine: AsyncEngine,
    *,
    messaging: MessagingActivities,
    digests: MailDigestActivities,
    spend: SpendActivities,
    news: NewsActivities,
    markets: MarketsActivities,
    jobs: JobTrackerActivities,
    brain: BrainActivities,
    client: Client,
) -> Listening:
    """What reads the messages the owner writes to his space's bot (docs/CONVERSATION.md).

    It asks with a connection of its own, since a request that waits half a minute for
    something to be written must not be in the way of one that sends. A space with no
    token has nothing to listen with, and listens to nothing.
    """
    listeners: dict[Channel, Listener] = {}
    if settings.telegram_token is not None:
        listeners[Channel.TELEGRAM] = TelegramChannel(
            httpx.AsyncClient(timeout=TELEGRAM_TIMEOUT_S),
            settings.telegram_token.get_secret_value(),
        )

    def channel() -> Messaging:
        return load_messaging(settings.config_dir, settings.space)

    def conversation() -> Conversation:
        return load_conversation(settings.config_dir, settings.space)

    return Listening(
        space=settings.space,
        engine=engine,
        listeners=listeners,
        messaging=messaging,
        answers=Answers(
            space=settings.space,
            engine=engine,
            digests=digests,
            spend=spend,
            news=news,
            markets=markets,
            jobs=jobs,
            channel=channel,
            conversation=conversation,
            brain=brain,
        ),
        conversation=conversation,
        channel=channel,
        reader=ModelReading(space=settings.space, client=client),
        trainer=TrainerDesk(
            space=settings.space,
            engine=engine,
            # What the trainer keeps is sealed with the space's key. Without one it
            # says so and keeps nothing.
            keys=build_keys(settings),
            reader=ModelTrainerReading(space=settings.space, client=client),
            settings=lambda: load_trainer(settings.config_dir, settings.space),
        ),
    )


def build_messaging(
    settings: WorkerSettings, engine: AsyncEngine, digests: MailDigestActivities
) -> MessagingActivities:
    """What says the owner's brief through the channel his space's messaging.yaml names.

    A channel is built only when its credential is there, so a space with no token has no
    channel to carry anything and says so. No tool server is given any of this: the
    channel to the owner is not a tool, and there is nothing for a run to be denied.
    """
    channels: dict[Channel, ChannelPort] = {}
    if settings.telegram_token is not None:
        channels[Channel.TELEGRAM] = TelegramChannel(
            httpx.AsyncClient(timeout=TELEGRAM_TIMEOUT_S),
            settings.telegram_token.get_secret_value(),
        )
    return MessagingActivities(
        space=settings.space,
        engine=engine,
        digests=digests,
        channels=channels,
        messaging=lambda: load_messaging(settings.config_dir, settings.space),
    )

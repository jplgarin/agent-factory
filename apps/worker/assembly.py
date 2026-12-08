"""Builds what one space's worker runs with, from its settings and the configuration.

A worker holds only its own space's things: its database role, its Anthropic key, its
folder of the private configuration and, from M5a, its MCP servers (ADR 0002, 0003).
"""

import threading
from collections.abc import Callable, Sequence
from pathlib import Path

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.shared.agent_specs import load_agent_permissions, load_agent_specs, load_output_models
from apps.shared.mailboxes import load_mailboxes
from apps.shared.settings import WorkerSettings
from apps.worker.activities import ConfigDirContexts, RunActivities
from apps.worker.catalog import Catalog
from apps.worker.mail_sync import GoogleAccess, ImapAccess, MailSyncActivities
from apps.worker.mailbox_auth import MailboxAuthActivities
from core.domain.agent import AgentSpec
from core.domain.space import Space
from core.llm.models import LLMRequest, LLMResponse
from core.llm.provider import LLMError, LLMProvider
from core.memory.embedding import EmbeddingProvider
from core.orchestration.registry import AgentRegistry
from core.tools.registry import ToolRegistry
from db.engine import create_engine
from integrations.crypto.envelope import KeyRing
from integrations.embeddings.fastembed_provider import FastembedProvider
from integrations.embeddings.models import DEFAULT_MODEL, EmbeddingModel
from integrations.google.oauth import GoogleOAuth
from integrations.llm.anthropic.pricing import PRICES
from integrations.llm.anthropic.provider import AnthropicProvider
from integrations.mcp_client.client import McpToolExecutor

# One attempt at a model call, a little under what the workflow allows an attempt.
LLM_TIMEOUT_S = 280.0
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
    space: Space, config_dir: Path, specs: tuple[AgentSpec, ...] | None = None
) -> Catalog:
    """The agents and tools of one space. No tool exists yet: the first MCP servers, and
    with them the first tool definitions, arrive in M5a."""
    known = load_agent_specs() if specs is None else specs
    own = tuple(spec for spec in known if space in spec.spaces)
    return Catalog(
        space=space,
        agents=AgentRegistry(space, known, load_agent_permissions(config_dir, space)),
        tools=ToolRegistry(space, ()),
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


def build_mail_sync(
    settings: WorkerSettings, engine: AsyncEngine, http: httpx.AsyncClient
) -> MailSyncActivities:
    """What keeps the copies of this space's mailboxes up to date. Without a key or a
    Google client the worker still starts, and the sync of a Google mailbox ends as
    `not_configured`. The same goes for an iCloud mailbox without its password."""
    config_dir, space = settings.config_dir, settings.space
    keys, google = build_keys(settings), build_google(settings, http)
    access = None
    if keys is not None and google is not None:
        access = GoogleAccess(space=space, engine=engine, keys=keys, google=google)
    return MailSyncActivities(
        space=space,
        engine=engine,
        mailboxes=lambda: load_mailboxes(config_dir, space),
        access=access,
        http=http,
        imap=build_imap(settings),
    )


def build_activities(
    settings: WorkerSettings, catalog: Catalog, engine: AsyncEngine
) -> RunActivities:
    models_dir = settings.embedding_models_dir
    return RunActivities(
        catalog=catalog,
        engine=engine,
        llm=build_llm(settings),
        tools=McpToolExecutor(settings.space, []),
        contexts=ConfigDirContexts(settings.config_dir),
        embedder=LazyEmbeddings(
            DEFAULT_MODEL, lambda: FastembedProvider(DEFAULT_MODEL, models_dir=models_dir)
        ),
    )

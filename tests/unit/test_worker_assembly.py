"""What a worker process is built from (apps/worker/assembly.py)."""

from pathlib import Path

import httpx
import pytest
import structlog
from pydantic import SecretStr

from apps.shared.mailboxes import load_mailboxes
from apps.shared.settings import WorkerSettings
from apps.worker import mail_sync
from apps.worker.activities import LogChannel, RunActivities
from apps.worker.assembly import (
    LazyEmbeddings,
    MissingModel,
    build_activities,
    build_catalog,
    build_engine,
    build_google,
    build_imap,
    build_keys,
    build_llm,
    build_mail_sync,
    build_mailbox_auth,
)
from apps.worker.mail_messages import (
    PAUSE_BETWEEN_RUNS_S,
    RUNS_WITHIN_S,
    MailboxSynced,
    SyncMailbox,
    SyncOutcome,
)
from apps.worker.mail_sync import RUN_BUDGET_S
from apps.worker.mail_workflows import SYNC_TIMEOUT
from apps.worker.mailbox_messages import AuthOutcome, BeginMailboxAuth, CompleteMailboxAuth
from apps.worker.schedules import SYNC_EVERY, SYNC_WORKFLOW_TIMEOUT
from core.domain.approval import Approval
from core.domain.mail import MailProviderKind
from core.domain.space import Space
from core.llm.models import LLMRequest, Message
from core.llm.provider import LLMError
from core.memory.embedding import FakeEmbeddingProvider
from integrations.crypto.envelope import SecretError, new_key_entry
from integrations.embeddings.models import DEFAULT_MODEL
from integrations.llm.anthropic.provider import AnthropicProvider
from integrations.mail.imap import ICLOUD, connect_tls
from tests.unit.runtime_fakes import RUN_ID, T0, TASK_ID

EXAMPLE = Path(__file__).resolve().parents[2] / "config.example"


def _settings(space: Space = Space.PERSONAL, **more: object) -> WorkerSettings:
    data: dict[str, object] = {
        "space": space,
        "database_url": SecretStr(f"postgresql://{space.db_role}:pw@127.0.0.1:1/af"),
        "redis_url": SecretStr("redis://:pw@127.0.0.1:1/0"),
        "config_dir": EXAMPLE,
    }
    return WorkerSettings.model_validate(data | more)


@pytest.mark.parametrize("space", list(Space))
def test_a_workers_catalog_holds_its_own_spaces_agents(space: Space) -> None:
    catalog = build_catalog(space, EXAMPLE)
    assert catalog.space is space
    assert [agent.id for agent in catalog.agents.instances()] == [
        f"orchestrator_{space.value}.{space.value}"
    ]
    assert catalog.tools.names() == ()
    assert list(catalog.outputs) == ["agents.outputs:Report"]
    other = next(s for s in Space if s is not space)
    assert catalog.agents.get(f"orchestrator_{other.value}.{other.value}") is None


async def test_a_worker_without_a_key_has_a_model_that_refuses() -> None:
    model = build_llm(_settings())
    assert isinstance(model, MissingModel)
    request = LLMRequest(
        model="claude-haiku-5-5", system="", messages=(Message.user("x"),), max_output_tokens=1
    )
    with pytest.raises(LLMError) as error:
        await model.complete(request)
    assert (error.value.kind, error.value.retryable) == ("not_configured", False)


def test_a_worker_with_a_key_talks_to_anthropic() -> None:
    model = build_llm(_settings(anthropic_api_key=SecretStr("test-key")))
    assert isinstance(model, AnthropicProvider)


def test_the_embedding_model_is_loaded_on_first_use_and_once() -> None:
    loads: list[int] = []

    def load() -> FakeEmbeddingProvider:
        loads.append(1)
        return FakeEmbeddingProvider()

    embeddings = LazyEmbeddings(DEFAULT_MODEL, load)
    assert (embeddings.model_id, embeddings.dim) == (DEFAULT_MODEL.model_id, DEFAULT_MODEL.dim)
    assert loads == []
    assert len(embeddings.embed_query("hello")) == DEFAULT_MODEL.dim
    assert len(embeddings.embed_documents(["a", "b"])) == 2
    assert loads == [1]


async def test_the_activities_of_a_worker_are_built_from_its_settings() -> None:
    settings = _settings(embedding_models_dir=Path("/nonexistent"))
    engine = build_engine(settings)
    try:
        activities = build_activities(settings, build_catalog(settings.space, EXAMPLE), engine)
        assert isinstance(activities, RunActivities)
        # Building them loads no model and opens no connection.
        assert engine.url.username == "af_personal"
    finally:
        await engine.dispose()


async def test_the_default_channel_announces_in_the_log() -> None:
    approval = Approval.request(
        space=Space.PERSONAL, task_id=TASK_ID, run_id=RUN_ID, payload={"tool": "x.y"}, at=T0
    )
    with structlog.testing.capture_logs() as logs:
        await LogChannel().announce(approval)
    assert logs == [
        {
            "event": "approval_requested",
            "approval_id": str(approval.id),
            "run_id": str(RUN_ID),
            "log_level": "info",
        }
    ]


def test_a_workers_key_ring_is_its_own_spaces() -> None:
    assert build_keys(_settings()) is None
    keys = build_keys(_settings(Space.SYNAPTION, kek=SecretStr(new_key_entry())))
    assert keys is not None
    assert (keys.space, keys.current_version) == (Space.SYNAPTION, 1)
    # A key that cannot be used stops the worker at start, not at the first authorisation.
    with pytest.raises(SecretError):
        build_keys(_settings(kek=SecretStr("1:too-short")))


def _begin(mailbox_id: str, space: Space = Space.PERSONAL) -> BeginMailboxAuth:
    return BeginMailboxAuth(
        space=space,
        mailbox_id=mailbox_id,
        redirect_uri="http://127.0.0.1:53682",
        requested_by="owner",
    )


@pytest.mark.parametrize(
    ("more", "mailbox_id", "refused"),
    [
        # Nothing configured: the worker runs, and says why it cannot authorise.
        ({}, "personal_gmail", AuthOutcome.NOT_CONFIGURED),
        ({"kek": SecretStr(new_key_entry())}, "personal_gmail", AuthOutcome.NOT_CONFIGURED),
        (
            {"google_client_id": "id", "google_client_secret": SecretStr("s" * 20)},
            "personal_gmail",
            AuthOutcome.NOT_CONFIGURED,
        ),
        ({"google_client_id": "id"}, "personal_gmail", AuthOutcome.NOT_CONFIGURED),
        # Which mailboxes exist comes from the worker's own folder of the configuration.
        ({}, "personal_icloud", AuthOutcome.NOT_A_GOOGLE_MAILBOX),
        ({}, "synaption_workspace", AuthOutcome.UNKNOWN_MAILBOX),
        ({}, "nobody", AuthOutcome.UNKNOWN_MAILBOX),
    ],
)
async def test_a_worker_refuses_an_authorisation_it_cannot_carry_out(
    more: dict[str, object], mailbox_id: str, refused: AuthOutcome
) -> None:
    settings = _settings(Space.PERSONAL, **more)
    engine = build_engine(settings)
    async with httpx.AsyncClient() as http:
        try:
            auth = build_mailbox_auth(settings, engine, http)
            # Refused before the database or Google is asked anything: neither is there.
            begun = await auth.begin(_begin(mailbox_id))
            assert (begun.refused, begun.state, begun.authorization_url) == (refused, None, None)
        finally:
            await engine.dispose()


async def test_a_worker_without_a_key_completes_no_authorisation() -> None:
    settings = _settings()
    engine = build_engine(settings)
    async with httpx.AsyncClient() as http:
        try:
            auth = build_mailbox_auth(settings, engine, http)
            result = await auth.complete(
                CompleteMailboxAuth(
                    space=Space.PERSONAL, state="s" * 43, code="code", requested_by="owner"
                )
            )
            assert result.outcome is AuthOutcome.NOT_CONFIGURED
        finally:
            await engine.dispose()


def test_an_icloud_mailbox_is_reached_with_the_workers_password_over_tls_only() -> None:
    assert build_imap(_settings()) is None
    access = build_imap(_settings(icloud_app_password=SecretStr("  abcd-efgh-ijkl-mnop\n")))
    assert access is not None
    # Apple's server, and the one way in that checks its certificate.
    assert (access.server, access.connect) == (ICLOUD, connect_tls)
    (mailbox,) = (m for m in load_mailboxes(EXAMPLE, Space.PERSONAL) if m.id == "personal_icloud")
    account = access.account_for(mailbox)
    # The name is the part of the address before the @, as Apple says. The password is
    # passed on as it was given, without the blanks a paste leaves around it.
    assert (account.server, account.login, account.sent_folder) == (ICLOUD, "alex.example", None)
    assert account.password == "abcd-efgh-ijkl-mnop"
    for shown in (repr(access), repr(account), repr(access.open(mailbox))):
        assert "abcd" not in shown


async def test_a_google_client_needs_both_its_id_and_its_secret() -> None:
    client = {"google_client_id": "id", "google_client_secret": SecretStr("s" * 20)}
    async with httpx.AsyncClient() as http:
        for settings in (
            _settings(),
            _settings(google_client_id="id"),
            _settings(google_client_secret=SecretStr("s" * 20)),
        ):
            assert build_google(settings, http) is None
        google = build_google(_settings(**client), http)
    assert google is not None
    assert google.client_id == "id"
    assert "s" * 20 not in repr(google)


@pytest.mark.parametrize(
    ("mailbox_id", "outcome"),
    [
        # Which mailboxes exist comes from the worker's own folder of the configuration.
        ("synaption_workspace", SyncOutcome.UNKNOWN_MAILBOX),
        ("nobody", SyncOutcome.UNKNOWN_MAILBOX),
    ],
)
async def test_a_worker_syncs_no_mailbox_that_is_not_one_of_its_own(
    mailbox_id: str, outcome: SyncOutcome
) -> None:
    settings = _settings(
        Space.PERSONAL,
        kek=SecretStr(new_key_entry()),
        google_client_id="id",
        google_client_secret=SecretStr("s" * 20),
    )
    engine = build_engine(settings)
    async with httpx.AsyncClient() as http:
        try:
            sync = build_mail_sync(settings, engine, http)
            # Decided before the database or Google is asked anything: neither is there.
            synced = await sync.sync(SyncMailbox(space=Space.PERSONAL, mailbox_id=mailbox_id))
            assert synced == MailboxSynced(outcome=outcome)
        finally:
            await engine.dispose()


async def test_a_kind_of_mailbox_without_a_sync_is_said_to_have_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every kind there is today has a sync. One that is added to the configuration's
    vocabulary before its sync exists must not be read as if it were another kind."""
    monkeypatch.setattr(mail_sync, "SYNCED_PROVIDERS", frozenset({MailProviderKind.GMAIL}))
    settings = _settings(Space.PERSONAL, icloud_app_password=SecretStr("abcd-efgh-ijkl-mnop"))
    engine = build_engine(settings)
    async with httpx.AsyncClient() as http:
        try:
            sync = build_mail_sync(settings, engine, http)
            # Decided before the database or a mail server is asked anything.
            request = SyncMailbox(space=Space.PERSONAL, mailbox_id="personal_icloud")
            assert await sync.sync(request) == MailboxSynced(outcome=SyncOutcome.NOT_SUPPORTED)
        finally:
            await engine.dispose()


def test_a_start_of_the_sync_has_ended_when_the_next_one_is_due() -> None:
    """No new run begins after `RUNS_WITHIN_S`, and one run takes at most `RUN_BUDGET_S`.
    The first must leave room before the next start of the schedule. The second is the
    worst case, which the schedule's "skip" covers: it must at least stay inside the time
    after which a whole start is ended."""
    every = SYNC_EVERY.total_seconds()
    assert every >= RUNS_WITHIN_S + PAUSE_BETWEEN_RUNS_S
    assert SYNC_WORKFLOW_TIMEOUT.total_seconds() > RUNS_WITHIN_S + RUN_BUDGET_S
    assert SYNC_TIMEOUT.total_seconds() > RUN_BUDGET_S
    assert SyncMailbox(space=Space.PERSONAL, mailbox_id="box").runs_within_s == RUNS_WITHIN_S

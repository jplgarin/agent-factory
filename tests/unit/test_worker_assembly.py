"""What a worker process is built from (apps/worker/assembly.py)."""

from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import structlog
from pydantic import SecretStr, ValidationError

from apps.shared.job_tracker import OFF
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
    build_job_tracker,
    build_keys,
    build_llm,
    build_mail_parts,
    build_mail_sending,
    build_mail_sync,
    build_mail_triage,
    build_mailbox_auth,
    build_tool_servers,
    open_tools,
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
from core.domain.tool import ToolRisk
from core.llm.models import LLMRequest, Message
from core.llm.provider import LLMError
from core.mail.rules import DEFAULT_RULES
from core.memory.embedding import FakeEmbeddingProvider
from core.runtime.state import CallTool
from integrations.crypto.envelope import SecretError, new_key_entry
from integrations.embeddings.models import DEFAULT_MODEL
from integrations.llm.anthropic.provider import AnthropicProvider
from integrations.mail.imap import ICLOUD, connect_tls
from integrations.mail.smtp import ICLOUD_SMTP, connect_starttls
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
    # The job reader and the agents of the facts and the news are the personal space's.
    # And the reader of what the owner writes to his bot, in the space that listens.
    personal = ("fact_checker", "fact_writer", "job_reader", "message_reader", "news_grouper")
    own = personal if space is Space.PERSONAL else ()
    assert [agent.id for agent in catalog.agents.instances()] == [
        f"email.{space.value}",
        f"email_writer.{space.value}",
        *(f"{agent}.{space.value}" for agent in own),
        f"orchestrator_{space.value}.{space.value}",
        # The two readers of what the owner tells his trainer.
        *(
            [f"trainer_day_reader.{space.value}", f"trainer_profile_reader.{space.value}"]
            if space is Space.PERSONAL
            else []
        ),
    ]
    assert catalog.tools.names() == ()
    assert sorted(catalog.outputs) == [
        *(
            [
                "agents.outputs:FactCheck",
                "agents.outputs:FactProposal",
                "agents.outputs:JobReading",
                "agents.outputs:MessageRead",
                "agents.outputs:NewsGrouping",
            ]
            if own
            else []
        ),
        "agents.outputs:Reply",
        "agents.outputs:Report",
        *(
            ["agents.outputs:TrainerDayReading", "agents.outputs:TrainerProfileReading"]
            if own
            else []
        ),
        "agents.outputs:Triage",
    ]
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


@pytest.mark.parametrize("space", list(Space))
async def test_a_workers_tools_are_the_mail_tools_served_inside_it(space: Space) -> None:
    settings = _settings(space)
    engine = build_engine(settings)
    async with httpx.AsyncClient() as http, AsyncExitStack() as servers:
        try:
            parts = build_mail_parts(settings, engine, http)
            # The server is checked against the definitions here, as at a worker's start.
            tools = await open_tools(servers, space, build_tool_servers(settings, engine, parts))
            catalog = build_catalog(space, EXAMPLE, tools=tools.definitions())
            assert tools.space is space
            assert catalog.tools.names() == (
                "mail.apply_labels",
                "mail.archive",
                "mail.create_draft",
                "mail.get_message",
                "mail.list_labels",
                "mail.mark_read",
                "mail.search",
            )
            # Nothing that cannot be undone is registered, so none of it can be called.
            assert all(tool.risk is not ToolRisk.IRREVERSIBLE for tool in tools.definitions())
            assert catalog.tools.get("mail.send_draft") is None
            activities = build_activities(settings, catalog, engine, tools)
            assert isinstance(activities, RunActivities)
            # A tool answers through the server, without a database or a provider here:
            # the other space's mailbox is refused from the configuration alone.
            other = "synaption_workspace" if space is Space.PERSONAL else "personal_gmail"
            command = CallTool(
                space=space,
                run_id=RUN_ID,
                step_no=1,
                call_id="c1",
                tool="mail.search",
                arguments={"mailbox_id": other},
                idempotency_key=f"{RUN_ID}:1:mail.search",
                timeout_s=5,
            )
            output = await tools.execute(command)
            assert (output.is_error, output.text) == (
                True,
                "this space has no mailbox with this ID",
            )
        finally:
            await engine.dispose()


async def test_how_far_back_a_mailbox_is_copied_is_the_owners_setting() -> None:
    """`AF_MAIL_WINDOW_DAYS`. Thirty days unless he says further back."""
    engine = build_engine(_settings())
    async with httpx.AsyncClient() as http:
        try:
            sync = build_mail_sync(_settings(), engine, http)
            assert sync._limits.window == timedelta(days=30)  # pyright: ignore[reportPrivateUsage]
            further = build_mail_sync(_settings(mail_window_days=240), engine, http)
            window = further._limits.window  # pyright: ignore[reportPrivateUsage]
            assert window == timedelta(days=240)
        finally:
            await engine.dispose()
    with pytest.raises(ValidationError):
        _settings(mail_window_days=0)
    with pytest.raises(ValidationError):
        _settings(mail_window_days=3651)


async def test_the_sync_and_the_tools_of_a_worker_share_one_access_to_its_mailboxes() -> None:
    settings = _settings(
        kek=SecretStr(new_key_entry()),
        reports_dir=Path("/reports"),
        google_client_id="id",
        google_client_secret=SecretStr("s" * 20),
        icloud_app_password=SecretStr("abcd-efgh-ijkl-mnop"),
    )
    engine = build_engine(settings)
    async with httpx.AsyncClient() as http:
        try:
            parts = build_mail_parts(settings, engine, http)
            assert parts.access is not None
            assert parts.imap is not None
            assert [box.id for box in parts.mailboxes()] == ["personal_gmail", "personal_icloud"]
            # One cache of access tokens and one holder of the password, for both.
            sync = build_mail_sync(settings, engine, http, parts)
            reach = sync._reach  # pyright: ignore[reportPrivateUsage]
            assert reach._access is parts.access  # pyright: ignore[reportPrivateUsage]
            assert reach._imap is parts.imap  # pyright: ignore[reportPrivateUsage]
            # And for what sends a draft at the owner's word, which no tool server holds.
            sending = build_mail_sending(settings, engine, parts)
            reach = sending._reach  # pyright: ignore[reportPrivateUsage]
            assert reach._access is parts.access  # pyright: ignore[reportPrivateUsage]
            assert reach._imap is parts.imap  # pyright: ignore[reportPrivateUsage]
            assert [activity.__name__ for activity in sending.all()] == ["drafts", "show", "send"]
            # And for what hands new mail to the email agent, which changes no mailbox.
            triage = build_mail_triage(settings, engine, parts)
            reach = triage._reach  # pyright: ignore[reportPrivateUsage]
            assert reach._access is parts.access  # pyright: ignore[reportPrivateUsage]
            assert reach._imap is parts.imap  # pyright: ignore[reportPrivateUsage]
            assert [activity.__name__ for activity in triage.all()] == [
                "pending",
                "store",
                "draft_pending",
                "draft_store",
                "act",
                "listed",
            ]
            # The job tracker reads with the same access, and is off unless the owner's
            # configuration switches it on.
            jobs = build_job_tracker(settings, engine, parts)
            assert jobs._reach._access is parts.access  # pyright: ignore[reportPrivateUsage]
            assert jobs._tracking() is OFF  # pyright: ignore[reportPrivateUsage]
            assert [activity.__name__ for activity in jobs.all()] == [
                "scan",
                "pending",
                "store",
                "listed",
                "report",
                "set_status",
                "merge",
            ]
            # It writes its report where the worker's settings say, and nowhere without.
            assert jobs._reports_dir == settings.reports_dir  # pyright: ignore[reportPrivateUsage]
            # The rules it applies are the space's own, read from its configuration.
            rules = triage._rules()  # pyright: ignore[reportPrivateUsage]
            assert rules is DEFAULT_RULES[settings.space]
            # An iCloud mailbox sends through Apple's own server, on a connection that is
            # encrypted before anything is said on it.
            assert parts.imap.smtp_server is ICLOUD_SMTP
            assert parts.imap.smtp_connect is connect_starttls
            assert (ICLOUD_SMTP.host, ICLOUD_SMTP.port) == ("smtp.mail.me.com", 587)
            # A worker that was given nothing still has its parts, and reaches no mailbox.
            bare = build_mail_parts(_settings(), engine, http)
            assert (bare.access, bare.imap) == (None, None)
        finally:
            await engine.dispose()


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
    assert account.drafts_folder is None
    named = mailbox.model_copy(update={"sent_folder": "Sent Mail", "drafts_folder": "Drafts"})
    account = access.account_for(named)
    assert (account.sent_folder, account.drafts_folder) == ("Sent Mail", "Drafts")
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

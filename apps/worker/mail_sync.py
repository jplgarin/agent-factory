"""Keeping the copies of a space's mailboxes up to date, inside its worker (SPEC 5.2).

Only this process turns a stored refresh token into an access token, and the access token
never leaves it. The same goes for the app-specific password of an iCloud mailbox, which
is given to this process alone and is never stored (ADR 0005). A run of the sync does a
bounded amount of work in a bounded time and says in one word how it ended. That word is
stored, so the owner can see how each mailbox is doing without reading a log.
"""

import asyncio
import re
import time
import traceback
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
import structlog
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.shared.space_config import ConfigFileError
from apps.worker.mail_messages import (
    CHECK_MAILBOX,
    MAILBOX_STATUS,
    SYNC_MAILBOX,
    SYNCED,
    CheckMailbox,
    MailboxChecked,
    MailboxState,
    MailboxStates,
    MailboxStatusRequest,
    MailboxSynced,
    SyncMailbox,
    SyncOutcome,
)
from core.audit.chain import AuditEventDraft, AuditEventType
from core.domain.mail import Mailbox, MailProviderKind
from core.domain.space import Space
from core.mail.provider import (
    MailAuthError,
    MailCredentialRefusedError,
    MailDrafter,
    MailError,
    MailProvider,
    MailRateLimitedError,
    MailReader,
    MailSender,
    MailUnavailableError,
    MailWriter,
)
from core.mail.sync import SyncLimits, sync_mailbox
from db.audit import append_event
from db.mail import (
    MailStore,
    clear_refusal,
    is_refused,
    mark_refused,
    message_counts,
    sender_check_counts,
    sync_summaries,
)
from db.mailbox_credentials import (
    CREDENTIALS_TABLE,
    GOOGLE_REFRESH_TOKEN,
    StoredCredential,
    credential_states,
    get_credential,
    refuse_credential,
)
from integrations.crypto.envelope import KeyRing, SecretError
from integrations.google.oauth import GoogleOAuth, GoogleRefusedError, GoogleUnreachableError
from integrations.mail.gmail import GmailProvider, TokenSource
from integrations.mail.imap import (
    ICLOUD,
    Connect,
    ImapAccount,
    ImapProvider,
    ImapServer,
    ImapSession,
    Known,
    connect_tls,
)
from integrations.mail.imap_changes import ChangingSession, ImapSender, ImapWriter
from integrations.mail.smtp import (
    ICLOUD_SMTP,
    SmtpAccount,
    SmtpConnect,
    SmtpServer,
    connect_starttls,
)

log = structlog.get_logger(__name__)

SYNC_ACTOR = "mail_sync"
# An access token is replaced this long before Google says it ends.
EXPIRY_MARGIN_S = 120.0
# The longest one run may take. Every request in it has its own, much shorter, time limit.
RUN_BUDGET_S = 180.0
# The longest a check of a mailbox's login may take.
CHECK_BUDGET_S = 45.0
# Google's code for a refresh token that no longer works.
INVALID_GRANT = "invalid_grant"
MAX_DETAIL_CHARS = 80
MAX_TRACE_FRAMES = 8
PROJECT_ROOT = Path(__file__).resolve().parents[2]
LIBRARIES = "site-packages"
_NOT_A_WORD = re.compile(r"[^A-Za-z0-9_ ]")
DEFAULT_LIMITS = SyncLimits()
# The kinds of mailbox a sync exists for.
SYNCED_PROVIDERS = frozenset({MailProviderKind.GMAIL, MailProviderKind.ICLOUD})
# A space is given one iCloud password, so it can hold one iCloud mailbox.
SEVERAL_ICLOUD = "one password several mailboxes"
Mailboxes = Callable[[], Sequence[Mailbox]]


class NoAccessError(MailError):
    """No access token can be had for the mailbox. `outcome` says why."""

    def __init__(self, outcome: SyncOutcome, detail: str | None = None) -> None:
        super().__init__(outcome.value)
        self.outcome = outcome
        self.detail = detail


def _place(filename: str) -> tuple[str, bool]:
    """A file of a traceback as a short path, and whether it is this project's own code."""
    library = filename.rpartition(f"{LIBRARIES}/")[2]
    if library != filename:
        return library, False
    path = Path(filename)
    if path.is_relative_to(PROJECT_ROOT):
        return path.relative_to(PROJECT_ROOT).as_posix(), True
    return path.name, False


def raised_at(error: BaseException) -> list[str]:
    """Where an error was raised, as `file:line function`: the last lines of this project
    it passed through, and the line that raised it, which may be inside a library. No
    values, and nothing of what the error said."""
    found: list[tuple[str, bool]] = []
    for frame in traceback.extract_tb(error.__traceback__):
        place, own = _place(frame.filename)
        found.append((f"{place}:{frame.lineno} {frame.name}", own))
    ours = [line for line, own in found if own][-MAX_TRACE_FRAMES:]
    if found and not found[-1][1]:
        ours.append(found[-1][0])
    return ours


def _detail(error: BaseException | str | None) -> str | None:
    """A provider's own word for what went wrong, such as `accessNotConfigured`, cut down
    to letters, digits and spaces. Never a message, which could quote a mailbox."""
    word = _NOT_A_WORD.sub("", str(error or ""))[:MAX_DETAIL_CHARS]
    return word or None


@dataclass
class _Issued:
    token: str = field(repr=False)
    # On this process's monotonic clock.
    good_until: float


class GoogleAccess:
    """Access tokens for the Google mailboxes of one space, made from their stored refresh
    tokens. A token is kept in memory until shortly before it ends, and nowhere else."""

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        keys: KeyRing,
        google: GoogleOAuth,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if keys.space is not space:
            raise ValueError("a worker holds only its own space's key")
        self._space = space
        self._engine = engine
        self._keys = keys
        self._google = google
        self._clock = clock
        self._issued: dict[str, _Issued] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def __repr__(self) -> str:
        return f"GoogleAccess({self._space.value})"

    def source(self, mailbox_id: str) -> TokenSource:
        async def token(fresh: bool) -> str:
            return await self.token(mailbox_id, fresh=fresh)

        return token

    async def token(self, mailbox_id: str, *, fresh: bool = False) -> str:
        """An access token for the mailbox. With `fresh`, the one in memory was refused and
        is thrown away."""
        # One at a time per mailbox, so two callers do not both ask Google for a token.
        async with self._locks.setdefault(mailbox_id, asyncio.Lock()):
            issued = self._issued.get(mailbox_id)
            if issued is not None and not fresh and issued.good_until > self._clock():
                return issued.token
            self._issued.pop(mailbox_id, None)
            token, lifetime = await self._refresh(mailbox_id)
            self._issued[mailbox_id] = _Issued(token, self._clock() + lifetime - EXPIRY_MARGIN_S)
            return token

    async def _refresh(self, mailbox_id: str) -> tuple[str, float]:
        async with self._engine.connect() as conn:
            credential = await get_credential(conn, self._space, mailbox_id)
        if credential is None or credential.kind != GOOGLE_REFRESH_TOKEN:
            raise NoAccessError(SyncOutcome.NOT_AUTHORISED)
        if credential.refused_at is not None:
            # Google said no to this token once. Asking again changes nothing, and a
            # refused token must not be tried in a loop.
            raise NoAccessError(SyncOutcome.CREDENTIAL_REFUSED)
        try:
            refresh_token = self._keys.open(
                credential.envelope, table=CREDENTIALS_TABLE, record_id=mailbox_id
            )
        except SecretError:
            raise NoAccessError(SyncOutcome.NOT_CONFIGURED, "key") from None
        try:
            access = await self._google.refresh(refresh_token.decode())
        except GoogleRefusedError as error:
            if error.code != INVALID_GRANT:
                # About the project's client, not about this mailbox's token.
                raise NoAccessError(SyncOutcome.CLIENT_REFUSED, _detail(error.code)) from None
            await self._refused(credential)
            raise NoAccessError(SyncOutcome.CREDENTIAL_REFUSED) from None
        except GoogleUnreachableError:
            raise MailUnavailableError("token endpoint") from None
        return access.token, float(access.expires_in)

    async def _refused(self, credential: StoredCredential) -> None:
        """Google refuses the stored token: note it on the credential, once, with an entry
        in the audit log. The mailbox is left alone until the owner authorises it again."""
        async with self._engine.begin() as conn:
            if not await refuse_credential(conn, self._space, credential):
                # The owner authorised the mailbox again meanwhile. The refusal was of the
                # token before, and the next run uses the new one.
                raise MailUnavailableError("credential replaced")
            await append_event(
                conn,
                AuditEventDraft(
                    space=self._space,
                    event_type=AuditEventType.MAILBOX_AUTH,
                    actor=SYNC_ACTOR,
                    task_id=None,
                    run_id=None,
                    payload={
                        "mailbox_id": credential.mailbox_id,
                        "stage": "token_refused",
                        "google_error": INVALID_GRANT,
                    },
                ),
            )
        log.error("mailbox_credential_refused", mailbox_id=credential.mailbox_id)


class _Closed(Protocol):
    async def close(self) -> None: ...


class ImapAccess:
    """The app-specific password of this space's iCloud mailbox. It comes from the worker's
    environment, stays in this object, and goes nowhere but to the mail server over TLS."""

    def __init__(
        self,
        password: str,
        *,
        server: ImapServer = ICLOUD,
        connect: Connect = connect_tls,
        smtp_server: SmtpServer = ICLOUD_SMTP,
        smtp_connect: SmtpConnect = connect_starttls,
    ) -> None:
        self._password = password
        self.server = server
        self.connect = connect
        # Where the same password sends from, at its owner's word.
        self.smtp_server = smtp_server
        self.smtp_connect = smtp_connect

    def __repr__(self) -> str:
        return f"ImapAccess({self.server.host})"

    def account_for(self, mailbox: Mailbox) -> ImapAccount:
        return ImapAccount(
            self.server,
            mailbox.login_name,
            self._password,
            mailbox.sent_folder,
            mailbox.drafts_folder,
        )

    def open(self, mailbox: Mailbox, known: Known | None = None) -> ImapProvider:
        """A provider for the mailbox. It connects when first used, and must be closed.
        With `known`, which says what the copy holds, it can follow the server's record
        of changes where the server keeps one."""
        return ImapProvider(ImapSession(self.account_for(mailbox), self.connect), known=known)

    def change(self, mailbox: Mailbox) -> ImapWriter:
        """Something to change one message of the mailbox with. It connects when first
        used, and must be closed."""
        return ImapWriter(ChangingSession(self.account_for(mailbox), self.connect))

    def send(self, mailbox: Mailbox) -> ImapSender:
        """Something to send one draft of the mailbox with. It connects when first used,
        and must be closed. No mail tool is handed this."""
        return ImapSender(
            ChangingSession(self.account_for(mailbox), self.connect),
            SmtpAccount(self.smtp_server, mailbox.send_login_name, self._password),
            self.smtp_connect,
        )


class MailReach:
    """How one space's worker reaches its mailboxes at their providers. The sync and the
    mail tools both go through here, so there is one place that knows which mailbox may
    be asked with which credential, and one place that notes a refused password."""

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        mailboxes: Mailboxes,
        access: GoogleAccess | None,
        http: httpx.AsyncClient,
        imap: ImapAccess | None = None,
    ) -> None:
        self._space = space
        self._engine = engine
        self._mailboxes = mailboxes
        self._access = access
        self._http = http
        self._imap = imap

    @property
    def has_password(self) -> bool:
        """Whether the worker was given an app-specific password for an iCloud mailbox."""
        return self._imap is not None

    def configured(self) -> Sequence[Mailbox] | None:
        """The space's mailboxes as its configuration names them now, or None if the file
        cannot be read. It is read each time: it is the source of truth."""
        try:
            return self._mailboxes()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("mailboxes_unreadable", problem=str(error))
            return None

    def gmail(self, mailbox: Mailbox) -> GmailProvider:
        """A provider for a Google mailbox. Its access token is made when first needed."""
        if self._access is None:
            raise NoAccessError(SyncOutcome.NOT_CONFIGURED)
        return GmailProvider(self._http, self._access.source(mailbox.id))

    def labels_are_folders(self, mailbox: Mailbox) -> bool:
        """Whether the mailbox's server has folders where Gmail has labels. There a
        message's label is kept by this system and not by the server, and archiving the
        message files it in the folder that is named like its label."""
        return mailbox.provider is MailProviderKind.ICLOUD

    def _password(self, mailboxes: Sequence[Mailbox]) -> ImapAccess:
        """The password for the space's iCloud mailbox, if it is clear whose it is."""
        if self._imap is None:
            raise NoAccessError(SyncOutcome.NOT_CONFIGURED)
        if sum(1 for other in mailboxes if other.provider is MailProviderKind.ICLOUD) > 1:
            # Which of them the one password belongs to, nothing here can tell. Trying it
            # on each would be a wrong password for all but one.
            raise NoAccessError(SyncOutcome.NOT_CONFIGURED, SEVERAL_ICLOUD)
        return self._imap

    def imap(
        self, mailbox: Mailbox, mailboxes: Sequence[Mailbox], known: Known | None = None
    ) -> ImapProvider:
        """A provider for an iCloud mailbox, not yet connected."""
        return self._password(mailboxes).open(mailbox, known)

    async def password_refused(self, mailbox_id: str, code: str | None) -> None:
        """The mail server refuses the password: note it, once, with an entry in the audit
        log. The mailbox is left alone until the owner has it checked again."""
        async with self._engine.begin() as conn:
            if not await mark_refused(conn, self._space, mailbox_id):
                return
            await append_event(
                conn,
                AuditEventDraft(
                    space=self._space,
                    event_type=AuditEventType.MAILBOX_AUTH,
                    actor=SYNC_ACTOR,
                    task_id=None,
                    run_id=None,
                    payload={
                        "mailbox_id": mailbox_id,
                        "stage": "password_refused",
                        "server_code": code,
                    },
                ),
            )
        log.error("mailbox_credential_refused", mailbox_id=mailbox_id)

    @asynccontextmanager
    async def _for_a_tool(self, mailbox: Mailbox, opened: _Closed) -> AsyncIterator[None]:
        """Hold a connection to an iCloud mailbox while a mail tool uses it. A password
        the server refused is not tried, and one it refuses now is noted, the same as in
        a sync. The connection is closed again, whatever happens."""
        try:
            async with self._engine.connect() as conn:
                refused = await is_refused(conn, self._space, mailbox.id)
            if refused:
                raise NoAccessError(SyncOutcome.CREDENTIAL_REFUSED)
            try:
                yield
            except MailCredentialRefusedError as error:
                await self.password_refused(mailbox.id, _detail(error))
                raise
        finally:
            await opened.close()

    @asynccontextmanager
    async def reading(
        self, mailbox: Mailbox, mailboxes: Sequence[Mailbox]
    ) -> AsyncIterator[MailReader]:
        """Something to read one message of the mailbox with, for a mail tool."""
        if mailbox.provider is not MailProviderKind.ICLOUD:
            yield self.gmail(mailbox)
            return
        imap = self.imap(mailbox, mailboxes)
        async with self._for_a_tool(mailbox, imap):
            yield imap

    @asynccontextmanager
    async def changing(
        self, mailbox: Mailbox, mailboxes: Sequence[Mailbox]
    ) -> AsyncIterator[MailWriter]:
        """Something to change one message of the mailbox with, for a mail tool. For an
        iCloud mailbox that is a connection of its own, which a sync never uses."""
        if mailbox.provider is not MailProviderKind.ICLOUD:
            yield self.gmail(mailbox)
            return
        writer = self._password(mailboxes).change(mailbox)
        async with self._for_a_tool(mailbox, writer):
            yield writer

    @asynccontextmanager
    async def drafting(
        self, mailbox: Mailbox, mailboxes: Sequence[Mailbox]
    ) -> AsyncIterator[MailDrafter]:
        """Something to put a draft into the mailbox with, for a mail tool. For an iCloud
        mailbox that is a connection of its own, as for a change."""
        if mailbox.provider is not MailProviderKind.ICLOUD:
            yield self.gmail(mailbox)
            return
        writer = self._password(mailboxes).change(mailbox)
        async with self._for_a_tool(mailbox, writer):
            yield writer

    @asynccontextmanager
    async def sending(
        self, mailbox: Mailbox, mailboxes: Sequence[Mailbox]
    ) -> AsyncIterator[MailSender]:
        """Something to send a draft of the mailbox with. No mail tool is handed this:
        it is for the owner's own request alone (apps/worker/mail_sending.py)."""
        if mailbox.provider is not MailProviderKind.ICLOUD:
            yield self.gmail(mailbox)
            return
        sender = self._password(mailboxes).send(mailbox)
        async with self._for_a_tool(mailbox, sender):
            yield sender


def _utc_now() -> datetime:
    return datetime.now(UTC)


class MailSyncActivities:
    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        mailboxes: Mailboxes,
        access: GoogleAccess | None,
        http: httpx.AsyncClient,
        imap: ImapAccess | None = None,
        limits: SyncLimits = DEFAULT_LIMITS,
        run_budget_s: float = RUN_BUDGET_S,
        check_budget_s: float = CHECK_BUDGET_S,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._space = space
        self._engine = engine
        self._reach = MailReach(
            space=space, engine=engine, mailboxes=mailboxes, access=access, http=http, imap=imap
        )
        self._limits = limits
        self._run_budget_s = run_budget_s
        self._check_budget_s = check_budget_s
        self._now = now

    def all(self) -> Sequence[Callable[..., Any]]:
        return [self.sync, self.status, self.check]

    def _own(self, space: Space) -> None:
        if space is not self._space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    async def _run(
        self, mailbox: Mailbox, mailboxes: Sequence[Mailbox], store: MailStore
    ) -> MailboxSynced:
        """One run of the sync, with every way it can end turned into an outcome."""
        before = await store.load_state()
        imap: ImapProvider | None = None
        try:
            provider: MailProvider
            if mailbox.provider is MailProviderKind.ICLOUD:
                imap = provider = self._reach.imap(mailbox, mailboxes, store.present_ids)
                if await store.is_refused():
                    # The server said no to this password once. Asking again changes
                    # nothing, and a server counts the logins it refuses.
                    raise NoAccessError(SyncOutcome.CREDENTIAL_REFUSED)
            else:
                provider = self._reach.gmail(mailbox)
            async with asyncio.timeout(self._run_budget_s):
                if imap is not None:
                    # The login. After it, the provider knows whether the server keeps a
                    # record of changes that the sync can follow.
                    await imap.prepare()
                report = await sync_mailbox(
                    provider, store, before, now=self._now(), limits=self._limits
                )
        except NoAccessError as error:
            failed, detail = error.outcome, error.detail
        except MailCredentialRefusedError as error:
            failed, detail = SyncOutcome.CREDENTIAL_REFUSED, _detail(error)
            await self._reach.password_refused(mailbox.id, detail)
        except MailAuthError as error:
            failed, detail = SyncOutcome.ACCESS_REFUSED, _detail(error)
        except MailRateLimitedError as error:
            failed, detail = SyncOutcome.RATE_LIMITED, _detail(error)
        except MailUnavailableError as error:
            failed, detail = SyncOutcome.UNAVAILABLE, _detail(error)
        except TimeoutError:
            failed, detail = SyncOutcome.TIMED_OUT, None
        except Exception as error:
            # Something this code did not foresee. It is said like every other ending, so
            # that it shows where the owner looks, and the next run tries again. The log
            # gets the kind of error and where it was raised, and not what it said: an
            # error raised while a message is being handled can quote that message.
            log.error(
                "mailbox_sync_failed",
                mailbox_id=mailbox.id,
                error=type(error).__name__,
                raised_at=raised_at(error),
            )
            failed, detail = SyncOutcome.FAILED, type(error).__name__
        else:
            if report.relisted:
                # Worth knowing, and no failure: the provider no longer took the page
                # token of a listing, and the listing was started again.
                log.warning("mailbox_listing_restarted", mailbox_id=mailbox.id)
            return MailboxSynced(
                outcome=SyncOutcome.MORE if report.more else SyncOutcome.OK,
                fetched=report.fetched,
                stored=report.stored,
                gone=report.gone,
                resynced=report.resynced,
                widened=report.widened,
            )
        finally:
            if imap is not None:
                # Also when the run was cut off: a connection is not left open.
                await imap.close()
                if imap.gave_up_following:
                    # The server announces a record of changes and then refused to be
                    # asked for it. The run went on by looking at the mailbox itself.
                    log.warning("mailbox_record_refused", mailbox_id=mailbox.id)
        # What the run stored before it failed stays, and so does where it stood. If it
        # had just found the provider's record of changes gone, or its messages numbered
        # anew, everything is being looked at again, and the cursor is no longer the one
        # it began with. A pass over an iCloud mailbox that merely failed keeps its cursor.
        after = await store.load_state()
        resynced = before.cursor is not None and after.cursor != before.cursor
        return MailboxSynced(outcome=failed, detail=detail, resynced=resynced)

    @activity.defn(name=SYNC_MAILBOX)
    async def sync(self, request: SyncMailbox) -> MailboxSynced:
        """Do one run of a mailbox's sync and note how it ended."""
        self._own(request.space)
        mailboxes = self._reach.configured()
        if mailboxes is None:
            return MailboxSynced(outcome=SyncOutcome.NOT_CONFIGURED)
        mailbox = next((m for m in mailboxes if m.id == request.mailbox_id), None)
        if mailbox is None:
            return MailboxSynced(outcome=SyncOutcome.UNKNOWN_MAILBOX)
        if mailbox.provider not in SYNCED_PROVIDERS:
            return MailboxSynced(outcome=SyncOutcome.NOT_SUPPORTED)
        store = MailStore(self._engine, self._space, mailbox.id)
        synced = await self._run(mailbox, mailboxes, store)
        await store.record_run(
            outcome=synced.outcome.value, ok=synced.outcome in SYNCED, detail=synced.detail
        )
        event = log.info if synced.outcome in SYNCED else log.warning
        event(
            "mailbox_synced",
            mailbox_id=mailbox.id,
            outcome=synced.outcome.value,
            detail=synced.detail,
            fetched=synced.fetched,
            stored=synced.stored,
            gone=synced.gone,
            resynced=synced.resynced,
            widened=synced.widened,
        )
        return synced

    @activity.defn(name=MAILBOX_STATUS)
    async def status(self, request: MailboxStatusRequest) -> MailboxStates:
        """How each mailbox of the space is doing. No address and nothing out of a message."""
        self._own(request.space)
        mailboxes = self._reach.configured()
        if mailboxes is None:
            return MailboxStates(configured=False)
        async with self._engine.connect() as conn:
            refused = await credential_states(conn, self._space)
            summaries = await sync_summaries(conn, self._space)
            counts = await message_counts(conn, self._space)
            checks = await sender_check_counts(conn, self._space)
        states: list[MailboxState] = []
        for mailbox in mailboxes:
            summary = summaries.get(mailbox.id)
            if mailbox.provider is MailProviderKind.ICLOUD:
                # Its credential is not stored: it is there when the worker was given one.
                authorised = self._reach.has_password
                needs_authorisation = summary is not None and summary.refused
            else:
                authorised = mailbox.id in refused
                needs_authorisation = refused.get(mailbox.id, False)
            states.append(
                MailboxState(
                    mailbox_id=mailbox.id,
                    provider=mailbox.provider,
                    authorised=authorised,
                    needs_authorisation=needs_authorisation,
                    phase=summary.phase if summary else None,
                    last_run_at=summary.last_run_at if summary else None,
                    last_ok_at=summary.last_ok_at if summary else None,
                    last_outcome=summary.last_outcome if summary else None,
                    last_detail=summary.last_detail if summary else None,
                    messages=counts.get(mailbox.id, 0),
                    window_days=summary.window_days if summary else self._limits.window.days,
                    sender_checks=checks.get(mailbox.id, {}),
                    shadow=mailbox.shadow,
                    sending=mailbox.sending,
                    triage=mailbox.triage,
                )
            )
        return MailboxStates(mailboxes=tuple(states))

    async def _checked(self, request: CheckMailbox, outcome: SyncOutcome, **more: Any) -> None:
        async with self._engine.begin() as conn:
            if outcome is SyncOutcome.OK:
                # The server takes the password. A refusal noted earlier is over.
                await clear_refusal(conn, self._space, request.mailbox_id)
            await append_event(
                conn,
                AuditEventDraft(
                    space=self._space,
                    event_type=AuditEventType.MAILBOX_AUTH,
                    actor=request.requested_by,
                    task_id=None,
                    run_id=None,
                    payload={
                        "mailbox_id": request.mailbox_id,
                        "stage": "checked",
                        "outcome": outcome.value,
                        **more,
                    },
                ),
            )

    @activity.defn(name=CHECK_MAILBOX)
    async def check(self, request: CheckMailbox) -> MailboxChecked:
        """Log in to an iCloud mailbox's server once, because the owner asks, and say what
        the server answered. A password that was refused before is tried again here, and
        only here: if the server takes it, the sync goes on."""
        self._own(request.space)
        mailboxes = self._reach.configured()
        if mailboxes is None:
            return MailboxChecked(outcome=SyncOutcome.NOT_CONFIGURED)
        mailbox = next((m for m in mailboxes if m.id == request.mailbox_id), None)
        if mailbox is None:
            return MailboxChecked(outcome=SyncOutcome.UNKNOWN_MAILBOX)
        if mailbox.provider is not MailProviderKind.ICLOUD:
            # A Google mailbox is authorised in the browser, and has no password to check.
            return MailboxChecked(outcome=SyncOutcome.NOT_SUPPORTED)
        try:
            imap = self._reach.imap(mailbox, mailboxes)
        except NoAccessError as error:
            return MailboxChecked(outcome=error.outcome, detail=error.detail)
        try:
            async with asyncio.timeout(self._check_budget_s):
                facts = await imap.facts()
        except MailCredentialRefusedError as error:
            detail = _detail(error)
            await self._reach.password_refused(mailbox.id, detail)
            checked = MailboxChecked(outcome=SyncOutcome.CREDENTIAL_REFUSED, detail=detail)
        except MailError as error:
            checked = MailboxChecked(outcome=SyncOutcome.UNAVAILABLE, detail=_detail(error))
        except TimeoutError:
            checked = MailboxChecked(outcome=SyncOutcome.TIMED_OUT)
        else:
            checked = MailboxChecked(
                outcome=SyncOutcome.OK,
                capabilities=facts.capabilities,
                sent=facts.sent,
                folders=facts.folders,
                follows_changes=facts.follows,
                drafts=facts.drafts,
            )
        finally:
            await imap.close()
        await self._checked(request, checked.outcome, server_code=checked.detail, sent=checked.sent)
        log.info(
            "mailbox_checked",
            mailbox_id=mailbox.id,
            outcome=checked.outcome.value,
            detail=checked.detail,
            sent=checked.sent,
        )
        return checked

"""Keeping the copies of a space's mailboxes up to date, inside its worker (SPEC 5.2).

Only this process turns a stored refresh token into an access token, and the access token
never leaves it. A run of the sync does a bounded amount of work in a bounded time and says
in one word how it ended. That word is stored, so the owner can see how each mailbox is
doing without reading a log.
"""

import asyncio
import re
import time
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import structlog
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.shared.space_config import ConfigFileError
from apps.worker.mail_messages import (
    MAILBOX_STATUS,
    SYNC_MAILBOX,
    SYNCED,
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
from core.mail.models import SyncPhase
from core.mail.provider import (
    MailAuthError,
    MailError,
    MailRateLimitedError,
    MailUnavailableError,
)
from core.mail.sync import SyncLimits, sync_mailbox
from db.audit import append_event
from db.mail import MailStore, message_counts, sync_summaries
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

log = structlog.get_logger(__name__)

SYNC_ACTOR = "mail_sync"
# An access token is replaced this long before Google says it ends.
EXPIRY_MARGIN_S = 120.0
# The longest one run may take. Every request in it has its own, much shorter, time limit.
RUN_BUDGET_S = 180.0
# Google's code for a refresh token that no longer works.
INVALID_GRANT = "invalid_grant"
MAX_DETAIL_CHARS = 80
MAX_TRACE_FRAMES = 8
PROJECT_ROOT = Path(__file__).resolve().parents[2]
LIBRARIES = "site-packages"
_NOT_A_WORD = re.compile(r"[^A-Za-z0-9_ ]")
DEFAULT_LIMITS = SyncLimits()
# The kinds of mailbox a sync exists for. iCloud follows.
SYNCED_PROVIDERS = frozenset({MailProviderKind.GMAIL})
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


def _raised_at(error: BaseException) -> list[str]:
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
        limits: SyncLimits = DEFAULT_LIMITS,
        run_budget_s: float = RUN_BUDGET_S,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._space = space
        self._engine = engine
        self._mailboxes = mailboxes
        self._access = access
        self._http = http
        self._limits = limits
        self._run_budget_s = run_budget_s
        self._now = now

    def all(self) -> Sequence[Callable[..., Any]]:
        return [self.sync, self.status]

    def _own(self, space: Space) -> None:
        if space is not self._space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    def _configured(self) -> Sequence[Mailbox] | None:
        """The space's mailboxes as its configuration names them now, or None if the file
        cannot be read. It is read each time: it is the source of truth."""
        try:
            return self._mailboxes()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("mailboxes_unreadable", problem=str(error))
            return None

    async def _run(self, mailbox_id: str, store: MailStore) -> MailboxSynced:
        """One run of the sync, with every way it can end turned into an outcome."""
        if self._access is None:
            return MailboxSynced(outcome=SyncOutcome.NOT_CONFIGURED)
        provider = GmailProvider(self._http, self._access.source(mailbox_id))
        before = await store.load_state()
        try:
            async with asyncio.timeout(self._run_budget_s):
                report = await sync_mailbox(
                    provider, store, before, now=self._now(), limits=self._limits
                )
        except NoAccessError as error:
            failed, detail = error.outcome, error.detail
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
                mailbox_id=mailbox_id,
                error=type(error).__name__,
                raised_at=_raised_at(error),
            )
            failed, detail = SyncOutcome.FAILED, type(error).__name__
        else:
            if report.relisted:
                # Worth knowing, and no failure: the provider no longer took the page
                # token of a listing, and the listing was started again.
                log.warning("mailbox_listing_restarted", mailbox_id=mailbox_id)
            return MailboxSynced(
                outcome=SyncOutcome.MORE if report.more else SyncOutcome.OK,
                fetched=report.fetched,
                stored=report.stored,
                gone=report.gone,
                resynced=report.resynced,
            )
        # What the run stored before it failed stays, and so does where it stood. If it
        # had just found the provider's record of changes gone, a full sync is under way.
        after = await store.load_state()
        resynced = before.phase is SyncPhase.INCREMENTAL and after.phase is SyncPhase.FULL
        return MailboxSynced(outcome=failed, detail=detail, resynced=resynced)

    @activity.defn(name=SYNC_MAILBOX)
    async def sync(self, request: SyncMailbox) -> MailboxSynced:
        """Do one run of a mailbox's sync and note how it ended."""
        self._own(request.space)
        mailboxes = self._configured()
        if mailboxes is None:
            return MailboxSynced(outcome=SyncOutcome.NOT_CONFIGURED)
        mailbox = next((m for m in mailboxes if m.id == request.mailbox_id), None)
        if mailbox is None:
            return MailboxSynced(outcome=SyncOutcome.UNKNOWN_MAILBOX)
        if mailbox.provider not in SYNCED_PROVIDERS:
            return MailboxSynced(outcome=SyncOutcome.NOT_SUPPORTED)
        store = MailStore(self._engine, self._space, mailbox.id)
        synced = await self._run(mailbox.id, store)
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
        )
        return synced

    @activity.defn(name=MAILBOX_STATUS)
    async def status(self, request: MailboxStatusRequest) -> MailboxStates:
        """How each mailbox of the space is doing. No address and nothing out of a message."""
        self._own(request.space)
        mailboxes = self._configured()
        if mailboxes is None:
            return MailboxStates(configured=False)
        async with self._engine.connect() as conn:
            refused = await credential_states(conn, self._space)
            summaries = await sync_summaries(conn, self._space)
            counts = await message_counts(conn, self._space)
        states: list[MailboxState] = []
        for mailbox in mailboxes:
            summary = summaries.get(mailbox.id)
            states.append(
                MailboxState(
                    mailbox_id=mailbox.id,
                    provider=mailbox.provider,
                    authorised=mailbox.id in refused,
                    needs_authorisation=refused.get(mailbox.id, False),
                    phase=summary.phase if summary else None,
                    last_run_at=summary.last_run_at if summary else None,
                    last_ok_at=summary.last_ok_at if summary else None,
                    last_outcome=summary.last_outcome if summary else None,
                    last_detail=summary.last_detail if summary else None,
                    messages=counts.get(mailbox.id, 0),
                )
            )
        return MailboxStates(mailboxes=tuple(states))

"""Authorising a Google mailbox inside its space's worker (ADR 0007).

Only this process sees the PKCE verifier and the tokens. The verifier waits encrypted in the
space's database between the two halves. The refresh token is stored encrypted, and only
after Google has confirmed that the account which gave consent is the mailbox's own and that
it granted exactly the scope we ask for. In every other case the grant is withdrawn and
nothing is stored.
"""

from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any
from uuid import uuid4

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.shared.space_config import ConfigFileError
from apps.worker.mailbox_messages import (
    BEGIN_MAILBOX_AUTH,
    COMPLETE_MAILBOX_AUTH,
    AuthOutcome,
    BeginMailboxAuth,
    CompleteMailboxAuth,
    MailboxAuthBegun,
    MailboxAuthResult,
)
from core.audit.chain import AuditEventDraft, AuditEventType
from core.domain.mail import Mailbox, MailProviderKind
from core.domain.space import Space
from db.audit import append_event
from db.mailbox_credentials import (
    AUTH_FLOWS_TABLE,
    CREDENTIALS_TABLE,
    GOOGLE_REFRESH_TOKEN,
    consume_auth_flow,
    open_auth_flow,
    store_credential,
)
from integrations.crypto.envelope import KeyRing, SecretError
from integrations.google.oauth import (
    GMAIL_MODIFY,
    GoogleOAuth,
    GoogleRefusedError,
    GoogleUnreachableError,
    authorization_url,
    challenge_of,
    loopback_redirect,
    new_state,
    new_verifier,
)

log = structlog.get_logger(__name__)

# How long the owner has between opening the consent page and coming back with a code.
FLOW_LIFETIME = timedelta(minutes=10)
Mailboxes = Callable[[], Sequence[Mailbox]]


class MailboxAuthActivities:
    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        mailboxes: Mailboxes,
        keys: KeyRing | None,
        google: GoogleOAuth | None,
    ) -> None:
        if keys is not None and keys.space is not space:
            raise ValueError("a worker holds only its own space's key")
        self._space = space
        self._engine = engine
        self._mailboxes = mailboxes
        self._keys = keys
        self._google = google

    def all(self) -> Sequence[Callable[..., Any]]:
        return [self.begin, self.complete]

    def _own(self, space: Space) -> None:
        if space is not self._space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    def _mailbox(self, mailbox_id: str) -> Mailbox | AuthOutcome:
        """The Google mailbox of this space with that ID, or why there is none to
        authorise. The configuration is read each time: it is the source of truth."""
        try:
            mailboxes = self._mailboxes()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("mailboxes_unreadable", problem=str(error))
            return AuthOutcome.NOT_CONFIGURED
        mailbox = next((m for m in mailboxes if m.id == mailbox_id), None)
        if mailbox is None:
            return AuthOutcome.UNKNOWN_MAILBOX
        if mailbox.provider is not MailProviderKind.GMAIL:
            return AuthOutcome.NOT_A_GOOGLE_MAILBOX
        return mailbox

    async def _record(
        self, actor: str, mailbox_id: str | None, stage: str, outcome: AuthOutcome, **more: Any
    ) -> None:
        async with self._engine.begin() as conn:
            await append_event(
                conn,
                AuditEventDraft(
                    space=self._space,
                    event_type=AuditEventType.MAILBOX_AUTH,
                    actor=actor,
                    task_id=None,
                    run_id=None,
                    payload={
                        "mailbox_id": mailbox_id,
                        "stage": stage,
                        "outcome": outcome.value,
                        **more,
                    },
                ),
            )

    @activity.defn(name=BEGIN_MAILBOX_AUTH)
    async def begin(self, request: BeginMailboxAuth) -> MailboxAuthBegun:
        """Open an authorisation and return the address of Google's consent page."""
        self._own(request.space)
        mailbox = self._mailbox(request.mailbox_id)
        if isinstance(mailbox, AuthOutcome):
            return MailboxAuthBegun(refused=mailbox)
        if self._keys is None or self._google is None:
            return MailboxAuthBegun(refused=AuthOutcome.NOT_CONFIGURED)
        try:
            redirect_uri = loopback_redirect(request.redirect_uri)
        except ValueError:
            return MailboxAuthBegun(refused=AuthOutcome.BAD_REDIRECT)
        # Made here on every attempt: a repeated activity opens a flow of its own, and the
        # one nobody uses expires.
        flow_id, state, verifier = uuid4(), new_state(), new_verifier()
        envelope = self._keys.seal(
            verifier.encode(), table=AUTH_FLOWS_TABLE, record_id=str(flow_id)
        )
        async with self._engine.begin() as conn:
            expires_at = await open_auth_flow(
                conn,
                space=self._space,
                flow_id=flow_id,
                mailbox_id=mailbox.id,
                state=state,
                redirect_uri=redirect_uri,
                envelope=envelope,
                lifetime=FLOW_LIFETIME,
            )
            await append_event(
                conn,
                AuditEventDraft(
                    space=self._space,
                    event_type=AuditEventType.MAILBOX_AUTH,
                    actor=request.requested_by,
                    task_id=None,
                    run_id=None,
                    payload={"mailbox_id": mailbox.id, "stage": "begun", "flow_id": str(flow_id)},
                ),
            )
        return MailboxAuthBegun(
            state=state,
            authorization_url=authorization_url(
                client_id=self._google.client_id,
                redirect_uri=redirect_uri,
                state=state,
                challenge=challenge_of(verifier),
            ),
            expires_at=expires_at,
        )

    @activity.defn(name=COMPLETE_MAILBOX_AUTH)
    async def complete(self, request: CompleteMailboxAuth) -> MailboxAuthResult:
        """Exchange the code, check who gave consent and for what, and keep the token."""
        self._own(request.space)
        actor = request.requested_by
        if self._keys is None or self._google is None:
            return MailboxAuthResult(outcome=AuthOutcome.NOT_CONFIGURED)
        keys, google = self._keys, self._google

        async def refuse(
            outcome: AuthOutcome, mailbox_id: str | None, **more: Any
        ) -> MailboxAuthResult:
            await self._record(actor, mailbox_id, "refused", outcome, **more)
            return MailboxAuthResult(outcome=outcome, mailbox_id=mailbox_id)

        # Used up first, in a transaction of its own: whatever happens below, this state
        # and this verifier are never tried a second time.
        async with self._engine.begin() as conn:
            flow = await consume_auth_flow(conn, self._space, request.state)
        if flow is None:
            return await refuse(AuthOutcome.UNKNOWN_FLOW, None)
        if not flow.live:
            return await refuse(AuthOutcome.EXPIRED, flow.mailbox_id)
        mailbox = self._mailbox(flow.mailbox_id)
        if isinstance(mailbox, AuthOutcome):
            return await refuse(mailbox, flow.mailbox_id)
        try:
            verifier = keys.open(flow.envelope, table=AUTH_FLOWS_TABLE, record_id=str(flow.id))
        except SecretError:
            return await refuse(AuthOutcome.NOT_CONFIGURED, mailbox.id)

        try:
            grant = await google.exchange(
                code=request.code, verifier=verifier.decode(), redirect_uri=flow.redirect_uri
            )
        except GoogleRefusedError as error:
            return await refuse(AuthOutcome.GOOGLE_REFUSED, mailbox.id, google_error=error.code)
        except GoogleUnreachableError:
            return await refuse(AuthOutcome.GOOGLE_UNREACHABLE, mailbox.id)

        async def withdraw(outcome: AuthOutcome) -> MailboxAuthResult:
            revoked = await google.revoke(grant.refresh_token or grant.access_token)
            return await refuse(outcome, mailbox.id, revoked=revoked)

        if grant.scopes != {GMAIL_MODIFY}:
            return await withdraw(AuthOutcome.WRONG_SCOPES)
        if grant.refresh_token is None:
            return await withdraw(AuthOutcome.NO_REFRESH_TOKEN)
        try:
            address = await google.account_address(grant.access_token)
        except GoogleUnreachableError:
            return await withdraw(AuthOutcome.GOOGLE_UNREACHABLE)
        if not mailbox.is_address(address):
            return await withdraw(AuthOutcome.WRONG_ACCOUNT)

        envelope = keys.seal(
            grant.refresh_token.encode(), table=CREDENTIALS_TABLE, record_id=mailbox.id
        )
        try:
            async with self._engine.begin() as conn:
                await store_credential(
                    conn,
                    space=self._space,
                    mailbox_id=mailbox.id,
                    kind=GOOGLE_REFRESH_TOKEN,
                    scopes=grant.scopes,
                    envelope=envelope,
                )
                await append_event(
                    conn,
                    AuditEventDraft(
                        space=self._space,
                        event_type=AuditEventType.MAILBOX_AUTH,
                        actor=actor,
                        task_id=None,
                        run_id=None,
                        payload={
                            "mailbox_id": mailbox.id,
                            "stage": "authorised",
                            "outcome": AuthOutcome.AUTHORISED.value,
                            "flow_id": str(flow.id),
                            "key_version": envelope.key_version,
                        },
                    ),
                )
        except Exception:
            # A token nobody holds a record of must not stay valid.
            await google.revoke(grant.refresh_token)
            raise
        return MailboxAuthResult(outcome=AuthOutcome.AUTHORISED, mailbox_id=mailbox.id)

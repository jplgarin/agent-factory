"""The owner's send of a draft, for one space (SPEC 5.1, PLAN M5a-4d-3).

No agent gets here. Sending is not a tool: no model can ask for it, and nothing a message
says can set it off. An agent writes a draft into a mailbox (`mail.create_draft`). The
owner looks at it with `af mail send`, which shows who it goes to and all of what it says,
and it is sent only when he says so, for that one draft.

What keeps a send to what the owner approved:

- The draft is shown from the record: the text a model wrote, and a recipient and a
  subject that code took from the message it answers. It is shown under a seal, one word
  that stands for all of it, and the send is asked for under that seal. If what would be
  sent no longer has that seal, nothing is sent.
- The mailbox has to hold the draft still exactly as it was written. A draft that was
  changed in a mail program, or given another recipient, is not sent from here.
- A mailbox in shadow mode sends nothing, and neither does one the owner has not switched
  sending on for.

What keeps a message from going out twice:

- That the send is about to happen is written down before the mailbox is asked. A send
  that was cut off leaves that note without an end, and then nobody knows whether the
  message went out. Nothing here sends that draft again. The owner is told to look.
- Only a refusal that is certain, one the provider gave before it took the message, lets
  the same draft be asked for again.
"""

import asyncio
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.worker.mail_messages import SyncOutcome
from apps.worker.mail_send_messages import (
    LIST_DRAFTS,
    MAX_DRAFTS_LISTED,
    SEND_DRAFT,
    SHOW_DRAFT,
    DraftListed,
    DraftSent,
    DraftShown,
    DraftsListed,
    ListDrafts,
    SendDraft,
    SendOutcome,
    ShowDraft,
)
from apps.worker.mail_sync import MailReach, NoAccessError, raised_at
from core.audit.chain import AuditEventDraft, AuditEventType
from core.domain.mail import Mailbox
from core.domain.space import Space
from core.mail.provider import (
    MailCredentialRefusedError,
    MailDraftGoneError,
    MailError,
    MailNotPossibleError,
    MailNotSentError,
)
from core.mail.reply import GONE, ReplyDraft, build_reply, seal
from db.audit import append_event
from db.mail import (
    ASKED,
    SENT,
    DraftMade,
    claim_send,
    draft_text,
    drafts_called,
    drafts_made,
    get_message,
    note_send,
    send_ordered,
    use_order,
)

log = structlog.get_logger(__name__)

# The longest one question to a provider may take: whether it holds the draft, the send
# itself, and tidying the mailbox after it. All three fit into the time the workflow
# gives the activity.
PROVIDER_BUDGET_S = 20.0
# How much of a draft's ID a log line carries: enough to find it, and no key to anything.
LOGGED_ID_CHARS = 12
# How long an order of the owner's to send stands. The gateway writes it and asks the
# worker in the same breath, so this is generous.
ORDER_OPEN_FOR = timedelta(minutes=5)
MAX_DETAIL_CHARS = 80


def _word(error: BaseException) -> str | None:
    """A provider's own word for a refusal, such as `invalidArgument`. Never a sentence,
    which could quote a message."""
    kept = "".join(c for c in str(error) if c.isascii() and (c.isalnum() or c in "_ "))
    return kept[:MAX_DETAIL_CHARS] or None


class MailSendActivities:
    """Shows the owner the drafts of one space's mailboxes, and sends the one he approves."""

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        reach: MailReach,
        provider_budget_s: float = PROVIDER_BUDGET_S,
    ) -> None:
        self._space = space
        self._engine = engine
        self._reach = reach
        self._provider_budget_s = provider_budget_s

    def all(self) -> Sequence[Callable[..., Any]]:
        return [self.drafts, self.show, self.send]

    def _own(self, space: Space) -> None:
        if space is not self._space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    async def _rebuilt(
        self, conn: AsyncConnection, draft: DraftMade, mailboxes: Sequence[Mailbox]
    ) -> tuple[Mailbox, ReplyDraft] | SendOutcome:
        """The reply a draft on record is, built again the way it was built when it was
        written: the text from the record, and who it goes to and what it is called from
        the message it answers. Or why that cannot be done any more."""
        mailbox = next(
            (m for m in mailboxes if m.id == draft.mailbox_id and m.space is self._space), None
        )
        if mailbox is None:
            return SendOutcome.UNKNOWN_MAILBOX
        original = await get_message(conn, self._space, mailbox.id, draft.reply_to)
        text = await draft_text(conn, self._space, draft.body_hash)
        if original is None or text is None:
            return SendOutcome.NOT_KEPT
        try:
            reply = build_reply(
                space=self._space,
                mailbox_id=mailbox.id,
                owner=mailbox.address,
                original=original,
                body=text,
            )
        except ValueError:
            # The mailbox's own address was changed into one no reply is written from.
            return SendOutcome.NOT_KEPT
        if reply is None or reply.key != draft.key:
            # Not the draft that was written: the record and the copy no longer agree.
            return SendOutcome.NOT_KEPT
        return mailbox, reply

    @activity.defn(name=LIST_DRAFTS)
    async def drafts(self, request: ListDrafts) -> DraftsListed:
        """The drafts the space's mailboxes were given, newest first, each with who it
        goes to and what it is called."""
        self._own(request.space)
        mailboxes = self._reach.configured()
        if mailboxes is None:
            return DraftsListed(configured=False)
        listed: list[DraftListed] = []
        async with self._engine.connect() as conn:
            for draft in await drafts_made(conn, self._space, limit=MAX_DRAFTS_LISTED):
                rebuilt = await self._rebuilt(conn, draft, mailboxes)
                reply = None if isinstance(rebuilt, SendOutcome) else rebuilt[1]
                listed.append(
                    DraftListed(
                        draft_id=draft.key,
                        mailbox_id=draft.mailbox_id,
                        made_at=draft.made_at,
                        to=None if reply is None else reply.to,
                        subject=None if reply is None else reply.subject,
                        send_state=draft.send_state,
                    )
                )
        return DraftsListed(drafts=tuple(listed))

    @activity.defn(name=SHOW_DRAFT)
    async def show(self, request: ShowDraft) -> DraftShown:
        """One draft as its recipient would get it, with the seal a send is asked for
        under. The mailbox is not asked anything."""
        self._own(request.space)
        mailboxes = self._reach.configured()
        if mailboxes is None:
            return DraftShown(outcome=SendOutcome.NOT_CONFIGURED)
        async with self._engine.connect() as conn:
            found = await drafts_called(conn, self._space, request.draft_id, limit=2)
            if len(found) != 1:
                return DraftShown(
                    outcome=SendOutcome.AMBIGUOUS if found else SendOutcome.NO_SUCH_DRAFT
                )
            draft = found[0]
            rebuilt = await self._rebuilt(conn, draft, mailboxes)
        if isinstance(rebuilt, SendOutcome):
            return DraftShown(outcome=rebuilt, draft_id=draft.key, mailbox_id=draft.mailbox_id)
        mailbox, reply = rebuilt
        return DraftShown(
            outcome=SendOutcome.OK,
            draft_id=draft.key,
            mailbox_id=mailbox.id,
            made_at=draft.made_at,
            sender=reply.sender,
            to=reply.to,
            subject=reply.subject,
            body=reply.body,
            seal=seal(reply),
            send_state=draft.send_state,
            shadow=mailbox.shadow,
            sending=mailbox.sending,
        )

    async def _note(
        self, request: SendDraft, mailbox_id: str, stage: str, detail: str | None = None
    ) -> None:
        """One more entry of a send in the audit log: which draft, under which seal, and
        how far it got. No address and nothing of what the draft says."""
        payload: dict[str, Any] = {
            "mailbox_id": mailbox_id,
            "draft_id": request.draft_id,
            "seal": request.seal,
            "stage": stage,
        }
        if detail is not None:
            payload["detail"] = detail
        async with self._engine.begin() as conn:
            if stage in ("sent", "not_sent"):
                await note_send(
                    conn,
                    self._space,
                    mailbox_id,
                    request.draft_id,
                    sent=stage == "sent",
                    provider_message_id=detail if stage == "sent" else None,
                )
            await append_event(
                conn,
                AuditEventDraft(
                    space=self._space,
                    event_type=AuditEventType.MAIL_SEND,
                    actor=request.requested_by,
                    task_id=None,
                    run_id=None,
                    payload=payload,
                ),
            )

    @activity.defn(name=SEND_DRAFT)
    async def send(self, request: SendDraft) -> DraftSent:
        """Send one draft, because the owner asks and under the seal he was shown it
        under. Every way this can end is an answer for him."""
        self._own(request.space)
        try:
            sent = await self._send(request)
        except NoAccessError as error:
            sent = DraftSent(outcome=SendOutcome.NO_ACCESS, detail=error.outcome.value)
        except MailCredentialRefusedError:
            # The mail server refuses the password. It is noted, and not tried again.
            refused = SyncOutcome.CREDENTIAL_REFUSED.value
            sent = DraftSent(outcome=SendOutcome.NO_ACCESS, detail=refused)
        except MailNotPossibleError:
            sent = DraftSent(outcome=SendOutcome.NOT_SUPPORTED)
        except (MailError, TimeoutError) as error:
            # Before anything was asked that sends: the send itself keeps its own errors.
            sent = DraftSent(outcome=SendOutcome.NO_ANSWER, detail=_word(error))
        log.info(
            "mail_send",
            mailbox_id=sent.mailbox_id,
            draft_id=request.draft_id[:LOGGED_ID_CHARS],
            outcome=sent.outcome.value,
            detail=sent.detail,
        )
        return sent

    async def _send(self, request: SendDraft) -> DraftSent:
        # Before anything else: whoever started this workflow is believed nothing. The
        # owner's order is what the gateway's role wrote in the database.
        async with self._engine.connect() as conn:
            ordered = await send_ordered(
                conn, self._space, request.draft_id, seal=request.seal, open_for=ORDER_OPEN_FOR
            )
        if not ordered:
            return DraftSent(outcome=SendOutcome.NOT_ORDERED)
        mailboxes = self._reach.configured()
        if mailboxes is None:
            return DraftSent(outcome=SendOutcome.NOT_CONFIGURED)
        async with self._engine.connect() as conn:
            found = await drafts_called(conn, self._space, request.draft_id, limit=1)
            if not found:
                return DraftSent(outcome=SendOutcome.NO_SUCH_DRAFT)
            draft = found[0]
            rebuilt = await self._rebuilt(conn, draft, mailboxes)
        if isinstance(rebuilt, SendOutcome):
            return DraftSent(outcome=rebuilt, mailbox_id=draft.mailbox_id)
        mailbox, reply = rebuilt

        def ended(outcome: SendOutcome, detail: str | None = None) -> DraftSent:
            return DraftSent(outcome=outcome, mailbox_id=mailbox.id, detail=detail)

        if mailbox.shadow:
            return ended(SendOutcome.SHADOW_MODE)
        if not mailbox.sending:
            return ended(SendOutcome.SENDING_OFF)
        if seal(reply) != request.seal:
            return ended(SendOutcome.NOT_AS_SHOWN)
        if draft.send_state == SENT:
            return ended(SendOutcome.ALREADY_SENT)
        if draft.send_state == ASKED:
            return ended(SendOutcome.EARLIER_UNKNOWN)
        async with self._reach.sending(mailbox, mailboxes) as sender:
            async with asyncio.timeout(self._provider_budget_s):
                differs = await sender.draft_differs(reply, draft.provider_draft_id)
            if differs is not None:
                # What differs is one of a few fixed words, and holds nothing of the draft.
                return ended(SendOutcome.DRAFT_CHANGED, differs)
            # Written down before the mailbox is asked to send, in one step with the
            # entry in the audit log. Of two requests for the same draft only one gets
            # past this.
            async with self._engine.begin() as conn:
                # The order is used in the same step. Who gave it is what the gateway
                # wrote, not what this request says of itself.
                asked_by = await use_order(
                    conn, self._space, draft.key, seal=request.seal, open_for=ORDER_OPEN_FOR
                )
                mine = asked_by is not None and await claim_send(
                    conn,
                    self._space,
                    mailbox.id,
                    draft.key,
                    seal=request.seal,
                    asked_by=asked_by,
                )
                if mine and asked_by is not None:
                    request = request.model_copy(update={"requested_by": asked_by})
                if mine:
                    await append_event(
                        conn,
                        AuditEventDraft(
                            space=self._space,
                            event_type=AuditEventType.MAIL_SEND,
                            actor=request.requested_by,
                            task_id=None,
                            run_id=None,
                            payload={
                                "mailbox_id": mailbox.id,
                                "draft_id": draft.key,
                                "seal": request.seal,
                                "stage": "asked",
                            },
                        ),
                    )
            if asked_by is None:
                # Used by another request in the moment since it was looked for.
                return ended(SendOutcome.NOT_ORDERED)
            if not mine:
                return ended(SendOutcome.EARLIER_UNKNOWN)
            try:
                async with asyncio.timeout(self._provider_budget_s):
                    named = await sender.send_draft(reply, draft.provider_draft_id)
            except (MailNotSentError, NoAccessError) as error:
                # Certain: the provider said no before it took the message, or was
                # never asked. The draft may be asked for again.
                detail = _word(error)
                await self._note(request, mailbox.id, "not_sent", detail)
                if isinstance(error, MailDraftGoneError):
                    return ended(SendOutcome.DRAFT_CHANGED, GONE)
                return ended(SendOutcome.NOT_SENT, detail)
            except Exception as error:
                # Cut off, or something nobody foresaw. The note that the send was
                # begun stays as it is, and so nothing here sends this draft again.
                log.error(
                    "mail_send_unknown",
                    mailbox_id=mailbox.id,
                    draft_id=draft.key[:LOGGED_ID_CHARS],
                    error=type(error).__name__,
                    raised_at=raised_at(error),
                )
                await self._note(request, mailbox.id, "unknown", type(error).__name__)
                return ended(SendOutcome.UNKNOWN)
            # Written down as sent before anything else is asked of the mailbox: what
            # follows only tidies, and must not leave the send without an end.
            await self._note(request, mailbox.id, "sent", named)
            try:
                async with asyncio.timeout(self._provider_budget_s):
                    filed = await sender.file_sent(reply, draft.provider_draft_id)
            except Exception as error:
                log.warning(
                    "mail_send_not_filed",
                    mailbox_id=mailbox.id,
                    draft_id=draft.key[:LOGGED_ID_CHARS],
                    error=type(error).__name__,
                    raised_at=raised_at(error),
                )
                filed = False
        return DraftSent(outcome=SendOutcome.SENT, mailbox_id=mailbox.id, filed=filed)

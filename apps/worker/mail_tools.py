"""What the mail tools do, for one space (SPEC 5.1). It runs inside the space's worker,
which already holds the space's access to its mailboxes for the sync (ADR 0003, amendment
of 2026-12-08).

The tools that read:

- `mail.search` looks at the copy of a mailbox the sync keeps, and asks the provider
  nothing.
- `mail.get_message` takes who, when and what about from the copy, and reads the text of
  that one message from the provider. Only a message the copy holds can be read.
- `mail.list_labels` asks Gmail for its labels. A mailbox without labels of its own lists
  the marks its copied messages carry.

The tools that change a message, `mail.mark_read`, `mail.apply_labels` and `mail.archive`:

- In shadow mode, which a mailbox is in unless its owner switched it off in the
  configuration, they record what they would do and ask the provider nothing (SPEC 5.2).
- Otherwise they make the change at the provider and record that they did.
- Only a message the copy holds can be changed.
- An iCloud mailbox has folders and no labels. There a label is kept in the record of what
  the tools did, and archiving a message moves it into the folder of its label.

`mail.create_draft` writes a reply to a message of the copy into the mailbox's drafts:

- The model gives the text. Who the reply goes to and what it is called are taken from the
  message that is answered (`core/mail/reply.py`). Nothing is sent.
- In shadow mode the reply is recorded with its text, and the provider is asked nothing.
- Otherwise what is about to be done is written down before the provider is asked, so that
  a call which was cut off can be told from one that never began, and makes no second
  draft.

A tool that cannot do its work says why in a fixed sentence. None of these sentences holds
anything out of a message, an address or a provider's own words. Everything a tool hands
back that came out of a mailbox is data for the model, and is fenced as such by the runtime.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.worker.mail_messages import SyncOutcome
from apps.worker.mail_sync import MailReach, NoAccessError, raised_at
from core.domain.mail import Mailbox, MailProviderKind
from core.domain.space import Space
from core.mail.models import MailAction, MessageContent, MessageMeta
from core.mail.provider import (
    MailAuthError,
    MailCredentialRefusedError,
    MailNoDraftsFolderError,
    MailNotPossibleError,
    MailRateLimitedError,
    MailUnavailableError,
)
from core.mail.reply import ReplyDraft, build_reply
from core.mail.sender import shown_sender
from db.mail import (
    MessageFilter,
    draft_on_record,
    find_messages,
    get_message,
    label_given,
    labels_in_use,
    note_draft_made,
    record_action,
    record_draft,
)
from integrations.mail.server import FAILED, ToolAnswer
from integrations.mail.tools import (
    APPLY_LABELS_TOOL,
    ARCHIVE_TOOL,
    CREATE_DRAFT_TOOL,
    GET_MESSAGE_TOOL,
    LIST_LABELS_TOOL,
    MARK_READ_TOOL,
    SEARCH_TOOL,
    ApplyLabelsInput,
    ArchiveInput,
    CreateDraftInput,
    GetMessageInput,
    ListLabelsInput,
    MarkReadInput,
    SearchInput,
)

log = structlog.get_logger(__name__)

# The longest a tool waits for a provider. Under the shortest time limit of a tool that
# asks one, so the tool answers for itself before its caller gives up on it.
PROVIDER_BUDGET_S = 20.0
# Room left in an answer for what is added around its list or its text.
MARGIN_CHARS = 200
# How much of each field of a found message is shown. A sender can make any of them long.
SHOWN_SENDER_CHARS = 200
SHOWN_SUBJECT_CHARS = 300
SHOWN_PREVIEW_CHARS = 300
SHOWN_RECIPIENTS = 3
SHOWN_RECIPIENT_CHARS = 120
SHOWN_LABELS = 20
SHOWN_ATTACHMENTS = 20
SHOWN_FILENAME_CHARS = 120
MAX_LABELS_LISTED = 500

# Why a tool could not do its work. Each is a whole answer.
NO_CONFIGURATION = "the mailboxes of this space cannot be read from its configuration right now"
NO_SUCH_MAILBOX = "this space has no mailbox with this ID"
NOT_CONNECTED = "the mailbox is not connected: the owner has not given this system access to it"
ACCESS_REFUSED = (
    "the provider refuses the access this system holds for the mailbox;"
    " the owner has to renew it before it can be read"
)
REFUSED_FOR_NOW = "the provider refused the request; it may work later"
RATE_LIMITED = "the provider asks for fewer requests; try again later"
NO_ANSWER = "the provider did not answer; try again later"
TOO_SLOW = "the provider took too long to answer; try again later"
NO_SUCH_MESSAGE = (
    "the mailbox's copy holds no message with this ID; use mail.search to find messages"
)
MESSAGE_GONE = "the message no longer exists in the mailbox"
NO_LABEL = (
    "the message has no label yet; this mailbox has folders and no labels, and a message is"
    " archived into the folder of its label, so give it one with mail.apply_labels first"
)
NOT_POSSIBLE = "the mailbox's server has no safe way to do this"
NO_DRAFTS_FOLDER = (
    "the mailbox has no folder that is known to be the one for drafts;"
    " its owner has to name one in the configuration"
)
NO_ADDRESS = "the message has no address a reply can go to"
NOT_RECEIVED = (
    "the message was sent from this mailbox; a reply is written to a message the mailbox was sent"
)
# What a tool that changes a message says when it changed nothing.
SHADOW_NOTE = "shadow mode: recorded for the owner to review; nothing was changed in the mailbox"
# What labelling says for a mailbox whose server has no labels.
KEPT_NOTE = (
    "this mailbox has folders and no labels: the label is kept by this system, and"
    " archiving the message files it in the folder of that name"
)

_REFUSED = frozenset({SyncOutcome.CREDENTIAL_REFUSED, SyncOutcome.CLIENT_REFUSED})


def _text(document: Mapping[str, Any]) -> str:
    # Compact, and with every character as it is: a model reads this, not a browser.
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"))


def _short(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit]


def _found(message: MessageMeta) -> dict[str, Any]:
    """A message as `mail.search` shows it: enough to choose, cut to a size."""
    shown: dict[str, Any] = {
        "id": message.provider_id,
        "received_at": message.received_at.isoformat(),
        # The real address first, then the name the sender chose (core.mail.sender).
        "from": shown_sender(message.sender, SHOWN_SENDER_CHARS),
        "to": [_short(r, SHOWN_RECIPIENT_CHARS) for r in message.recipients[:SHOWN_RECIPIENTS]],
        "subject": _short(message.subject, SHOWN_SUBJECT_CHARS),
        "preview": _short(message.snippet, SHOWN_PREVIEW_CHARS),
        "unread": message.unread,
        "in_inbox": message.in_inbox,
        "in_sent": message.in_sent,
        "labels": list(message.labels[:SHOWN_LABELS]),
    }
    if len(message.recipients) > SHOWN_RECIPIENTS:
        shown["to_more"] = len(message.recipients) - SHOWN_RECIPIENTS
    return shown


def _fitting(items: Sequence[dict[str, Any]], room: int) -> list[dict[str, Any]]:
    """As many of `items`, from the first, as fit into `room` characters of an answer."""
    kept: list[dict[str, Any]] = []
    for item in items:
        room -= len(_text(item)) + 1
        if room < 0:
            break
        kept.append(item)
    return kept


class MailTools:
    """Does the work of the mail tools for the mailboxes of one space."""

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

    def _mailbox(self, mailbox_id: str) -> tuple[Mailbox, Sequence[Mailbox]] | str:
        """The mailbox as the space's configuration names it now, with the others of the
        space, or the reason there is none. The policy engine has already checked that
        the agent may name it. This checks that it exists here."""
        mailboxes = self._reach.configured()
        if mailboxes is None:
            return NO_CONFIGURATION
        mailbox = next((m for m in mailboxes if m.id == mailbox_id), None)
        if mailbox is None or mailbox.space is not self._space:
            return NO_SUCH_MAILBOX
        return mailbox, mailboxes

    async def _guarded(
        self, tool: str, mailbox_id: str, work: Callable[[], Awaitable[ToolAnswer]]
    ) -> ToolAnswer:
        """Do a tool's work and turn every way it can go wrong into an answer."""
        try:
            return await work()
        except NoAccessError as error:
            reason = ACCESS_REFUSED if error.outcome in _REFUSED else NOT_CONNECTED
        except MailCredentialRefusedError:
            reason = ACCESS_REFUSED
        except MailNoDraftsFolderError:
            reason = NO_DRAFTS_FOLDER
        except MailNotPossibleError:
            reason = NOT_POSSIBLE
        except MailAuthError:
            reason = REFUSED_FOR_NOW
        except MailRateLimitedError:
            reason = RATE_LIMITED
        except MailUnavailableError:
            reason = NO_ANSWER
        except TimeoutError:
            reason = TOO_SLOW
        except Exception as error:
            # Something this code did not foresee. The log gets the kind of error and
            # where it was raised, and not what it said: it can quote a message.
            log.error(
                "mail_tool_failed",
                tool=tool,
                mailbox_id=mailbox_id,
                error=type(error).__name__,
                raised_at=raised_at(error),
            )
            return ToolAnswer(FAILED, is_error=True)
        log.warning("mail_tool_refused", tool=tool, mailbox_id=mailbox_id, reason=reason)
        return ToolAnswer(reason, is_error=True)

    # mail.search

    async def search(self, wanted: SearchInput) -> ToolAnswer:
        return await self._guarded(
            SEARCH_TOOL.name, wanted.mailbox_id, lambda: self._search(wanted)
        )

    async def _search(self, wanted: SearchInput) -> ToolAnswer:
        found = self._mailbox(wanted.mailbox_id)
        if isinstance(found, str):
            return ToolAnswer(found, is_error=True)
        mailbox, _ = found
        which = MessageFilter(
            words=tuple((wanted.text or "").split()),
            sender=wanted.sender,
            received_after=wanted.received_after,
            received_before=wanted.received_before,
            unread=wanted.unread,
            in_inbox=True if wanted.folder == "inbox" else None,
            in_sent=True if wanted.folder == "sent" else None,
            label=wanted.label,
        )
        async with self._engine.connect() as conn:
            # One more than asked for, to know whether there are more.
            messages = await find_messages(
                conn, self._space, mailbox.id, which, limit=wanted.limit + 1
            )
        items = [_found(message) for message in messages[: wanted.limit]]
        room = SEARCH_TOOL.max_output_chars - MARGIN_CHARS
        shown = _fitting(items, room)
        return ToolAnswer(
            _text(
                {
                    "mailbox_id": mailbox.id,
                    "messages": shown,
                    # More fit the question than are shown: ask for less at a time, or
                    # for what was received before the last one shown.
                    "more": len(messages) > len(shown),
                }
            )
        )

    # mail.get_message

    async def get_message(self, wanted: GetMessageInput) -> ToolAnswer:
        return await self._guarded(
            GET_MESSAGE_TOOL.name, wanted.mailbox_id, lambda: self._get_message(wanted)
        )

    async def _get_message(self, wanted: GetMessageInput) -> ToolAnswer:
        found = self._mailbox(wanted.mailbox_id)
        if isinstance(found, str):
            return ToolAnswer(found, is_error=True)
        mailbox, mailboxes = found
        async with self._engine.connect() as conn:
            message = await get_message(conn, self._space, mailbox.id, wanted.message_id)
        if message is None:
            # What the sync does not keep, a tool does not read: a draft, spam, a message
            # of another folder, or an ID that is none.
            return ToolAnswer(NO_SUCH_MESSAGE, is_error=True)
        async with self._reach.reading(mailbox, mailboxes) as reader:
            async with asyncio.timeout(self._provider_budget_s):
                content = await reader.content(message.provider_id)
        if content is None:
            return ToolAnswer(MESSAGE_GONE, is_error=True)
        return ToolAnswer(self._shown(mailbox, message, content, wanted.max_chars))

    @staticmethod
    def _shown(mailbox: Mailbox, message: MessageMeta, content: MessageContent, limit: int) -> str:
        files = [
            {
                "name": _short(file.name, SHOWN_FILENAME_CHARS),
                "type": file.content_type,
                "size_bytes": file.size_bytes,
            }
            for file in content.attachments[:SHOWN_ATTACHMENTS]
        ]
        document: dict[str, Any] = {
            "mailbox_id": mailbox.id,
            **_found(message),
            "text": "",
            # "plain": as the sender wrote it. "html": taken out of a web page.
            "text_from": content.source.value,
            "text_cut": False,
            "attachments": files,
        }
        del document["preview"]
        if len(content.attachments) > len(files):
            document["attachments_more"] = len(content.attachments) - len(files)
        if content.partial:
            document["note"] = (
                "only the beginning of this message was read:"
                " text may be missing at the end, and so may attachments"
            )
        document["text_cut"] = content.truncated or len(content.text) > limit
        # What is left for the text once everything else is written down.
        room = max(0, GET_MESSAGE_TOOL.max_output_chars - MARGIN_CHARS - len(_text(document)))
        text = content.text[:limit]
        while True:
            # A quote or a line break takes two characters once written down, so text can
            # need up to twice its length.
            needed = len(json.dumps(text, ensure_ascii=False)) - 2
            if needed <= room:
                break
            text = text[: len(text) * room // needed]
            document["text_cut"] = True
        document["text"] = text
        return _text(document)

    # mail.list_labels

    async def list_labels(self, wanted: ListLabelsInput) -> ToolAnswer:
        return await self._guarded(
            LIST_LABELS_TOOL.name, wanted.mailbox_id, lambda: self._list_labels(wanted)
        )

    async def _list_labels(self, wanted: ListLabelsInput) -> ToolAnswer:
        found = self._mailbox(wanted.mailbox_id)
        if isinstance(found, str):
            return ToolAnswer(found, is_error=True)
        mailbox, _ = found
        if mailbox.provider is MailProviderKind.GMAIL:
            async with asyncio.timeout(self._provider_budget_s):
                labels = await self._reach.gmail(mailbox).labels()
            items = [
                {"id": label.id, "name": label.name, "kind": "system" if label.system else "user"}
                for label in labels
            ]
        else:
            # No labels of its own. What its messages carry are the server's marks.
            async with self._engine.connect() as conn:
                marks = await labels_in_use(conn, self._space, mailbox.id)
            items = [{"id": mark, "name": mark, "kind": "mark"} for mark in marks]
        room = LIST_LABELS_TOOL.max_output_chars - MARGIN_CHARS
        shown = _fitting(items[:MAX_LABELS_LISTED], room)
        return ToolAnswer(
            _text({"mailbox_id": mailbox.id, "labels": shown, "more": len(items) > len(shown)})
        )

    # mail.mark_read, mail.apply_labels, mail.archive

    async def mark_read(self, wanted: MarkReadInput) -> ToolAnswer:
        return await self._guarded(
            MARK_READ_TOOL.name,
            wanted.mailbox_id,
            lambda: self._change(wanted.mailbox_id, wanted.message_id, MailAction.MARK_READ),
        )

    async def apply_labels(self, wanted: ApplyLabelsInput) -> ToolAnswer:
        return await self._guarded(
            APPLY_LABELS_TOOL.name,
            wanted.mailbox_id,
            lambda: self._change(
                wanted.mailbox_id, wanted.message_id, MailAction.APPLY_LABELS, wanted.labels
            ),
        )

    async def archive(self, wanted: ArchiveInput) -> ToolAnswer:
        return await self._guarded(
            ARCHIVE_TOOL.name,
            wanted.mailbox_id,
            lambda: self._change(wanted.mailbox_id, wanted.message_id, MailAction.ARCHIVE),
        )

    # mail.create_draft

    async def create_draft(self, wanted: CreateDraftInput) -> ToolAnswer:
        return await self._guarded(
            CREATE_DRAFT_TOOL.name, wanted.mailbox_id, lambda: self._draft(wanted)
        )

    async def draft_found(self, wanted: CreateDraftInput) -> ToolAnswer:
        """Whether the mailbox holds the draft `mail.create_draft` makes of this. For the
        owner's check: no tool asks this, and it writes nothing down."""
        return await self._guarded(
            CREATE_DRAFT_TOOL.name, wanted.mailbox_id, lambda: self._draft_found(wanted)
        )

    async def _reply(
        self, wanted: CreateDraftInput
    ) -> tuple[Mailbox, Sequence[Mailbox], MessageMeta, ReplyDraft] | str:
        """The reply the model's text makes, with the mailbox, the others of its space and
        the message it answers, or why there is none. The model gave the text. Who the
        reply goes to and what it is called come from the message that is answered."""
        found = self._mailbox(wanted.mailbox_id)
        if isinstance(found, str):
            return found
        mailbox, mailboxes = found
        async with self._engine.connect() as conn:
            message = await get_message(conn, self._space, mailbox.id, wanted.message_id)
        if message is None:
            return NO_SUCH_MESSAGE
        if message.in_sent and not message.in_inbox:
            # Mail the owner sent. A reply answers what somebody else wrote. A message
            # that was archived since is in neither place, and is answered.
            return NOT_RECEIVED
        reply = build_reply(
            space=self._space,
            mailbox_id=mailbox.id,
            owner=mailbox.address,
            original=message,
            body=wanted.body,
        )
        return NO_ADDRESS if reply is None else (mailbox, mailboxes, message, reply)

    async def _draft(self, wanted: CreateDraftInput) -> ToolAnswer:
        """Write a reply to a message of the copy into the mailbox's drafts, or in shadow
        mode write down that it would be."""
        made_of = await self._reply(wanted)
        if isinstance(made_of, str):
            return ToolAnswer(made_of, is_error=True)
        mailbox, mailboxes, message, reply = made_of

        async def write_down() -> None:
            async with self._engine.begin() as conn:
                await record_draft(
                    conn,
                    self._space,
                    mailbox.id,
                    reply_to=message.provider_id,
                    key=reply.key,
                    body=reply.body,
                    shadow=mailbox.shadow,
                )

        before = None
        if not mailbox.shadow:
            async with self._engine.connect() as conn:
                before = await draft_on_record(conn, self._space, mailbox.id, reply.key)
        if mailbox.shadow or (before is not None and before.provider_draft_id is not None):
            # Only recorded, or in the mailbox already: the provider is asked nothing.
            await write_down()
        else:
            async with self._reach.drafting(mailbox, mailboxes) as drafter:
                # Written before the mailbox is asked, and after it is known that it can
                # be reached. A call that was cut off after the mailbox made the draft
                # can then be told from one that never got that far.
                await write_down()
                async with asyncio.timeout(self._provider_budget_s):
                    # Only a call that follows one which was cut off looks whether the
                    # mailbox holds the draft by now. The first one has nothing to find.
                    made = await drafter.find_draft(reply) if before is not None else None
                    if made is None:
                        made = await drafter.create_draft(reply)
            if made is None:
                return ToolAnswer(MESSAGE_GONE, is_error=True)
            async with self._engine.begin() as conn:
                await note_draft_made(conn, self._space, mailbox.id, reply.key, made)
        answer: dict[str, Any] = {
            "mailbox_id": mailbox.id,
            "id": message.provider_id,
            "action": "create_draft",
            # The same for the same text in answer to the same message.
            "draft_id": reply.key,
            "applied": not mailbox.shadow,
        }
        if mailbox.shadow:
            answer["note"] = SHADOW_NOTE
        log.info(
            "mail_action", mailbox_id=mailbox.id, action="create_draft", applied=not mailbox.shadow
        )
        return ToolAnswer(_text(answer))

    async def _draft_found(self, wanted: CreateDraftInput) -> ToolAnswer:
        made_of = await self._reply(wanted)
        if isinstance(made_of, str):
            return ToolAnswer(made_of, is_error=True)
        mailbox, mailboxes, _, reply = made_of
        async with self._reach.drafting(mailbox, mailboxes) as drafter:
            async with asyncio.timeout(self._provider_budget_s):
                found = await drafter.find_draft(reply)
        return ToolAnswer(_text({"mailbox_id": mailbox.id, "found": found is not None}))

    async def _change(
        self, mailbox_id: str, message_id: str, action: MailAction, labels: Sequence[str] = ()
    ) -> ToolAnswer:
        """Do one change to one message of the copy, or in shadow mode record it."""
        found = self._mailbox(mailbox_id)
        if isinstance(found, str):
            return ToolAnswer(found, is_error=True)
        mailbox, mailboxes = found
        folders = self._reach.labels_are_folders(mailbox)
        under: str | None = None
        async with self._engine.connect() as conn:
            message = await get_message(conn, self._space, mailbox.id, message_id)
            if message is None:
                return ToolAnswer(NO_SUCH_MESSAGE, is_error=True)
            if folders and action is MailAction.ARCHIVE and message.in_inbox:
                # Where the message goes is the folder of the label it was given last.
                # In shadow mode a label that was only recorded counts: it tells where
                # the message would go.
                under = await label_given(
                    conn,
                    self._space,
                    mailbox.id,
                    message.provider_id,
                    counting_shadow=mailbox.shadow,
                )
                if under is None:
                    return ToolAnswer(NO_LABEL, is_error=True)
        answer: dict[str, Any] = {
            "mailbox_id": mailbox.id,
            "id": message.provider_id,
            "action": action.value,
        }
        if labels:
            answer["labels"] = sorted(labels)
        if under is not None:
            answer["filed_under"] = under
        if not mailbox.shadow:
            # The mailbox is changed first and the record written after. A record that
            # could not be written fails the call, which is then made again: doing one of
            # these changes twice leaves the message as doing it once.
            async with self._reach.changing(mailbox, mailboxes) as writer:
                async with asyncio.timeout(self._provider_budget_s):
                    if action is MailAction.MARK_READ:
                        there = await writer.mark_read(message.provider_id)
                    elif action is MailAction.ARCHIVE:
                        there = await writer.archive(message.provider_id, under)
                    else:
                        there = await writer.add_labels(message.provider_id, sorted(labels))
            if not there:
                return ToolAnswer(MESSAGE_GONE, is_error=True)
        async with self._engine.begin() as conn:
            await record_action(
                conn,
                self._space,
                mailbox.id,
                message.provider_id,
                action,
                labels=labels,
                shadow=mailbox.shadow,
            )
        answer["applied"] = not mailbox.shadow
        if mailbox.shadow:
            answer["note"] = SHADOW_NOTE
        elif folders and action is MailAction.APPLY_LABELS:
            answer["note"] = KEPT_NOTE
        log.info(
            "mail_action",
            mailbox_id=mailbox.id,
            action=action.value,
            applied=not mailbox.shadow,
        )
        return ToolAnswer(_text(answer))

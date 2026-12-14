"""The activities of the triage (SPEC 5.2, PLAN M5b).

`pending` finds the messages of a mailbox the email agent has still to be asked about,
reads each from the provider and claims it. `store` reads what the agent's run answered
and writes the verdict down. Between the two the workflow runs the agent, which holds no
tool: this code hands it the message and this code reads its answer, so the verdict of a
message can only ever be stored for that message.

`act` then applies the space's rules to what was sorted (PLAN M5b-2): a label, and for
mail nobody waits for an answer to, marking as read or taking out of the inbox. It goes
through the code of the mail tools, so in shadow mode every change is recorded and none
is made.
"""

import asyncio
import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import structlog
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.shared.space_config import ConfigFileError
from apps.worker.mail_sync import MailReach, NoAccessError
from apps.worker.mail_tools import (
    MESSAGE_GONE,
    NO_ADDRESS,
    NO_SUCH_MESSAGE,
    NOT_RECEIVED,
    MailTools,
)
from apps.worker.mail_triage_messages import (
    DRAFT_PENDING,
    DRAFT_STORE,
    SHOWN_SENDER_CHARS,
    SHOWN_SUBJECT_CHARS,
    TRIAGE_ACT,
    TRIAGE_ACTOR,
    TRIAGE_LIST,
    TRIAGE_PENDING,
    TRIAGE_STORE,
    DraftStored,
    ListTriage,
    MailboxActed,
    StoreDraft,
    StoreTriage,
    TriageBatch,
    TriageItem,
    TriageLine,
    TriageListed,
    TriageMailbox,
    TriageOutcome,
    TriageStored,
)
from core.audit.chain import AuditEventDraft, AuditEventType
from core.domain.mail import Mailbox
from core.domain.space import Space
from core.domain.task import RunStatus
from core.mail.drafting import DraftedReply, reply_brief_for
from core.mail.models import MailAction, SenderCheck
from core.mail.notices import security_notice
from core.mail.provider import (
    MailAuthError,
    MailCredentialRefusedError,
    MailRateLimitedError,
    MailUnavailableError,
)
from core.mail.rules import DEFAULT_RULES, MailRules, label_of, planned
from core.mail.sender import shown_sender
from core.mail.triage import TriageState, Verdict, brief_for, settle, shortened
from core.runtime.state import RunResult
from db.audit import append_event
from db.mail import get_message
from db.triage import (
    DraftOnRecord,
    TriageRecord,
    asked_since,
    claim,
    claim_draft,
    decide,
    draft_answering,
    draft_awaited,
    drafted_texts,
    drafts_asked_since,
    give_up_draft,
    note_act_failed,
    note_acted,
    note_draft,
    records,
    to_act_on,
    to_draft_for,
    waiting,
)
from integrations.mail.server import ToolAnswer
from integrations.mail.tools import (
    ApplyLabelsInput,
    ArchiveInput,
    CreateDraftInput,
    MarkReadInput,
)

log = structlog.get_logger(__name__)

# One read of a message from its provider.
PROVIDER_BUDGET_S = 20.0
# Only mail this new is sorted. Switching sorting on does not send a whole inbox to the
# model, and a message nobody could sort for two days is left alone.
NEW_FOR = timedelta(hours=48)
# A claim this old belongs to a run that ended without storing anything.
STALE_AFTER = timedelta(minutes=30)
RETRY_AFTER = timedelta(minutes=15)
# How often the agent is asked about one message whose answer could not be used.
MAX_ATTEMPTS = 3
# The most messages of one mailbox the agent is given in a day, so that a flood of mail,
# or a mistake here, has a bounded price.
MAX_PER_DAY = 300
DAY = timedelta(hours=24)

# How many sorted messages one start applies the rules to, and how often it tries one.
MAX_ACTED_PER_RUN = 30
MAX_ACT_TRIES = 5
# The message left the mailbox before the rules reached it.
GONE = "gone"
CHANGE_FAILED = "change_failed"

# How many replies one start has drafted, how often one is tried, and the most a day.
MAX_DRAFTS_PER_RUN = 5
MAX_DRAFT_TRIES = 3
MAX_DRAFTS_PER_DAY = 40
# No reply can be written to this message, now or later.
NO_REPLY_POSSIBLE = "no_reply_possible"
SORTING_OFF = "sorting_off"
SUPERSEDED = "superseded"
DRAFT_NOT_MADE = "draft_not_made"

RUN_NOT_CARRIED_OUT = "run_not_carried_out"
# Why less was done to a message than the rules say: code kept it in the owner's sight.
KEPT_IN_SIGHT = "kept_in_sight"
UNUSABLE_ANSWER = "unusable_answer"
# The ways a run ends that say something about the message or the model's answer to it.
# Every other failure (no key, the agent paused, the provider away) is no try of the
# message, and it is asked about again later however often that happens.
ABOUT_THE_MESSAGE = frozenset(
    {
        "context_overflow",
        "invalid_output",
        "model_escalated",
        "model_refused",
        "output_truncated",
        "unexpected_stop",
    }
)


def judged(
    space: Space, result: RunResult | None, sender_check: SenderCheck | None = None
) -> tuple[TriageState, Verdict | None, str | None, bool]:
    """What a run's end means for its message: the state, the verdict if there is one,
    the reason if it is not simply sorted, and whether the try counts. `sender_check` is
    what the provider found out about the message's sender, from the copy."""
    if result is None:
        return TriageState.FAILED, None, RUN_NOT_CARRIED_OUT, False
    if result.status is not RunStatus.DONE:
        reason = result.reason or result.status.value
        counted = result.status is RunStatus.BUDGET_EXCEEDED or reason in ABOUT_THE_MESSAGE
        return TriageState.FAILED, None, reason, counted
    try:
        answered = Verdict.model_validate(result.output)
    except ValidationError:
        # The runtime checked the answer against the agent's own form. This is a form
        # that has since changed, or an agent configured with another one.
        return TriageState.FAILED, None, UNUSABLE_ANSWER, True
    verdict = answered.model_copy(update={"summary": shortened(answered.summary)})
    state, reason = settle(space, verdict, sender_check)
    return state, verdict, reason, True


def _utc_now() -> datetime:
    return datetime.now(UTC)


class MailTriageActivities:
    """Hands the new messages of one space's mailboxes to the email agent, one at a
    time, and keeps what it said."""

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        reach: MailReach,
        tools: MailTools | None = None,
        rules: Callable[[], MailRules] | None = None,
        provider_budget_s: float = PROVIDER_BUDGET_S,
        max_per_day: int = MAX_PER_DAY,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._space = space
        self._engine = engine
        self._reach = reach
        # What changes a message, or in shadow mode records the change: the same code
        # the mail tools run, so shadow mode and the record are the same too.
        self._tools = tools or MailTools(space=space, engine=engine, reach=reach)
        # The space's rules as its configuration has them now. Read each time.
        self._rules = rules or (lambda: DEFAULT_RULES[space])
        self._provider_budget_s = provider_budget_s
        self._max_per_day = max_per_day
        self._now = now

    def all(self) -> Sequence[Callable[..., Any]]:
        return [
            self.pending,
            self.store,
            self.draft_pending,
            self.draft_store,
            self.act,
            self.listed,
        ]

    def _own(self, space: Space) -> None:
        if space is not self._space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    def _sorted_mailbox(self, mailbox_id: str) -> tuple[Mailbox, Sequence[Mailbox]] | TriageOutcome:
        """The mailbox as the space's configuration names it now, if the owner switched
        sorting on for it, with the others of the space. Or why not."""
        mailboxes = self._reach.configured()
        if mailboxes is None:
            return TriageOutcome.NOT_CONFIGURED
        mailbox = next(
            (m for m in mailboxes if m.id == mailbox_id and m.space is self._space), None
        )
        if mailbox is None:
            return TriageOutcome.UNKNOWN_MAILBOX
        if not mailbox.triage:
            return TriageOutcome.OFF
        return mailbox, mailboxes

    @activity.defn(name=TRIAGE_PENDING)
    async def pending(self, request: TriageMailbox) -> TriageBatch:
        """Claim the messages that wait and read each one. A message that cannot be
        read now is not claimed, and waits for the next start."""
        self._own(request.space)
        found = self._sorted_mailbox(request.mailbox_id)
        if isinstance(found, TriageOutcome):
            return TriageBatch(outcome=found)
        mailbox, mailboxes = found
        now = self._now()
        async with self._engine.connect() as conn:
            room = self._max_per_day - await asked_since(conn, self._space, mailbox.id, now - DAY)
            if room <= 0:
                log.warning("mail_triage_daily_limit", mailbox_id=mailbox.id)
                return TriageBatch(outcome=TriageOutcome.DAILY_LIMIT)
            ids = await waiting(
                conn,
                self._space,
                mailbox.id,
                received_after=now - NEW_FOR,
                stale_before=now - STALE_AFTER,
                retry_before=now - RETRY_AFTER,
                max_attempts=MAX_ATTEMPTS,
                limit=min(request.max_messages, room),
            )
            found = [await get_message(conn, self._space, mailbox.id, one) for one in ids]
        messages = [message for message in found if message is not None]
        if not messages:
            return TriageBatch(outcome=TriageOutcome.OK)
        items: list[TriageItem] = []
        outcome = TriageOutcome.OK
        try:
            # One connection for the whole batch: for an iCloud mailbox each is a login.
            async with self._reach.reading(mailbox, mailboxes) as reader:
                for message in messages:
                    async with asyncio.timeout(self._provider_budget_s):
                        content = await reader.content(message.provider_id)
                    if content is None:
                        # Gone from the mailbox since the copy was made. The sync notes it.
                        continue
                    brief = brief_for(self._space, mailbox.id, message, content)
                    task_id = uuid4()
                    async with self._engine.begin() as conn:
                        claimed = await claim(
                            conn, self._space, mailbox.id, message.provider_id, task_id
                        )
                    if claimed:
                        items.append(
                            TriageItem(
                                provider_id=message.provider_id, task_id=task_id, brief=brief
                            )
                        )
        except (NoAccessError, MailCredentialRefusedError):
            outcome = TriageOutcome.NO_ACCESS
        except (MailAuthError, MailRateLimitedError, MailUnavailableError, TimeoutError):
            outcome = TriageOutcome.NO_ANSWER
        if outcome is not TriageOutcome.OK:
            log.warning("mail_triage_cut_short", mailbox_id=mailbox.id, outcome=outcome.value)
        # What was claimed before the provider failed is still handed to the agent.
        return TriageBatch(outcome=outcome, items=tuple(items))

    @activity.defn(name=TRIAGE_STORE)
    async def store(self, request: StoreTriage) -> TriageStored:
        """Write down what the agent's run means for its message. Only the message the
        run was started for can be written to: it is named by this code, not by the run."""
        self._own(request.space)
        async with self._engine.begin() as conn:
            # Read from the copy by this code. The run was told of a failed check and
            # has no say in what follows from it.
            message = await get_message(conn, self._space, request.mailbox_id, request.provider_id)
            state, verdict, reason, counted = judged(
                self._space, request.result, None if message is None else message.sender_check
            )
            stored = await decide(
                conn,
                self._space,
                request.mailbox_id,
                request.provider_id,
                request.task_id,
                state=state,
                verdict=verdict,
                reason=reason,
                counted=counted,
            )
        # The state and a fixed label. Nothing of the message, and not the summary.
        log.info(
            "mail_triaged",
            mailbox_id=request.mailbox_id,
            task_id=str(request.task_id),
            state=state.value,
            reason=reason,
            stored=stored,
        )
        return TriageStored(state=state if stored else None)

    @activity.defn(name=DRAFT_PENDING)
    async def draft_pending(self, request: TriageMailbox) -> TriageBatch:
        """Claim the sorted messages a reply is to be drafted to, and read each one for
        the writer. Which those are is the space's rule: a message whose sender expects
        a reply, of at least the priority the rules name."""
        self._own(request.space)
        found = self._sorted_mailbox(request.mailbox_id)
        if isinstance(found, TriageOutcome):
            return TriageBatch(outcome=found)
        mailbox, mailboxes = found
        try:
            rules = self._rules()
        except ConfigFileError as error:
            log.error("mail_rules_unreadable", problem=str(error))
            return TriageBatch(outcome=TriageOutcome.NOT_CONFIGURED)
        if rules.draft_from_priority is None:
            return TriageBatch(outcome=TriageOutcome.OK)
        now = self._now()
        async with self._engine.connect() as conn:
            asked = await drafts_asked_since(conn, self._space, mailbox.id, now - DAY)
            room = MAX_DRAFTS_PER_DAY - asked
            if room <= 0:
                log.warning("mail_drafts_daily_limit", mailbox_id=mailbox.id)
                return TriageBatch(outcome=TriageOutcome.DAILY_LIMIT)
            ids = await to_draft_for(
                conn,
                self._space,
                mailbox.id,
                min_priority=rules.draft_from_priority,
                again_before=now - STALE_AFTER,
                max_tries=MAX_DRAFT_TRIES,
                limit=min(MAX_DRAFTS_PER_RUN, room),
            )
            wanted = [await get_message(conn, self._space, mailbox.id, one) for one in ids]
        messages = [message for message in wanted if message is not None]
        if not messages:
            return TriageBatch(outcome=TriageOutcome.OK)
        items: list[TriageItem] = []
        outcome = TriageOutcome.OK
        try:
            async with self._reach.reading(mailbox, mailboxes) as reader:
                for message in messages:
                    async with asyncio.timeout(self._provider_budget_s):
                        content = await reader.content(message.provider_id)
                    if content is None:
                        continue
                    brief = reply_brief_for(self._space, mailbox.id, message, content)
                    task_id = uuid4()
                    async with self._engine.begin() as conn:
                        claimed = await claim_draft(
                            conn, self._space, mailbox.id, message.provider_id, task_id
                        )
                    if claimed:
                        items.append(
                            TriageItem(
                                provider_id=message.provider_id, task_id=task_id, brief=brief
                            )
                        )
        except (NoAccessError, MailCredentialRefusedError):
            outcome = TriageOutcome.NO_ACCESS
        except (MailAuthError, MailRateLimitedError, MailUnavailableError, TimeoutError):
            outcome = TriageOutcome.NO_ANSWER
        return TriageBatch(outcome=outcome, items=tuple(items))

    async def _put_draft(self, request: StoreDraft) -> tuple[str | None, str | None, bool]:
        """Turn the writer's answer into a draft. The answer is the draft's key, or the
        reason there is none and whether that reason uses up a try."""
        result = request.result
        if result is None:
            return None, RUN_NOT_CARRIED_OUT, False
        if result.status is not RunStatus.DONE:
            reason = result.reason or result.status.value
            counted = result.status is RunStatus.BUDGET_EXCEEDED or reason in ABOUT_THE_MESSAGE
            return None, reason, counted
        found = self._sorted_mailbox(request.mailbox_id)
        if isinstance(found, TriageOutcome):
            # The owner switched sorting off, or took the mailbox away, in the meantime.
            return None, SORTING_OFF, False
        mailbox, _ = found
        async with self._engine.connect() as conn:
            if not await draft_awaited(
                conn, self._space, mailbox.id, request.provider_id, request.task_id
            ):
                # A later attempt has taken over. This one's text is dropped.
                return None, SUPERSEDED, False
            already = await draft_answering(
                conn, self._space, mailbox.id, request.provider_id, shadow=mailbox.shadow
            )
        if already is not None:
            # One reply to a message: an attempt that was cut off after its draft was
            # made is not followed by a second draft with other words (PLAN G12).
            return already, None, True
        try:
            reply = DraftedReply.model_validate(result.output)
            wanted = CreateDraftInput(
                mailbox_id=request.mailbox_id, message_id=request.provider_id, body=reply.body
            )
        except ValidationError:
            # Not a text a draft can be made of.
            return None, UNUSABLE_ANSWER, True
        # The same code as the mail tool: who the reply goes to and what it is called
        # come from the message that is answered, and in shadow mode it is recorded.
        answer = await self._tools.create_draft(wanted)
        if answer.is_error:
            final = answer.text in (NO_SUCH_MESSAGE, MESSAGE_GONE, NOT_RECEIVED, NO_ADDRESS)
            return None, NO_REPLY_POSSIBLE if final else DRAFT_NOT_MADE, final
        made = json.loads(answer.text)
        async with self._engine.begin() as conn:
            await append_event(
                conn,
                AuditEventDraft(
                    space=self._space,
                    event_type=AuditEventType.MAIL_DRAFT,
                    actor=TRIAGE_ACTOR,
                    task_id=request.task_id,
                    run_id=None,
                    payload={
                        "mailbox_id": request.mailbox_id,
                        "message_id": request.provider_id,
                        "draft_id": made["draft_id"],
                        "applied": made["applied"] is True,
                    },
                ),
            )
        return str(made["draft_id"]), None, True

    @activity.defn(name=DRAFT_STORE)
    async def draft_store(self, request: StoreDraft) -> DraftStored:
        """Put the reply the writer's run answered with among the drafts of the mailbox,
        as a reply to the message the run was started for, and note it. Nothing here
        sends: a draft waits for the owner."""
        self._own(request.space)
        key, reason, counted = await self._put_draft(request)
        async with self._engine.begin() as conn:
            stored = await note_draft(
                conn,
                self._space,
                request.mailbox_id,
                request.provider_id,
                request.task_id,
                key=key,
                reason=reason,
                # A message no reply can be written to is not asked about again.
                counted=counted,
            )
            if stored and reason == NO_REPLY_POSSIBLE:
                await give_up_draft(conn, self._space, request.mailbox_id, request.provider_id)
        log.info(
            "mail_reply_drafted",
            mailbox_id=request.mailbox_id,
            task_id=str(request.task_id),
            drafted=key is not None,
            reason=reason,
            stored=stored,
        )
        return DraftStored(drafted=(key is not None) if stored else None)

    async def _change(
        self, mailbox_id: str, provider_id: str, action: MailAction, verdict: Verdict
    ) -> ToolAnswer:
        if action is MailAction.APPLY_LABELS:
            return await self._tools.apply_labels(
                ApplyLabelsInput(
                    mailbox_id=mailbox_id,
                    message_id=provider_id,
                    labels=(label_of(verdict.category),),
                )
            )
        if action is MailAction.MARK_READ:
            return await self._tools.mark_read(
                MarkReadInput(mailbox_id=mailbox_id, message_id=provider_id)
            )
        return await self._tools.archive(
            ArchiveInput(mailbox_id=mailbox_id, message_id=provider_id)
        )

    async def _apply(
        self, mailbox_id: str, provider_id: str, plan: Sequence[MailAction], verdict: Verdict
    ) -> tuple[list[str], bool, str | None]:
        """Make the planned changes to one message, in order. The answer is what was
        done, whether all of it was done in the mailbox, and a word if it stopped."""
        done: list[str] = []
        applied = True
        for action in plan:
            answer = await self._change(mailbox_id, provider_id, action, verdict)
            if answer.is_error:
                gone = answer.text in (NO_SUCH_MESSAGE, MESSAGE_GONE)
                return done, applied and bool(done), GONE if gone else CHANGE_FAILED
            applied = applied and json.loads(answer.text).get("applied") is True
            done.append(action.value)
        return done, applied, None

    @activity.defn(name=TRIAGE_ACT)
    async def act(self, request: TriageMailbox) -> MailboxActed:
        """Apply the space's rules to the mailbox's sorted messages: a label for each,
        and for mail nobody waits for an answer to, what the rules say. The verdict
        decides nothing but which of these three changes are made to its own message."""
        self._own(request.space)
        found = self._sorted_mailbox(request.mailbox_id)
        if isinstance(found, TriageOutcome):
            return MailboxActed(outcome=found)
        mailbox, _ = found
        try:
            rules = self._rules()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("mail_rules_unreadable", problem=str(error))
            return MailboxActed(outcome=TriageOutcome.NOT_CONFIGURED)
        async with self._engine.connect() as conn:
            waiting_for_rules = await to_act_on(
                conn,
                self._space,
                mailbox.id,
                max_tries=MAX_ACT_TRIES,
                limit=MAX_ACTED_PER_RUN,
            )
        acted = failed = 0
        for provider_id, verdict in waiting_for_rules:
            async with self._engine.connect() as conn:
                message = await get_message(conn, self._space, mailbox.id, provider_id)
            # Decided by code from the message itself, before the rules: a notice about
            # an account's security is not a model's to take out of the owner's sight.
            notice = message is not None and security_notice(message.subject, message.snippet)
            plan = planned(rules, verdict, stays_in_sight=notice)
            done, applied, note = await self._apply(mailbox.id, provider_id, plan, verdict)
            if note is None and plan != planned(rules, verdict):
                note = KEPT_IN_SIGHT
            async with self._engine.begin() as conn:
                if note == CHANGE_FAILED:
                    # Each change is one that can be made twice. The whole plan is
                    # tried again by the next start.
                    await note_act_failed(conn, self._space, mailbox.id, provider_id, note=note)
                    failed += 1
                    continue
                first = await note_acted(
                    conn,
                    self._space,
                    mailbox.id,
                    provider_id,
                    actions=done,
                    applied=applied,
                    note=note,
                )
                if first:
                    await append_event(
                        conn,
                        AuditEventDraft(
                            space=self._space,
                            event_type=AuditEventType.MAIL_RULES,
                            actor=TRIAGE_ACTOR,
                            task_id=None,
                            run_id=None,
                            payload={
                                "mailbox_id": mailbox.id,
                                "message_id": provider_id,
                                "category": verdict.category.value,
                                "actions": [*done],
                                "applied": applied,
                                "note": note,
                            },
                        ),
                    )
            acted += 1
        return MailboxActed(outcome=TriageOutcome.OK, acted=acted, failed=failed)

    @activity.defn(name=TRIAGE_LIST)
    async def listed(self, request: ListTriage) -> TriageListed:
        """What the agent said about the space's latest messages, for the owner."""
        self._own(request.space)
        async with self._engine.connect() as conn:
            found = await records(conn, self._space, limit=request.limit)
            drafts = await drafted_texts(
                conn,
                self._space,
                [(r.mailbox_id, r.draft_key) for r in found if r.draft_key is not None],
            )

        def draft(record: TriageRecord) -> DraftOnRecord | None:
            key = record.draft_key
            return None if key is None else drafts.get((record.mailbox_id, key))

        return TriageListed(
            lines=tuple(
                TriageLine(
                    mailbox_id=record.mailbox_id,
                    state=record.state,
                    reason=record.reason,
                    verdict=record.verdict,
                    asked_at=record.asked_at,
                    sender=(
                        None
                        if record.sender is None
                        else shown_sender(record.sender, SHOWN_SENDER_CHARS)
                    ),
                    subject=None
                    if record.subject is None
                    else record.subject[:SHOWN_SUBJECT_CHARS],
                    received_at=record.received_at,
                    actions=record.actions,
                    applied=record.applied,
                    act_note=record.act_note,
                    draft_state=record.draft_state,
                    draft_id=record.draft_key,
                    draft_reason=record.draft_reason,
                    draft_text=None if (made := draft(record)) is None else made.text,
                    draft_in_mailbox=None if made is None else made.in_mailbox,
                )
                for record in found
            )
        )

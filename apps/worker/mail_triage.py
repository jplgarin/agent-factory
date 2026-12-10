"""The activities of the triage (SPEC 5.2, PLAN M5b).

`pending` finds the messages of a mailbox the email agent has still to be asked about,
reads each from the provider and claims it. `store` reads what the agent's run answered
and writes the verdict down. Between the two the workflow runs the agent, which holds no
tool: this code hands it the message and this code reads its answer, so the verdict of a
message can only ever be stored for that message.

Nothing here changes a mailbox. Sorting works the same in shadow mode.
"""

import asyncio
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import structlog
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.worker.mail_sync import MailReach, NoAccessError
from apps.worker.mail_triage_messages import (
    SHOWN_SENDER_CHARS,
    SHOWN_SUBJECT_CHARS,
    TRIAGE_LIST,
    TRIAGE_PENDING,
    TRIAGE_STORE,
    ListTriage,
    StoreTriage,
    TriageBatch,
    TriageItem,
    TriageLine,
    TriageListed,
    TriageMailbox,
    TriageOutcome,
    TriageStored,
)
from core.domain.space import Space
from core.domain.task import RunStatus
from core.mail.provider import (
    MailAuthError,
    MailCredentialRefusedError,
    MailRateLimitedError,
    MailUnavailableError,
)
from core.mail.triage import TriageState, Verdict, brief_for, settle, shortened
from core.runtime.state import RunResult
from db.mail import get_message
from db.triage import asked_since, claim, decide, records, waiting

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

RUN_NOT_CARRIED_OUT = "run_not_carried_out"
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
    space: Space, result: RunResult | None
) -> tuple[TriageState, Verdict | None, str | None, bool]:
    """What a run's end means for its message: the state, the verdict if there is one,
    the reason if it is not simply sorted, and whether the try counts."""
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
    state, reason = settle(space, verdict)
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
        provider_budget_s: float = PROVIDER_BUDGET_S,
        max_per_day: int = MAX_PER_DAY,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._space = space
        self._engine = engine
        self._reach = reach
        self._provider_budget_s = provider_budget_s
        self._max_per_day = max_per_day
        self._now = now

    def all(self) -> Sequence[Callable[..., Any]]:
        return [self.pending, self.store, self.listed]

    def _own(self, space: Space) -> None:
        if space is not self._space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    @activity.defn(name=TRIAGE_PENDING)
    async def pending(self, request: TriageMailbox) -> TriageBatch:
        """Claim the messages that wait and read each one. A message that cannot be
        read now is not claimed, and waits for the next start."""
        self._own(request.space)
        mailboxes = self._reach.configured()
        if mailboxes is None:
            return TriageBatch(outcome=TriageOutcome.NOT_CONFIGURED)
        mailbox = next(
            (m for m in mailboxes if m.id == request.mailbox_id and m.space is self._space), None
        )
        if mailbox is None:
            return TriageBatch(outcome=TriageOutcome.UNKNOWN_MAILBOX)
        if not mailbox.triage:
            return TriageBatch(outcome=TriageOutcome.OFF)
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
        state, verdict, reason, counted = judged(self._space, request.result)
        async with self._engine.begin() as conn:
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

    @activity.defn(name=TRIAGE_LIST)
    async def listed(self, request: ListTriage) -> TriageListed:
        """What the agent said about the space's latest messages, for the owner."""
        self._own(request.space)
        async with self._engine.connect() as conn:
            found = await records(conn, self._space, limit=request.limit)
        return TriageListed(
            lines=tuple(
                TriageLine(
                    mailbox_id=record.mailbox_id,
                    state=record.state,
                    reason=record.reason,
                    verdict=record.verdict,
                    asked_at=record.asked_at,
                    sender=None if record.sender is None else record.sender[:SHOWN_SENDER_CHARS],
                    subject=None
                    if record.subject is None
                    else record.subject[:SHOWN_SUBJECT_CHARS],
                    received_at=record.received_at,
                )
                for record in found
            )
        )

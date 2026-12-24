"""The owner's daily digest of his mail, and the record of shadow mode (SPEC 5.2, PLAN
M5b-4). Both only read: what the agents said, what the rules did or would have done, and
how each mailbox is doing. Nothing here asks a provider or a model anything.
"""

from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.worker.mail_digest_messages import (
    MAKE_DIGEST,
    MAX_DIGEST_LINES,
    MAX_DIGEST_MESSAGES,
    SHADOW_RECORD,
    SHOWN_SENDER_CHARS,
    SHOWN_SUBJECT_CHARS,
    Attention,
    DigestLine,
    DigestMailbox,
    DigestRequest,
    MailDigest,
    ReplyState,
    ShadowLine,
    ShadowRecord,
    ShadowRequest,
    cut_draft,
)
from apps.worker.mail_messages import MailboxState, MailboxStatusRequest
from apps.worker.mail_sync import MailSyncActivities
from apps.worker.mail_triage import DAY, MAX_PER_DAY, NEW_FOR
from core.domain.mail import MailProviderKind
from core.domain.space import Space
from core.mail.digest import digest_window
from core.mail.sender import shown_sender
from core.mail.triage import TriageState
from core.mail.who import Who, who_wrote
from db.digest import shadow_entries
from db.triage import (
    DRAFT_ASKED,
    DRAFTED,
    TriageRecord,
    asked_since,
    drafted_texts,
    records,
    unsorted_count,
)

# A sync that has not done its work for this long is something for the owner to see.
STALE_AFTER = timedelta(days=1)
# Other mail from this priority up is named in the digest.
URGENT_FROM = 4


def attention(state: MailboxState, now: datetime) -> Attention | None:
    """Why a mailbox needs the owner, or None while it does not."""
    icloud = state.provider is MailProviderKind.ICLOUD
    if state.needs_authorisation:
        return Attention.REFUSED if icloud else Attention.NEEDS_AUTHORISING
    if not state.authorised:
        return Attention.NOT_GIVEN if icloud else Attention.NOT_AUTHORISED
    if state.last_ok_at is None:
        return Attention.NEVER_SYNCED
    if now - state.last_ok_at > STALE_AFTER:
        return Attention.SYNC_STALE
    return None


@dataclass(frozen=True)
class Backlog:
    """What of a mailbox's new mail the agent has not been asked about, and whether that
    is because the day's sorting is used up."""

    day_limit_reached: bool = False
    unsorted: int = 0


def _reply(record: TriageRecord, in_mailbox: Collection[tuple[str, str]]) -> ReplyState | None:
    if record.draft_state is None:
        return None
    if record.draft_state == DRAFT_ASKED:
        return ReplyState.BEING_DRAFTED
    if record.draft_state != DRAFTED or record.draft_key is None:
        return ReplyState.NOT_DRAFTED
    held = (record.mailbox_id, record.draft_key) in in_mailbox
    return ReplyState.IN_MAILBOX if held else ReplyState.RECORDED


def _line(record: TriageRecord, in_mailbox: Collection[tuple[str, str]]) -> DigestLine | None:
    verdict = record.verdict
    if verdict is None:
        return None
    who = Who() if record.sender is None else who_wrote(record.sender)
    return DigestLine(
        mailbox_id=record.mailbox_id,
        sender=None if record.sender is None else shown_sender(record.sender, SHOWN_SENDER_CHARS),
        who=who.name,
        who_site=who.site,
        subject=None if record.subject is None else record.subject[:SHOWN_SUBJECT_CHARS],
        received_at=record.received_at,
        category=verdict.category.value,
        priority=verdict.priority,
        summary=verdict.summary,
        reason=record.reason,
        reply=_reply(record, in_mailbox),
    )


def build_digest(
    space: Space,
    since: datetime,
    until: datetime,
    found: Sequence[TriageRecord],
    states: Sequence[MailboxState],
    *,
    now: datetime,
    in_mailbox: Collection[tuple[str, str]] = (),
    cut: bool = False,
    backlog: Mapping[str, Backlog] | None = None,
) -> MailDigest:
    """One day of a space's mail as the record has it. What needs the owner comes first
    in each list: the higher priority, and of two the same, the one that came earlier."""
    waiting: list[DigestLine] = []
    urgent: list[DigestLine] = []
    unsure: list[DigestLine] = []
    sorted_into: Counter[str] = Counter()
    not_sorted: Counter[str] = Counter()
    done: Counter[str] = Counter()
    recorded: Counter[str] = Counter()
    being_sorted = 0
    for record in found:
        line = _line(record, in_mailbox)
        if record.state is TriageState.ASKED:
            being_sorted += 1
        elif record.state is TriageState.FAILED or line is None or record.verdict is None:
            not_sorted[record.reason or TriageState.FAILED.value] += 1
        elif record.state is TriageState.REVIEW:
            unsure.append(line)
        else:
            sorted_into[line.category] += 1
            if record.verdict.needs_reply:
                waiting.append(line)
            elif line.priority >= URGENT_FROM:
                urgent.append(line)
            if record.applied is not None:
                (done if record.applied else recorded).update(record.actions)

    def first(lines: list[DigestLine]) -> tuple[DigestLine, ...]:
        ordered = sorted(
            lines,
            key=lambda m: (-m.priority, m.received_at or until, m.mailbox_id, m.subject or ""),
        )
        return tuple(ordered[:MAX_DIGEST_LINES])

    return MailDigest(
        space=space,
        since=since,
        until=until,
        mailboxes=tuple(
            DigestMailbox(
                mailbox_id=state.mailbox_id,
                sorting=state.triage,
                shadow=state.shadow,
                attention=attention(state, now),
                day_limit_reached=waits.day_limit_reached,
                unsorted=waits.unsorted,
            )
            for state in states
            for waits in [(backlog or {}).get(state.mailbox_id, Backlog())]
        ),
        waiting_for_reply=first(waiting),
        urgent=first(urgent),
        for_the_owner=first(unsure),
        sorted_into=dict(sorted(sorted_into.items())),
        not_sorted=dict(sorted(not_sorted.items())),
        being_sorted=being_sorted,
        done=dict(sorted(done.items())),
        recorded=dict(sorted(recorded.items())),
        cut=cut or any(len(lines) > MAX_DIGEST_LINES for lines in (waiting, urgent, unsure)),
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


class MailDigestActivities:
    """Reads one space's record of its mail for the owner."""

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        sync: MailSyncActivities,
        max_per_day: int = MAX_PER_DAY,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._space = space
        self._engine = engine
        # How each mailbox is doing is asked of the sync, as `af mailboxes` asks it.
        self._sync = sync
        # The same number the sorting stops at (MailTriageActivities).
        self._max_per_day = max_per_day
        self._now = now

    def all(self) -> Sequence[Callable[..., Any]]:
        return [self.digest, self.shadow]

    def _own(self, space: Space) -> None:
        if space is not self._space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    @activity.defn(name=MAKE_DIGEST)
    async def digest(self, request: DigestRequest) -> MailDigest:
        """The digest of the last whole day, or of the day that is still going."""
        self._own(request.space)
        now = self._now()
        since, until = digest_window(now, until_now=request.until_now)
        states = await self._sync.status(MailboxStatusRequest(space=self._space))
        async with self._engine.connect() as conn:
            found = await records(
                conn, self._space, limit=MAX_DIGEST_MESSAGES + 1, since=since, until=until
            )
            drafts = await drafted_texts(
                conn,
                self._space,
                [(r.mailbox_id, r.draft_key) for r in found if r.draft_key is not None],
            )
            # As the sorting itself counts them, at this moment: what it asked about in
            # the last 24 hours, and what of the mail it still takes it has not asked about.
            backlog = {
                state.mailbox_id: Backlog(
                    day_limit_reached=await asked_since(
                        conn, self._space, state.mailbox_id, now - DAY
                    )
                    >= self._max_per_day,
                    unsorted=await unsorted_count(
                        conn, self._space, state.mailbox_id, received_after=now - NEW_FOR
                    ),
                )
                for state in states.mailboxes
                if state.triage
            }
        made = build_digest(
            self._space,
            since,
            until,
            found[:MAX_DIGEST_MESSAGES],
            states.mailboxes,
            now=now,
            in_mailbox={key for key, draft in drafts.items() if draft.in_mailbox},
            cut=len(found) > MAX_DIGEST_MESSAGES,
            backlog=backlog,
        )
        return made.model_copy(update={"configured": states.configured})

    @activity.defn(name=SHADOW_RECORD)
    async def shadow(self, request: ShadowRequest) -> ShadowRecord:
        """What was recorded in shadow mode: for each message, the changes that would
        have been made and the text of the reply that would have been drafted."""
        self._own(request.space)
        async with self._engine.connect() as conn:
            entries = await shadow_entries(conn, self._space, limit=request.limit)
        return ShadowRecord(
            lines=tuple(
                ShadowLine(
                    mailbox_id=entry.mailbox_id,
                    sender=None
                    if entry.sender is None
                    else shown_sender(entry.sender, SHOWN_SENDER_CHARS),
                    subject=None if entry.subject is None else entry.subject[:SHOWN_SUBJECT_CHARS],
                    received_at=entry.received_at,
                    last_at=entry.last_at,
                    actions=tuple(entry.actions[:10]),
                    labels=tuple(entry.labels[:20]),
                    drafts=tuple(cut_draft(text) for text in entry.drafts[:5]),
                )
                for entry in entries
            )
        )

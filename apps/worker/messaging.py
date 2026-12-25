"""The channel to the owner, inside the worker (docs/MESSAGING.md, PLAN M8).

What happens every morning: the digest of the day that ended is read from the record, a
brief is built from its counts, the attempt is written down, and the channel is asked to
carry it. Nothing here asks a model anything, so a morning costs nothing.

Four things stand between a schedule and a message on the owner's telephone, and each is
here rather than in the adapter, so that a second channel inherits all four:

- the space says nothing at all unless its `messaging.yaml` is there and switched on;
- while it is in shadow mode the message is built and recorded and carried nowhere;
- a day has one brief, held by the record and not by the schedule;
- a space sends at most `MAX_A_DAY` messages in a day, counted from what actually left.

No agent is given a tool that reaches any of this. It is the worker's own code, started
by a schedule the owner set up, by his own command through the gateway, or by a word he
wrote to the bot himself (docs/CONVERSATION.md).
"""

from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity

from apps.shared.messaging import OFF, ZONE, Messaging
from apps.shared.space_config import ConfigFileError
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.mail_digest_messages import DigestLine, DigestRequest, MailDigest
from apps.worker.messaging_messages import (
    MAX_A_DAY,
    RECENT_MESSAGES,
    SEND_BRIEF,
    SEND_FACT,
    SEND_MARKETS,
    SEND_NEWS,
    BriefSent,
    RecentMessages,
    SaidLine,
    SendBrief,
    SendFact,
    SendMarkets,
    SendNews,
    WhatWasSaid,
)
from core.domain.space import Space
from core.messaging.channel import Channel as ChannelPort
from core.messaging.channel import (
    ChannelRefusedError,
    ChannelUnknownError,
    ChannelUnreachableError,
)
from core.messaging.models import (
    MAX_ATTENTION_LINES,
    MAX_MAIL_LINES,
    Brief,
    Channel,
    KindCount,
    MailLine,
    Message,
    Outcome,
    Reply,
)
from core.messaging.render import written_message
from db.messaging import (
    BRIEF,
    FACT,
    MARKETS,
    NEWS,
    REPLY,
    finish_message,
    intend_message,
    recent_messages,
    sent_since,
)
from db.messaging import start_attempt as count_attempt

log = structlog.get_logger(__name__)

# A day of sending, counted back from now and not from midnight, so that a flood cannot
# be waited out by an hour.
DAY = timedelta(days=1)
# What the record holds in place of the words of a private answer.
NOT_KEPT = "(an answer whose words are not kept)"


# A category in the word the owner reads. One that is not here is read as it is written.
_KINDS = {
    "recruiters": "jobs",
    "bookings_travel": "travel",
    "investors_grants": "grants",
    "partners_clinical": "clinical",
    "admin_legal": "legal",
}


def attention_lines(digest: MailDigest) -> tuple[tuple[str, ...], int]:
    """What the owner has to do something about, in the system's own words.

    Each line names a mailbox by the name he gave it in his own configuration and says
    what is wrong with it. None of it is anybody's mail: no address, no subject, no
    summary, nothing a model wrote.
    """
    lines: list[str] = []
    if not digest.configured:
        lines.append("the mailboxes file cannot be read")
    for mailbox in digest.mailboxes:
        if mailbox.attention is not None:
            lines.append(f"{mailbox.mailbox_id}: {mailbox.attention.value.replace('_', ' ')}")
        elif mailbox.day_limit_reached:
            lines.append(f"{mailbox.mailbox_id}: sorting stopped for today")
        elif mailbox.unsorted:
            lines.append(f"{mailbox.mailbox_id}: {mailbox.unsorted} not sorted yet")
    if digest.for_the_owner:
        lines.append(f"not sure how to sort: {len(digest.for_the_owner)}")
    return tuple(lines[:MAX_ATTENTION_LINES]), max(0, len(lines) - MAX_ATTENTION_LINES)


def _kind(category: str) -> str:
    return _KINDS.get(category, category.replace("_", " "))[:30]


def _mail_lines(lines: Sequence[DigestLine]) -> tuple[MailLine, ...]:
    zone = ZoneInfo(ZONE)
    return tuple(
        MailLine(
            name=line.who,
            site=line.who_site,
            kind=_kind(line.category),
            at="" if line.received_at is None else f"{line.received_at.astimezone(zone):%H:%M}",
        )
        for line in lines[:MAX_MAIL_LINES]
    )


def brief_of(digest: MailDigest, covers: date, *, senders: bool = False) -> Brief:
    """The brief of one day, from what the record already holds. Who wrote is in it only
    if the owner's file says so."""
    carried, left_out = attention_lines(digest)
    by_count = sorted(digest.sorted_into.items(), key=lambda one: (-one[1], one[0]))
    return Brief(
        day=covers,
        sorted_today=sum(digest.sorted_into.values()),
        waiting_for_reply=len(digest.waiting_for_reply),
        urgent=len(digest.urgent),
        kinds=tuple(KindCount(kind=_kind(name), count=n) for name, n in by_count if n),
        urgent_from=_mail_lines(digest.urgent) if senders else (),
        waiting_from=_mail_lines(digest.waiting_for_reply) if senders else (),
        attention=carried,
        attention_left_out=left_out,
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def kept_text(message: Message) -> str:
    """What the record keeps of a message: its words, or for an answer that is private
    only that there was one."""
    if isinstance(message, Reply) and message.private:
        return NOT_KEPT
    return written_message(message)


class MessagingActivities:
    """Says the owner's brief, and shows what was said."""

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        digests: MailDigestActivities,
        channels: dict[Channel, ChannelPort],
        messaging: Callable[[], Messaging],
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.space = space
        self.engine = engine
        self.digests = digests
        self.channels = channels
        self._messaging = messaging
        self._now = now

    def all(self) -> list[Callable[..., object]]:
        return [
            self.send_brief,
            self.send_fact,
            self.send_news,
            self.send_markets,
            self.recent,
        ]

    def _own(self, space: Space) -> None:
        if space is not self.space:
            raise ValueError("a space's messages are said by that space's worker")

    def _settings(self) -> Messaging:
        """What the owner decided, read every time: switching the channel on or off, or
        leaving shadow mode, works without restarting the worker. Only the hour of the
        brief is read at start, because that is what a schedule is made of."""
        try:
            return self._messaging()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("messaging_unreadable", space=self.space.value, problem=str(error))
            return OFF

    @activity.defn(name=SEND_BRIEF)
    async def send_brief(self, request: SendBrief) -> BriefSent:
        """Build the brief of a day and, unless something says otherwise, carry it.

        The order is the point: the attempt is written down before the provider is
        called. A worker that dies in between leaves an attempt with no outcome, which
        the next start closes as `outcome_unknown` and never carries out again, because
        sending is not something to do twice on a guess.
        """
        self._own(request.space)
        settings = self._settings()
        digest = await self.digests.digest(DigestRequest(space=self.space))
        covers = request.covers or digest.since.date()
        brief = brief_of(digest, covers, senders=settings.senders)
        text = written_message(brief)
        if request.dry_run:
            # Nothing is written down either: looking at the brief is not saying it.
            return BriefSent(outcome=Outcome.SHADOW, covers=covers, text=text)
        if not settings.enabled:
            return BriefSent(outcome=Outcome.NOT_CONFIGURED, covers=covers, text=text)

        return await self._say(settings, brief, kind=BRIEF, covers=covers)

    @activity.defn(name=SEND_FACT)
    async def send_fact(self, request: SendFact) -> BriefSent:
        """Carry one checked fact, under everything a brief is under and its own shadow
        mode besides, so that taking the brief out of shadow mode does not take the facts
        out with it."""
        self._own(request.space)
        settings = self._settings()
        text = written_message(request.fact)
        if not settings.enabled:
            return BriefSent(outcome=Outcome.NOT_CONFIGURED, covers=request.covers, text=text)
        if request.shadow:
            settings = settings.model_copy(update={"shadow": True})
        return await self._say(
            settings, request.fact, kind=FACT, covers=request.covers, slot=request.slot
        )

    @activity.defn(name=SEND_NEWS)
    async def send_news(self, request: SendNews) -> BriefSent:
        """Carry the news, under everything a brief is under and its own shadow mode
        besides."""
        self._own(request.space)
        settings = self._settings()
        text = written_message(request.news)
        if not settings.enabled:
            return BriefSent(outcome=Outcome.NOT_CONFIGURED, covers=request.covers, text=text)
        if request.shadow:
            settings = settings.model_copy(update={"shadow": True})
        return await self._say(
            settings, request.news, kind=NEWS, covers=request.covers, slot=request.slot
        )

    @activity.defn(name=SEND_MARKETS)
    async def send_markets(self, request: SendMarkets) -> BriefSent:
        """Carry how the markets closed, under everything a brief is under and its own
        shadow mode besides."""
        self._own(request.space)
        settings = self._settings()
        text = written_message(request.markets)
        if not settings.enabled:
            return BriefSent(outcome=Outcome.NOT_CONFIGURED, covers=request.covers, text=text)
        if request.shadow:
            settings = settings.model_copy(update={"shadow": True})
        return await self._say(
            settings, request.markets, kind=MARKETS, covers=request.covers, slot=request.slot
        )

    async def reply(self, message: Message, *, covers: date, slot: int, shadow: bool) -> BriefSent:
        """Carry the answer to something the owner wrote (docs/CONVERSATION.md).

        Under everything a brief is under: the channel switched on, its shadow mode, and
        a place in the record that is said once, so a message of his that is handled
        twice is answered once. `shadow` is the conversation's own shadow mode.

        This is not an activity and no workflow reaches it. It is called by the worker's
        own code for a message that code decided was the owner's.
        """
        settings = self._settings()
        if not settings.enabled:
            return BriefSent(
                outcome=Outcome.NOT_CONFIGURED, covers=covers, text=written_message(message)
            )
        if shadow:
            settings = settings.model_copy(update={"shadow": True})
        return await self._say(settings, message, kind=REPLY, covers=covers, slot=slot)

    async def _say(
        self, settings: Messaging, message: Message, *, kind: str, covers: date, slot: int = 0
    ) -> BriefSent:
        """Write a message down and, unless something says otherwise, carry it."""
        now, text = self._now(), kept_text(message)
        async with self.engine.begin() as conn:
            attempt = await intend_message(
                conn,
                self.space,
                message_id=uuid4(),
                channel=settings.channel,
                kind=kind,
                covers=covers,
                slot=slot,
                text=text,
            )
            if attempt.outcome is not None:
                # This day was already said, or already given up on.
                return BriefSent(
                    outcome=attempt.outcome,
                    channel=attempt.channel,
                    covers=covers,
                    text=attempt.text,
                    detail=attempt.detail,
                    already=True,
                )
            if attempt.attempts:
                # It was written down, a provider was called, and no answer came back.
                # Whether it went out cannot be told, so it is not sent again.
                await finish_message(
                    conn,
                    self.space,
                    attempt.id,
                    outcome=Outcome.OUTCOME_UNKNOWN,
                    detail="a call to the provider never came back",
                    now=now,
                )
                return BriefSent(
                    outcome=Outcome.OUTCOME_UNKNOWN,
                    channel=attempt.channel,
                    covers=covers,
                    text=attempt.text,
                )
            if settings.shadow:
                await finish_message(
                    conn, self.space, attempt.id, outcome=Outcome.SHADOW, detail=None, now=now
                )
                return BriefSent(
                    outcome=Outcome.SHADOW,
                    channel=settings.channel,
                    covers=covers,
                    text=attempt.text,
                )
            # An answer is not held to the day's limit and does not count against it:
            # what bounds answers is how many of the owner's messages a day takes.
            if kind != REPLY and await sent_since(conn, self.space, now - DAY) >= MAX_A_DAY:
                await finish_message(
                    conn,
                    self.space,
                    attempt.id,
                    outcome=Outcome.DAY_LIMIT_REACHED,
                    detail=None,
                    now=now,
                )
                return BriefSent(
                    outcome=Outcome.DAY_LIMIT_REACHED,
                    channel=settings.channel,
                    covers=covers,
                    text=attempt.text,
                )
            await count_attempt(conn, self.space, attempt.id)

        outcome, detail = await self._carry(settings, message)
        async with self.engine.begin() as conn:
            # This is the one attempt that called the provider, so it has the last word
            # on how the attempt ended: if somebody asked meanwhile and wrote the
            # attempt off as not known, what really happened replaces that.
            await finish_message(
                conn,
                self.space,
                attempt.id,
                outcome=outcome,
                detail=detail,
                now=self._now(),
                came_back=True,
            )
        # Counts and one word. Nothing of the message.
        log.info(
            "message_said",
            space=self.space.value,
            kind=kind,
            channel=settings.channel.value,
            outcome=outcome.value,
        )
        return BriefSent(
            outcome=outcome,
            channel=settings.channel,
            covers=covers,
            text=attempt.text,
            detail=detail,
        )

    async def _carry(self, settings: Messaging, message: Message) -> tuple[Outcome, str | None]:
        channel = self.channels.get(settings.channel)
        if channel is None:
            return Outcome.NOT_CONFIGURED, f"no {settings.channel.value} channel is built"
        try:
            await channel.send(message, to=settings.to)
        except ChannelRefusedError as refusal:
            return Outcome.REFUSED, str(refusal)
        except ChannelUnreachableError as away:
            return Outcome.UNREACHABLE, str(away)
        except ChannelUnknownError as unknown:
            return Outcome.OUTCOME_UNKNOWN, str(unknown)
        except Exception as error:
            # An adapter that breaks in a way it did not foresee. By now the provider may
            # have been called, so the honest record is that the end is not known, and it
            # is written at once and not left for the next start to find. Only the kind
            # of error is kept: its text is the adapter's, and an adapter holds a token.
            log.error(
                "channel_broke",
                space=self.space.value,
                channel=settings.channel.value,
                error=type(error).__name__,
            )
            return Outcome.OUTCOME_UNKNOWN, "the channel broke while it was sending"
        return Outcome.SENT, None

    @activity.defn(name=RECENT_MESSAGES)
    async def recent(self, request: RecentMessages) -> WhatWasSaid:
        """What the channel of this space did, for the owner to read."""
        self._own(request.space)
        settings = self._settings()
        async with self.engine.connect() as conn:
            said = await recent_messages(conn, self.space, request.limit)
            sent_today = await sent_since(conn, self.space, self._now() - DAY)
        return WhatWasSaid(
            space=self.space,
            configured=settings.enabled,
            shadow=settings.shadow,
            channel=settings.channel if settings.enabled else None,
            sent_today=sent_today,
            day_limit=MAX_A_DAY,
            lines=tuple(
                SaidLine(
                    covers=one.covers,
                    channel=one.channel,
                    kind=one.kind,
                    outcome=one.outcome,
                    detail=one.detail,
                    attempts=one.attempts,
                    created_at=one.created_at,
                    text=one.text,
                )
                for one in said
            ),
        )

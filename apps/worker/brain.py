"""Keeping and showing a space's brain inside its worker (docs/BRAIN.md, ADR 0010).

No model is asked anything here. The owner types a line at his terminal, code checks it
against the rules (core/brain/rules.py), and what passes is sealed with the space's key
and kept. It runs in the worker rather than the gateway for the same reason everything
else does: the gateway holds no key and no access to a space's data.

A change is made only under an order the gateway's role wrote in the database for a
request that carried the space's token. What a workflow says the owner asked is not
believed, because anything that reaches Temporal can start one.

An agent is given the lines of its own areas when a run begins (`given`). That is the
one way a line reaches a model: read here, by code, and put with the agent's
instructions.
"""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError

from apps.shared.brain import OFF, Brain
from apps.shared.space_config import ConfigFileError
from apps.worker.brain_messages import (
    BRAIN_FORGET,
    BRAIN_KEEP,
    BRAIN_SHOW,
    BrainShown,
    BrainState,
    EntryForgotten,
    EntryKept,
    ForgetEntry,
    ForgetOutcome,
    KeepEntry,
    KeepOutcome,
    ShowBrain,
    ShownEntry,
    seal_of,
)
from core.audit.chain import AuditEventDraft, AuditEventType
from core.brain import words_es as words
from core.brain.models import MAX_ACTIVE_PER_AREA, Entry, Kind, Note, in_order
from core.brain.rules import problems, tidy
from core.domain.agent import AgentInstance, OwnerData
from core.domain.space import Space
from core.messaging.models import Reply
from db.audit import append_event
from db.brain import (
    ENTRIES_TABLE,
    FORGET,
    KEEP,
    StoredEntry,
    active_entries,
    add_entry,
    lock_keeping,
    retire_entry,
    use_order,
    was_retired,
)
from integrations.crypto.envelope import KeyRing, SecretError

log = structlog.get_logger(__name__)

# How a change reached the brain, in the audit log. The terminal is the one way today.
VIA_TERMINAL = "terminal"
KEPT, RETIRED = "kept", "retired"
# How long an order of the owner's to change his brain stands. The gateway writes it and
# asks the worker in the same breath, so this is generous.
ORDER_OPEN_FOR = timedelta(minutes=5)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class BrainActivities:
    """What the owner told this space's agents to keep in mind: kept, shown, taken back."""

    def __init__(
        self,
        *,
        space: Space,
        engine: AsyncEngine,
        keys: KeyRing | None,
        settings: Callable[[], Brain] | None = None,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._space = space
        self._engine = engine
        # What every line is sealed with. Without it there is nothing to keep with.
        self._keys = keys
        # What the owner decided about the brain, as his configuration has it now.
        self._settings = settings or (lambda: OFF)
        self._now = now

    def all(self) -> Sequence[Callable[..., Any]]:
        return [self.show, self.keep, self.forget]

    def _own(self, space: Space) -> None:
        if space is not self._space:
            raise ApplicationError("wrong_space", type="wrong_space", non_retryable=True)

    def _state(self) -> BrainState:
        try:
            settings = self._settings()
        except ConfigFileError as error:
            # The message names the file and the field, never a value from it.
            log.error("brain_unreadable", space=self._space.value, problem=str(error))
            return BrainState.NOT_CONFIGURED
        if not settings.enabled:
            return BrainState.OFF
        return BrainState.ON if self._keys is not None else BrainState.NO_KEY

    def _opened(self, keys: KeyRing, stored: StoredEntry) -> Entry:
        """An entry with his line read out of its seal. One that does not open is given
        without it, so that the rest can still be shown and that one taken back."""
        try:
            plain = keys.open(stored.envelope, table=ENTRIES_TABLE, record_id=str(stored.id))
            note = Note.model_validate_json(plain)
        except (SecretError, ValidationError) as error:
            log.error(
                "brain_entry_not_opened",
                space=self._space.value,
                entry_id=str(stored.id),
                error=type(error).__name__,
            )
            note = None
        return Entry(
            id=stored.id,
            kind=stored.kind,
            areas=stored.areas,
            note=note,
            created_at=stored.created_at,
        )

    async def entries(self) -> tuple[BrainState, tuple[Entry, ...]]:
        """Every entry that stands, oldest first, if this space has a brain."""
        state = self._state()
        keys = self._keys
        if state is not BrainState.ON or keys is None:
            return state, ()
        async with self._engine.connect() as conn:
            stored = await active_entries(conn, self._space)
        return state, tuple(self._opened(keys, one) for one in stored)

    async def given(self, agent: AgentInstance) -> tuple[Entry, ...]:
        """The lines an agent is given for a run: the ones that stand and open, of the
        areas its spec names, oldest first. None where the space has no brain.

        A fact about the owner goes only to an agent that is shown his profile. The
        areas already keep that apart, and it is checked again here, on the kind of each
        line, so that neither check stands alone."""
        if not agent.brain_areas:
            return ()
        self._own(agent.space)
        state, entries = await self.entries()
        if state is not BrainState.ON:
            return ()
        wanted = set(agent.brain_areas)
        whole = agent.owner_data is OwnerData.FULL
        return tuple(
            entry
            for entry in entries
            if entry.note is not None
            and wanted.intersection(entry.areas)
            and (whole or entry.kind is Kind.PREFERENCE)
        )

    async def answer(self) -> Reply:
        """What the owner is told when he asks the bot for his brain. The answer holds
        his own lines, so its words are carried and not written down a second time."""
        state, entries = await self.entries()
        if state is BrainState.NO_KEY:
            return Reply(lines=words.NO_KEY)
        if state is not BrainState.ON:
            return Reply(lines=words.OFF)
        return Reply(lines=words.shown_lines(entries), private=True)

    async def _record(
        self, conn: AsyncConnection, actor: str, change: str, entry_id: str, **more: Any
    ) -> None:
        await append_event(
            conn,
            AuditEventDraft(
                space=self._space,
                event_type=AuditEventType.BRAIN,
                actor=actor,
                # Which entry and what became of it. Never what it says.
                payload={"change": change, "entry_id": entry_id, "via": VIA_TERMINAL, **more},
            ),
        )

    @activity.defn(name=BRAIN_SHOW)
    async def show(self, request: ShowBrain) -> BrainShown:
        """The entries that stand, each under the number the owner calls it by."""
        self._own(request.space)
        state, entries = await self.entries()
        return BrainShown(
            state=state,
            entries=tuple(
                ShownEntry(
                    number=number,
                    id=entry.id,
                    kind=entry.kind,
                    areas=entry.areas,
                    text=None if entry.note is None else entry.note.text,
                    why=None if entry.note is None else entry.note.why,
                    kept_at=entry.created_at,
                )
                for number, entry in enumerate(entries, start=1)
            ),
        )

    @activity.defn(name=BRAIN_KEEP)
    async def keep(self, request: KeepEntry) -> EntryKept:
        """Keep one line, if the owner ordered it, it passes the rules and its areas
        have room. Asked twice with the same id, it is kept once."""
        self._own(request.space)
        state = self._state()
        keys = self._keys
        if state is not BrainState.ON or keys is None:
            return EntryKept(outcome=KeepOutcome(state.value))
        text = tidy(request.text)
        why = tidy(request.why or "") or None
        areas = in_order(request.areas)
        entry_id = str(request.entry_id)
        async with self._engine.begin() as conn:
            await lock_keeping(conn, self._space)
            standing = await active_entries(conn, self._space)
            ids = [one.id for one in standing]
            if request.entry_id in ids:
                # An earlier attempt of this same request kept it.
                return EntryKept(outcome=KeepOutcome.KEPT, number=ids.index(request.entry_id) + 1)
            asked_by = await use_order(
                conn,
                self._space,
                entry_id=request.entry_id,
                action=KEEP,
                seal=seal_of(request),
                open_for=ORDER_OPEN_FOR,
            )
            if asked_by is None:
                # Before anything is said about the line: whoever asks without an order
                # learns nothing from the answer.
                log.warning("brain_change_not_ordered", space=self._space.value, action=KEEP)
                return EntryKept(outcome=KeepOutcome.NOT_ORDERED)
            found = problems(kind=request.kind, areas=areas, text=text, why=why)
            if found:
                return EntryKept(outcome=KeepOutcome.REFUSED, problems=found)
            full = tuple(
                area
                for area in areas
                if sum(area in one.areas for one in standing) >= MAX_ACTIVE_PER_AREA
            )
            if full:
                return EntryKept(outcome=KeepOutcome.FULL, full=full)
            envelope = keys.seal(
                Note(text=text, why=why).model_dump_json().encode(),
                table=ENTRIES_TABLE,
                record_id=entry_id,
            )
            await add_entry(
                conn,
                self._space,
                entry_id=request.entry_id,
                kind=request.kind,
                areas=areas,
                envelope=envelope,
            )
            await self._record(
                conn,
                asked_by,
                KEPT,
                entry_id,
                kind=request.kind.value,
                areas=[area.value for area in areas],
            )
        log.info(
            "brain_entry_kept",
            space=self._space.value,
            entry_id=entry_id,
            kind=request.kind.value,
            areas=[area.value for area in areas],
        )
        return EntryKept(outcome=KeepOutcome.KEPT, number=len(standing) + 1)

    @activity.defn(name=BRAIN_FORGET)
    async def forget(self, request: ForgetEntry) -> EntryForgotten:
        """Take one entry back, if the owner ordered it. It is in nothing from now on,
        and the retention sweep deletes it 30 days from now. This needs no key and works
        with the brain switched off: taking something back must never be the thing that
        cannot be done."""
        self._own(request.space)
        async with self._engine.begin() as conn:
            if await was_retired(conn, self._space, request.entry_id):
                # An earlier attempt of this same request took it back, or he did before.
                return EntryForgotten(outcome=ForgetOutcome.FORGOTTEN)
            asked_by = await use_order(
                conn,
                self._space,
                entry_id=request.entry_id,
                action=FORGET,
                seal=seal_of(request),
                open_for=ORDER_OPEN_FOR,
            )
            if asked_by is None:
                log.warning("brain_change_not_ordered", space=self._space.value, action=FORGET)
                return EntryForgotten(outcome=ForgetOutcome.NOT_ORDERED)
            retired = await retire_entry(conn, self._space, request.entry_id, now=self._now())
            if retired:
                await self._record(conn, asked_by, RETIRED, str(request.entry_id))
        if not retired:
            return EntryForgotten(outcome=ForgetOutcome.NOT_FOUND)
        log.info("brain_entry_retired", space=self._space.value, entry_id=str(request.entry_id))
        return EntryForgotten(outcome=ForgetOutcome.FORGOTTEN)

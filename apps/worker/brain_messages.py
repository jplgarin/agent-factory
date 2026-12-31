"""What the gateway, the workflows and the activities send each other for the brain
(docs/BRAIN.md, ADR 0010). Plain data: it is stored in a workflow's history, in the
space's own Temporal namespace, for as long as that keeps it. So the lines the owner
types and the ones he is shown pass through there in the clear, like a brief does.
Nothing here carries a token or a password."""

import hashlib
from enum import StrEnum
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from core.brain.models import MAX_ACTIVE_PER_AREA, MAX_TEXT_CHARS, MAX_WHY_CHARS, Area, Kind
from core.brain.rules import Problem
from core.domain.space import Space

BRAIN_SHOW_WORKFLOW = "BrainShown"
BRAIN_KEEP_WORKFLOW = "BrainEntryKept"
BRAIN_FORGET_WORKFLOW = "BrainEntryForgotten"
BRAIN_SHOW = "af.brain_show"
BRAIN_KEEP = "af.brain_keep"
BRAIN_FORGET = "af.brain_forget"
# What a request may carry: well over what is kept, so that a line that is too long is
# answered with the rule it broke and not with a refusal of the request itself.
MAX_SENT_CHARS = 2_000
MAX_SHOWN = MAX_ACTIVE_PER_AREA * len(Area)
# 32 bytes in hexadecimal, drawn by the gateway for each request.
NONCE = r"^[0-9a-f]{64}$"


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BrainState(StrEnum):
    """Whether this space has a brain to work with."""

    ON = "on"
    # His file says no, or there is no file.
    OFF = "off"
    # His file cannot be read. The worker's log names the field.
    NOT_CONFIGURED = "not_configured"
    # The worker was given no key to seal with.
    NO_KEY = "no_key"


class ShowBrain(_Message):
    space: Space


class ShownEntry(_Message):
    """One entry as the owner is shown it. The text is his own line."""

    # What he calls it by: its place among the entries that stand, oldest first.
    number: int = Field(ge=1)
    id: UUID
    kind: Kind
    areas: tuple[Area, ...] = Field(min_length=1)
    # None if what is sealed did not open with the keys this worker holds.
    text: str | None = Field(default=None, max_length=MAX_TEXT_CHARS)
    why: str | None = Field(default=None, max_length=MAX_WHY_CHARS)
    kept_at: AwareDatetime


class BrainShown(_Message):
    state: BrainState
    entries: tuple[ShownEntry, ...] = Field(default=(), max_length=MAX_SHOWN)


def seal_of(request: "KeepEntry | ForgetEntry") -> str:
    """What the owner's order for a change is bound to: a hash over every field of the
    request, so that an order for one line is no order for another. The request carries
    a number drawn for it and stored nowhere else, so the hash that the database keeps
    says nothing of the line once the workflow's history is gone."""
    whole = f"{type(request).__name__}:{request.model_dump_json()}"
    return hashlib.sha256(whole.encode()).hexdigest()


class KeepEntry(_Message):
    space: Space
    # Made by whoever asks, so that asking twice keeps once.
    entry_id: UUID
    kind: Kind
    areas: tuple[Area, ...] = Field(max_length=len(Area))
    text: str = Field(max_length=MAX_SENT_CHARS)
    why: str | None = Field(default=None, max_length=MAX_SENT_CHARS)
    requested_by: str = Field(min_length=1, max_length=100)
    nonce: str = Field(pattern=NONCE)


class KeepOutcome(StrEnum):
    KEPT = "kept"
    # No order of the owner's stands for this request. Nothing was looked at.
    NOT_ORDERED = "not_ordered"
    # The line breaks a rule. `problems` says which.
    REFUSED = "refused"
    # An area it is for already holds as many entries as one takes. `full` says which.
    FULL = "full"
    OFF = BrainState.OFF.value
    NOT_CONFIGURED = BrainState.NOT_CONFIGURED.value
    NO_KEY = BrainState.NO_KEY.value


class EntryKept(_Message):
    outcome: KeepOutcome
    number: int | None = Field(default=None, ge=1)
    problems: tuple[Problem, ...] = ()
    full: tuple[Area, ...] = ()


class ForgetEntry(_Message):
    space: Space
    entry_id: UUID
    requested_by: str = Field(min_length=1, max_length=100)
    nonce: str = Field(pattern=NONCE)


class ForgetOutcome(StrEnum):
    FORGOTTEN = "forgotten"
    # No order of the owner's stands for this request. Nothing was changed.
    NOT_ORDERED = "not_ordered"
    # No entry that stands has that id. It may have been taken back already.
    NOT_FOUND = "not_found"


class EntryForgotten(_Message):
    outcome: ForgetOutcome

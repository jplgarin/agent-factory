"""What the brain holds (docs/BRAIN.md, ADR 0010).

The brain is what the owner has told his agents to keep in mind: who he is, and how he
wants things done. An entry is one line of his own words, typed by him. No model writes
one, and nothing read out of a message, a page or a file becomes one.
"""

from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

# One line that is read at a glance and fits whole in a message to him.
MAX_TEXT_CHARS = 280
MAX_WHY_CHARS = 200
# What a brief can carry of one area without crowding out the task itself.
MAX_ACTIVE_PER_AREA = 40


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Kind(StrEnum):
    # Something that is true of him.
    ABOUT = "about"
    # How he wants a thing done.
    PREFERENCE = "preference"


class Area(StrEnum):
    """The work an entry is for. An entry names one or more."""

    MAIL = "mail"
    MAIL_WRITING = "mail_writing"
    FACTS = "facts"
    JOBS = "jobs"
    TASKS = "tasks"


# The areas whose agents are told who the owner is (`OwnerData.FULL`). The agents of the
# other areas are told his name and nothing more of him, because what they write leaves
# the system or is built from public pages. So a fact about him is not kept for those.
TOLD_ABOUT_HIM = frozenset({Area.MAIL, Area.JOBS, Area.TASKS})


# The areas an agent is given today (`brain_areas` in agents/*/spec.yaml). An entry for
# any other area is kept and shown, and no agent reads it yet. A test holds this to the
# agents' own files.
READ_BY_AGENTS = frozenset({Area.MAIL, Area.MAIL_WRITING})


def in_order(areas: Iterable[Area]) -> tuple[Area, ...]:
    """Areas once each, in the order of the list above."""
    named = set(areas)
    return tuple(area for area in Area if area in named)


class Note(_Model):
    """The part of an entry that is sealed: his words, and why, if he said."""

    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    why: str | None = Field(default=None, min_length=1, max_length=MAX_WHY_CHARS)


class Entry(_Model):
    """One thing the owner told his agents to keep in mind."""

    id: UUID
    kind: Kind
    areas: tuple[Area, ...] = Field(min_length=1, max_length=len(Area))
    # None if what is sealed did not open: the entry is there and cannot be read.
    note: Note | None
    created_at: datetime

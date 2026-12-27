"""The words the trainer takes with no model (docs/TRAINER.md).

A message that is one of these words, and nothing else, is acted on by code alone. They
are part of the list of core/messaging/inbound.py, which sends them here.
"""

from enum import StrEnum


class Word(StrEnum):
    HELP = "help"
    TODAY = "today"
    PROFILE = "profile"
    PLAN = "plan"
    PROGRESS = "progress"
    UNDO = "undo"
    YES = "yes"
    NO = "no"


# As a message is compared: no case, no accents, no mark at its end.
WORDS: dict[str, Word] = {
    "entrenador": Word.HELP,
    "trainer": Word.HELP,
    "entreno": Word.HELP,
    "hoy": Word.TODAY,
    "today": Word.TODAY,
    "perfil": Word.PROFILE,
    "profile": Word.PROFILE,
    "plan": Word.PLAN,
    "rutina": Word.PLAN,
    "progreso": Word.PROGRESS,
    "progress": Word.PROGRESS,
    "deshacer": Word.UNDO,
    "undo": Word.UNDO,
    "si": Word.YES,
    "yes": Word.YES,
    "no": Word.NO,
}

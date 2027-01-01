"""What is said to the owner about his brain, in Spanish (docs/BRAIN.md).

The sentences here are the system's own and the same every time. The entries shown
between them are his: each is one line he typed himself, which passed the rules
(rules.py) before it was kept. No model writes any of it.
"""

import textwrap
from collections.abc import Sequence

from core.brain.models import READ_BY_AGENTS, Area, Entry, Kind
from core.messaging.models import MAX_LINE_CHARS, MAX_REPLY_LINES

KINDS: dict[Kind, str] = {Kind.ABOUT: "sobre ti", Kind.PREFERENCE: "preferencia"}
AREAS: dict[Area, str] = {
    Area.MAIL: "correo",
    Area.MAIL_WRITING: "redacción de correos",
    Area.FACTS: "curiosidades",
    Area.JOBS: "empleo",
    Area.TASKS: "tareas",
}

OFF = (
    "El cerebro no está activado en este espacio.",
    "Se activa en brain.yaml, en tu configuración privada.",
)
NO_KEY = ("El cerebro necesita la clave de este espacio, y el worker no la tiene.",)
EMPTY = (
    "Tu cerebro está vacío.",
    "Se guarda desde tu terminal. Por ejemplo:",
    'af brain add preference "Respuestas cortas, sin emojis" --area mail_writing',
)
# Said for as long as it is true: which areas an agent is given today. A line for any
# other area is kept and shown, and nothing reads it yet.
READ_TODAY = (
    "Hoy lo leen los agentes de: "
    + ", ".join(AREAS[area] for area in Area if area in READ_BY_AGENTS)
    + ". Lo de las demás áreas se guarda y aún no se lee."
)
TERMINAL = "af brain"
# In the place of a line that did not open with the keys the worker holds.
SEALED = "[no se puede abrir con la clave de este espacio]"


def _count(entries: int) -> str:
    return "1 anotación" if entries == 1 else f"{entries} anotaciones"


def entry_lines(number: int, entry: Entry) -> list[str]:
    """One entry as a message carries it: its number, his line, and what it is for."""
    areas = ", ".join(AREAS[area] for area in entry.areas)
    text = SEALED if entry.note is None else entry.note.text
    whole = f"{number}. {text} ({KINDS[entry.kind]}; {areas})"
    return textwrap.wrap(whole, MAX_LINE_CHARS, break_long_words=False)


def shown_lines(entries: Sequence[Entry]) -> tuple[str, ...]:
    """His brain as one message: how many entries there are and as many of the latest
    as fit, each under the number `af brain` gives it. The entries come oldest first."""
    if not entries:
        return (*EMPTY, READ_TODAY)
    # A first line, and at the end the one about the rest and the one about its use.
    room = MAX_REPLY_LINES - 3
    shown: list[list[str]] = []
    for number in range(len(entries), 0, -1):
        lines = entry_lines(number, entries[number - 1])
        if len(lines) > room:
            break
        shown.insert(0, lines)
        room -= len(lines)
    left = len(entries) - len(shown)
    rest = ()
    if left:
        before = "La anterior" if left == 1 else f"Las {left} anteriores"
        rest = (f"{before}, en tu terminal: {TERMINAL}",)
    body = tuple(line for lines in shown for line in lines)
    return (f"Tu cerebro: {_count(len(entries))}.", *body, *rest, READ_TODAY)

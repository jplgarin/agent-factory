"""The passages of a page that speak of a fact.

A page is long, and what the checker reads has to be short. Which part it is shown is
decided here, by code, by counting words and figures: no model chooses, so none can choose
the line that suits it, and what is shown is the page's own text, uncut within a line.
"""

import re
from collections.abc import Sequence

from core.facts.models import MAX_QUOTE_CHARS
from core.facts.sources import numbers_in, numbers_not_in
from core.untrusted import strip_unseen

_END = re.compile(r"(?<=[.!?])[\"')\]\u201d\u2019]*\s+|\n+")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MARKS = re.compile(r"[*_`#|]+")
_WORD = re.compile(r"[^\W\d_]{4,}")
# Words are compared by their first letters, so that `erupted` is found in `eruption`.
_STEM = 5
# A line that holds less than this much of a sentence's words does not speak of it.
_ENOUGH = 0.34
# How much of a page is looked at. The search is asked for less than this.
_MAX_PAGE_CHARS = 60_000


def _stems(text: str) -> frozenset[str]:
    return frozenset(word[:_STEM] for word in _WORD.findall(text.casefold()))


def one_line(text: str) -> str:
    seen = "".join(c if c.isprintable() else " " for c in strip_unseen(text))
    return " ".join(seen.split())


def _lines(page: str) -> list[str]:
    """The sentences of a page, none longer than a passage may be."""
    lines: list[str] = []
    for piece in _END.split(_LINK.sub(r"\1", page[:_MAX_PAGE_CHARS])):
        line = one_line(_MARKS.sub(" ", piece))
        while len(line) > MAX_QUOTE_CHARS:
            at = line.rfind(" ", 1, MAX_QUOTE_CHARS)
            at = MAX_QUOTE_CHARS if at < 1 else at
            lines.append(line[:at])
            line = line[at:].strip()
        if line:
            lines.append(line)
    return lines


def _best(lines: Sequence[str], statement: str) -> str | None:
    """The shortest run of lines that holds the most of a sentence, and the line before it
    if there is room, which is often where the page names what it speaks of."""
    wanted = _stems(statement)
    figures = len(numbers_in(statement))
    if not wanted:
        return None
    best: tuple[float, int, int] | None = None
    found: tuple[int, int] | None = None
    for start in range(len(lines)):
        end, text = start, ""
        while end < len(lines) and len(text) + len(lines[end]) < MAX_QUOTE_CHARS:
            text = f"{text} {lines[end]}".strip()
            end += 1
            words = len(wanted & _stems(text)) / len(wanted)
            if words < _ENOUGH:
                continue
            held = 1 - numbers_not_in(statement, text) / figures if figures else 0
            score = (words + held, -len(text), -start)
            if best is None or score > best:
                best, found = score, (start, end)
    if found is None:
        return None
    start, end = found
    if start and len(" ".join(lines[start - 1 : end])) <= MAX_QUOTE_CHARS:
        start -= 1
    return " ".join(lines[start:end])


def excerpts(page: str, statements: Sequence[str]) -> tuple[str, ...]:
    """What a page says of each of a fact's sentences, in their order. A passage that
    speaks of two is there once, and a page that speaks of none gives nothing."""
    lines = _lines(page)
    kept: list[str] = []
    for statement in statements:
        passage = _best(lines, statement)
        if passage is not None and not any(passage in one for one in kept):
            kept.append(passage)
    return tuple(kept)

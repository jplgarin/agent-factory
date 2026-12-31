"""What a line must be before the brain keeps it (docs/BRAIN.md).

Code decides, and every refusal is one of a fixed list. The line is the owner's, so
these are not a defence against him. They keep out what he may paste without meaning
to: an address a model could be led to, a character nobody sees, a key or a number that
must never sit in what an agent is told.

The check for secrets knows a few shapes and no more. A password written as a plain
word passes it. It is a net, not a promise.
"""

import re
import unicodedata
from collections.abc import Collection
from enum import StrEnum

from core.brain.models import MAX_TEXT_CHARS, MAX_WHY_CHARS, TOLD_ABOUT_HIM, Area, Kind


class Problem(StrEnum):
    """Why a line is not kept."""

    EMPTY = "empty"
    TOO_LONG = "too_long"
    SEVERAL_LINES = "several_lines"
    # A character that takes no room on the screen, or changes how the rest is shown.
    HIDDEN = "hidden"
    LINK = "link"
    KEY_OR_NUMBER = "key_or_number"
    WHY_TOO_LONG = "why_too_long"
    NO_AREA = "no_area"
    # A fact about him, for an area whose agents are told only his name.
    NOT_TOLD_ABOUT_HIM = "not_told_about_him"


_SPACES = re.compile(r"[ \t]+")
_LINE_ENDS = ("\n", "\r", "\v", "\f", "\x85", "\u2028", "\u2029")
_LINK = re.compile(r"[a-z][a-z0-9+.\-]*://|\bwww\.", re.IGNORECASE)
# How the keys of a few services begin. What follows the beginning is the key.
_KEY = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:sk-|ghp_|gho_|ghs_|ghu_|github_pat_|xox[abp]-|AKIA|AIza)[A-Za-z0-9_\-]{8,}"
    r"|-----BEGIN"
)
# A long run with no space or hyphen in it that mixes letters and digits is nobody's
# sentence.
_TOKEN = re.compile(r"[A-Za-z0-9_+/=]{24,}")
# The numbers of the card networks begin with 2 to 6. A phone number written out with
# its country in front begins with 0, and is as long as a card.
_CARD = re.compile(r"(?<!\d)[2-6][ \-]?(?:\d[ \-]?){11,17}\d(?!\d)")
_IBAN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}")
_IBAN_LENGTHS = range(15, 35)


def tidy(text: str) -> str:
    """A line as it is kept: composed characters, one plain space between words and none
    at either end. Nothing else is changed, and a line that needs more is refused."""
    spaced = "".join(" " if unicodedata.category(c) == "Zs" else c for c in text)
    return _SPACES.sub(" ", unicodedata.normalize("NFC", spaced)).strip()


def _passes_luhn(digits: str) -> bool:
    total = 0
    for place, digit in enumerate(reversed(digits)):
        value = int(digit)
        if place % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _is_iban(compact: str) -> bool:
    moved = compact[4:] + compact[:4]
    return int("".join(str(int(c, 36)) for c in moved)) % 97 == 1


def _holds_iban(text: str) -> bool:
    for found in _IBAN.finditer(text):
        compact = found.group().replace(" ", "")
        # The words after an account number may be capitals too, so every length an
        # account number can have is tried.
        if any(_is_iban(compact[:n]) for n in _IBAN_LENGTHS if n <= len(compact)):
            return True
    return False


def looks_secret(text: str) -> bool:
    """Whether a line holds one of the shapes of a key, a card or an account number."""
    if _KEY.search(text):
        return True
    for token in _TOKEN.findall(text):
        if any(c.isdigit() for c in token) and any(c.isalpha() for c in token):
            return True
    for found in _CARD.finditer(text):
        digits = re.sub(r"\D", "", found.group())
        if _passes_luhn(digits):
            return True
    return _holds_iban(text)


def _line_problems(text: str) -> list[Problem]:
    if any(end in text for end in _LINE_ENDS):
        return [Problem.SEVERAL_LINES]
    found: list[Problem] = []
    if not text.isprintable():
        found.append(Problem.HIDDEN)
    if _LINK.search(text):
        found.append(Problem.LINK)
    if looks_secret(text):
        found.append(Problem.KEY_OR_NUMBER)
    return found


def problems(
    *, kind: Kind, areas: Collection[Area], text: str, why: str | None
) -> tuple[Problem, ...]:
    """Everything that keeps a line out of the brain, in a fixed order. None means it
    may be kept as it is. The text and the reason are judged as `tidy` leaves them."""
    found: list[Problem] = []
    if not text:
        found.append(Problem.EMPTY)
    elif len(text) > MAX_TEXT_CHARS:
        found.append(Problem.TOO_LONG)
    if why is not None and len(why) > MAX_WHY_CHARS:
        found.append(Problem.WHY_TOO_LONG)
    for line in (text, why or ""):
        found += [problem for problem in _line_problems(line) if problem not in found]
    if not areas:
        found.append(Problem.NO_AREA)
    elif kind is Kind.ABOUT and not TOLD_ABOUT_HIM.issuperset(areas):
        found.append(Problem.NOT_TOLD_ABOUT_HIM)
    return tuple(found)

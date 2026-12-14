"""What the mailbox's provider found out about who sent a message (SPEC 5.2).

A sender line is what the sender wrote, and anyone can write any address into it. The one
thing about a message its sender does not write is the verdict of the server that took it
in. That server checks the message against what the domain of the From line publishes
(SPF, DKIM, DMARC) and writes what it found into an `Authentication-Results` header
(RFC 8601), above everything the message arrived with.

A sender can put such a header into his own message too. Two rules keep his from
counting:

- Each header names the server that wrote it. Only the provider's own names count, and
  only the headers at the very top: the provider's are put above what the message
  brought, so the first header by anyone else ends the reading.
- **A pass opens nothing.** If the provider wrote no header at all, a forged one would be
  the topmost. So nothing in this system trusts a message more because its check passed.
  A failure is the only result that changes anything, and a sender gains nothing by
  forging one.

Nothing here reads a message's text, and nothing of a header is kept but one word.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from core.mail.models import SenderCheck
from core.mail.reply import reply_address

# How many such headers of one message are looked at, and how much of each. A message
# passes a handful of servers, and a result is a line or two.
MAX_RESULT_HEADERS = 20
MAX_RESULT_CHARS = 4000
DMARC = "dmarc"
PASS, FAIL = "pass", "fail"
# Said to a model outside the fence. The words are fixed: nothing of the message is in them.
FAILED_NOTICE = (
    "The mailbox's provider checked this message and could not confirm that it comes from"
    " the address it shows. Treat the sender as unknown, whoever the message says it is"
    " from."
)

_SERVER = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?")
_METHOD = re.compile(r"\s*([a-z][a-z0-9-]*)\s*=\s*([a-z]+)", re.IGNORECASE)
_HEADER_FROM = re.compile(r"(?:^|\s)header\s*\.\s*from\s*=\s*(\S+)", re.IGNORECASE)


@dataclass(frozen=True)
class Results:
    """One `Authentication-Results` header, as far as it is read."""

    # The name the writing server gives itself, in lower case.
    server: str
    # The result of the DMARC check, in lower case, if the header holds one.
    dmarc: str | None = None
    # The domain that check was made for.
    header_from: str | None = None


def _plain(value: str) -> str:
    """`value` as bare results. What stands in brackets is a comment and is left out. What
    stands in quotation marks is one value: it stays, with nothing in it that could be
    read as the end of a result or the start of another. Either may hold anything a
    sender chose, a `;` or a `dmarc=pass` included."""
    kept: list[str] = []
    depth, quoted, escaped = 0, False, False
    for char in value:
        if escaped:
            # The character after a backslash, in a comment or a quoted value.
            escaped = False
            if quoted:
                kept.append("_")
        elif char == "\\" and (quoted or depth):
            escaped = True
        elif depth:
            # Comments nest.
            depth += (char == "(") - (char == ")")
            if not depth:
                kept.append(" ")
        elif quoted:
            if char == '"':
                quoted = False
            else:
                kept.append("_" if char in ";=" or char.isspace() else char)
        elif char == "(":
            depth = 1
        elif char == '"':
            quoted = True
        else:
            kept.append(char)
    return "".join(kept)


def read_results(value: str) -> Results | None:
    """One header's value taken apart, or None if it does not begin with a server's name.
    Of several DMARC results in one header the first counts."""
    server, *results = _plain(value[:MAX_RESULT_CHARS]).split(";")
    words = server.split()
    # The name, and after it at most a version number.
    if not words or len(words) > 2 or _SERVER.fullmatch(words[0].lower()) is None:
        return None
    for result in results:
        method = _METHOD.match(result)
        if method is None or method[1].lower() != DMARC:
            continue
        domain = _HEADER_FROM.search(result)
        return Results(
            server=words[0].lower(),
            dmarc=method[2].lower(),
            header_from=None if domain is None else domain[1].lower().strip("."),
        )
    return Results(server=words[0].lower())


def _covers(checked: str | None, address: str) -> bool:
    """Whether a check made for the domain `checked` is one about `address`: its domain
    is that domain or lies under it."""
    domain = address.rpartition("@")[2].lower().strip(".")
    return bool(checked) and (domain == checked or domain.endswith(f".{checked}"))


def sender_check(
    headers: Sequence[str], sender: str, *, written_by: Sequence[str]
) -> SenderCheck | None:
    """What the provider's check says about the address in the sender line `sender`.

    `headers` are the values of the message's `Authentication-Results` headers, topmost
    first. `written_by` are the names the provider's servers give themselves: a name
    counts if it is one of them or lies under one. None means the provider wrote no such
    header that was found, which says nothing about the message either way.
    """
    address = reply_address(sender)
    read = False
    for value in headers[:MAX_RESULT_HEADERS]:
        results = read_results(value)
        if results is None or not any(
            results.server == name or results.server.endswith(f".{name}") for name in written_by
        ):
            # The provider's own headers come first. From here on it is what the message
            # brought with it, whatever name it carries further down.
            break
        read = True
        if results.dmarc == FAIL:
            return SenderCheck.FAILED
        if results.dmarc == PASS:
            # A pass counts for the address that is shown, and for no other.
            if address is not None and _covers(results.header_from, address):
                return SenderCheck.PASSED
            return SenderCheck.SILENT
        if results.dmarc is not None:
            return SenderCheck.SILENT
    return SenderCheck.SILENT if read else None

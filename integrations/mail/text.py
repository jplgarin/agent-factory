"""Text out of a message's headers, made fit to keep. The same for every provider."""

import re


def cut(text: str, limit: int) -> str:
    """Text out of a message, made storable and cut to `limit`. A sender can put anything
    into a header: a NUL character, which the database does not take, or half of a
    character pair, which cannot be written as UTF-8. One such header must not stop the
    sync of the whole mailbox."""
    storable = text.encode("utf-8", errors="replace").decode("utf-8").replace("\x00", "")
    return storable if len(storable) <= limit else storable[:limit]


# The end of a sender line, where the address is: an opening bracket and what follows it.
MAX_ADDRESS_PART_CHARS = 400
# The characters that mean something in a sender line besides being part of a name.
_NAME_SYNTAX = re.compile(r'["(),;<>\\]')


def cut_sender(text: str, limit: int) -> str:
    """A sender line made storable and cut to `limit`, from the middle. The address of
    a sender line comes last, after a name that is as long as the sender likes. Cut at
    its end, a line with a very long name would be kept as a name without an address:
    whoever is shown it later could no longer be told who the message came from."""
    storable = cut(text, len(text))
    if len(storable) <= limit:
        return storable
    opening = storable.rfind("<")
    address = storable[opening:] if opening >= 0 else ""
    if not address or len(address) > min(MAX_ADDRESS_PART_CHARS, limit - 1):
        return storable[:limit]
    # What is kept of the name is a name and nothing else: a quote or a bracket that the
    # cut left open would make the whole line unreadable as a sender.
    name = _NAME_SYNTAX.sub(" ", storable[: limit - len(address) - 1])
    return name.rstrip() + " " + address


def split_addresses(value: str) -> list[str]:
    """Split a To or Cc header at the commas that are not inside a quoted name."""
    parts, current, quoted = list[str](), list[str](), False
    for char in value:
        if char == '"':
            quoted = not quoted
        if char == "," and not quoted:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]

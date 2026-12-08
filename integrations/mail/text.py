"""Text out of a message's headers, made fit to keep. The same for every provider."""


def cut(text: str, limit: int) -> str:
    """Text out of a message, made storable and cut to `limit`. A sender can put anything
    into a header: a NUL character, which the database does not take, or half of a
    character pair, which cannot be written as UTF-8. One such header must not stop the
    sync of the whole mailbox."""
    storable = text.encode("utf-8", errors="replace").decode("utf-8").replace("\x00", "")
    return storable if len(storable) <= limit else storable[:limit]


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

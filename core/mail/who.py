"""Who wrote, in the few words that may leave the owner's machine (docs/MESSAGING.md).

A message to the owner passes through somebody else's servers and arrives as his own
assistant's words. So what a sender wrote does not go in it as it was written. The site he
wrote from is worked out from the real address and says more than any name. The name is
what he chose to be called, so only its letters are kept, and few of them: no number to
ring, no address to open. A name that holds another address is a disguise and is dropped.
"""

import unicodedata
from dataclasses import dataclass

from core.facts.sources import site_of
from core.mail.sender import sender_of

MAX_NAME_CHARS = 30
MAX_SITE_CHARS = 60
_KEPT = " &'-"


@dataclass(frozen=True, slots=True)
class Who:
    # What the sender calls itself, in letters. Empty if it says nothing the site does not.
    name: str = ""
    # The site the address belongs to. Empty if the line holds no address that can be read.
    site: str = ""


def _name(text: str) -> str:
    composed = unicodedata.normalize("NFC", text)
    letters = "".join(c if c.isalpha() or c in _KEPT else " " for c in composed)
    kept = (word for word in letters.split() if word == "&" or any(c.isalpha() for c in word))
    words = " ".join(kept).strip(" &")
    if len(words) <= MAX_NAME_CHARS:
        return words
    # Cut between words, unless the first alone is too long.
    cut = words[: MAX_NAME_CHARS + 1].rpartition(" ")[0].rstrip(" &")
    return cut or words[:MAX_NAME_CHARS]


def who_wrote(line: str) -> Who:
    """The sender of a line as the mailbox gave it."""
    sender = sender_of(line)
    if sender.address is None:
        return Who()
    host = sender.address.rpartition("@")[2].casefold()
    site = (site_of(f"https://{host}/") or host)[:MAX_SITE_CHARS]
    name = "" if sender.names_another else _name(sender.name)
    if "".join(name.casefold().split()) == site.partition(".")[0]:
        name = ""
    return Who(name=name, site=site)

"""What the tests ask of a fence around untrusted text (core.untrusted)."""

import re

_OPENING = re.compile(r'\A<untrusted_data source="[^"\n]*" id="([0-9a-f]{32})">\n')
_CLOSING = re.compile(r'\n</untrusted_data id="([0-9a-f]{32})">\Z')


def closed(fenced: str) -> bool:
    """Whether `fenced` is one fence from its first character to its last: it opens with
    a tag that carries an id and ends with the closing tag of the same id."""
    opening, closing = _OPENING.search(fenced), _CLOSING.search(fenced)
    return opening is not None and closing is not None and opening[1] == closing[1]


def inside(fenced: str) -> str:
    """The text between the two tags of a fence."""
    assert closed(fenced), fenced[:200]
    return fenced.split("\n", 1)[1].rsplit("\n", 1)[0]

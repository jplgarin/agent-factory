"""Who is calling the gateway (PLAN G10, ADR 0007).

The gateway is reachable only over the private network, and that is not authorization: every
request must carry the bearer token of a space, and it then acts in that space and no other.
There is one token per space and no token for both.
"""

import hashlib
import hmac
from collections.abc import Mapping

from pydantic import SecretStr

from core.domain.space import Space

MIN_TOKEN_CHARS = 32


class TokenError(Exception):
    """The configured tokens cannot tell the spaces apart safely."""


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class TokenAuth:
    def __init__(self, tokens: Mapping[Space, SecretStr]) -> None:
        if set(tokens) != set(Space):
            raise TokenError("every space needs its own token")
        values = [token.get_secret_value() for token in tokens.values()]
        if any(len(value) < MIN_TOKEN_CHARS for value in values):
            raise TokenError(f"a token has at least {MIN_TOKEN_CHARS} characters")
        if len(set(values)) != len(values):
            raise TokenError("two spaces cannot share a token")
        # Only digests are kept, and digests are what is compared: equal length, whatever
        # the caller sent.
        self._digests = {
            space: _digest(token.get_secret_value()) for space, token in tokens.items()
        }

    def space_of(self, authorization: str | None) -> Space | None:
        """The space whose token the `Authorization` header carries, or None."""
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        given = _digest(token)
        found: Space | None = None
        # Every token is compared, in constant time, so the answer takes as long whichever
        # space it is, or none.
        for space, digest in self._digests.items():
            if hmac.compare_digest(given, digest):
                found = space
        return found

"""The interface every model provider implements, and a scripted fake for tests (SPEC 6)."""

import re
from collections.abc import Iterable
from typing import Protocol

from core.llm.models import LLMRequest, LLMResponse

_DETAIL = re.compile(r"[a-z0-9_ ]{1,120}")


class LLMError(Exception):
    """A model call that did not produce a response.

    `kind` is a short machine-readable label. `retryable` tells the caller whether the same
    request may succeed later. `detail` may add identifiers the provider reported, such as an
    HTTP status and an error code. Neither field ever holds prompt or response text: a
    `detail` that is not made of lowercase identifiers is dropped.
    """

    def __init__(self, kind: str, *, retryable: bool, detail: str | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.retryable = retryable
        self.detail = detail if detail is not None and _DETAIL.fullmatch(detail) else None


class LLMProvider(Protocol):
    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Send one request and return the model's reply. Raises `LLMError`."""
        ...


class FakeLLMProvider:
    """Replies with a fixed script, in order, and records every request it received."""

    def __init__(self, script: Iterable[LLMResponse | LLMError]) -> None:
        self._script = list(script)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if not self._script:
            raise AssertionError("the fake model was called more often than its script allows")
        reply = self._script.pop(0)
        if isinstance(reply, LLMError):
            raise reply
        return reply

    @property
    def remaining(self) -> int:
        return len(self._script)

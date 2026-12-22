"""The interface a channel to the owner is reached through.

One method, and two kinds of failure told apart, because they are acted on differently:
a provider that refused the message will refuse it again, and one that could not be
reached might take it in a minute.

What a channel is given is a `Brief` and where it goes. How a brief becomes words is the
channel's own, since a message written freely and the holes of an approved template are
not the same shape ([render.py](render.py)).

No agent is given a tool that reaches this. It is called by the worker's own code, from a
schedule the owner set, and by nothing else.
"""

from typing import Protocol

from core.messaging.models import Brief


class ChannelError(Exception):
    """A message could not be carried. Never holds the token or the message."""


class ChannelRefusedError(ChannelError):
    """The provider took the request and would not carry it: the destination is unknown,
    the owner never wrote to the bot first, the token is not accepted, the template was
    not approved. Trying the same message again changes nothing."""


class ChannelUnreachableError(ChannelError):
    """The provider could not be reached, or answered that it is busy. The same message
    may well go through later."""


class Channel(Protocol):
    """What a channel to the owner can do."""

    async def send(self, brief: Brief, *, to: str) -> str:
        """Carry the brief to the owner and give back the provider's id for it.

        Raises `ChannelRefusedError` when the provider will not carry it, and
        `ChannelUnreachableError` when it could not be reached.
        """
        ...

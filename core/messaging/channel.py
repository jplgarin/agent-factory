"""The interface a channel to the owner is reached through.

One method, and three kinds of failure told apart, because they are acted on
differently: a provider that refused the message will refuse it again, one that could
not be reached might take it in a minute, and one that was asked and never answered may
have carried it already, so asking again could say it twice.

What a channel is given is a `Brief` or a `Fact` and where it goes. How it becomes words is
the channel's own, since a message written freely and the holes of an approved template are
not the same shape ([render.py](render.py)).

No agent is given a tool that reaches this. It is called by the worker's own code, from a
schedule the owner set or to answer what he wrote himself, and by nothing else.
"""

from collections.abc import Sequence
from typing import Protocol

from core.messaging.inbound import Incoming
from core.messaging.models import Message


class ChannelError(Exception):
    """A message could not be carried. Never holds the token or the message."""


class ChannelRefusedError(ChannelError):
    """The provider took the request and would not carry it: the destination is unknown,
    the owner never wrote to the bot first, the token is not accepted, the template was
    not approved. Trying the same message again changes nothing."""


class ChannelUnreachableError(ChannelError):
    """The provider could not be reached, or answered that it is busy. Nothing was
    carried, and the same message may well go through later."""


class ChannelUnknownError(ChannelError):
    """The message left for the provider and what became of it is not known: no answer
    came back, or the answer could not be read. It may have arrived.

    This is told apart from `ChannelUnreachableError` because of what each allows. A
    message that never left can be tried again. One that may have arrived cannot, without
    the risk of saying it twice."""


class Listener(Protocol):
    """What a channel that can be written to gives back
    ([docs/CONVERSATION.md](../../docs/CONVERSATION.md)).

    It asks and is never called: the request goes out from this machine and waits there
    for something to arrive, so nothing has to be open to the internet to be written to.
    """

    async def receive(self, *, after: int | None, wait_s: int) -> Sequence[Incoming]:
        """What arrived after the message numbered `after`, waiting up to `wait_s` seconds
        for something if nothing has. Asking with `after` tells the provider that
        everything up to it was taken, so it is not given again.

        Raises `ChannelRefusedError` when asking again will change nothing until somebody
        puts something right, and `ChannelUnreachableError` when it may work in a minute.
        """
        ...


class Channel(Protocol):
    """What a channel to the owner can do."""

    async def send(self, message: Message, *, to: str) -> str:
        """Carry the message to the owner and give back the provider's id for it.

        Raises `ChannelRefusedError` when the provider will not carry it,
        `ChannelUnreachableError` when it could not be reached, and `ChannelUnknownError`
        when it was asked and what it did is not known.
        """
        ...

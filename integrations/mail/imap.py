"""A mailbox on an IMAP server, as a `MailProvider` (SPEC 1, ADR 0006). iCloud Mail is the
first to use it.

IMAP has no record of changes that every server keeps. The copy is therefore kept up to
date by passes over the window: the listing says which flags each message carries, and
only a message that is new or flagged differently is fetched.

Nothing here changes the mailbox. A folder is opened with EXAMINE, which is read-only, a
header is read with BODY.PEEK, which does not mark the message as read, and no command
that stores, copies, moves, appends or expunges is ever sent.

`imapclient` blocks, so every exchange with the server runs in a thread (ADR 0006).
Nothing here logs or raises message content, a folder name or the password.
"""

import asyncio
import email
import email.policy
import hashlib
import re
import socket
import ssl
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Literal

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError, LoginError
from imapclient.imapclient import SocketTimeout

from core.mail.models import (
    MAX_HEADER_CHARS,
    MAX_LABELS,
    MAX_RECIPIENTS,
    MAX_SUBJECT_CHARS,
    Changes,
    Listing,
    MessageMeta,
)
from core.mail.provider import (
    MailCredentialRefusedError,
    MailUnavailableError,
    PageExpiredError,
)
from integrations.mail.text import cut, split_addresses

IMAPS_PORT = 993
CONNECT_TIMEOUT_S = 10.0
# One answer of the server. A page of flags or one message's header is small.
READ_TIMEOUT_S = 30.0
LOGOUT_TIMEOUT_S = 5.0
# Messages of one page of a listing. Their flags come in one answer.
LIST_PAGE_SIZE = 100
HEADER_FIELDS = "BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT MESSAGE-ID)]"
MESSAGE_ITEMS = ("FLAGS", "INTERNALDATE", "RFC822.SIZE", HEADER_FIELDS)
INBOX = "INBOX"
INBOX_KEY = "inbox"
SENT_MARK = b"\\sent"
SEEN = "\\Seen"
# Set by the server for one session. It says nothing about the message.
RECENT = "\\recent"
MAX_FLAG_CHARS = 100
MAX_CAPABILITIES = 100
MAX_FOLDERS_SHOWN = 50
MAX_FOLDER_CHARS = 100
STAMP_CHARS = 32
# RFC 5530. A LOGIN refused with one of these is the server's trouble, not the password's.
PASSING_REFUSALS = frozenset({"UNAVAILABLE", "INUSE", "SERVERBUG"})
_RESPONSE_CODE = re.compile(r"\[([A-Z][A-Z-]{1,30})\]")
_FLAG = re.compile(rf"[\x21-\x7e]{{1,{MAX_FLAG_CHARS}}}")
_CAPABILITY = re.compile(r"[A-Z0-9][A-Z0-9=+._-]{0,59}")
_SENT_KEY = r"sent-[0-9a-f]{8}"
_MESSAGE = re.compile(
    rf"(?P<key>{INBOX_KEY}|{_SENT_KEY})\.(?P<validity>\d{{1,10}})\.(?P<uid>\d{{1,10}})"
)
_PAGE = re.compile(rf"(?P<key>{INBOX_KEY}|{_SENT_KEY}):(?P<below>\d{{0,10}})")


@dataclass(frozen=True)
class ImapServer:
    host: str
    port: int = IMAPS_PORT


# Apple's support page "iCloud Mail server settings for other email client apps", read on
# 2026-12-08: this host, SSL required, port 993.
ICLOUD = ImapServer("imap.mail.me.com")


@dataclass(frozen=True)
class ImapAccount:
    server: ImapServer
    login: str
    password: str = field(repr=False)
    # The folder that holds sent mail, for a server that does not mark one as such.
    sent_folder: str | None = None


@dataclass(frozen=True)
class ServerFacts:
    """What a server says about itself and the mailbox after a login."""

    # In the server's own words, such as `UIDPLUS`. A fixed vocabulary, safe to show.
    capabilities: tuple[str, ...]
    # How the folder of sent mail was found: marked by the server, named in the
    # configuration, or not at all.
    sent: Literal["marked", "named", "missing"]
    # The folders there are, given only when the one for sent mail is missing, so that
    # the owner can name it.
    folders: tuple[str, ...] = ()


Connect = Callable[[ImapAccount], Any]


def connect_tls(account: ImapAccount) -> Any:
    """A connection that is encrypted from its first byte, with the server's certificate
    checked. There is no other way in: nothing here can be told to connect in the clear."""
    return IMAPClient(
        account.server.host,
        port=account.server.port,
        ssl=True,
        ssl_context=ssl.create_default_context(),
        # The library takes this pair of limits, though its annotation says a number.
        timeout=SocketTimeout(connect=CONNECT_TIMEOUT_S, read=READ_TIMEOUT_S),  # pyright: ignore[reportArgumentType]
    )


def sent_key(folder: str) -> str:
    """How the folder of sent mail is named in a message's ID. It changes when another
    folder is taken for sent mail, so that two folders' numbers are never mixed up."""
    return f"sent-{hashlib.sha256(folder.encode()).hexdigest()[:8]}"


def flag_names(flags: Sequence[Any]) -> tuple[str, ...]:
    """A message's flags as text, in a fixed order. A flag that is not plain text is left
    out: a keyword is whatever some mail program once wrote."""
    names: set[str] = set()
    for flag in flags:
        name = flag.decode("ascii", errors="replace") if isinstance(flag, bytes) else str(flag)
        if _FLAG.fullmatch(name) and name.lower() != RECENT:
            names.add(name)
    return tuple(sorted(names)[:MAX_LABELS])


def stamp_of(flags: Sequence[str]) -> str:
    """One short word for a message's flags. A message on an IMAP server never changes
    apart from them, so equal stamps mean an unchanged message."""
    return hashlib.sha256("\n".join(flags).encode()).hexdigest()[:STAMP_CHARS]


def _header(message: Any, plain: Any, name: str) -> str:
    """One header as text, with encoded words decoded. The first of a repeated one."""
    try:
        value = message.get(name)
    except Exception:
        # The standard library's newer parser reads what a stranger wrote, and has failed
        # on odd headers before. Its older one takes anything, and decodes nothing.
        value = plain.get(name)
    return "" if value is None else " ".join(str(value).split())


def _recipients(message: Any, plain: Any) -> list[str]:
    found: list[str] = []
    for name in ("to", "cc"):
        try:
            header = message.get(name)
            found += [str(address) for address in getattr(header, "addresses", ())]
        except Exception:
            # As above. The header is split at its commas, the plain way.
            found += split_addresses(_header(message, plain, name))
    return found


def parse_headers(raw: bytes) -> tuple[str | None, str, tuple[str, ...], str]:
    """The Message-ID, the sender, the recipients and the subject out of a header block.
    Everything is cut to the lengths the model allows: a header is as long as its sender
    made it."""
    message = email.message_from_bytes(raw, policy=email.policy.default)
    plain = email.message_from_bytes(raw)
    recipients = _recipients(message, plain)[:MAX_RECIPIENTS]
    return (
        cut(_header(message, plain, "message-id"), MAX_HEADER_CHARS) or None,
        cut(_header(message, plain, "from"), MAX_HEADER_CHARS),
        tuple(cut(recipient, MAX_HEADER_CHARS) for recipient in recipients),
        cut(_header(message, plain, "subject"), MAX_SUBJECT_CHARS),
    )


def _refusal_code(text: str) -> str | None:
    found = _RESPONSE_CODE.search(text)
    return found.group(1) if found else None


@contextmanager
def _talking(what: str) -> Iterator[None]:
    """Turn whatever goes wrong in an exchange with the server into the provider's own
    error, with a fixed word for it. What the library's error says is dropped: it can
    quote the server's answer, and that can quote a message."""
    try:
        yield
    except (OSError, IMAPClientError):
        raise MailUnavailableError(what) from None


class ImapSession:
    """One connection to the server, opened when first needed. It blocks, and one thread
    at a time uses it."""

    def __init__(self, account: ImapAccount, connect: Connect = connect_tls) -> None:
        self._account = account
        self._connect = connect
        self._busy = threading.Lock()
        self._client: Any = None
        self._logged_in = False
        self._closed = False
        self._sent: str | None = None
        self._facts: ServerFacts | None = None
        # The folder that is open, by its key, and its UIDVALIDITY.
        self._open_folder: tuple[str, int] | None = None
        self._windows: dict[tuple[str, date], list[int]] = {}

    def __repr__(self) -> str:
        return f"ImapSession({self._account.server.host})"

    # Opening and closing

    def _login(self, client: Any) -> None:
        try:
            client.login(self._account.login, self._account.password)
        except LoginError as error:
            # The library wraps whatever went wrong during the login. What it wrapped
            # tells a refusal by the server from a connection that broke.
            origin = error.__context__
            said = origin.args[0] if isinstance(origin, IMAPClientError) and origin.args else None
            if isinstance(origin, IMAPClientAbortError) or not isinstance(said, bytes):
                # No answer, or one the server gives to a command it did not understand.
                raise MailUnavailableError("no login") from None
            code = _refusal_code(said.decode("ascii", errors="replace"))
            if code in PASSING_REFUSALS:
                # The server says the trouble is its own.
                raise MailUnavailableError(code) from None
            # The server says no to this name and password. Without a code that says
            # otherwise it is taken at its word: trying again and again can get the
            # account locked.
            raise MailCredentialRefusedError(code or "login refused") from None

    def _find_sent(self, client: Any) -> tuple[ServerFacts, str | None]:
        folders = client.list_folders()
        names = [str(name) for _, _, name in folders]
        marked = [
            str(name)
            for flags, _, name in folders
            if any(isinstance(flag, bytes) and flag.lower() == SENT_MARK for flag in flags)
        ]
        capabilities = tuple(
            name
            for name in (c.decode("ascii", errors="replace") for c in client.capabilities())
            if _CAPABILITY.fullmatch(name)
        )[:MAX_CAPABILITIES]
        wanted = self._account.sent_folder
        if wanted is not None and wanted in names:
            # What the owner wrote down counts for more than the server's mark.
            return ServerFacts(capabilities, "named"), wanted
        if marked:
            return ServerFacts(capabilities, "marked"), marked[0]
        shown = tuple(cut(name, MAX_FOLDER_CHARS) for name in names[:MAX_FOLDERS_SHOWN])
        return ServerFacts(capabilities, "missing", shown), None

    def _drop(self) -> None:
        client, self._client = self._client, None
        self._logged_in = False
        if client is not None:
            with suppress(OSError, IMAPClientError):
                client.shutdown()

    def _opened(self) -> Any:
        """The connection, logged in. Called with `_busy` held."""
        if self._closed:
            raise MailUnavailableError("closed")
        if self._client is None:
            with _talking("no connection"):
                self._client = self._connect(self._account)
            # Times as the server gives them, with their offset.
            self._client.normalise_times = False
            if self._closed:
                # Closed while the connection was being made. It is not left open.
                self._drop()
                raise MailUnavailableError("closed")
        if not self._logged_in:
            try:
                with _talking("no answer"):
                    self._login(self._client)
                    self._facts, self._sent = self._find_sent(self._client)
            except BaseException:
                self._drop()
                raise
            self._logged_in = True
        return self._client

    def facts(self) -> ServerFacts:
        """Log in, if that has not happened yet, and say what the server answered."""
        with self._busy:
            self._opened()
            if self._facts is None:  # pragma: no cover - set whenever a login succeeded
                raise MailUnavailableError("no answer")
            return self._facts

    def close(self) -> None:
        """Log out. If an exchange is still under way, because the run it belongs to was
        cut off, the connection is cut instead, which ends that exchange."""
        self._closed = True
        if not self._busy.acquire(blocking=False):
            client = self._client
            if client is not None:
                with suppress(OSError):
                    client.socket().shutdown(socket.SHUT_RDWR)
            return
        try:
            client, self._client = self._client, None
            if client is None:
                return
            try:
                client.socket().settimeout(LOGOUT_TIMEOUT_S)
                client.logout()
            except (OSError, IMAPClientError):
                with suppress(OSError, IMAPClientError):
                    client.shutdown()
        finally:
            self._busy.release()

    # Reading

    def _keys(self) -> tuple[str, str]:
        self._opened()
        if self._sent is None:
            raise MailUnavailableError("no sent folder")
        return INBOX_KEY, sent_key(self._sent)

    def _examine(self, key: str) -> int:
        """Open a folder read-only, if it is not the one that is open, and return its
        UIDVALIDITY."""
        if self._open_folder is not None and self._open_folder[0] == key:
            return self._open_folder[1]
        name = INBOX if key == INBOX_KEY else self._sent
        with _talking("no answer"):
            answer = self._client.select_folder(name, readonly=True)
        validity = answer.get(b"UIDVALIDITY")
        if not isinstance(validity, int) or validity < 0:
            raise MailUnavailableError("no UIDVALIDITY")
        self._open_folder = (key, validity)
        return validity

    def cursor(self) -> str:
        """Both folders' UIDVALIDITY in one word. While it stays the same, a UID means
        the message it meant before."""
        with self._busy:
            inbox, sent = self._keys()
            # Sent mail first: the listing that follows begins with the inbox.
            sent_validity = self._examine(sent)
            return f"{inbox}.{self._examine(inbox)};{sent}.{sent_validity}"

    def listing(self, since: date, page: str | None, size: int) -> Listing:
        """A page of the messages since a day, newest first: the inbox, then sent mail.
        Each comes with a stamp of its flags."""
        with self._busy:
            inbox, sent = self._keys()
            key, below = inbox, None
            if page is not None:
                found = _PAGE.fullmatch(page)
                if found is None or found.group("key") not in (inbox, sent):
                    # Not a page of this listing: another folder holds sent mail now.
                    raise PageExpiredError("not a page of this mailbox")
                key = found.group("key")
                below = int(found.group("below")) if found.group("below") else None
            validity = self._examine(key)
            if (key, since) not in self._windows:
                # Asked once per connection. RFC 3501: SINCE goes by the day a message
                # arrived, so the window is counted in whole days.
                with _talking("no answer"):
                    uids = self._client.search(["SINCE", since])
                self._windows[(key, since)] = sorted((int(uid) for uid in uids), reverse=True)
            rest = [uid for uid in self._windows[(key, since)] if below is None or uid < below]
            chunk = rest[:size]
            flags: dict[int, tuple[str, ...]] = {}
            if chunk:
                with _talking("no answer"):
                    answer = self._client.fetch(chunk, ["FLAGS"])
                flags = {
                    int(uid): flag_names(item.get(b"FLAGS", ()))
                    for uid, item in answer.items()
                    if isinstance(item, dict)
                }
            # A message that went away between the two answers is left out.
            present = [uid for uid in chunk if uid in flags]
            if len(rest) > len(chunk):
                next_page = f"{key}:{chunk[-1]}"
            else:
                next_page = f"{sent}:" if key == inbox else None
            return Listing(
                ids=tuple(f"{key}.{validity}.{uid}" for uid in present),
                stamps=tuple(stamp_of(flags[uid]) for uid in present),
                next_page=next_page,
            )

    def message(self, provider_id: str) -> MessageMeta | None:
        """One message without its body, or None if it is no longer there."""
        found = _MESSAGE.fullmatch(provider_id)
        if found is None:
            return None
        key, validity, uid = found.group("key"), int(found["validity"]), int(found["uid"])
        with self._busy:
            if key not in self._keys() or self._examine(key) != validity:
                # A name from before the folder was numbered anew, or of another folder.
                return None
            with _talking("no answer"):
                answer = self._client.fetch([uid], list(MESSAGE_ITEMS))
            item = answer.get(uid)
            if not isinstance(item, dict):
                return None
            try:
                return _message(key, validity, uid, item)
            except (KeyError, ValueError, TypeError):
                raise MailUnavailableError("a message that cannot be read") from None


def _message(key: str, validity: int, uid: int, item: dict[bytes, Any]) -> MessageMeta:
    raw = next(
        (value for name, value in item.items() if name.upper().startswith(b"BODY[HEADER.FIELDS")),
        None,
    )
    received = item[b"INTERNALDATE"]
    if not isinstance(raw, bytes) or not isinstance(received, datetime):
        raise TypeError("not a message")
    if received.tzinfo is None:
        received = received.replace(tzinfo=UTC)
    flags = flag_names(item.get(b"FLAGS", ()))
    message_id, sender, recipients, subject = parse_headers(raw)
    return MessageMeta(
        provider_id=f"{key}.{validity}.{uid}",
        message_id=message_id,
        sender=sender,
        recipients=recipients,
        subject=subject,
        # A snippet would take reading the body, which this part does not do.
        snippet="",
        received_at=received.astimezone(UTC),
        labels=flags,
        in_inbox=key == INBOX_KEY,
        in_sent=key != INBOX_KEY,
        unread=SEEN not in flags,
        size_bytes=int(item[b"RFC822.SIZE"]),
        stamp=stamp_of(flags),
    )


class ImapProvider:
    """Implements `MailProvider` over one `ImapSession`. Close it when the run is over."""

    # IMAP itself has no record of changes. The extensions that add one are not on
    # every server.
    follows_changes = False

    def __init__(self, session: ImapSession, *, page_size: int = LIST_PAGE_SIZE) -> None:
        self._session = session
        self._page_size = page_size

    async def close(self) -> None:
        # Not given up when the caller is: a connection must not stay open because a
        # run was cut off.
        await asyncio.shield(asyncio.to_thread(self._session.close))

    async def facts(self) -> ServerFacts:
        return await asyncio.to_thread(self._session.facts)

    async def current_cursor(self) -> str:
        return await asyncio.to_thread(self._session.cursor)

    async def list_recent(self, *, since: datetime, page: str | None) -> Listing:
        day = since.astimezone(UTC).date()
        return await asyncio.to_thread(self._session.listing, day, page, self._page_size)

    async def fetch(self, provider_id: str) -> MessageMeta | None:
        return await asyncio.to_thread(self._session.message, provider_id)

    async def changes(self, *, cursor: str, page: str | None) -> Changes:
        raise MailUnavailableError("no record of changes")

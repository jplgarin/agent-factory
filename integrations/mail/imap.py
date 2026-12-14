"""A mailbox on an IMAP server, as a `MailProvider` (SPEC 1, ADR 0006). iCloud Mail is the
first to use it.

There are two ways to keep the copy up to date, and the server decides which. A server
with CONDSTORE (RFC 7162) keeps a number for every change, and the sync follows that
record: it asks what changed since the number it stopped at. A server without it is kept
up to date by passes over the window: the listing says which flags each message carries,
and only a message that is new or flagged differently is fetched.

Nothing here changes the mailbox. A folder is opened with EXAMINE, which is read-only, a
header is read with BODY.PEEK, which does not mark the message as read, and no command
that stores, copies, moves, appends or expunges is ever sent. What changes a message is in
`integrations/mail/imap_changes.py`, and neither the sync nor a tool that reads uses it.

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
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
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
    MessageContent,
    MessageMeta,
)
from core.mail.provider import (
    CursorExpiredError,
    MailCredentialRefusedError,
    MailUnavailableError,
    PageExpiredError,
)
from core.mail.sender_check import MAX_RESULT_CHARS, MAX_RESULT_HEADERS, sender_check
from integrations.mail.content import compose, leaves_of_raw
from integrations.mail.text import cut, cut_sender, split_addresses

IMAPS_PORT = 993
CONNECT_TIMEOUT_S = 10.0
# One answer of the server. A page of flags or one message's header is small.
READ_TIMEOUT_S = 30.0
LOGOUT_TIMEOUT_S = 5.0
# Messages of one page of a listing. Their flags come in one answer.
LIST_PAGE_SIZE = 100
# Changed messages of one page of what changed. Each is then fetched.
CHANGES_PAGE_SIZE = 50
# What is asked about a folder to follow its changes. HIGHESTMODSEQ is CONDSTORE's.
STATUS_ITEMS = ("UIDVALIDITY", "UIDNEXT", "MESSAGES", "HIGHESTMODSEQ")
CONDSTORE = b"CONDSTORE"
# RFC 7162 asks a server with CONDSTORE to take command lines of 8192 octets.
MAX_UID_SET_CHARS = 4000
RESULTS_HEADER = "Authentication-Results"
HEADER_FIELDS = "BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT MESSAGE-ID AUTHENTICATION-RESULTS)]"
# How much of a message is read to find its text. The text comes before the files in
# nearly every message, and a file is never needed.
BODY_BYTES = 262_144
MESSAGE_ITEMS = ("FLAGS", "INTERNALDATE", "RFC822.SIZE", HEADER_FIELDS)
INBOX = "INBOX"
INBOX_KEY = "inbox"
# Between the parts of a folder's name, for a server that does not say what it uses.
DEFAULT_SEPARATOR = "/"
SENT_MARK = b"\\sent"
# How a server marks the folder its drafts are kept in (RFC 6154).
DRAFTS_MARK = b"\\drafts"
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
_CHANGES_PAGE = re.compile(rf"(?P<key>{INBOX_KEY}|{_SENT_KEY}):(?P<above>\d{{0,10}})")
_FOLLOWED = re.compile(
    rf"(?P<key>{INBOX_KEY}|{_SENT_KEY})\.(?P<validity>\d{{1,10}})\.(?P<modseq>\d{{1,20}})"
    r"\.(?P<uidnext>\d{1,10})\.(?P<exists>\d{1,10})"
)


@dataclass(frozen=True)
class ImapServer:
    host: str
    port: int = IMAPS_PORT
    # The names the provider's receiving servers sign what they found out about a sender
    # with (core.mail.sender_check). A name counts if it is one of these or lies under
    # one. Empty: this provider's results are not read.
    results_written_by: tuple[str, ...] = ()


# Apple's support page "iCloud Mail server settings for other email client apps", read on
# 2026-12-08: this host, SSL required, port 993.
# The name under which iCloud writes its results is NOT from a page of Apple's: its
# postmaster page says that it checks SPF, DKIM and DMARC and not how it reports them.
# Headers of delivered iCloud mail carry names under icloud.com, such as
# dmarc.icloud.com. If that is not so for a mailbox, its messages get no verdict, which
# changes nothing about them, and `af mailboxes` shows that none was read.
ICLOUD = ImapServer("imap.mail.me.com", results_written_by=("icloud.com",))


@dataclass(frozen=True)
class ImapAccount:
    server: ImapServer
    login: str
    password: str = field(repr=False)
    # The folder that holds sent mail, for a server that does not mark one as such.
    sent_folder: str | None = None
    # The folder a draft is put into, for a server that does not mark one as such.
    drafts_folder: str | None = None


@dataclass(frozen=True)
class ServerFacts:
    """What a server says about itself and the mailbox after a login."""

    # In the server's own words, such as `UIDPLUS`. A fixed vocabulary, safe to show.
    capabilities: tuple[str, ...]
    # How the folder of sent mail was found: marked by the server, named in the
    # configuration, or not at all.
    sent: Literal["marked", "named", "missing"]
    # The folders there are, given only when the one for sent mail or the one for drafts
    # is missing, so that the owner can name it.
    folders: tuple[str, ...] = ()
    # The server keeps a record of changes for both folders, which the sync can follow.
    follows: bool = False
    # How the folder for drafts was found, in the same three words.
    drafts: Literal["marked", "named", "missing"] = "missing"


@dataclass(frozen=True)
class FolderStatus:
    """Where a folder stands, for a server that numbers every change (RFC 7162)."""

    validity: int
    # The number of the last change. Everything that changes gets a higher one.
    modseq: int
    uidnext: int
    exists: int


@dataclass(frozen=True)
class _Plan:
    """The part of what changed that one call looks at."""

    key: str
    # Report the changed messages with a UID above this one.
    above: int | None
    # Where the folder stood at the cursor.
    old: FolderStatus
    # The folder to go on with after this one.
    then: str | None


# What the copy of the mailbox holds now: the IDs of its messages that are not gone.
Known = Callable[[], Awaitable[Collection[str]]]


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
        cut_sender(_header(message, plain, "from"), MAX_HEADER_CHARS),
        tuple(cut(recipient, MAX_HEADER_CHARS) for recipient in recipients),
        cut(_header(message, plain, "subject"), MAX_SUBJECT_CHARS),
    )


def parse_results(raw: bytes) -> tuple[str, ...]:
    """What the servers on a message's way wrote about its sender, out of a header
    block: the value of every `Authentication-Results` header, topmost first. Read the
    plain way: these are servers' words with nothing in them to decode, and the order
    they stand in is what says which of them is the provider's."""
    found = email.message_from_bytes(raw).get_all(RESULTS_HEADER) or []
    return tuple(
        " ".join(str(value).split())[:MAX_RESULT_CHARS] for value in found[:MAX_RESULT_HEADERS]
    )


def followed_cursor(statuses: dict[str, FolderStatus]) -> str:
    """Where both folders stand, in one word that fits a cursor."""
    return ";".join(
        f"{key}.{at.validity}.{at.modseq}.{at.uidnext}.{at.exists}" for key, at in statuses.items()
    )


def parse_followed(cursor: str) -> dict[str, FolderStatus] | None:
    """The reverse of `followed_cursor`, or None for any other word, such as the cursor of
    a mailbox that was kept up to date by passes."""
    statuses: dict[str, FolderStatus] = {}
    for part in cursor.split(";"):
        found = _FOLLOWED.fullmatch(part)
        if found is None:
            return None
        statuses[found["key"]] = FolderStatus(
            int(found["validity"]),
            int(found["modseq"]),
            int(found["uidnext"]),
            int(found["exists"]),
        )
    return statuses


def uid_sets(uids: Sequence[int]) -> Iterator[str]:
    """Sorted UIDs as IMAP sets such as `3:9,12`, each short enough for one command."""
    parts: list[str] = []
    length, start, last = 0, None, None
    for uid in [*uids, None]:
        if uid is not None and last is not None and uid == last + 1:
            last = uid
            continue
        if start is not None and last is not None:
            part = str(start) if start == last else f"{start}:{last}"
            if parts and length + len(part) + 1 > MAX_UID_SET_CHARS:
                yield ",".join(parts)
                parts, length = [], 0
            parts.append(part)
            length += len(part) + 1
        start = last = uid
    if parts:
        yield ",".join(parts)


def id_parts(provider_id: str) -> tuple[str, int, int] | None:
    """What a message's ID names: the key of its folder, the folder's UIDVALIDITY and the
    message's UID. None for something that is not an ID of a message here."""
    found = _MESSAGE.fullmatch(provider_id)
    if found is None:
        return None
    return found.group("key"), int(found["validity"]), int(found["uid"])


def _refusal_code(text: str) -> str | None:
    found = _RESPONSE_CODE.search(text)
    return found.group(1) if found else None


@contextmanager
def talking(what: str) -> Iterator[None]:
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
        # The folders there are, by their names without regard to case, and what the
        # server puts between the parts of a folder's name. Known after a login.
        self._folders: dict[str, str] = {}
        self._separator = DEFAULT_SEPARATOR
        # The folder the server marks as the one for drafts, if it marks one.
        self._drafts: str | None = None
        self._facts: ServerFacts | None = None
        # Where both folders stood at the login, if the server numbers every change.
        self._statuses: dict[str, FolderStatus] | None = None
        # The server announced a record of changes and then refused to be asked for it.
        self.gave_up_following = False
        # The folder that is open, by its key, with its UIDVALIDITY and how many
        # messages it held when it was opened.
        self._open_folder: tuple[str, int, int] | None = None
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
        self._folders = {name.casefold(): name for name in names}
        self._separator = next(
            (
                separator.decode("ascii", errors="replace")
                for _, separator, _ in folders
                if isinstance(separator, bytes) and len(separator) == 1
            ),
            DEFAULT_SEPARATOR,
        )
        marked = [
            str(name)
            for flags, _, name in folders
            if any(isinstance(flag, bytes) and flag.lower() == SENT_MARK for flag in flags)
        ]
        marked_for_drafts = [
            str(name)
            for flags, _, name in folders
            if any(isinstance(flag, bytes) and flag.lower() == DRAFTS_MARK for flag in flags)
        ]
        capabilities = tuple(
            name
            for name in (c.decode("ascii", errors="replace") for c in client.capabilities())
            if _CAPABILITY.fullmatch(name)
        )[:MAX_CAPABILITIES]
        # What the owner wrote down counts for more than the server's mark, for either
        # folder. A name the server does not have is no folder: none is made.
        wanted = self._account.sent_folder
        sent, how = (
            (wanted, "named")
            if wanted is not None and wanted in names
            else (marked[0], "marked")
            if marked
            else (None, "missing")
        )
        wanted = self._account.drafts_folder
        self._drafts, drafts = (
            (wanted, "named")
            if wanted is not None and wanted in names
            else (marked_for_drafts[0], "marked")
            if marked_for_drafts
            else (None, "missing")
        )
        if self._drafts is not None and self._drafts in (sent, INBOX):
            # A reply nobody sent, among the mail that is copied as sent or received.
            self._drafts, drafts = None, "missing"
        shown = (
            tuple(cut(name, MAX_FOLDER_CHARS) for name in names[:MAX_FOLDERS_SHOWN])
            if "missing" in (how, drafts)
            else ()
        )
        return ServerFacts(capabilities, how, shown, drafts=drafts), sent

    def _read_statuses(self, client: Any) -> dict[str, FolderStatus] | None:
        """Where both folders stand, or None if the server keeps no record of changes
        that could be followed. Then the mailbox is kept up to date by passes."""
        if self._sent is None or CONDSTORE not in client.capabilities():
            return None
        statuses: dict[str, FolderStatus] = {}
        for key, name in ((INBOX_KEY, INBOX), (sent_key(self._sent), self._sent)):
            try:
                answer = client.folder_status(name, STATUS_ITEMS)
            except IMAPClientAbortError:
                raise
            except IMAPClientError:
                # It announces the record and does not answer for it. The passes need
                # nothing of it.
                return None
            numbers = [answer.get(item.encode()) for item in STATUS_ITEMS]
            if not all(isinstance(number, int) and number >= 0 for number in numbers):
                return None
            validity, uidnext, exists, modseq = numbers
            if modseq == 0:
                # RFC 7162: this folder has no numbers for its changes.
                return None
            statuses[key] = FolderStatus(validity, modseq, uidnext, exists)
        return statuses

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
            with talking("no connection"):
                self._client = self._connect(self._account)
            # Times as the server gives them, with their offset.
            self._client.normalise_times = False
            if self._closed:
                # Closed while the connection was being made. It is not left open.
                self._drop()
                raise MailUnavailableError("closed")
        if not self._logged_in:
            try:
                with talking("no answer"):
                    self._login(self._client)
                    facts, self._sent = self._find_sent(self._client)
                    self._statuses = self._read_statuses(self._client)
                    self._facts = replace(facts, follows=self._statuses is not None)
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

    def _open(self, key: str) -> tuple[str, int, int]:
        """Open a folder read-only, if it is not the one that is open. Returns its key,
        its UIDVALIDITY and how many messages it held when it was opened."""
        if self._open_folder is not None and self._open_folder[0] == key:
            return self._open_folder
        name = INBOX if key == INBOX_KEY else self._sent
        with talking("no answer"):
            answer = self._client.select_folder(name, readonly=True)
        validity, exists = answer.get(b"UIDVALIDITY"), answer.get(b"EXISTS")
        if not isinstance(validity, int) or validity < 0:
            raise MailUnavailableError("no UIDVALIDITY")
        self._open_folder = (key, validity, exists if isinstance(exists, int) else 0)
        return self._open_folder

    def _examine(self, key: str) -> int:
        """The UIDVALIDITY of a folder, which is opened for it if it is not open."""
        return self._open(key)[1]

    @property
    def follows(self) -> bool:
        """Whether the server keeps a record of changes for both folders that can be
        followed. Known once the connection is open."""
        return self._statuses is not None and not self.gave_up_following

    def cursor(self, following: bool) -> str:
        """Where the mailbox stands, in one word. For a mailbox whose changes are followed:
        each folder's UIDVALIDITY and the number of its last change, as they were at the
        login. Otherwise both folders' UIDVALIDITY: while it stays the same, a UID means
        the message it meant before."""
        with self._busy:
            inbox, sent = self._keys()
            if following and self._statuses is not None:
                return followed_cursor(self._statuses)
            # Sent mail first: the listing that follows begins with the inbox.
            sent_validity = self._examine(sent)
            return f"{inbox}.{self._examine(inbox)};{sent}.{sent_validity}"

    def plan(self, cursor: str, page: str | None) -> tuple[str, _Plan | None]:
        """What a call for the changes since `cursor` has to look at, and the cursor to
        store once all of it is reported. No plan: nothing has changed at all, which costs
        no command beyond the ones of the login."""
        with self._busy:
            keys = self._keys()
            now, old = self._statuses, parse_followed(cursor)
            if now is None or self.gave_up_following:
                raise CursorExpiredError("no record of changes")
            if old is None or tuple(old) != keys:
                # The cursor of a mailbox kept up to date by passes, or of a time when
                # another folder held sent mail. Everything is looked at once more.
                raise CursorExpiredError("not a cursor of this record")
            target, start, above = now, None, None
            if page is not None:
                where, _, goal = page.partition("|")
                found, then = _CHANGES_PAGE.fullmatch(where), parse_followed(goal)
                if found is None or then is None or tuple(then) != keys:
                    raise PageExpiredError("not a page of these changes")
                target, start = then, found["key"]
                above = int(found["above"]) if found["above"] else None
            if any(at[key].validity != old[key].validity for at in (now, target) for key in keys):
                # RFC 3501: the folder was numbered anew, and no old UID means anything.
                raise CursorExpiredError("numbering changed")
            changed = [key for key in keys if target[key] != old[key]]
            if start is None:
                if not changed:
                    return followed_cursor(target), None
                start = changed[0]
            later = [key for key in changed if keys.index(key) > keys.index(start)]
            plan = _Plan(start, above, old[start], later[0] if later else None)
            return followed_cursor(target), plan

    def changed(self, plan: _Plan, target: str, known: Collection[str], size: int) -> Changes:
        """A page of what changed in one folder since the cursor: messages that are new,
        kept messages whose flags changed, and kept messages that are no longer there."""
        with self._busy:
            self._keys()
            # `exists` is how many it held when this connection opened it, moments ago.
            # A message that leaves after that is found by the next run: the cursor that
            # gets stored carries the count from the login, which is older still.
            _, validity, exists = self._open(plan.key)
            if validity != plan.old.validity:
                raise CursorExpiredError("numbering changed")
            try:
                # RFC 7162: every message whose number of change is this one or higher.
                # A message whose flags changed has one.
                found = self._client.search(f"MODSEQ {plan.old.modseq + 1}")
            except (OSError, IMAPClientAbortError):
                raise MailUnavailableError("no answer") from None
            except IMAPClientError:
                # The server announced a record of changes and refuses to be asked for
                # it. The mailbox is looked at in full, and kept up to date by passes.
                self.gave_up_following = True
                raise CursorExpiredError("no record of changes after all") from None
            touched = {int(uid) for uid in found}
            # What arrived is asked for by its UID, which every IMAP server answers. A
            # new message has a number of change too, but finding new mail is not left
            # to an extension. RFC 3501: `n:*` also names the last message when its UID
            # is below n, hence the comparison.
            with talking("no answer"):
                latest = self._client.search(f"UID {plan.old.uidnext}:*")
            new = sorted(uid for uid in map(int, latest) if uid >= plan.old.uidnext)
            kept = {
                int(known_id["uid"])
                for known_id in map(_MESSAGE.fullmatch, known)
                if known_id is not None
                and known_id["key"] == plan.key
                and int(known_id["validity"]) == validity
            }
            # An old message that was never copied is not copied because it was touched.
            changed = sorted(set(new) | (touched & kept))
            removed: list[int] = []
            # A message that left the folder got no number for it that a search would
            # find. That one did shows in the count: fewer than there were, plus the new.
            if plan.above is None and kept and plan.old.exists != exists - len(new):
                present: set[int] = set()
                for uid_set in uid_sets(sorted(kept)):
                    with talking("no answer"):
                        present.update(int(uid) for uid in self._client.search(f"UID {uid_set}"))
                removed = sorted(kept - present)
            rest = [uid for uid in changed if plan.above is None or uid > plan.above]
            chunk = rest[:size]
            if len(rest) > len(chunk):
                next_page = f"{plan.key}:{chunk[-1]}|{target}"
            else:
                next_page = f"{plan.then}:|{target}" if plan.then is not None else None
            return Changes(
                changed=tuple(f"{plan.key}.{validity}.{uid}" for uid in chunk),
                removed=tuple(f"{plan.key}.{validity}.{uid}" for uid in removed),
                next_page=next_page,
                cursor=target if next_page is None else None,
            )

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
                with talking("no answer"):
                    uids = self._client.search(["SINCE", since])
                self._windows[(key, since)] = sorted((int(uid) for uid in uids), reverse=True)
            rest = [uid for uid in self._windows[(key, since)] if below is None or uid < below]
            chunk = rest[:size]
            flags: dict[int, tuple[str, ...]] = {}
            if chunk:
                with talking("no answer"):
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
        named = id_parts(provider_id)
        if named is None:
            return None
        key, validity, uid = named
        with self._busy:
            if key not in self._keys() or self._examine(key) != validity:
                # A name from before the folder was numbered anew, or of another folder.
                return None
            with talking("no answer"):
                answer = self._client.fetch([uid], list(MESSAGE_ITEMS))
            item = answer.get(uid)
            if not isinstance(item, dict):
                return None
            try:
                return _message(key, validity, uid, item, self._account.server.results_written_by)
            except (KeyError, ValueError, TypeError):
                raise MailUnavailableError("a message that cannot be read") from None

    def content(self, provider_id: str) -> MessageContent | None:
        """What a message says, or None if it is no longer there. Its beginning is read
        with BODY.PEEK, which does not mark it as read."""
        named = id_parts(provider_id)
        if named is None:
            return None
        key, validity, uid = named
        with self._busy:
            if key not in self._keys() or self._examine(key) != validity:
                return None
            with talking("no answer"):
                answer = self._client.fetch([uid], [f"BODY.PEEK[]<0.{BODY_BYTES}>", "RFC822.SIZE"])
            item = answer.get(uid)
            if not isinstance(item, dict):
                return None
            try:
                return _content(item)
            except (ValueError, TypeError):
                raise MailUnavailableError("a message that cannot be read") from None


def _content(item: dict[bytes, Any]) -> MessageContent:
    raw = next((value for name, value in item.items() if name.upper().startswith(b"BODY[]")), None)
    if not isinstance(raw, bytes):
        raise TypeError("not a message")
    size = item.get(b"RFC822.SIZE")
    # Without a size, a full measure is taken for a message that goes on.
    whole = size <= len(raw) if isinstance(size, int) else len(raw) < BODY_BYTES
    return compose(leaves_of_raw(raw, cut_short=not whole), cut_short=not whole)


def _message(
    key: str, validity: int, uid: int, item: dict[bytes, Any], written_by: tuple[str, ...] = ()
) -> MessageMeta:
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
        sender_check=sender_check(parse_results(raw), sender, written_by=written_by),
    )


class ImapProvider:
    """Implements `MailProvider` over one `ImapSession`. Call `prepare` before handing it
    to a sync, and close it when the run is over."""

    # A folder can be numbered anew, and then every ID of its messages is a new one.
    ids_last = False

    def __init__(
        self,
        session: ImapSession,
        *,
        known: Known | None = None,
        page_size: int = LIST_PAGE_SIZE,
        changes_size: int = CHANGES_PAGE_SIZE,
    ) -> None:
        self._session = session
        self._known = known
        self._page_size = page_size
        self._changes_size = changes_size

    @property
    def follows_changes(self) -> bool:
        """Whether this mailbox is kept up to date by following the server's record of
        changes. It takes a server that keeps one, which is known after `prepare`, and a
        way to ask what the copy holds. Without either, by passes."""
        return self._known is not None and self._session.follows

    @property
    def gave_up_following(self) -> bool:
        return self._session.gave_up_following

    async def prepare(self) -> None:
        """Log in. After this, `follows_changes` says how the mailbox is kept up to date."""
        await asyncio.to_thread(self._session.facts)

    async def close(self) -> None:
        # Not given up when the caller is: a connection must not stay open because a
        # run was cut off.
        await asyncio.shield(asyncio.to_thread(self._session.close))

    async def facts(self) -> ServerFacts:
        return await asyncio.to_thread(self._session.facts)

    async def current_cursor(self) -> str:
        return await asyncio.to_thread(self._session.cursor, self.follows_changes)

    async def list_recent(self, *, since: datetime, page: str | None) -> Listing:
        day = since.astimezone(UTC).date()
        return await asyncio.to_thread(self._session.listing, day, page, self._page_size)

    async def fetch(self, provider_id: str) -> MessageMeta | None:
        return await asyncio.to_thread(self._session.message, provider_id)

    async def content(self, provider_id: str) -> MessageContent | None:
        return await asyncio.to_thread(self._session.content, provider_id)

    async def changes(self, *, cursor: str, page: str | None) -> Changes:
        if self._known is None:
            raise MailUnavailableError("no record of changes")
        target, plan = await asyncio.to_thread(self._session.plan, cursor, page)
        if plan is None:
            return Changes(cursor=target)
        # Asked only when something changed: what the copy holds decides which touched
        # messages matter, and which of them to look for when one has left.
        known = await self._known()
        return await asyncio.to_thread(
            self._session.changed, plan, target, known, self._changes_size
        )

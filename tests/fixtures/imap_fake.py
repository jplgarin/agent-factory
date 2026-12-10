"""An IMAP server on a local socket, for tests (ADR 0006). No test talks to a real one.

It speaks the part of IMAP4rev1 that reading a mailbox takes, the way RFC 3501 words it,
and writes down every command it is sent. A test can therefore say which commands a sync
uses, and that it never sends one that changes the mailbox.

It also speaks what changing one message takes: STORE, COPY with its confirmation and UID
EXPUNGE (RFC 4315), MOVE for a server that offers it (RFC 6851), CREATE and SUBSCRIBE. And
it does what EXPUNGE and CLOSE do to a folder opened for writing, which is to remove every
message marked for deletion: a test can show that nothing sends them by a message that is
still there. Everything in it is synthetic.
"""

import re
import socketserver
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Self, cast

from imapclient import IMAPClient
from imapclient.imapclient import SocketTimeout

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
LOGIN = "alex.example"
# Synthetic, in the shape of an app-specific password.
PASSWORD = "abcd-efgh-ijkl-mnop"
ADDRESS = "alex.example@example.org"
SENT = "Sent Messages"
# What Apple's server announces. Before a login: measured with `openssl s_client` on
# 2026-11-23 (docs/PLAN.md). After one: the first real `af mailbox check`, 2026-12-08
# (ADR 0006). It marks its folder of sent mail without announcing SPECIAL-USE.
BEFORE_LOGIN = (
    "XAPPLEPUSHSERVICE",
    "IMAP4",
    "IMAP4rev1",
    "SASL-IR",
    "AUTH=ATOKEN",
    "AUTH=PLAIN",
    "AUTH=ATOKEN2",
    "AUTH=XOAUTH2",
)
AFTER_LOGIN = (
    "XAPPLEPUSHSERVICE",
    "IMAP4",
    "IMAP4rev1",
    "CONDSTORE",
    "ENABLE",
    "QRESYNC",
    "QUOTA",
    "XAPPLELITERAL",
    "NAMESPACE",
    "UIDPLUS",
    "UNSELECT",
    "SORT",
    "ESEARCH",
    "ESORT",
    "CONTEXT=SORT",
    "WITHIN",
    "SASL-IR",
    "ID",
    "IDLE",
    "X-APPLE-REMOTE-LINKS",
    "LIST-STATUS",
)
WRONG_PASSWORD = "[AUTHENTICATIONFAILED] Authentication failed."
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# The commands that read. Anything else a test finds in `commands` changes something.
READING = frozenset(
    {"CAPABILITY", "LOGIN", "LIST", "STATUS", "EXAMINE", "UID SEARCH", "UID FETCH", "LOGOUT"}
)
# What changing one message may take besides. Nothing else is ever to be sent: not EXPUNGE
# or CLOSE, which remove whatever is marked for deletion, and not DELETE, RENAME or APPEND.
CHANGING = frozenset(
    {"SELECT", "UID STORE", "UID COPY", "UID EXPUNGE", "UID MOVE", "CREATE", "SUBSCRIBE"}
)
# What writing a draft takes besides reading: one message put into one folder.
DRAFTING = frozenset({"APPEND"})
DRAFTS = "Drafts"
DRAFT = "\\Draft"
DELETED = "\\Deleted"
# What Apple's server announces without the record of changes: a server that is kept up to
# date by passes.
WITHOUT_RECORD = tuple(name for name in AFTER_LOGIN if name not in ("CONDSTORE", "QRESYNC"))
STATUS_ITEMS = ("MESSAGES", "UIDNEXT", "UIDVALIDITY", "HIGHESTMODSEQ")

_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"|(\S+)')
_FETCH = re.compile(r"(?P<set>[0-9,:*]+) \((?P<items>.*)\)")
# RFC 3501: a part of the message, from an octet on and so many octets long.
_BODY = re.compile(r"BODY\.PEEK\[\]<(?P<start>\d+)\.(?P<length>\d+)>")
_STORE = re.compile(
    r"(?P<set>[0-9,:*]+) (?P<how>[+-]?)FLAGS(?P<silent>\.SILENT)? \((?P<flags>[^)]*)\)"
)
_FIELDS = re.compile(r"BODY\.PEEK\[HEADER\.FIELDS \((?P<names>[^)]*)\)\]")
# RFC 3501, APPEND: a folder, flags and a date if the client gives them, and how many
# bytes of message follow once the server has said to go on.
_APPEND = re.compile(
    r'(?P<folder>"(?:[^"\\]|\\.)*"|\S+)(?: \((?P<flags>[^)]*)\))?(?: "(?P<date>[^"]*)")?'
    r" \{(?P<size>\d+)\}"
)
_BY_HEADER = re.compile(r'HEADER (?P<name>[\w-]+) (?:"(?P<quoted>[^"]*)"|(?P<plain>\S+))')


def plain_connect(read_s: float = 5.0) -> Callable[[Any], Any]:
    """A way in without TLS, which only a test may use: the server is on this machine."""

    def connect(account: Any) -> Any:
        return IMAPClient(
            account.server.host,
            port=account.server.port,
            ssl=False,
            timeout=SocketTimeout(connect=2.0, read=read_s),  # pyright: ignore[reportArgumentType]
        )

    return connect


def imap_date(day: date) -> str:
    return f"{day.day:02d}-{MONTHS[day.month - 1]}-{day.year}"


def _words(text: str) -> list[str]:
    """The arguments of a command: atoms and quoted strings."""
    return [
        re.sub(r"\\(.)", r"\1", quoted) if atom == "" else atom
        for quoted, atom in _QUOTED.findall(text)
    ]


@dataclass
class FakeMessage:
    uid: int
    # The header as it stands in the message: (name, value as sent), in order.
    headers: list[tuple[str, bytes]]
    flags: set[str]
    internal: datetime
    size: int = 2048
    # The number of its last change (RFC 7162).
    modseq: int = 0
    # The whole message as it travelled, for the ones that were delivered with a body.
    raw: bytes | None = None


@dataclass
class FakeFolder:
    name: str
    # What LIST says about it, such as `\\Sent`.
    marks: tuple[str, ...] = ()
    uidvalidity: int = 7
    uidnext: int = 1
    messages: dict[int, FakeMessage] = field(default_factory=dict[int, FakeMessage])
    # The number of the last change in the folder. Every change takes the next one.
    modseq: int = 100

    def changed(self) -> int:
        self.modseq += 1
        return self.modseq


class _Connection(socketserver.StreamRequestHandler):
    def _send(self, *lines: str | bytes) -> None:
        # In one piece: sent line by line, each waits for the one before to be confirmed.
        self.wfile.write(
            b"".join((line.encode() if isinstance(line, str) else line) + b"\r\n" for line in lines)
        )
        self.wfile.flush()

    def handle(self) -> None:
        fake = cast("_Server", self.server).fake
        with fake.lock:
            fake.connections += 1
        self._send(fake.greeting)
        selected: FakeFolder | None = None
        # Whether the open folder was opened for writing.
        writable = False
        authenticated = False
        # RFC 7162: once a client has asked about numbers of change, the server says
        # them wherever it speaks of a message or a folder.
        numbered = False
        while True:
            try:
                raw = self.rfile.readline()
            except OSError:
                return
            if not raw:
                return
            tag, _, rest = raw.decode("utf-8", errors="replace").strip().partition(" ")
            verb, _, args = rest.partition(" ")
            verb = verb.upper()
            if verb == "UID":
                sub, _, args = args.partition(" ")
                verb = f"UID {sub.upper()}"
            with fake.lock:
                # The password is not written down, only that a login was tried.
                command = verb if verb == "LOGIN" else f"{verb} {args}".strip()
                fake.commands.append(command)
                # By the beginning of the command: "UID SEARCH" is every search, and
                # "UID SEARCH MODSEQ" only the ones for what changed.
                failing = next(
                    (answer for start, answer in fake.failing.items() if command.startswith(start)),
                    None,
                )
                drop, stall, bye = fake.drop_at == verb, fake.stall_at == verb, fake.bye_at == verb
            if bye:
                # The server ends the session itself, as it does when it has had enough.
                self._send("* BYE Too many connections", f"{tag} NO Session ended")
                return
            if drop:
                return
            if stall:
                fake.stopping.wait()
                return
            if failing is not None:
                self._send(f"{tag} {failing}")
                continue
            if verb == "CAPABILITY":
                with fake.lock:
                    known = fake.after_login if authenticated else fake.before_login
                self._send(f"* CAPABILITY {' '.join(known)}", f"{tag} OK CAPABILITY completed")
            elif verb == "LOGIN":
                with fake.lock:
                    fake.logins += 1
                    given = _words(args)
                    right = given == [fake.login, fake.password] and fake.login_refusal is None
                    refusal = fake.login_refusal or WRONG_PASSWORD
                    announce = " ".join(fake.after_login) if fake.announce_after_login else None
                if not right:
                    self._send(f"{tag} NO {refusal}")
                    continue
                authenticated = True
                code = f"[CAPABILITY {announce}] " if announce else ""
                self._send(f"{tag} OK {code}LOGIN completed")
            elif verb == "LOGOUT":
                self._send("* BYE Logging out", f"{tag} OK LOGOUT completed")
                return
            elif not authenticated:
                self._send(f"{tag} BAD Not authenticated")
            elif verb == "NOOP":
                self._send(f"{tag} OK NOOP completed")
            elif verb == "LIST":
                with fake.lock:
                    between = fake.separator
                    listed = [
                        f"* LIST ({' '.join(('\\HasNoChildren', *folder.marks))})"
                        f' "{between}" "{name}"'
                        for name, folder in fake.folders.items()
                    ]
                self._send(*listed, f"{tag} OK LIST completed")
            elif verb == "CREATE":
                name = (_words(args) or [""])[0]
                with fake.lock:
                    taken = not name or name.casefold() in {n.casefold() for n in fake.folders}
                    if not taken:
                        fake.folders[name] = FakeFolder(name, uidvalidity=20 + len(fake.folders))
                self._send(
                    f"{tag} NO [ALREADYEXISTS] Mailbox exists" if taken else f"{tag} OK CREATE"
                )
            elif verb == "APPEND":
                given = _APPEND.fullmatch(args)
                if given is None:
                    self._send(f"{tag} BAD Could not parse command")
                    continue
                self._send("+ Ready for literal data")
                message = self.rfile.read(int(given["size"]))
                self.rfile.readline()
                name = _words(given["folder"])[0]
                said = ""
                with fake.lock:
                    known = name in fake.folders
                    if known:
                        flags = tuple((given["flags"] or "").split())
                        uid = fake.deliver(name, raw=message, flags=flags, days_old=0)
                        if fake.confirms_appends:
                            said = f"[APPENDUID {fake.folders[name].uidvalidity} {uid}] "
                if known:
                    self._send(f"{tag} OK {said}APPEND completed")
                else:
                    self._send(f"{tag} NO [TRYCREATE] No such mailbox")
            elif verb == "SUBSCRIBE":
                name = (_words(args) or [""])[0]
                with fake.lock:
                    known = name in fake.folders
                    if known:
                        fake.subscribed.add(name)
                self._send(f"{tag} OK SUBSCRIBE" if known else f"{tag} NO No such mailbox")
            elif verb == "STATUS":
                with fake.lock:
                    status = self._status(fake, args)
                    numbered = numbered or (status is not None and "HIGHESTMODSEQ" in args)
                self._send(
                    *([status] if status else []), f"{tag} {'OK' if status else 'BAD'} STATUS"
                )
            elif verb in ("EXAMINE", "SELECT"):
                name = (_words(args) or [""])[0]
                with fake.lock:
                    selected = fake.folders.get(name)
                    says = numbered and selected is not None and fake.numbers_changes(name)
                    answer = None if selected is None else self._opened(selected, verb, says)
                    if answer is not None:
                        answer.extend(fake.said_on_opening)
                if answer is None:
                    self._send(f"{tag} NO [NONEXISTENT] No such mailbox")
                else:
                    writable = verb == "SELECT"
                    self._send(*answer, f"{tag} OK [{_ACCESS[verb]}] {verb} completed")
            elif selected is None:
                self._send(f"{tag} BAD No mailbox selected")
            elif verb == "UID SEARCH":
                with fake.lock:
                    found = self._search(selected, args)
                    numbered = numbered or (found is not None and args.startswith("MODSEQ"))
                if found is None:
                    self._send(f"{tag} BAD Could not parse command")
                else:
                    self._send(f"* SEARCH{found}", f"{tag} OK SEARCH completed")
            elif verb == "UID FETCH":
                with fake.lock:
                    says = numbered and fake.numbers_changes(selected.name)
                    fetched = self._fetch(selected, args, says)
                if fetched is None:
                    self._send(f"{tag} BAD Could not parse command")
                else:
                    self._send(*fetched, f"{tag} OK FETCH completed")
            elif verb == "UID STORE":
                with fake.lock:
                    stored = self._store(selected, args) if writable else None
                if stored is None:
                    self._send(f"{tag} NO Mailbox is read-only or the command is not understood")
                else:
                    self._send(*stored, f"{tag} OK STORE completed")
            elif verb in ("UID COPY", "UID MOVE"):
                with fake.lock:
                    offered = verb == "UID COPY" or "MOVE" in fake.after_login
                    moved = (
                        self._copy(fake, selected, args, verb == "UID MOVE") if offered else None
                    )
                if not offered or (verb == "UID MOVE" and not writable):
                    self._send(f"{tag} BAD Unknown command")
                elif moved is None:
                    self._send(f"{tag} NO [TRYCREATE] No such mailbox")
                else:
                    self._send(*moved[:-1], f"{tag} OK {moved[-1]}")
            elif verb == "UID EXPUNGE":
                with fake.lock:
                    numbered_uids = "UIDPLUS" in fake.after_login
                    gone = (
                        self._expunge(fake, selected, set(self._wanted(selected, args.strip())))
                        if numbered_uids and writable
                        else None
                    )
                if gone is None:
                    self._send(f"{tag} BAD Unknown command, or the mailbox is read-only")
                else:
                    self._send(*gone, f"{tag} OK EXPUNGE completed")
            elif verb in ("EXPUNGE", "CLOSE"):
                # What nothing here is ever to send. Both remove every message of the
                # folder that somebody marked for deletion.
                with fake.lock:
                    gone = self._expunge(fake, selected, set(selected.messages)) if writable else []
                if verb == "CLOSE":
                    selected, writable = None, False
                    self._send(f"{tag} OK CLOSE completed")
                else:
                    self._send(*gone, f"{tag} OK EXPUNGE completed")
            else:
                # APPEND, DELETE, RENAME, a STORE or a COPY without UID, and the rest: not
                # spoken here. A test that finds one in `commands` has found a mistake.
                self._send(f"{tag} BAD Unknown command")

    def _store(self, folder: FakeFolder, args: str) -> list[str] | None:
        """Change the flags of messages. Returns what the server says about each, which
        is nothing for a silent change, or None for a command it does not understand."""
        match = _STORE.fullmatch(args.strip())
        if match is None:
            return None
        flags, how = set(match["flags"].split()), match["how"]
        order = sorted(folder.messages)
        said: list[str] = []
        for uid in self._wanted(folder, match["set"]):
            found = folder.messages[uid]
            before = set(found.flags)
            found.flags = (
                found.flags | flags if how == "+" else found.flags - flags if how == "-" else flags
            )
            if found.flags != before:
                found.modseq = folder.changed()
            if match["silent"] is None:
                shown = " ".join(sorted(found.flags))
                said.append(f"* {order.index(uid) + 1} FETCH (UID {uid} FLAGS ({shown}))")
        return said

    def _copy(
        self, fake: "FakeImap", folder: FakeFolder, args: str, move: bool
    ) -> list[str] | None:
        """Copy messages into another folder, and for a move take them out of this one.
        Returns the lines of the answer, the last of them for the tagged one, or None if
        there is no such folder."""
        words = _words(args)
        target = fake.folders.get(words[1]) if len(words) == 2 else None
        if target is None:
            return None
        pairs: list[tuple[int, int]] = []
        for uid in self._wanted(folder, words[0]):
            found = folder.messages[uid]
            copy = FakeMessage(
                target.uidnext,
                list(found.headers),
                set(found.flags),
                found.internal,
                found.size,
                target.changed(),
                found.raw,
            )
            target.messages[copy.uid] = copy
            target.uidnext += 1
            pairs.append((uid, copy.uid))
        word = "MOVE" if move else "COPY"
        if not pairs or not fake.confirms_copies or "UIDPLUS" not in fake.after_login:
            # RFC 4315: no confirmation when nothing was copied.
            return [f"{word} completed"]
        source = fake.copy_names if fake.copy_names is not None else pairs[0][0]
        code = f"[COPYUID {target.uidvalidity} {source} {pairs[0][1]}]"
        if not move:
            return [f"{code} COPY completed"]
        # RFC 6851: the confirmation first, then each message as it leaves.
        gone = self._expunge(fake, folder, {uid for uid, _ in pairs}, marked_only=False)
        return [f"* OK {code} Moved", *gone, "MOVE completed"]

    @staticmethod
    def _expunge(
        fake: "FakeImap", folder: FakeFolder, uids: set[int], *, marked_only: bool = True
    ) -> list[str]:
        """Remove messages for good and say so, each by the place it had at that moment."""
        said: list[str] = []
        for uid in sorted(uids & set(folder.messages), reverse=True):
            if marked_only and DELETED not in folder.messages[uid].flags:
                continue
            said.append(f"* {sorted(folder.messages).index(uid) + 1} EXPUNGE")
            del folder.messages[uid]
            if fake.removal_is_numbered:
                folder.changed()
        return said

    @staticmethod
    def _opened(folder: FakeFolder, verb: str, numbered: bool) -> list[str]:
        keepable = "()" if verb == "EXAMINE" else "(\\Answered \\Flagged \\Deleted \\Seen \\*)"
        answer = [
            f"* {len(folder.messages)} EXISTS",
            "* 0 RECENT",
            "* FLAGS (\\Answered \\Flagged \\Deleted \\Seen \\Draft)",
            f"* OK [PERMANENTFLAGS {keepable}] Flags permitted",
            f"* OK [UIDVALIDITY {folder.uidvalidity}] UIDs valid",
            f"* OK [UIDNEXT {folder.uidnext}] Predicted next UID",
        ]
        if numbered:
            answer.append(f"* OK [HIGHESTMODSEQ {folder.modseq}] Highest")
        return answer

    @staticmethod
    def _status(fake: "FakeImap", args: str) -> str | None:
        """The answer to STATUS, or None for one that cannot be given."""
        match = re.fullmatch(r'"?(?P<name>[^"]+?)"? \((?P<items>[A-Z ]+)\)', args.strip())
        folder = fake.folders.get(match["name"]) if match else None
        if match is None or folder is None:
            return None
        asked = match["items"].split()
        if not set(asked) <= set(STATUS_ITEMS):
            return None
        if "HIGHESTMODSEQ" in asked and not fake.numbers_changes(folder.name, asking=True):
            return None
        values = {
            "MESSAGES": len(folder.messages),
            "UIDNEXT": folder.uidnext,
            "UIDVALIDITY": folder.uidvalidity,
            # RFC 7162: 0 for a folder that has no numbers for its changes.
            "HIGHESTMODSEQ": folder.modseq if fake.numbers_changes(folder.name) else 0,
        }
        return f'* STATUS "{folder.name}" ({" ".join(f"{item} {values[item]}" for item in asked)})'

    def _search(self, folder: FakeFolder, args: str) -> str | None:
        """The UIDs a search finds, as the rest of its answer, or None for one that this
        server does not understand."""
        fake = cast("_Server", self.server).fake
        text = args.strip()
        by_change = re.fullmatch(r"MODSEQ (\d{1,20})", text)
        by_uid = re.fullmatch(r"UID ([0-9,:*]+)", text)
        by_day = re.fullmatch(r"SINCE (\d{1,2})-([A-Za-z]{3})-(\d{4})", text)
        by_header = _BY_HEADER.fullmatch(text)
        if by_header is not None:
            # RFC 3501: the header of that name holds the text, in whatever letters.
            name = by_header["name"].lower()
            wanted = (by_header["quoted"] or by_header["plain"] or "").lower().encode()
            found = sorted(
                uid
                for uid, message in folder.messages.items()
                if any(n.lower() == name and wanted in v.lower() for n, v in message.headers)
            )
            return "".join(f" {uid}" for uid in found)
        if by_change is not None and fake.numbers_changes(folder.name):
            # RFC 7162: this number of change or a higher one. A result that is not empty
            # ends with the highest number among what was found.
            found = sorted(
                u for u, m in folder.messages.items() if m.modseq >= int(by_change.group(1))
            )
            highest = max((folder.messages[u].modseq for u in found), default=None)
            uids = "".join(f" {uid}" for uid in found)
            return uids if highest is None else f"{uids} (MODSEQ {highest})"
        if by_uid is not None:
            return "".join(f" {uid}" for uid in self._wanted(folder, by_uid.group(1)))
        if by_day is None or by_day.group(2).title() not in MONTHS:
            return None
        day, month, year = by_day.groups()
        since = date(int(year), MONTHS.index(month.title()) + 1, int(day))
        # RFC 3501: the internal date, disregarding time and timezone.
        found = sorted(u for u, m in folder.messages.items() if m.internal.date() >= since)
        return "".join(f" {uid}" for uid in found)

    @staticmethod
    def _wanted(folder: FakeFolder, uid_set: str) -> list[int]:
        wanted: set[int] = set()
        highest = max(folder.messages, default=0)
        for part in uid_set.split(","):
            low, _, high = part.partition(":")
            first = highest if low == "*" else int(low)
            last = first if not high else (highest if high == "*" else int(high))
            wanted.update(u for u in folder.messages if min(first, last) <= u <= max(first, last))
        return sorted(wanted)

    def _fetch(self, folder: FakeFolder, args: str, numbered: bool) -> list[bytes] | None:
        match = _FETCH.fullmatch(args.strip())
        if match is None:
            return None
        items = match.group("items")
        fields, body = _FIELDS.search(items), _BODY.search(items)
        order = sorted(folder.messages)
        answers: list[bytes] = []
        for uid in self._wanted(folder, match.group("set")):
            found = folder.messages[uid]
            parts = [f"UID {uid}"]
            if "FLAGS" in items:
                parts.append(f"FLAGS ({' '.join(sorted(found.flags))})")
            if "INTERNALDATE" in items:
                when = found.internal
                offset = when.strftime("%z")
                parts.append(f'INTERNALDATE "{imap_date(when.date())} {when:%H:%M:%S} {offset}"')
            if "RFC822.SIZE" in items:
                parts.append(f"RFC822.SIZE {found.size}")
            if numbered:
                # Not asked for, and said all the same (RFC 7162).
                parts.append(f"MODSEQ ({found.modseq})")
            answer = f"* {order.index(uid) + 1} FETCH ({' '.join(parts)}".encode()
            if fields is not None:
                names = fields.group("names")
                asked = {name.lower() for name in names.split()}
                block = b"".join(
                    name.encode() + b": " + value + b"\r\n"
                    for name, value in found.headers
                    if name.lower() in asked
                )
                block += b"\r\n"
                answer += f" BODY[HEADER.FIELDS ({names})] {{{len(block)}}}\r\n".encode() + block
            if body is not None and not cast("_Server", self.server).fake.leaves_out_the_body:
                start, length = int(body.group("start")), int(body.group("length"))
                piece = (found.raw or b"")[start : start + length]
                # The answer names where the piece begins, and not how long it was asked.
                answer += f" BODY[]<{start}> {{{len(piece)}}}\r\n".encode() + piece
            answers.append(answer + b")")
        return answers


_ACCESS = {"EXAMINE": "READ-ONLY", "SELECT": "READ-WRITE"}


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    fake: "FakeImap"


@dataclass
class FakeImap:
    login: str = LOGIN
    password: str = field(default=PASSWORD, repr=False)
    greeting: str = "* OK IMAP4rev1 Service Ready"
    before_login: tuple[str, ...] = BEFORE_LOGIN
    after_login: tuple[str, ...] = AFTER_LOGIN
    # Say the capabilities in the answer to LOGIN, as some servers do.
    announce_after_login: bool = False
    folders: dict[str, FakeFolder] = field(default_factory=dict[str, FakeFolder])
    # Every command received, without its tag. A LOGIN without its arguments.
    commands: list[str] = field(default_factory=list[str])
    # Connections accepted, and logins tried on them.
    connections: int = 0
    logins: int = 0
    # Refuse every LOGIN with this text, whatever the password.
    login_refusal: str | None = None
    # Answers to give to a command instead of the real one, such as "NO [UNAVAILABLE] Busy".
    failing: dict[str, str] = field(default_factory=dict[str, str])
    # Close the connection, or stop answering, when this command arrives.
    drop_at: str | None = None
    stall_at: str | None = None
    # Answer this command by ending the session: `* BYE`, a refusal, and a closed line.
    bye_at: str | None = None
    # Folders that have no numbers for their changes, although the server keeps them for
    # others (RFC 7162, NOMODSEQ).
    unnumbered: set[str] = field(default_factory=set[str])
    # Announce the record of changes and refuse to say where a folder stands in it.
    status_refuses_modseq: bool = False
    # Whether a message that leaves a folder takes a number of change. A server with
    # QRESYNC does. The sync must not depend on it.
    removal_is_numbered: bool = True
    # Answer a fetch of a message's content without the content.
    leaves_out_the_body: bool = False
    # What stands between the parts of a folder's name.
    separator: str = "/"
    # The folders a client asked to be shown.
    subscribed: set[str] = field(default_factory=set[str])
    # Say that a copy was made (RFC 4315). Without it the copy is made all the same.
    confirms_copies: bool = True
    # Name this message as the one copied, whichever was.
    copy_names: int | None = None
    # Say where an appended message was put (RFC 4315). Without it the message is put
    # there all the same.
    confirms_appends: bool = True
    # Lines the server adds, unasked, when a folder is opened.
    said_on_opening: tuple[str, ...] = ()
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    stopping: threading.Event = field(default_factory=threading.Event, repr=False)
    _server: _Server | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.folders:
            self.folders = {
                "INBOX": FakeFolder("INBOX"),
                SENT: FakeFolder(SENT, marks=("\\Sent",), uidvalidity=9),
                "Archive": FakeFolder("Archive", marks=("\\Archive",), uidvalidity=11),
                DRAFTS: FakeFolder(DRAFTS, marks=("\\Drafts",), uidvalidity=13),
            }

    # The server

    def __enter__(self) -> Self:
        self._server = _Server(("127.0.0.1", 0), _Connection)
        self._server.fake = self
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stopping.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    def numbers_changes(self, folder: str, *, asking: bool = False) -> bool:
        """Whether the server keeps numbers of change for the folder. With `asking`:
        whether it answers a question about them at all."""
        if "CONDSTORE" not in self.after_login or (asking and self.status_refuses_modseq):
            return False
        return asking or folder not in self.unnumbered

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("the fake IMAP server is not running")
        return int(self._server.server_address[1])

    def verbs(self) -> set[str]:
        """The kinds of command received so far."""
        with self.lock:
            return {
                " ".join(command.split(" ")[: 2 if command.startswith("UID ") else 1])
                for command in self.commands
            }

    def count(self, verb: str) -> int:
        with self.lock:
            return sum(
                1 for command in self.commands if command == verb or command.startswith(f"{verb} ")
            )

    # What happens in the mailbox

    def deliver(
        self,
        folder: str = "INBOX",
        *,
        subject: str = "Lunch on Friday",
        sender: str = "Sam Sender <sam@example.com>",
        to: str = ADDRESS,
        cc: str | None = None,
        message_id: str | None = None,
        flags: tuple[str, ...] = (),
        days_old: float = 1,
        size: int = 2048,
        headers: list[tuple[str, bytes]] | None = None,
        raw: bytes | None = None,
    ) -> int:
        """Put a message into a folder and return its UID. With `raw`, the whole message
        as it travelled: its header is what the server then reports."""
        with self.lock:
            box = self.folders[folder]
            uid = box.uidnext
            box.uidnext += 1
            if raw is not None:
                head = raw.split(b"\r\n\r\n", 1)[0].replace(b"\r\n ", b" ").replace(b"\r\n\t", b" ")
                headers = [
                    (name.decode(), value.strip())
                    for name, _, value in (line.partition(b":") for line in head.split(b"\r\n"))
                ]
                size = len(raw)
            if headers is None:
                headers = [
                    ("Received", b"from mx.example.net by mail.example.org"),
                    ("From", sender.encode()),
                    ("To", to.encode()),
                    ("Subject", subject.encode()),
                    (
                        "Message-ID",
                        (message_id or f"<{folder[:1].lower()}{uid}@mail.example>").encode(),
                    ),
                    ("X-Mailer", b"Synthetic 1.0"),
                ]
                if cc is not None:
                    headers.insert(3, ("Cc", cc.encode()))
            box.messages[uid] = FakeMessage(
                uid, headers, set(flags), NOW - timedelta(days=days_old), size, box.changed(), raw
            )
            return uid

    def flag(self, folder: str, uid: int, *flags: str) -> None:
        """Set the flags of a message, as another mail program would."""
        with self.lock:
            box = self.folders[folder]
            box.messages[uid].flags = set(flags)
            box.messages[uid].modseq = box.changed()

    def remove(self, folder: str, uid: int) -> None:
        with self.lock:
            box = self.folders[folder]
            del box.messages[uid]
            if self.removal_is_numbered:
                box.changed()

    def rebuild(self, folder: str) -> None:
        """The server numbers the folder's messages anew, and says so with a new
        UIDVALIDITY."""
        with self.lock:
            box = self.folders[folder]
            kept = [box.messages[uid] for uid in sorted(box.messages)]
            box.uidvalidity += 1000
            box.messages = {}
            for number, found in enumerate(kept, start=1):
                found.uid = number
                box.messages[number] = found
            box.uidnext = len(kept) + 1

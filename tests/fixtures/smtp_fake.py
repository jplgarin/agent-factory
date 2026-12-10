"""An SMTP server on a local socket, for tests. No test talks to a real one.

It speaks what handing over one message takes (RFC 5321, and AUTH PLAIN of RFC 4954), keeps
every message it took, and writes down every command it is sent. At each step it can be
told to refuse, or to say nothing and hang up, so that a test can tell a send that
certainly did not happen from one nobody knows the end of. It offers no encryption: only a
test may talk to it, on this machine. Everything in it is synthetic."""

import base64
import smtplib
import socketserver
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Self, cast

LOGIN = "alex.example@example.org"
# Synthetic, in the shape of an app-specific password.
PASSWORD = "abcd-efgh-ijkl-mnop"
# What the server says it can do, after its name.
EXTENSIONS = ("8BITMIME", "SIZE 28311552", "AUTH PLAIN")
# The steps at which it can be told to refuse, or to hang up without a word.
LOGIN_STEP, SENDER, RECIPIENT, DATA, MESSAGE = "login", "sender", "recipient", "data", "message"
# After the whole message came in: hang up having kept it, or having thrown it away.
TAKEN_AND_SILENT, LOST_AND_SILENT = "taken and silent", "lost and silent"


@dataclass(frozen=True)
class Taken:
    """A message the server took for delivery."""

    sender: str
    recipients: tuple[str, ...]
    message: bytes
    # The sender said that the message holds bytes outside ASCII.
    eight_bit: bool


def plain_connect(read_s: float = 5.0) -> Callable[[Any], smtplib.SMTP]:
    """A way in without TLS, which only a test may use: the server is on this machine."""

    def connect(server: Any) -> smtplib.SMTP:
        return smtplib.SMTP(server.host, server.port, timeout=read_s)

    return connect


def _address(argument: str) -> str:
    """The address between the angle brackets of `FROM:<a@b>` or `TO:<a@b>`."""
    return argument.partition("<")[2].partition(">")[0]


class _Connection(socketserver.StreamRequestHandler):
    def _say(self, *lines: str) -> None:
        self.wfile.write("".join(f"{line}\r\n" for line in lines).encode("ascii"))
        self.wfile.flush()

    def _message(self) -> bytes:
        """Everything up to the line that holds one dot, with the dots that were put
        before a line's own dot taken away again (RFC 5321, 4.5.2)."""
        lines: list[bytes] = []
        while True:
            line = self.rfile.readline()
            if not line or line == b".\r\n":
                return b"".join(lines)
            lines.append(line[1:] if line.startswith(b"..") else line)

    def handle(self) -> None:
        fake = cast(_Server, self.server).fake
        self._say("220 smtp.example.org ESMTP")
        logged_in, sender, eight_bit = False, None, False
        recipients: list[str] = []
        while True:
            line = self.rfile.readline()
            if not line:
                return
            command = line.decode("ascii", errors="replace").rstrip("\r\n")
            verb, _, argument = command.partition(" ")
            verb = verb.upper()
            with fake.lock:
                # A password is never written down, not even a synthetic one.
                fake.commands.append("AUTH" if verb == "AUTH" else command)
                refuse, silent = fake.refuse, fake.silent
            if verb in ("EHLO", "HELO"):
                names = ("smtp.example.org", *fake.extensions)
                self._say(*(f"250-{name}" for name in names[:-1]), f"250 {names[-1]}")
            elif verb == "AUTH":
                with fake.lock:
                    fake.logins += 1
                    wanted = base64.b64encode(f"\0{fake.login}\0{fake.password}".encode()).decode()
                if silent == LOGIN_STEP:
                    return
                if refuse == LOGIN_STEP or argument != f"PLAIN {wanted}":
                    self._say("535 5.7.8 Error: authentication failed")
                else:
                    logged_in = True
                    self._say("235 2.7.0 Authentication successful")
            elif verb == "MAIL":
                if silent == SENDER:
                    return
                if not logged_in:
                    self._say("530 5.7.0 Authentication required")
                elif refuse == SENDER:
                    self._say("550 5.7.1 Sender address rejected")
                else:
                    sender, recipients = _address(argument), []
                    eight_bit = "BODY=8BITMIME" in argument.upper()
                    self._say("250 2.1.0 Ok")
            elif verb == "RCPT":
                if silent == RECIPIENT:
                    return
                if sender is None:
                    self._say("503 5.5.1 Error: need MAIL command")
                elif refuse == RECIPIENT:
                    self._say("550 5.1.1 Recipient address rejected")
                else:
                    recipients.append(_address(argument))
                    self._say("250 2.1.5 Ok")
            elif verb == "DATA":
                if silent == DATA:
                    return
                if sender is None or not recipients:
                    self._say("503 5.5.1 Error: need RCPT command")
                    continue
                if refuse == DATA:
                    self._say("554 5.5.1 Error: no valid recipients")
                    continue
                self._say("354 End data with <CR><LF>.<CR><LF>")
                message = self._message()
                if silent == LOST_AND_SILENT:
                    return
                if refuse == MESSAGE:
                    self._say("552 5.3.4 Message size exceeds fixed limit")
                    continue
                with fake.lock:
                    fake.taken.append(Taken(sender, tuple(recipients), message, eight_bit))
                if silent == TAKEN_AND_SILENT:
                    return
                self._say("250 2.0.0 Ok: queued")
                sender, recipients = None, []
            elif verb == "QUIT":
                self._say("221 2.0.0 Bye")
                return
            elif verb in ("RSET", "NOOP"):
                self._say("250 2.0.0 Ok")
            else:
                self._say("502 5.5.2 Error: command not recognized")


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    fake: "FakeSmtp"


@dataclass
class FakeSmtp:
    login: str = LOGIN
    password: str = field(default=PASSWORD, repr=False)
    extensions: tuple[str, ...] = EXTENSIONS
    # The step at which the server says no, if any.
    refuse: str | None = None
    # The step at which it hangs up without a word, if any.
    silent: str | None = None
    # Every message it took, in order.
    taken: list[Taken] = field(default_factory=list[Taken])
    # Every command it was sent, without what came after AUTH.
    commands: list[str] = field(default_factory=list[str])
    logins: int = 0
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _server: _Server | None = field(default=None, repr=False)

    @property
    def port(self) -> int:
        assert self._server is not None, "the server is not running"
        return int(self._server.server_address[1])

    def verbs(self) -> list[str]:
        """The commands it was sent, by their first word."""
        with self.lock:
            return [command.partition(" ")[0].upper() for command in self.commands]

    def __enter__(self) -> Self:
        self._server = _Server(("127.0.0.1", 0), _Connection)
        self._server.fake = self
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        return self

    def __exit__(self, *_: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

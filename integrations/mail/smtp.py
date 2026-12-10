"""Handing one message to a mail server for sending (SMTP submission, RFC 6409). iCloud Mail
is the first to use it: a draft of an iCloud mailbox is sent this way, and only at its
owner's word (docs/MAIL_SENDING.md).

One connection hands over one message for one recipient and is closed. Up to the moment
the message itself is handed over, everything can fail without anything being sent, and
says so with `MailNotSentError`. After that, only the server's answer tells: it took the
message, it refused it, or it said nothing. Nothing is `MailUnavailableError`, and then
nobody knows whether the message went out.

Nothing is said on a connection before it is encrypted, and the server's certificate is
checked against its name. The standard library's `smtplib` does the talking. It blocks,
so a caller runs this in a thread.
"""

import re
import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field

from core.mail.provider import MailNotSentError, MailUnavailableError

# How long each step of the conversation may take.
TIMEOUT_S = 15.0
TAKEN = 250
# What a server says when it is ready to be handed the message.
GO_AHEAD = 354
_LEADING_DOT = re.compile(rb"(?m)^\.")
# The answers to RCPT that mean the server will deliver (RFC 5321, 4.2.3).
RECIPIENT_TAKEN = frozenset({250, 251})
EIGHT_BIT = "8bitmime"


@dataclass(frozen=True)
class SmtpServer:
    host: str
    port: int


# Apple's server for sending, on the port that begins unencrypted and is encrypted with
# STARTTLS before anything else (Apple Support, "iCloud Mail server settings for other
# email client apps").
ICLOUD_SMTP = SmtpServer("smtp.mail.me.com", 587)


@dataclass(frozen=True)
class SmtpAccount:
    server: SmtpServer
    # Kept out of `repr`, so neither reaches a log or an error by accident.
    login: str = field(repr=False)
    password: str = field(repr=False)


SmtpConnect = Callable[[SmtpServer], smtplib.SMTP]


def connect_starttls(server: SmtpServer) -> smtplib.SMTP:
    """A connection to the server, encrypted. A server that offers no encryption, or whose
    certificate is not its own, is not talked to."""
    smtp = smtplib.SMTP(server.host, server.port, timeout=TIMEOUT_S)
    try:
        smtp.starttls(context=ssl.create_default_context())
        smtp.ehlo()
    except BaseException:
        smtp.close()
        raise
    return smtp


def _refused(what: str, error: BaseException | None = None, code: int | None = None) -> str:
    """Which step was refused, and the server's number for why. Never its words, which can
    quote an address."""
    number = code if code is not None else getattr(error, "smtp_code", None)
    return f"{what} {number}" if isinstance(number, int) else what


def _begin(smtp: smtplib.SMTP, account: SmtpAccount, sender: str, to: str, message: bytes) -> None:
    """Everything before the message: log in, and name who it is from and who it is for."""
    try:
        smtp.login(account.login, account.password)
    except OSError as error:
        raise MailNotSentError(_refused("login refused", error)) from None
    options: list[str] = []
    if any(byte > 127 for byte in message):
        # A text with letters outside ASCII is handed over as it is, which a server has
        # to say it takes (RFC 6152).
        if not smtp.has_extn(EIGHT_BIT):
            raise MailNotSentError("a server that takes no 8-bit text")
        options = ["BODY=8BITMIME"]
    try:
        code, _ = smtp.mail(sender, options)
        if code != TAKEN:
            raise MailNotSentError(_refused("sender refused", code=code))
        code, _ = smtp.rcpt(to)
        if code not in RECIPIENT_TAKEN:
            raise MailNotSentError(_refused("recipient refused", code=code))
    except MailNotSentError:
        raise
    except OSError as error:
        raise MailNotSentError(_refused("no answer before the message", error)) from None


def _hand_over(smtp: smtplib.SMTP, message: bytes) -> None:
    """The message itself. The server first says whether it will take one at all. Until
    it has said so, nothing was handed over, and whatever goes wrong is certain."""
    try:
        smtp.putcmd("data")
        code, _ = smtp.getreply()
    except OSError as error:
        raise MailNotSentError(_refused("no answer before the message", error)) from None
    if code != GO_AHEAD:
        raise MailNotSentError(_refused("message refused", code=code))
    # A line that begins with a dot is given a second one, because a dot alone on a
    # line ends the message (RFC 5321, 4.5.2).
    written = _LEADING_DOT.sub(b"..", message)
    if not written.endswith(b"\r\n"):
        written += b"\r\n"
    try:
        smtp.send(written + b".\r\n")
        code, _ = smtp.getreply()
    except OSError:
        # Handed over, in whole or in part, and no word back.
        raise MailUnavailableError("no answer to the message") from None
    if code != TAKEN:
        raise MailNotSentError(_refused("message refused", code=code))


def submit(
    account: SmtpAccount, connect: SmtpConnect, *, sender: str, to: str, message: bytes
) -> None:
    """Hand one message to the server, for one recipient. Returns once the server has said
    that it took it.

    `MailNotSentError`: certain that it did not. `MailUnavailableError`: the message was
    handed over and no answer came, so nobody knows."""
    try:
        smtp = connect(account.server)
    except OSError:
        raise MailNotSentError("no connection") from None
    try:
        _begin(smtp, account, sender, to, message)
        _hand_over(smtp, message)
    finally:
        try:
            smtp.quit()
        except OSError:
            smtp.close()

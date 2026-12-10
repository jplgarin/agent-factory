"""Handing one message to a mail server for sending (SMTP), against a server on a local
socket. A send cannot be taken back, so what counts is told apart exactly: the server took
the message, it certainly did not, or nobody knows. Every message is synthetic."""

import smtplib
import ssl
from collections.abc import Iterator

import pytest

from core.mail.provider import MailError, MailNotSentError, MailUnavailableError
from integrations.mail.smtp import (
    ICLOUD_SMTP,
    TIMEOUT_S,
    SmtpAccount,
    SmtpConnect,
    SmtpServer,
    connect_starttls,
    submit,
)
from tests.fixtures.smtp_fake import (
    DATA,
    LOGIN,
    LOGIN_STEP,
    LOST_AND_SILENT,
    MESSAGE,
    PASSWORD,
    RECIPIENT,
    SENDER,
    TAKEN_AND_SILENT,
    FakeSmtp,
    plain_connect,
)

SAM = "sam@example.com"
WRITTEN = (
    f"From: {LOGIN}\r\nTo: {SAM}\r\nSubject: Re: Lunch on Friday?\r\n\r\n"
    "Friday works for me.\r\n.a line that begins with a dot\r\n..and one with two\r\n"
).encode()


@pytest.fixture
def fake() -> Iterator[FakeSmtp]:
    with FakeSmtp() as server:
        yield server


def hand_over(
    fake: FakeSmtp,
    message: bytes = WRITTEN,
    *,
    password: str = PASSWORD,
    connect: SmtpConnect | None = None,
) -> None:
    account = SmtpAccount(SmtpServer("127.0.0.1", fake.port), LOGIN, password)
    submit(account, connect or plain_connect(1.0), sender=LOGIN, to=SAM, message=message)


def test_a_message_is_handed_over_once_for_one_recipient_as_it_was_written(
    fake: FakeSmtp,
) -> None:
    hand_over(fake)
    (taken,) = fake.taken
    assert (taken.sender, taken.recipients) == (LOGIN, (SAM,))
    # Byte for byte, the lines that begin with a dot among them.
    assert taken.message == WRITTEN
    assert taken.eight_bit is False
    # One conversation: log in, say who it is from and for, hand it over, leave.
    assert fake.verbs() == ["EHLO", "AUTH", "MAIL", "RCPT", "DATA", "QUIT"]
    assert fake.logins == 1


def test_a_message_without_a_last_line_end_is_given_one(fake: FakeSmtp) -> None:
    hand_over(fake, WRITTEN.rstrip(b"\r\n"))
    assert fake.taken[0].message == WRITTEN


def test_text_outside_ascii_is_handed_over_as_it_is_to_a_server_that_takes_it(
    fake: FakeSmtp,
) -> None:
    message = WRITTEN + "Gr\u00fc\u00dfe, \u3042\u308a\u304c\u3068\u3046\r\n".encode()
    hand_over(fake, message)
    (taken,) = fake.taken
    assert taken.message == message
    assert taken.eight_bit is True
    # A server that does not say it takes such text is not handed any.
    fake.extensions = ("AUTH PLAIN",)
    with pytest.raises(MailNotSentError, match="8-bit"):
        hand_over(fake, message)
    assert len(fake.taken) == 1
    assert fake.verbs()[-3:] == ["EHLO", "AUTH", "QUIT"]
    # Plain text needs no such word.
    hand_over(fake)
    assert len(fake.taken) == 2


@pytest.mark.parametrize(
    ("step", "said"),
    [
        (LOGIN_STEP, "login refused 535"),
        (SENDER, "sender refused 550"),
        (RECIPIENT, "recipient refused 550"),
        (DATA, "message refused 554"),
        (MESSAGE, "message refused 552"),
    ],
)
def test_a_refusal_at_any_step_is_certain_nothing_was_sent(
    fake: FakeSmtp, step: str, said: str
) -> None:
    fake.refuse = step
    with pytest.raises(MailNotSentError) as refused:
        hand_over(fake)
    # The step and the server's number. Never its words, which can quote an address.
    assert str(refused.value) == said
    assert fake.taken == []
    assert fake.verbs()[-1] == "QUIT"


@pytest.mark.parametrize("step", [LOGIN_STEP, SENDER, RECIPIENT, DATA])
def test_a_server_that_hangs_up_before_the_message_was_handed_over_sent_nothing(
    fake: FakeSmtp, step: str
) -> None:
    fake.silent = step
    with pytest.raises(MailNotSentError):
        hand_over(fake)
    assert fake.taken == []


@pytest.mark.parametrize(("step", "took"), [(LOST_AND_SILENT, 0), (TAKEN_AND_SILENT, 1)])
def test_no_answer_to_the_message_itself_leaves_open_whether_it_went_out(
    fake: FakeSmtp, step: str, took: int
) -> None:
    """The message was handed over and the server said nothing. It may have taken it, and
    it may not: from here the two look the same, and the error says neither."""
    fake.silent = step
    with pytest.raises(MailError) as cut_off:
        hand_over(fake)
    assert isinstance(cut_off.value, MailUnavailableError)
    assert not isinstance(cut_off.value, MailNotSentError)
    assert len(fake.taken) == took


def test_a_wrong_password_sends_nothing_and_is_tried_once(fake: FakeSmtp) -> None:
    with pytest.raises(MailNotSentError, match="login refused 535") as refused:
        hand_over(fake, password="wxyz-wxyz-wxyz-wxyz")
    assert fake.logins == 1
    assert "MAIL" not in fake.verbs()
    # Neither the password nor the name is in what is said about it.
    assert "wxyz" not in str(refused.value)
    assert LOGIN not in str(refused.value)


def test_nothing_is_said_to_a_server_that_offers_no_encryption(fake: FakeSmtp) -> None:
    """The real way in encrypts the connection first. A server that cannot is left
    without a login: the password is not sent in the clear."""
    with pytest.raises(MailNotSentError, match="no connection"):
        hand_over(fake, connect=connect_starttls)
    assert fake.verbs() == ["EHLO"]
    assert fake.logins == 0
    assert fake.taken == []


def test_a_server_nobody_listens_at_sends_nothing() -> None:
    with FakeSmtp() as gone:
        port = gone.port
    account = SmtpAccount(SmtpServer("127.0.0.1", port), LOGIN, PASSWORD)
    with pytest.raises(MailNotSentError, match="no connection"):
        submit(account, plain_connect(1.0), sender=LOGIN, to=SAM, message=WRITTEN)


def test_an_account_prints_neither_its_name_nor_its_password() -> None:
    account = SmtpAccount(ICLOUD_SMTP, LOGIN, PASSWORD)
    assert repr(account) == "SmtpAccount(server=SmtpServer(host='smtp.mail.me.com', port=587))"


def test_apples_server_for_sending_is_the_one_apple_names() -> None:
    # Apple Support, "iCloud Mail server settings for other email client apps".
    assert (ICLOUD_SMTP.host, ICLOUD_SMTP.port) == ("smtp.mail.me.com", 587)


def test_the_fake_never_writes_a_password_down(fake: FakeSmtp) -> None:
    hand_over(fake)
    assert not any(PASSWORD in command or "PLAIN" in command for command in fake.commands)


class _Recorded:
    """Stands in for the connection the standard library opens, and writes down what is
    done with it."""

    calls: list[tuple[object, ...]]
    refuses_encryption = False

    def __init__(self, host: str, port: int, timeout: float) -> None:
        type(self).calls = [("connect", host, port, timeout)]

    def starttls(self, *, context: ssl.SSLContext) -> None:
        self.calls.append(("starttls", context.check_hostname, context.verify_mode))
        if self.refuses_encryption:
            raise ssl.SSLCertVerificationError("a certificate that is not the server's own")

    def ehlo(self) -> None:
        self.calls.append(("ehlo",))

    def close(self) -> None:
        self.calls.append(("close",))


def test_the_real_way_in_encrypts_first_and_checks_whose_certificate_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(smtplib, "SMTP", _Recorded)
    monkeypatch.setattr(_Recorded, "refuses_encryption", False)
    opened = connect_starttls(ICLOUD_SMTP)
    assert isinstance(opened, _Recorded)
    # Encrypted with a context that wants a certificate and compares it with the
    # server's name, and only then greeted again, which is when a login becomes possible.
    assert opened.calls == [
        ("connect", "smtp.mail.me.com", 587, TIMEOUT_S),
        ("starttls", True, ssl.CERT_REQUIRED),
        ("ehlo",),
    ]


def test_a_server_whose_certificate_is_not_its_own_is_hung_up_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(smtplib, "SMTP", _Recorded)
    monkeypatch.setattr(_Recorded, "refuses_encryption", True)
    account = SmtpAccount(ICLOUD_SMTP, LOGIN, PASSWORD)
    with pytest.raises(MailNotSentError, match="no connection"):
        submit(account, connect_starttls, sender=LOGIN, to=SAM, message=WRITTEN)
    assert _Recorded.calls[1:] == [("starttls", True, ssl.CERT_REQUIRED), ("close",)]

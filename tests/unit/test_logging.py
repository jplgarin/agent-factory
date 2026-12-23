import json
import logging
from collections.abc import Iterator

import pytest
import structlog

from apps.shared.logging import REDACTED, configure_logging, redact_secrets


@pytest.fixture(autouse=True)
def _logging_as_it_was() -> Iterator[None]:
    """`configure_logging` changes the process's logging. Put it back, so that a later test
    does not write to this test's captured output after it is closed."""
    root, httpx_logger = logging.getLogger(), logging.getLogger("httpx")
    handlers, level, httpx_level = list(root.handlers), root.level, httpx_logger.level
    yield
    root.handlers, httpx_logger.level = handlers, httpx_level
    root.setLevel(level)
    structlog.reset_defaults()
    structlog.contextvars.clear_contextvars()


def test_redacts_secret_keys_at_any_depth() -> None:
    event = {
        "event": "x",
        "api_key": "k",
        "nested": {"Authorization": "Bearer t", "ok": 1, "items": [{"refresh_token": "r"}]},
    }
    out = redact_secrets(None, "info", event)
    assert out["api_key"] == REDACTED
    assert out["nested"]["Authorization"] == REDACTED
    assert out["nested"]["ok"] == 1
    assert out["nested"]["items"][0]["refresh_token"] == REDACTED


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Bearer abc.def-123",
        "key sk-ant-api03-FAKEFAKEFAKE",
        "google ya29.a0FAKEFAKE",
        "refresh 1//0gFAKEFAKEFAKEFAKEFAKEFAKE",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl",
        "telegram 123456789:FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAK",
        "POST https://api.telegram.org/bot123456789:FAKE-FAKE_FAKEFAKEFAKEFAKEFAKEFAKEFA/sendMessage",
        "GET https://eodhd.com/api/eod/GSPC.INDX?api_token=FAKE.FAKE123&fmt=json",
        "GET https://api.eia.gov/v2/?length=5&api_key=FAKEFAKE",
    ],
)
def test_redacts_token_shaped_values_under_ordinary_keys(text: str) -> None:
    out = redact_secrets(None, "info", {"event": text, "detail": [text]})
    assert REDACTED in out["event"]
    assert REDACTED in out["detail"][0]
    assert "FAKE" not in out["event"]


def test_a_telegram_address_keeps_everything_but_the_token() -> None:
    # Telegram wants the token in the path. What is left says where the request went
    # and what it asked for, which is what a log line is for.
    token = "123456789:FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAK"
    said = f'HTTP Request: POST https://api.telegram.org/bot{token}/sendMessage "200 OK"'
    out = redact_secrets(None, "info", {"event": said})
    assert out["event"] == (
        f'HTTP Request: POST https://api.telegram.org/{REDACTED}/sendMessage "200 OK"'
    )


@pytest.mark.parametrize(
    "text",
    [
        # Things a log line is full of, and none of them a token.
        "last run 2026-12-22T13:25:00.787132Z: ok",
        "tool 3f2a9c1e-0000-4000-8000-123456789012:0:mail.search",
        "chat 1000000001: 75 messages sorted",
        "listening on 127.0.0.1:8080",
        "a number, 123456789: and then words that go on for quite a while after it",
    ],
)
def test_what_only_looks_a_little_like_a_token_is_left_as_it_is(text: str) -> None:
    assert redact_secrets(None, "info", {"event": text})["event"] == text


def test_redacts_credentials_in_urls() -> None:
    out = redact_secrets(None, "info", {"event": "connect postgresql://af:s3cret@db:5432/x"})
    assert out["event"] == f"connect postgresql://{REDACTED}@db:5432/x"


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]


def test_structlog_and_stdlib_both_emit_json(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", service="test", space="personal")
    structlog.get_logger("a").info("hello", password="p", count=2)
    logging.getLogger("temporalio.test").warning("from stdlib %s", "Bearer leaked-token")
    logging.getLogger("x").debug("filtered out")
    first, second = _lines(capsys)
    assert first["event"] == "hello"
    assert first["password"] == REDACTED
    assert first["count"] == 2
    assert first["service"] == "test"
    assert first["space"] == "personal"
    assert first["level"] == "info"
    assert second["event"] == f"from stdlib {REDACTED}"
    assert second["level"] == "warning"
    assert second["service"] == "test"


ACCESS = "ya29.synthetic-access-token-0001"
REFRESH = "1//synthetic-refresh-token-0001-abcdefghij"
SUBJECT = "A private subject line out of a mailbox"


def _fails_while_holding_private_things() -> None:
    subject, access, refresh = SUBJECT, ACCESS, REFRESH
    plain = {"password": "hunter2-not-token-shaped", "mail": [subject, access, refresh]}
    raise RuntimeError(f"refused with {access} and {refresh} while reading {len(plain)} things")


@pytest.mark.parametrize("through", ["structlog", "stdlib"])
def test_an_exception_is_logged_without_what_the_code_was_holding(
    capsys: pytest.CaptureFixture[str], through: str
) -> None:
    """A traceback says where an error was raised. It must not show the local variables on
    the way: they hold whatever the code was working on. Libraries that log through the
    standard library, as Temporal does for a failed activity, go the same way."""
    configure_logging("INFO", service="test")
    try:
        _fails_while_holding_private_things()
    except RuntimeError:
        if through == "structlog":
            structlog.get_logger("a").exception("failed", mailbox_id="personal_gmail")
        else:
            logging.getLogger("temporalio.activity").exception("failed")
    written = capsys.readouterr().out
    (line,) = [json.loads(text) for text in written.splitlines() if text]
    for private in (SUBJECT, ACCESS, REFRESH, "hunter2"):
        assert private not in written, private
    (exception,) = line["exception"]
    assert exception["exc_type"] == "RuntimeError"
    # What the error said is kept, with the tokens in it masked.
    assert exception["exc_value"] == (
        f"refused with {REDACTED} and {REDACTED} while reading 2 things"
    )
    frames = exception["frames"]
    assert [frame["name"] for frame in frames][-1] == "_fails_while_holding_private_things"
    assert all("locals" not in frame for frame in frames)


def test_a_line_per_http_request_is_not_written(capsys: pytest.CaptureFixture[str]) -> None:
    """httpx logs every request at INFO. A sync makes a request per message, and the
    address of a request names the message."""
    configure_logging("INFO", service="test")
    logging.getLogger("httpx").info('HTTP Request: GET https://example.com/messages/m1 "200"')
    logging.getLogger("httpx").warning("something worth knowing")
    (line,) = _lines(capsys)
    assert line["event"] == "something worth knowing"
    # Asking for less than warnings is respected, asking for more is not.
    configure_logging("ERROR", service="test")
    assert logging.getLogger("httpx").level == logging.ERROR
    configure_logging("DEBUG", service="test")
    assert logging.getLogger("httpx").level == logging.WARNING


def test_a_request_line_that_got_through_would_still_not_hold_the_token(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The silence above is what keeps httpx's line per request out of the logs. This is
    the second line: the same text written by anything at all, at a level that is let
    through, comes out with the token masked."""
    configure_logging("INFO", service="test")
    token = "123456789:FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAK"
    logging.getLogger("httpx").warning(
        'HTTP Request: POST https://api.telegram.org/bot%s/sendMessage "500"', token
    )
    (line,) = _lines(capsys)
    assert "FAKE" not in json.dumps(line)
    assert f"api.telegram.org/{REDACTED}/sendMessage" in str(line["event"])


def test_what_the_imap_library_sends_and_receives_is_not_written(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """At DEBUG the library logs every line of its talk with the server, and those lines
    are the mailbox: senders, subjects, and the login."""
    try:
        configure_logging("DEBUG", service="test")
        talk = logging.getLogger("imapclient.imaplib")
        talk.debug("< b'* 1 FETCH (BODY[HEADER.FIELDS (SUBJECT)] \"Subject: private\")'")
        logging.getLogger("imapclient").info("Connection closed")
        logging.getLogger("imapclient").warning("something worth knowing")
        (line,) = _lines(capsys)
        assert line["event"] == "something worth knowing"
        assert logging.getLogger("imapclient").level == logging.WARNING
        configure_logging("ERROR", service="test")
        assert logging.getLogger("imapclient").level == logging.ERROR
    finally:
        logging.getLogger("imapclient").setLevel(logging.NOTSET)


def test_exceptions_render_as_structured_json(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", service="test")
    try:
        raise ValueError("boom")
    except ValueError:
        structlog.get_logger().exception("failed")
    (line,) = _lines(capsys)
    assert line["event"] == "failed"
    assert isinstance(line["exception"], list)

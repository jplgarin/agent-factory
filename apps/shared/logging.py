import logging
import re
import sys
from collections.abc import Mapping
from typing import Any

import structlog
from structlog.tracebacks import ExceptionDictTransformer
from structlog.typing import EventDict, Processor, WrappedLogger

REDACTED = "[REDACTED]"
_SENSITIVE_PARTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "api_key",
    "apikey",
    "cookie",
    "credential",
    "dsn",
    "database_url",
    "redis_url",
    "private_key",
)

_TOKEN_VALUE = re.compile(
    r"(?i:\bbearer\s+)[A-Za-z0-9._~+/=-]+"
    r"|\bsk-ant-[A-Za-z0-9_-]+"
    r"|\bya29\.[A-Za-z0-9._-]+"
    r"|\b1//[A-Za-z0-9_-]{20,}"
    r"|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    # A Telegram bot's token: the bot's number, a colon, and the secret. Telegram wants
    # it in the path of the address, as `/bot<token>/`, so it is matched with and
    # without that word in front: a digit straight after a letter is no word boundary.
    r"|\b(?:bot)?\d{6,12}:[A-Za-z0-9_-]{30,}"
)
# A key some providers want in the query of the address. The name stays and the key goes.
_QUERY_KEY = re.compile(r"(?i)([?&](?:api_?key|api_?token|token)=)[^&\s\"'#]+")
_URL_CREDENTIALS = re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+@")


def _scrub(text: str) -> str:
    text = _TOKEN_VALUE.sub(REDACTED, text)
    text = _QUERY_KEY.sub(rf"\g<1>{REDACTED}", text)
    return _URL_CREDENTIALS.sub(f"{REDACTED}@", text)


def _is_sensitive(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in _SENSITIVE_PARTS)


def _redact(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            k: REDACTED if isinstance(k, str) and _is_sensitive(k) else _redact(v)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        return _scrub(value)
    return value


def redact_secrets(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """Mask secret-looking keys and token-shaped values, at any depth, before rendering."""
    for key in list(event_dict):
        if _is_sensitive(key):
            event_dict[key] = REDACTED
        else:
            event_dict[key] = _redact(event_dict[key])
    return event_dict


# A traceback says where an error was raised and what it said. It does not show the local
# variables of the functions on the way: those hold whatever the code was working on, such
# as a token or a line of somebody's mail.
render_exceptions = structlog.processors.ExceptionRenderer(
    ExceptionDictTransformer(show_locals=False)
)


def configure_logging(level: str, **context: str) -> None:
    """Send structlog and stdlib logging (uvicorn, temporalio) to stdout as JSON lines."""
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        redact_secrets,
    ]
    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            render_exceptions,
            # Again, after the traceback exists: an error's own message is text too.
            redact_secrets,
            structlog.processors.JSONRenderer(),
        ],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    # httpx writes a line per request at INFO, with the address in it. A sync makes one
    # request per message, which is noise. The address of a request to Telegram holds the
    # bot's token (integrations/messaging/telegram.py), and that of a request for the
    # markets the key of its source, which are secrets: so this
    # silence is not only for the noise, and it is not to be lifted to debug something.
    # The redactor above knows the shape of both as well, for the day somebody does.
    logging.getLogger("httpx").setLevel(max(root.level, logging.WARNING))
    # At DEBUG the IMAP library writes down what it sends and receives, line by line, and
    # that is the mailbox itself.
    logging.getLogger("imapclient").setLevel(max(root.level, logging.WARNING))
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(**context)

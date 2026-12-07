"""A listener on this machine for the end of Google's consent (ADR 0007).

Google sends the owner's browser to `http://127.0.0.1:<port>` with a single-use code. The
listener takes that one answer and closes. It binds the loopback address only, so nothing
outside this machine can reach it.
"""

import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlsplit

DONE_PAGE = (
    "<!doctype html><meta charset=utf-8><title>Agent Factory</title>"
    "<p>Done. You can close this window and go back to the terminal.</p>"
)
# If the answer ever arrives after a `#`, which a server never sees, the page sends it again
# as a normal query.
FORWARD_PAGE = (
    "<!doctype html><meta charset=utf-8><title>Agent Factory</title>"
    "<script>if (location.hash.length > 1) location.replace('/?' + location.hash.slice(1));"
    "</script><p>Waiting for the answer from Google.</p>"
)
ANSWER_KEYS = ("code", "error")


class LoopbackListener:
    def __init__(self) -> None:
        listener = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                query = dict(parse_qsl(urlsplit(self.path).query))
                answered = any(key in query for key in ANSWER_KEYS)
                if answered:
                    # The listener stops at the first answer, so there is no second one.
                    listener.answer = query
                body = (DONE_PAGE if answered else FORWARD_PAGE).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                # The request line holds the code. It is never printed.
                return

        self.answer: dict[str, str] | None = None
        self._server = HTTPServer(("127.0.0.1", 0), Handler)

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def wait(self, timeout_s: float) -> dict[str, str] | None:
        """The query of Google's answer, or None if none came in time."""
        deadline = time.monotonic() + timeout_s
        while self.answer is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._server.timeout = min(remaining, 0.5)
            self._server.handle_request()
        return self.answer

    def close(self) -> None:
        self._server.server_close()

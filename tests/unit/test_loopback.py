"""The listener that waits on this machine for the end of Google's consent (ADR 0007)."""

import threading
import time

import httpx
import pytest

from apps.cli.loopback import LoopbackListener
from integrations.google.oauth import loopback_redirect


def _visit(url: str, results: list[httpx.Response], delay_s: float = 0.05) -> threading.Thread:
    def go() -> None:
        time.sleep(delay_s)
        results.append(httpx.get(url, timeout=5))

    thread = threading.Thread(target=go)
    thread.start()
    return thread


def test_it_listens_on_this_machine_only_on_a_port_of_its_own() -> None:
    first, second = LoopbackListener(), LoopbackListener()
    try:
        assert first.redirect_uri.startswith("http://127.0.0.1:")
        # Bound to the loopback address itself, not to every address of the machine.
        host, port = first._server.server_address[:2]  # pyright: ignore[reportPrivateUsage]
        assert (host, f":{port}") == ("127.0.0.1", first.redirect_uri[-len(f":{port}") :])
        assert first.redirect_uri != second.redirect_uri
        # Exactly the form the gateway and the database accept.
        assert loopback_redirect(first.redirect_uri) == first.redirect_uri
    finally:
        first.close()
        second.close()


def test_it_returns_the_answer_google_sends_the_browser_back_with(
    capfd: pytest.CaptureFixture[str],
) -> None:
    listener, pages = LoopbackListener(), list[httpx.Response]()
    try:
        visit = _visit(f"{listener.redirect_uri}/?state=abc&code=4%2Fxyz&scope=s", pages)
        assert listener.wait(5) == {"state": "abc", "code": "4/xyz", "scope": "s"}
        visit.join()
    finally:
        listener.close()
    # The request holds the code. The listener does not print its access log line, which
    # http.server would write to the terminal as `127.0.0.1 - - [date] "GET /?... " 200 -`.
    printed = capfd.readouterr()
    assert printed.out == ""
    assert '] "GET /' not in printed.err
    assert "- - [" not in printed.err
    assert pages[0].status_code == 200
    assert "close this window" in pages[0].text
    assert pages[0].headers["cache-control"] == "no-store"
    # The page shows nothing of the answer.
    assert "4/xyz" not in pages[0].text


def test_a_refusal_by_the_owner_comes_back_as_an_error() -> None:
    listener, pages = LoopbackListener(), list[httpx.Response]()
    try:
        visit = _visit(f"{listener.redirect_uri}/?error=access_denied&state=abc", pages)
        assert listener.wait(5) == {"error": "access_denied", "state": "abc"}
        visit.join()
    finally:
        listener.close()


def test_a_visit_without_an_answer_is_not_taken_for_one() -> None:
    """A browser asking for the bare address, or for an icon, must not end the wait. If the
    answer arrived after a `#`, the page sends it again as a query."""
    listener, pages = LoopbackListener(), list[httpx.Response]()
    try:
        first = _visit(f"{listener.redirect_uri}/", pages)
        second = _visit(f"{listener.redirect_uri}/?state=abc&code=late", pages, delay_s=0.3)
        assert listener.wait(5) == {"state": "abc", "code": "late"}
        first.join()
        second.join()
    finally:
        listener.close()
    assert "location.hash" in pages[0].text


def test_it_stops_waiting_when_no_answer_comes() -> None:
    listener, answers = LoopbackListener(), list[dict[str, str] | None]()
    # In a thread of its own, so that a listener that never gives up fails the test
    # instead of hanging it.
    waiting = threading.Thread(target=lambda: answers.append(listener.wait(0.3)), daemon=True)
    try:
        waiting.start()
        waiting.join(timeout=5)
        assert not waiting.is_alive()
        assert answers == [None]
    finally:
        listener.close()

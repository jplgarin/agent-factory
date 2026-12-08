"""`af mailbox auth`: consent in the browser, the answer caught on this machine, the code
handed to the gateway (ADR 0007). The gateway and the browser are played by the test."""

import json
import threading
import time
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest

from apps.cli.__main__ import _inside_wsl, main  # pyright: ignore[reportPrivateUsage]
from integrations.google.oauth import loopback_redirect

TOKEN = "personal-" + "p" * 32
STATE = "state-" + "s" * 40
CODE = "4/synthetic-authorisation-code"
CONSENT_URL = "https://accounts.google.com/o/oauth2/v2/auth?client_id=test"


class Gateway:
    def __init__(
        self, start: tuple[int, Any] | None = None, complete: tuple[int, Any] | None = None
    ):
        self.start = start or (
            200,
            {
                "state": STATE,
                "authorization_url": CONSENT_URL,
                "expires_at": "2026-12-07T12:10:00Z",
            },
        )
        self.complete = complete or (200, {"mailbox_id": "personal_gmail", "outcome": "authorised"})
        self.requests: list[tuple[str, dict[str, Any], str | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((request.url.path, body, request.headers.get("authorization")))
        status, answer = self.start if request.url.path == "/oauth/google/start" else self.complete
        return httpx.Response(status, json=answer)

    @property
    def redirect_uri(self) -> str:
        return self.requests[0][1]["redirect_uri"]


class Browser:
    """Stands in for the owner's browser: opened with the consent address, it comes back to
    the listener with whatever `answer` says Google sent."""

    def __init__(self, gateway: Gateway, answer: dict[str, str] | None) -> None:
        self.gateway = gateway
        self.answer = answer
        self.opened: list[str] = []
        self.thread: threading.Thread | None = None

    def __call__(self, url: str) -> bool:
        self.opened.append(url)
        self.come_back()
        return True

    def come_back(self) -> None:
        if self.answer is None:
            return
        target = f"{self.gateway.redirect_uri}/?{urlencode(self.answer)}"
        self.thread = threading.Thread(target=lambda: httpx.get(target, timeout=5))
        self.thread.start()


def run(
    gateway: Gateway, browser: Browser, *extra: str, inside_wsl: bool = False
) -> tuple[int, list[str], list[str]]:
    out: list[str] = []
    err: list[str] = []
    client = httpx.Client(transport=httpx.MockTransport(gateway), base_url="http://gateway.test")
    argv = ["--space", "personal", "mailbox", "auth", "personal_gmail", "--wait", "5", *extra]
    code = main(
        argv,
        client=client,
        out=out.append,
        err=err.append,
        open_browser=browser,
        # Whatever machine the tests run on.
        inside_wsl=lambda: inside_wsl,
    )
    if browser.thread is not None:
        browser.thread.join(timeout=5)
    return code, out, err


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", TOKEN)


def test_a_mailbox_is_authorised_from_consent_to_the_gateways_confirmation() -> None:
    gateway = Gateway()
    browser = Browser(gateway, {"state": STATE, "code": CODE, "scope": "x"})
    code, out, err = run(gateway, browser)
    assert (code, err) == (0, [])
    assert browser.opened == [CONSENT_URL]
    assert out == [
        "Open this address in a browser on this machine to authorise personal_gmail:",
        CONSENT_URL,
        "personal_gmail is authorised",
    ]
    (start_path, start, start_auth), (complete_path, complete, complete_auth) = gateway.requests
    assert (start_path, complete_path) == ("/oauth/google/start", "/oauth/google/complete")
    assert start == {"mailbox_id": "personal_gmail", "redirect_uri": gateway.redirect_uri}
    # The address it asks Google to come back to is this machine and nothing else.
    assert loopback_redirect(start["redirect_uri"]) == start["redirect_uri"]
    assert complete == {"state": STATE, "code": CODE}
    assert start_auth == complete_auth == f"Bearer {TOKEN}"
    # The code is handed to the gateway and shown to nobody.
    assert CODE not in "\n".join(out + err)


def test_without_a_browser_the_address_is_only_printed() -> None:
    gateway = Gateway()
    browser = Browser(gateway, {"state": STATE, "code": CODE})

    def by_hand() -> None:
        while not gateway.requests:
            time.sleep(0.01)
        browser.come_back()

    typing = threading.Thread(target=by_hand)
    typing.start()
    code, out, _ = run(gateway, browser, "--no-browser")
    typing.join(timeout=5)
    assert code == 0
    assert browser.opened == []
    assert CONSENT_URL in out


def test_consent_refused_by_the_owner_ends_it_and_sends_nothing_more() -> None:
    gateway = Gateway()
    browser = Browser(gateway, {"error": "access_denied", "state": STATE})
    code, _, err = run(gateway, browser)
    assert (code, err) == (1, ["Google did not authorise it: access_denied"])
    assert [path for path, _, _ in gateway.requests] == ["/oauth/google/start"]


@pytest.mark.parametrize(
    "answer", [{"state": "state-of-someone-else", "code": CODE}, {"code": CODE}]
)
def test_an_answer_for_another_authorisation_is_not_passed_on(answer: dict[str, str]) -> None:
    """Something on this machine other than the owner's consent reached the listener. Its
    code goes nowhere."""
    gateway = Gateway()
    code, out, err = run(gateway, Browser(gateway, answer))
    assert (code, err) == (1, ["the answer does not belong to this authorisation"])
    assert [path for path, _, _ in gateway.requests] == ["/oauth/google/start"]
    assert CODE not in "\n".join(out + err)


def test_no_answer_in_time_ends_it() -> None:
    gateway = Gateway()
    out: list[str] = []
    err: list[str] = []
    client = httpx.Client(transport=httpx.MockTransport(gateway), base_url="http://gateway.test")
    argv = ["--space", "personal", "mailbox", "auth", "personal_gmail", "--wait", "0.3"]
    started = time.monotonic()
    code = main(
        argv,
        client=client,
        out=out.append,
        err=err.append,
        open_browser=lambda _: True,
        inside_wsl=lambda: False,
    )
    assert (code, err) == (1, ["no answer from the browser in 0 seconds"])
    assert time.monotonic() - started < 5
    assert [path for path, _, _ in gateway.requests] == ["/oauth/google/start"]


def test_a_mailbox_the_gateway_refuses_opens_no_browser() -> None:
    refusal = {"detail": {"outcome": "unknown_mailbox", "mailbox_id": "personal_gmail"}}
    gateway = Gateway(start=(404, refusal))
    browser = Browser(gateway, {"state": STATE, "code": CODE})
    code, out, err = run(gateway, browser)
    assert (code, out, browser.opened) == (1, [], [])
    assert err == [f"404: {json.dumps(refusal['detail'])}"]


def test_a_refusal_after_consent_is_shown_with_its_reason() -> None:
    refusal = {"detail": {"outcome": "wrong_account", "mailbox_id": "personal_gmail"}}
    gateway = Gateway(complete=(409, refusal))
    code, out, err = run(gateway, Browser(gateway, {"state": STATE, "code": CODE}))
    assert code == 1
    assert err == [f"409: {json.dumps(refusal['detail'])}"]
    assert "personal_gmail is authorised" not in out


def test_the_space_and_its_token_are_needed_before_anything_is_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AF_GATEWAY_TOKEN_PERSONAL")
    gateway = Gateway()
    browser = Browser(gateway, None)
    code, _, err = run(gateway, browser)
    assert code == 2
    assert err == ["set AF_GATEWAY_TOKEN_PERSONAL to the gateway token of the personal space"]
    assert (gateway.requests, browser.opened) == ([], [])


# Linux inside Windows


class PastedByHand:
    """The owner on WSL: nothing opens by itself, so the address is pasted into the browser
    of Windows, and Google's answer comes back to the listener all the same."""

    def __init__(self, gateway: Gateway, answer: dict[str, str]) -> None:
        self.gateway, self.answer = gateway, answer
        self.thread = threading.Thread(target=self._paste)
        self.thread.start()

    def _paste(self) -> None:
        # Once the authorisation has been started, the listener's address is known.
        deadline = time.monotonic() + 5
        while not self.gateway.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        httpx.get(f"{self.gateway.redirect_uri}/?{urlencode(self.answer)}", timeout=5)


def test_inside_windows_no_browser_is_tried_and_the_owner_is_told_what_to_do() -> None:
    """The first real authorisation was done from WSL. Trying to open a browser there only
    printed a failure of a helper program, with the whole address in it a second time."""
    gateway = Gateway()
    browser = Browser(gateway, None)
    owner = PastedByHand(gateway, {"state": STATE, "code": CODE})
    code, out, err = run(gateway, browser, inside_wsl=True)
    owner.thread.join(timeout=5)
    assert (code, err) == (0, [])
    assert browser.opened == []
    assert out == [
        "Open this address in a browser on this machine to authorise personal_gmail:",
        CONSENT_URL,
        "This terminal runs inside Windows and cannot open a browser itself.",
        "Paste the address into your browser in Windows. The answer comes back here.",
        "personal_gmail is authorised",
    ]


@pytest.mark.parametrize(
    ("release", "environ", "inside"),
    [
        ("5.15.167.4-microsoft-standard-WSL2", {}, True),
        ("4.4.0-19041-Microsoft", {}, True),
        ("6.8.0-45-generic", {"WSL_DISTRO_NAME": "Ubuntu"}, True),
        ("6.8.0-45-generic", {}, False),
        ("24.1.0", {"HOME": "/Users/alex"}, False),
    ],
)
def test_linux_inside_windows_is_told_from_its_kernel_or_its_environment(
    release: str, environ: dict[str, str], inside: bool
) -> None:
    assert _inside_wsl(release, environ) is inside

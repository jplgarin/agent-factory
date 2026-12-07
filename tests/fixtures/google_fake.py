"""Google's token, profile and revoke endpoints, for tests. No test calls the real ones.

It checks what Google checks in the code exchange: the code is known and unused, the client
and the redirect are the ones consent was given to, and the verifier fits the challenge.
A refresh token is exchanged for a new access token as long as it is live, and for the
client it was issued to.
"""

from dataclasses import dataclass, field
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx

from integrations.google.oauth import (
    AUTH_ENDPOINT,
    GMAIL_MODIFY,
    PROFILE_ENDPOINT,
    REVOKE_ENDPOINT,
    TOKEN_ENDPOINT,
    challenge_of,
)

CLIENT_ID = "test-client.apps.example"
CLIENT_SECRET = "test-client-secret"
ACCESS_TOKEN = "ya29.synthetic-access-token"
REFRESH_TOKEN = "1//synthetic-refresh-token-0001"


@dataclass
class _Consent:
    client_id: str
    redirect_uri: str
    challenge: str
    used: bool = False


@dataclass
class FakeGoogle:
    # The account that gives consent in the browser.
    account: str = "alex.example@example.com"
    scope: str = GMAIL_MODIFY
    refresh_token: str | None = REFRESH_TOKEN
    access_token: str = ACCESS_TOKEN
    # Set to make an endpoint fail: an HTTP status, or "down" for no answer at all.
    token_failure: int | str | None = None
    profile_failure: int | str | None = None
    revoke_failure: int | str | None = None
    exchanges: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    revoked: list[str] = field(default_factory=list[str])
    profile_calls: int = 0
    # Refresh tokens that still work. One leaves when it is revoked, or when a test says
    # the owner changed the password.
    live_refresh_tokens: set[str] = field(default_factory=lambda: {REFRESH_TOKEN})
    # Access tokens the mail API accepts. A fake Gmail can share this set.
    live_access_tokens: set[str] = field(default_factory=lambda: {ACCESS_TOKEN})
    refreshes: int = 0
    expires_in: int = 3599
    _consents: dict[str, _Consent] = field(default_factory=dict[str, _Consent])

    def consent(self, authorization_url: str, code: str = "code-1") -> dict[str, str]:
        """The owner opens the consent page and agrees. Returns what Google would send to
        the redirect address."""
        parts = urlsplit(authorization_url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == AUTH_ENDPOINT
        query = dict(parse_qsl(parts.query))
        assert query["response_type"] == "code"
        assert query["code_challenge_method"] == "S256"
        self._consents[code] = _Consent(
            query["client_id"], query["redirect_uri"], query["code_challenge"]
        )
        return {"state": query["state"], "code": code}

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.answer), timeout=5)

    @property
    def calls(self) -> int:
        return len(self.exchanges) + len(self.revoked) + self.profile_calls

    def invalidate(self, refresh_token: str = REFRESH_TOKEN) -> None:
        """The owner withdrew access or changed the password: the refresh token is dead,
        and so is every access token made from it."""
        self.live_refresh_tokens.discard(refresh_token)
        self.live_access_tokens.clear()

    @staticmethod
    def _fail(failure: int | str | None, request: httpx.Request) -> httpx.Response | None:
        if failure == "down":
            raise httpx.ConnectError("no route", request=request)
        if isinstance(failure, int):
            return httpx.Response(failure, text="<html>server error</html>")
        return None

    def answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if url == TOKEN_ENDPOINT:
            return self._token(request)
        if url == PROFILE_ENDPOINT:
            self.profile_calls += 1
            failed = self._fail(self.profile_failure, request)
            if failed is not None:
                return failed
            if request.headers.get("authorization") != f"Bearer {self.access_token}":
                return httpx.Response(401, json={"error": {"code": 401}})
            return httpx.Response(200, json={"emailAddress": self.account, "messagesTotal": 3})
        if url == REVOKE_ENDPOINT:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.revoked.append(form.get("token", ""))
            failed = self._fail(self.revoke_failure, request)
            if failed is not None:
                return failed
            self.live_refresh_tokens.discard(form.get("token", ""))
            return httpx.Response(200, json={})
        return httpx.Response(404)

    def _refresh(self, form: dict[str, str]) -> httpx.Response:
        self.refreshes += 1
        if (form.get("client_id"), form.get("client_secret")) != (CLIENT_ID, CLIENT_SECRET):
            return httpx.Response(
                401, json={"error": "invalid_client", "error_description": "Unauthorized"}
            )
        if form.get("refresh_token") not in self.live_refresh_tokens:
            return httpx.Response(
                400,
                json={
                    "error": "invalid_grant",
                    "error_description": "Token has been expired or revoked.",
                },
            )
        token = f"ya29.synthetic-refreshed-{self.refreshes}"
        self.live_access_tokens.add(token)
        body = {
            "access_token": token,
            "expires_in": self.expires_in,
            "scope": self.scope,
            "token_type": "Bearer",
        }
        return httpx.Response(200, json=body)

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        refreshing = form.get("grant_type") == "refresh_token"
        if not refreshing:
            self.exchanges.append(form)
        failed = self._fail(self.token_failure, request)
        if failed is not None:
            return failed
        if refreshing:
            return self._refresh(form)
        consent = self._consents.get(form.get("code", ""))
        fits = (
            consent is not None
            and not consent.used
            and form.get("grant_type") == "authorization_code"
            and form.get("client_id") == consent.client_id == CLIENT_ID
            and form.get("client_secret") == CLIENT_SECRET
            and form.get("redirect_uri") == consent.redirect_uri
            and challenge_of(form.get("code_verifier", "")) == consent.challenge
        )
        if consent is None or not fits:
            return httpx.Response(
                400, json={"error": "invalid_grant", "error_description": "Bad Request"}
            )
        consent.used = True
        body: dict[str, object] = {
            "access_token": self.access_token,
            "expires_in": 3599,
            "scope": self.scope,
            "token_type": "Bearer",
        }
        if self.refresh_token is not None:
            body["refresh_token"] = self.refresh_token
            self.live_refresh_tokens.add(self.refresh_token)
        self.live_access_tokens.add(self.access_token)
        return httpx.Response(200, json=body)

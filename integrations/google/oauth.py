"""Google's OAuth endpoints for the loopback flow of an installed app (ADR 0007).

Checked against Google's "OAuth 2.0 for iOS & Desktop Apps" guide on 2026-12-07. Nothing here
logs or raises a token, a code or a verifier.
"""

import base64
import hashlib
import secrets
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

import httpx

AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"  # noqa: S105 - a URL, not a secret
REVOKE_ENDPOINT = "https://oauth2.googleapis.com/revoke"
PROFILE_ENDPOINT = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
# Read, label, archive and draft. It also allows sending and moving to the bin, which only
# our own code prevents (PLAN G9). It does not allow permanent deletion.
GMAIL_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
LOOPBACK_HOSTS = ("127.0.0.1", "[::1]")


class GoogleRefusedError(Exception):
    """Google answered and said no. `code` is its error code, for example `invalid_grant`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class GoogleUnreachableError(Exception):
    """No usable answer from Google: the network, a server error or a malformed reply."""


@dataclass(frozen=True)
class Grant:
    access_token: str = field(repr=False)
    # Absent when Google issues none, which it should not do for an installed app.
    refresh_token: str | None = field(repr=False)
    scopes: frozenset[str]


@dataclass(frozen=True)
class AccessToken:
    token: str = field(repr=False)
    # Seconds the token is valid for, counted from when Google issued it.
    expires_in: int


def new_state() -> str:
    return secrets.token_urlsafe(32)


def new_verifier() -> str:
    """A PKCE code verifier (RFC 7636): 86 characters from the unreserved set."""
    return secrets.token_urlsafe(64)


def challenge_of(verifier: str) -> str:
    """The S256 code challenge of a verifier (RFC 7636, section 4.2)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def loopback_redirect(uri: str) -> str:
    """Accept only a redirect to this machine: `http://127.0.0.1:<port>` or
    `http://[::1]:<port>`. Anything else would send the authorisation code elsewhere."""
    try:
        parts = urlsplit(uri)
        port = parts.port
    except ValueError:
        raise ValueError("not a loopback redirect URI") from None
    # Everything before the port, so `user@127.0.0.1` is not taken for the loopback host.
    host = parts.netloc.rsplit(":", 1)[0]
    plain = parts.scheme == "http" and not (parts.query or parts.fragment)
    if not plain or host not in LOOPBACK_HOSTS or port is None or parts.path not in ("", "/"):
        raise ValueError("not a loopback redirect URI")
    return f"http://{host}:{port}"


def authorization_url(*, client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    """Where the owner's browser goes to give consent."""
    query = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": GMAIL_MODIFY,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        # Ask for a refresh token and show the consent screen every time, so that a new
        # authorisation always returns a new refresh token (ADR 0007).
        "access_type": "offline",
        "prompt": "consent",
    }
    return f"{AUTH_ENDPOINT}?{urlencode(query)}"


class GoogleOAuth:
    """One OAuth client, which is one Google Cloud project and so one space (PLAN G9)."""

    def __init__(self, client_id: str, client_secret: str, http: httpx.AsyncClient) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = http

    def __repr__(self) -> str:
        return "GoogleOAuth()"

    @property
    def client_id(self) -> str:
        return self._client_id

    async def _token(self, form: dict[str, str]) -> dict[str, object]:
        """One request to the token endpoint. A refusal by Google and no usable answer
        are told apart, because only the first means the credential is worthless."""
        client = {"client_id": self._client_id, "client_secret": self._client_secret}
        try:
            response = await self._http.post(TOKEN_ENDPOINT, data=client | form)
        except httpx.HTTPError:
            raise GoogleUnreachableError("token endpoint") from None
        body = _json(response)
        error = body.get("error")
        if response.status_code in (400, 401, 403) and isinstance(error, str):
            raise GoogleRefusedError(error[:80])
        if response.status_code != httpx.codes.OK or not isinstance(body.get("access_token"), str):
            raise GoogleUnreachableError("token endpoint")
        return body

    async def exchange(self, *, code: str, verifier: str, redirect_uri: str) -> Grant:
        """Turn the single-use authorisation code into tokens."""
        body = await self._token(
            {
                "code": code,
                "code_verifier": verifier,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            }
        )
        refresh_token, scope = body.get("refresh_token"), body.get("scope")
        return Grant(
            access_token=str(body["access_token"]),
            refresh_token=refresh_token if isinstance(refresh_token, str) else None,
            scopes=frozenset(scope.split()) if isinstance(scope, str) else frozenset(),
        )

    async def refresh(self, refresh_token: str) -> AccessToken:
        """A new access token from a stored refresh token. `GoogleRefusedError` with
        `invalid_grant` means the refresh token no longer works: the owner revoked it,
        changed the password, or it expired."""
        body = await self._token({"grant_type": "refresh_token", "refresh_token": refresh_token})
        expires_in = body.get("expires_in")
        return AccessToken(
            token=str(body["access_token"]),
            expires_in=expires_in if isinstance(expires_in, int) and expires_in > 0 else 0,
        )

    async def account_address(self, access_token: str) -> str:
        """The address of the account that gave consent."""
        try:
            response = await self._http.get(
                PROFILE_ENDPOINT, headers={"Authorization": f"Bearer {access_token}"}
            )
        except httpx.HTTPError:
            raise GoogleUnreachableError("profile") from None
        address = _json(response).get("emailAddress")
        if response.status_code != httpx.codes.OK or not isinstance(address, str):
            raise GoogleUnreachableError("profile")
        return address

    async def revoke(self, token: str) -> bool:
        """Withdraw a grant. Google withdraws it for the whole project, so every token this
        account gave this client stops working. False if it could not be confirmed."""
        try:
            response = await self._http.post(REVOKE_ENDPOINT, data={"token": token})
        except httpx.HTTPError:
            return False
        return response.status_code == httpx.codes.OK


def _json(response: httpx.Response) -> dict[str, object]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}

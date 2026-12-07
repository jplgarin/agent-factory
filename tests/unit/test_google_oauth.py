"""The calls to Google's OAuth endpoints (ADR 0007), against a fake of them."""

import base64
import hashlib
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from integrations.google.oauth import (
    GMAIL_MODIFY,
    GoogleOAuth,
    GoogleRefusedError,
    GoogleUnreachableError,
    Grant,
    authorization_url,
    challenge_of,
    loopback_redirect,
    new_state,
    new_verifier,
)
from tests.fixtures.google_fake import (
    ACCESS_TOKEN,
    CLIENT_ID,
    CLIENT_SECRET,
    REFRESH_TOKEN,
    FakeGoogle,
)

REDIRECT = "http://127.0.0.1:53682"


def test_the_challenge_is_the_one_rfc_7636_gives_for_its_example_verifier() -> None:
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert challenge_of(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_states_and_verifiers_are_long_random_and_never_repeat() -> None:
    verifiers = {new_verifier() for _ in range(50)}
    states = {new_state() for _ in range(50)}
    assert len(verifiers) == len(states) == 50
    for verifier in verifiers:
        # RFC 7636: 43 to 128 characters of the unreserved set.
        assert 43 <= len(verifier) <= 128
        assert set(verifier) <= set(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
        )
    assert all(len(state) >= 43 for state in states)


def test_the_consent_address_asks_for_one_scope_with_pkce_and_goes_back_to_this_machine() -> None:
    verifier = new_verifier()
    url = authorization_url(
        client_id=CLIENT_ID, redirect_uri=REDIRECT, state="s" * 43, challenge=challenge_of(verifier)
    )
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == (
        "https",
        "accounts.google.com",
        "/o/oauth2/v2/auth",
    )
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert dict(parse_qsl(parts.query)) == {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "scope": GMAIL_MODIFY,
        "state": "s" * 43,
        "code_challenge": expected.decode(),
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
    }
    # The verifier itself is in no address.
    assert verifier not in url


@pytest.mark.parametrize(
    ("uri", "normal"),
    [
        ("http://127.0.0.1:53682", "http://127.0.0.1:53682"),
        ("http://127.0.0.1:53682/", "http://127.0.0.1:53682"),
        ("http://[::1]:8085", "http://[::1]:8085"),
    ],
)
def test_a_redirect_to_this_machine_is_accepted(uri: str, normal: str) -> None:
    assert loopback_redirect(uri) == normal


@pytest.mark.parametrize(
    "uri",
    [
        "https://127.0.0.1:53682",
        "http://127.0.0.1",
        "http://localhost:53682",
        "http://127.0.0.1.evil.example:53682",
        "http://evil.example:53682",
        "http://evil.example@127.0.0.1:53682",
        "http://127.0.0.1:53682@evil.example",
        "http://127.0.0.1:53682/callback",
        "http://127.0.0.1:53682?next=http://evil.example",
        "http://127.0.0.1:53682#x",
        "http://127.0.0.2:53682",
        "http://0.0.0.0:53682",
        "http://127.0.0.1:port",
        "http://127.0.0.1:99999",
        "127.0.0.1:53682",
        "",
    ],
)
def test_a_redirect_to_anywhere_else_is_refused(uri: str) -> None:
    with pytest.raises(ValueError, match="not a loopback redirect URI"):
        loopback_redirect(uri)


def _agreed(fake: FakeGoogle, verifier: str, code: str = "code-1") -> None:
    fake.consent(
        authorization_url(
            client_id=CLIENT_ID,
            redirect_uri=REDIRECT,
            state="s" * 43,
            challenge=challenge_of(verifier),
        ),
        code,
    )


async def test_a_code_is_exchanged_with_its_verifier_for_tokens() -> None:
    fake, verifier = FakeGoogle(), new_verifier()
    _agreed(fake, verifier)
    async with fake.client() as http:
        google = GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http)
        grant = await google.exchange(code="code-1", verifier=verifier, redirect_uri=REDIRECT)
        assert grant == Grant(ACCESS_TOKEN, REFRESH_TOKEN, frozenset({GMAIL_MODIFY}))
        assert fake.exchanges == [
            {
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "code": "code-1",
                "code_verifier": verifier,
                "grant_type": "authorization_code",
                "redirect_uri": REDIRECT,
            }
        ]
        assert await google.account_address(grant.access_token) == "alex.example@example.com"
        assert await google.revoke(REFRESH_TOKEN) is True
        assert fake.revoked == [REFRESH_TOKEN]


@pytest.mark.parametrize("wrong", ["verifier", "redirect", "code", "used"])
async def test_google_refuses_an_exchange_that_does_not_fit_the_consent(wrong: str) -> None:
    fake, verifier = FakeGoogle(), new_verifier()
    _agreed(fake, verifier)
    async with fake.client() as http:
        google = GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http)
        if wrong == "used":
            await google.exchange(code="code-1", verifier=verifier, redirect_uri=REDIRECT)
        with pytest.raises(GoogleRefusedError) as refused:
            await google.exchange(
                code="code-2" if wrong == "code" else "code-1",
                verifier=new_verifier() if wrong == "verifier" else verifier,
                redirect_uri="http://127.0.0.1:1" if wrong == "redirect" else REDIRECT,
            )
    assert refused.value.code == "invalid_grant"
    assert verifier not in str(refused.value)


@pytest.mark.parametrize("failure", [500, 503, 200, "down"])
async def test_no_usable_answer_from_the_token_endpoint_is_not_a_refusal(
    failure: int | str,
) -> None:
    fake, verifier = FakeGoogle(token_failure=failure), new_verifier()
    _agreed(fake, verifier)
    async with fake.client() as http:
        google = GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http)
        with pytest.raises(GoogleUnreachableError):
            await google.exchange(code="code-1", verifier=verifier, redirect_uri=REDIRECT)


async def test_a_grant_without_a_refresh_token_or_with_other_scopes_is_reported_as_it_is() -> None:
    fake, verifier = FakeGoogle(refresh_token=None, scope="a b"), new_verifier()
    _agreed(fake, verifier)
    async with fake.client() as http:
        grant = await GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http).exchange(
            code="code-1", verifier=verifier, redirect_uri=REDIRECT
        )
    assert (grant.refresh_token, grant.scopes) == (None, frozenset({"a", "b"}))


@pytest.mark.parametrize("failure", [401, 500, "down"])
async def test_a_profile_or_revocation_that_fails_is_reported(failure: int | str) -> None:
    fake = FakeGoogle(profile_failure=failure, revoke_failure=failure)
    async with fake.client() as http:
        google = GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http)
        with pytest.raises(GoogleUnreachableError):
            await google.account_address(ACCESS_TOKEN)
        assert await google.revoke(REFRESH_TOKEN) is False


async def test_a_wrong_access_token_does_not_read_the_profile() -> None:
    fake = FakeGoogle()
    async with fake.client() as http:
        with pytest.raises(GoogleUnreachableError):
            await GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http).account_address("ya29.other")


def test_tokens_and_the_client_secret_stay_out_of_what_is_printed() -> None:
    grant = Grant(ACCESS_TOKEN, REFRESH_TOKEN, frozenset({GMAIL_MODIFY}))
    assert ACCESS_TOKEN not in repr(grant)
    assert REFRESH_TOKEN not in repr(grant)
    google = GoogleOAuth(CLIENT_ID, CLIENT_SECRET, httpx.AsyncClient())
    assert CLIENT_SECRET not in repr(google)
    assert google.client_id == CLIENT_ID


# Refreshing


async def test_a_refresh_token_is_turned_into_an_access_token() -> None:
    fake = FakeGoogle()
    async with fake.client() as http:
        google = GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http)
        access = await google.refresh(REFRESH_TOKEN)
        again = await google.refresh(REFRESH_TOKEN)
    assert access.token in fake.live_access_tokens
    assert (access.expires_in, again.expires_in) == (3599, 3599)
    assert access.token != again.token
    assert fake.refreshes == 2
    # The token is not what a log line or an error message would show of it.
    assert access.token not in repr(access)


async def test_a_refresh_token_that_no_longer_works_is_a_refusal_with_googles_code() -> None:
    """Withdrawn by the owner, ended by a changed password, or unused for six months
    (GOOGLE_OAUTH.md): Google answers `invalid_grant`, and asking again is pointless."""
    fake = FakeGoogle()
    fake.invalidate()
    async with fake.client() as http:
        with pytest.raises(GoogleRefusedError) as refused:
            await GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http).refresh(REFRESH_TOKEN)
    assert refused.value.code == "invalid_grant"
    assert REFRESH_TOKEN not in str(refused.value)


async def test_a_refusal_of_the_client_is_told_apart_from_a_refusal_of_the_token() -> None:
    fake = FakeGoogle()
    async with fake.client() as http:
        with pytest.raises(GoogleRefusedError) as refused:
            await GoogleOAuth(CLIENT_ID, "not-the-client-secret", http).refresh(REFRESH_TOKEN)
    assert refused.value.code == "invalid_client"


@pytest.mark.parametrize("failure", [500, 503, 200, "down"])
async def test_no_usable_answer_to_a_refresh_is_not_a_refusal(failure: int | str) -> None:
    fake = FakeGoogle(token_failure=failure)
    async with fake.client() as http:
        with pytest.raises(GoogleUnreachableError):
            await GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http).refresh(REFRESH_TOKEN)


@pytest.mark.parametrize("expires_in", [0, -5])
async def test_a_token_without_a_sensible_lifetime_is_good_for_no_time_at_all(
    expires_in: int,
) -> None:
    fake = FakeGoogle(expires_in=expires_in)
    async with fake.client() as http:
        access = await GoogleOAuth(CLIENT_ID, CLIENT_SECRET, http).refresh(REFRESH_TOKEN)
    assert access.expires_in == 0

"""Who a request to the gateway acts for (PLAN G10): the space whose token it carries."""

import hmac
from typing import Any, cast

import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from apps.gateway.api import SpaceGateway, install
from apps.gateway.auth import MIN_TOKEN_CHARS, TokenAuth, TokenError
from core.domain.space import Space
from tests.unit.runtime_fakes import agents

PERSONAL = "personal-" + "p" * 32
SYNAPTION = "synaption-" + "s" * 32


def _auth(personal: str = PERSONAL, synaption: str = SYNAPTION) -> TokenAuth:
    return TokenAuth({Space.PERSONAL: SecretStr(personal), Space.SYNAPTION: SecretStr(synaption)})


def test_a_token_names_exactly_its_own_space() -> None:
    auth = _auth()
    assert auth.space_of(f"Bearer {PERSONAL}") is Space.PERSONAL
    assert auth.space_of(f"Bearer {SYNAPTION}") is Space.SYNAPTION
    assert auth.space_of(f"bearer {SYNAPTION}") is Space.SYNAPTION


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        PERSONAL,
        f"Basic {PERSONAL}",
        f"Bearer {PERSONAL}x",
        f"Bearer {PERSONAL[:-1]}",
        f"Bearer {PERSONAL.upper()}",
        f"Bearer  {PERSONAL}",
        f"Bearer {PERSONAL} {SYNAPTION}",
        "Bearer " + "x" * 64,
    ],
)
def test_anything_else_names_no_space(header: str | None) -> None:
    assert _auth().space_of(header) is None


def test_the_tokens_must_tell_the_spaces_apart() -> None:
    with pytest.raises(TokenError, match="cannot share"):
        _auth(PERSONAL, PERSONAL)
    with pytest.raises(TokenError, match=f"at least {MIN_TOKEN_CHARS}"):
        _auth("short", SYNAPTION)
    with pytest.raises(TokenError, match="every space"):
        TokenAuth({Space.PERSONAL: SecretStr(PERSONAL)})


def test_the_tokens_themselves_are_not_kept() -> None:
    auth = _auth()
    assert PERSONAL not in repr(vars(auth))
    assert SYNAPTION not in str(vars(auth))


@pytest.mark.parametrize(
    "header", [f"Bearer {PERSONAL}", f"Bearer {SYNAPTION}", "Bearer " + "w" * 40, "Bearer x"]
)
def test_a_token_is_compared_in_constant_time_against_every_space(
    monkeypatch: pytest.MonkeyPatch, header: str
) -> None:
    """How long the answer takes must not say which space a token is close to, or whether
    it matched the first one tried."""
    compared: list[tuple[int, int]] = []
    real = hmac.compare_digest

    def counting(a: bytes, b: bytes) -> bool:
        compared.append((len(a), len(b)))
        return real(a, b)

    monkeypatch.setattr("apps.gateway.auth.hmac.compare_digest", counting)
    _auth().space_of(header)
    # One comparison per space, whatever was sent, each of two SHA-256 digests.
    assert compared == [(32, 32)] * len(Space)


def _served(space: Space, registry_of: Space) -> SpaceGateway:
    return SpaceGateway(space, cast(Any, None), agents(registry_of), cast(Any, None))


def test_the_gateway_does_not_start_without_every_space() -> None:
    """A token of a space the gateway does not serve would otherwise be a server error."""
    only_one = {Space.PERSONAL: _served(Space.PERSONAL, Space.PERSONAL)}
    swapped = {
        Space.PERSONAL: _served(Space.SYNAPTION, Space.SYNAPTION),
        Space.SYNAPTION: _served(Space.PERSONAL, Space.PERSONAL),
    }
    for gateways in (only_one, swapped, {}):
        with pytest.raises(ValueError, match="every space"):
            install(FastAPI(), gateways, _auth())
    both = {space: _served(space, space) for space in Space}
    install(FastAPI(), both, _auth())

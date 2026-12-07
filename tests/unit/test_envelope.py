"""Secrets at rest (ADR 0005): a stored secret opens only with its own space's key, for
its own record, and a changed byte anywhere is noticed."""

import base64
import dataclasses
import os

import pytest

from core.domain.space import Space
from integrations.crypto.envelope import Envelope, KeyRing, SecretError, new_key_entry
from scripts.make_env import GENERATED_KEYS, new_env

SECRET = b"1//synthetic-refresh-token"
TABLE, RECORD = "mailbox_credentials", "personal_gmail"


def ring(space: Space = Space.PERSONAL, versions: int = 1) -> KeyRing:
    return KeyRing(space, {n: os.urandom(32) for n in range(1, versions + 1)})


def test_a_secret_comes_back_for_the_record_it_was_sealed_for() -> None:
    keys = ring()
    envelope = keys.seal(SECRET, table=TABLE, record_id=RECORD)
    assert keys.open(envelope, table=TABLE, record_id=RECORD) == SECRET
    assert envelope.key_version == 1
    assert (len(envelope.wrapped_key), len(envelope.nonce)) == (60, 12)
    stored = envelope.wrapped_key + envelope.nonce + envelope.ciphertext
    assert SECRET not in stored
    assert SECRET[:8] not in stored


def test_the_same_secret_is_stored_differently_every_time() -> None:
    keys = ring()
    first = keys.seal(SECRET, table=TABLE, record_id=RECORD)
    second = keys.seal(SECRET, table=TABLE, record_id=RECORD)
    assert first.ciphertext != second.ciphertext
    assert first.wrapped_key != second.wrapped_key
    assert first.nonce != second.nonce
    # Each has a data key of its own: reading one secret's key opens no other secret.
    data_keys = {
        keys._unwrap(envelope, TABLE, RECORD)  # pyright: ignore[reportPrivateUsage]
        for envelope in (first, second)
    }
    assert len(data_keys) == 2
    assert all(len(key) == 32 and key != bytes(32) for key in data_keys)


@pytest.mark.parametrize(
    ("table", "record_id"),
    [("mailbox_auth_flows", RECORD), (TABLE, "personal_icloud"), (TABLE, ""), ("", RECORD)],
)
def test_a_secret_copied_to_another_record_or_table_does_not_open(
    table: str, record_id: str
) -> None:
    keys = ring()
    envelope = keys.seal(SECRET, table=TABLE, record_id=RECORD)
    with pytest.raises(SecretError):
        keys.open(envelope, table=table, record_id=record_id)


def test_the_parts_that_name_a_record_cannot_be_shifted_into_each_other() -> None:
    keys = ring()
    envelope = keys.seal(SECRET, table="ab", record_id="c")
    with pytest.raises(SecretError):
        keys.open(envelope, table="a", record_id="bc")


def test_a_secret_does_not_open_in_the_other_space_even_with_the_same_key() -> None:
    key = os.urandom(32)
    envelope = KeyRing(Space.PERSONAL, {1: key}).seal(SECRET, table=TABLE, record_id=RECORD)
    with pytest.raises(SecretError):
        KeyRing(Space.SYNAPTION, {1: key}).open(envelope, table=TABLE, record_id=RECORD)


def test_a_secret_does_not_open_with_another_key() -> None:
    envelope = ring().seal(SECRET, table=TABLE, record_id=RECORD)
    with pytest.raises(SecretError):
        ring().open(envelope, table=TABLE, record_id=RECORD)


@pytest.mark.parametrize("part", ["wrapped_key", "nonce", "ciphertext"])
@pytest.mark.parametrize("position", [0, -1])
def test_a_changed_byte_is_noticed(part: str, position: int) -> None:
    keys = ring()
    envelope = keys.seal(SECRET, table=TABLE, record_id=RECORD)
    data = bytearray(getattr(envelope, part))
    data[position] ^= 1
    tampered = dataclasses.replace(envelope, **{part: bytes(data)})
    with pytest.raises(SecretError):
        keys.open(tampered, table=TABLE, record_id=RECORD)


def test_a_secret_sealed_under_one_version_does_not_open_as_another() -> None:
    keys = ring(versions=2)
    envelope = keys.seal(SECRET, table=TABLE, record_id=RECORD)
    assert envelope.key_version == 2
    with pytest.raises(SecretError):
        keys.open(dataclasses.replace(envelope, key_version=1), table=TABLE, record_id=RECORD)
    with pytest.raises(SecretError, match="no key of version 3"):
        keys.open(dataclasses.replace(envelope, key_version=3), table=TABLE, record_id=RECORD)


def test_rotation_rewraps_the_data_key_and_leaves_the_secret_as_it_is() -> None:
    """ADR 0005: add a new key version, re-wrap, then drop the old version."""
    old_key, new_key = os.urandom(32), os.urandom(32)
    old = KeyRing(Space.PERSONAL, {1: old_key})
    envelope = old.seal(SECRET, table=TABLE, record_id=RECORD)
    both = KeyRing(Space.PERSONAL, {1: old_key, 2: new_key})
    assert both.open(envelope, table=TABLE, record_id=RECORD) == SECRET
    fresh = both.rewrap(envelope, table=TABLE, record_id=RECORD)
    assert fresh.key_version == 2
    assert (fresh.nonce, fresh.ciphertext) == (envelope.nonce, envelope.ciphertext)
    assert fresh.wrapped_key != envelope.wrapped_key
    # The old version can go: the new one alone reads it, and the old one alone does not.
    only_new = KeyRing(Space.PERSONAL, {2: new_key})
    assert only_new.open(fresh, table=TABLE, record_id=RECORD) == SECRET
    with pytest.raises(SecretError):
        old.open(fresh, table=TABLE, record_id=RECORD)
    assert both.rewrap(fresh, table=TABLE, record_id=RECORD) is fresh
    with pytest.raises(SecretError):
        both.rewrap(envelope, table=TABLE, record_id="personal_icloud")


def test_a_key_ring_is_read_from_the_form_make_env_writes() -> None:
    first, second = os.urandom(32), os.urandom(32)
    encoded = [base64.urlsafe_b64encode(key).decode() for key in (first, second)]
    text = f"1:{encoded[0]}, 2:{encoded[1]}"
    keys = KeyRing.parse(Space.PERSONAL, text)
    assert keys.current_version == 2
    envelope = keys.seal(SECRET, table=TABLE, record_id=RECORD)
    assert (
        KeyRing(Space.PERSONAL, {2: second}).open(envelope, table=TABLE, record_id=RECORD) == SECRET
    )
    generated = KeyRing.parse(Space.SYNAPTION, new_key_entry())
    assert (generated.space, generated.current_version) == (Space.SYNAPTION, 1)
    # What `make env` puts into .env is readable as it is, and differs per space.
    env = dict(
        line.split("=", 1)
        for line in new_env("\n".join(f"{key}=" for key in GENERATED_KEYS)).splitlines()
    )
    assert len(set(env.values())) == len(GENERATED_KEYS)
    for value in env.values():
        assert KeyRing.parse(Space.PERSONAL, value).current_version == 1


@pytest.mark.parametrize(
    "text",
    [
        "",
        "no-version",
        "x:AAAA",
        "0:" + base64.urlsafe_b64encode(bytes(32)).decode(),
        "-1:" + base64.urlsafe_b64encode(bytes(32)).decode(),
        "1:" + base64.urlsafe_b64encode(bytes(31)).decode(),
        "1:" + base64.urlsafe_b64encode(bytes(33)).decode(),
        "1:not base64 at all!",
        "1:{k},1:{k}".format(k=base64.urlsafe_b64encode(bytes(range(32))).decode()),
        "1:{k},2:{k}".format(k=base64.urlsafe_b64encode(bytes(range(32))).decode()),
    ],
)
def test_keys_that_are_not_usable_are_refused_without_being_shown(text: str) -> None:
    with pytest.raises(SecretError) as refused:
        KeyRing.parse(Space.PERSONAL, text)
    payload = text.partition(":")[2]
    assert not payload or payload not in str(refused.value)


def test_nothing_about_a_key_ring_prints_its_keys() -> None:
    key = os.urandom(32)
    keys = KeyRing(Space.PERSONAL, {1: key})
    shown = repr(keys) + str(keys) + str(vars(keys).keys())
    assert key.hex() not in shown
    assert base64.urlsafe_b64encode(key).decode() not in shown
    assert repr(keys) == "KeyRing(space='personal', versions=[1])"
    with pytest.raises(SecretError):
        KeyRing(Space.PERSONAL, {})
    assert isinstance(keys.seal(b"x", table=TABLE, record_id=RECORD), Envelope)

"""Envelope encryption for secrets stored in the database (ADR 0005).

Each secret is encrypted with its own random data key (AES-256-GCM). The data key is
encrypted with the space's key, which comes from the secret manager and is held only by that
space's worker. Both ciphertexts are bound to the place they belong to, so a row copied to
another record, table or space does not decrypt.
"""

import base64
import binascii
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.domain.space import Space

KEY_BYTES = 32
NONCE_BYTES = 12


class SecretError(Exception):
    """A secret could not be decrypted, or the keys are not usable. Never carries key
    material or plaintext."""


@dataclass(frozen=True)
class Envelope:
    """What is stored for one secret. Nothing in it is useful without the space's key."""

    key_version: int
    # The data key, encrypted with the space's key of `key_version`: nonce, then ciphertext.
    wrapped_key: bytes
    nonce: bytes
    ciphertext: bytes


def _bound_to(*parts: str | int) -> bytes:
    # JSON keeps the parts apart: ("ab", "c") and ("a", "bc") give different bytes.
    return json.dumps(parts, separators=(",", ":")).encode()


class KeyRing:
    """The keys of one space, by version. New secrets use the highest version; older
    versions stay only so that what they encrypted can still be read and re-wrapped."""

    def __init__(self, space: Space, keys: Mapping[int, bytes]) -> None:
        if not keys:
            raise SecretError("a key ring needs at least one key")
        for version, key in keys.items():
            if version < 1:
                raise SecretError("a key version is a positive number")
            if len(key) != KEY_BYTES:
                raise SecretError(f"key version {version} is not {KEY_BYTES} bytes")
        if len(set(keys.values())) != len(keys):
            raise SecretError("two key versions hold the same key")
        self._space = space
        self._keys = dict(keys)
        self._current = max(keys)

    def __repr__(self) -> str:
        return f"KeyRing(space={self._space.value!r}, versions={sorted(self._keys)})"

    @classmethod
    def parse(cls, space: Space, text: str) -> "KeyRing":
        """Read `1:<base64 key>` entries separated by commas, as `make env` writes them."""
        keys: dict[int, bytes] = {}
        for entry in text.split(","):
            version, colon, encoded = entry.strip().partition(":")
            if not colon or not version.isascii() or not version.isdigit():
                raise SecretError("each key is written as <version>:<base64 key>")
            try:
                key = base64.urlsafe_b64decode(encoded)
            except (binascii.Error, ValueError):
                raise SecretError(f"key version {version} is not valid base64") from None
            if int(version) in keys:
                raise SecretError(f"key version {version} appears twice")
            keys[int(version)] = key
        return cls(space, keys)

    @property
    def space(self) -> Space:
        return self._space

    @property
    def current_version(self) -> int:
        return self._current

    def _wrap(self, data_key: bytes, version: int, table: str, record_id: str) -> bytes:
        nonce = os.urandom(NONCE_BYTES)
        bound = _bound_to(self._space.value, table, record_id, version)
        return nonce + AESGCM(self._keys[version]).encrypt(nonce, data_key, bound)

    def _unwrap(self, envelope: Envelope, table: str, record_id: str) -> bytes:
        key = self._keys.get(envelope.key_version)
        if key is None:
            raise SecretError(f"no key of version {envelope.key_version}")
        nonce, wrapped = envelope.wrapped_key[:NONCE_BYTES], envelope.wrapped_key[NONCE_BYTES:]
        bound = _bound_to(self._space.value, table, record_id, envelope.key_version)
        try:
            return AESGCM(key).decrypt(nonce, wrapped, bound)
        except InvalidTag:
            raise SecretError("the secret does not decrypt with this space's key") from None

    def seal(self, plaintext: bytes, *, table: str, record_id: str) -> Envelope:
        """Encrypt `plaintext` for one record of one table of this space."""
        data_key = AESGCM.generate_key(bit_length=KEY_BYTES * 8)
        nonce = os.urandom(NONCE_BYTES)
        bound = _bound_to(self._space.value, table, record_id)
        return Envelope(
            key_version=self._current,
            wrapped_key=self._wrap(data_key, self._current, table, record_id),
            nonce=nonce,
            ciphertext=AESGCM(data_key).encrypt(nonce, plaintext, bound),
        )

    def open(self, envelope: Envelope, *, table: str, record_id: str) -> bytes:
        """Decrypt an envelope that was sealed for exactly this record, table and space."""
        data_key = self._unwrap(envelope, table, record_id)
        bound = _bound_to(self._space.value, table, record_id)
        try:
            return AESGCM(data_key).decrypt(envelope.nonce, envelope.ciphertext, bound)
        except InvalidTag:
            raise SecretError("the secret does not decrypt for this record") from None

    def rewrap(self, envelope: Envelope, *, table: str, record_id: str) -> Envelope:
        """The same secret under the current key version. Only the data key is encrypted
        again, the secret itself is not touched (ADR 0005, rotation)."""
        if envelope.key_version == self._current:
            return envelope
        data_key = self._unwrap(envelope, table, record_id)
        return Envelope(
            key_version=self._current,
            wrapped_key=self._wrap(data_key, self._current, table, record_id),
            nonce=envelope.nonce,
            ciphertext=envelope.ciphertext,
        )


def new_key_entry(version: int = 1) -> str:
    """A fresh key in the form `KeyRing.parse` reads."""
    return f"{version}:{base64.urlsafe_b64encode(os.urandom(KEY_BYTES)).decode()}"

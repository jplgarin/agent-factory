"""A file sealed with a passphrase, written and read as a stream (docs/BACKUP.md).

For backups: a database dump is too large to hold in memory and must not touch a disk
unencrypted. The construction is the usual one for sealing a stream piece by piece
(STREAM, Hoang, Reyhanitabar, Rogaway and Vizar, 2015), with AES-256-GCM:

    header   = magic || salt(16) || prefix(7)
    key      = scrypt(passphrase, salt, n=2**15, r=8, p=1), 32 bytes
    piece i  = length(4, big endian) || AES-GCM(key, nonce_i, plaintext_i, aad=header)
    nonce_i  = prefix || i(4, big endian) || last(1)

`last` is 1 for the final piece and 0 for every other. So a file cut short has no final
piece, pieces put in another order or taken from another file do not open, and anything
after the final piece is refused. Nothing is given out of a piece that does not open.
"""

import os
import struct
from collections.abc import Iterator
from typing import BinaryIO, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"AFBK1\n"
SALT_BYTES = 16
PREFIX_BYTES = 7
HEADER_BYTES = len(MAGIC) + SALT_BYTES + PREFIX_BYTES
KEY_BYTES = 32
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
PIECE_BYTES = 1024 * 1024
TAG_BYTES = 16
# A counter of four bytes: far more pieces than any backup has.
MAX_PIECES = 2**32 - 1
MIN_PASSPHRASE_CHARS = 20


class Sink(Protocol):
    """Whatever takes bytes: a file, a pipe, or nothing at all."""

    def write(self, data: bytes, /) -> object: ...


class SealError(Exception):
    """The file is not one this passphrase opens, or it was changed or cut short."""


def _key(passphrase: str, salt: bytes) -> bytes:
    if len(passphrase) < MIN_PASSPHRASE_CHARS:
        raise SealError(f"the passphrase has fewer than {MIN_PASSPHRASE_CHARS} characters")
    kdf = Scrypt(salt=salt, length=KEY_BYTES, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P)
    return kdf.derive(passphrase.encode())


def _nonce(prefix: bytes, index: int, last: bool) -> bytes:
    return prefix + struct.pack(">IB", index, int(last))


def _exactly(source: BinaryIO, count: int) -> bytes:
    data = source.read(count)
    while len(data) < count:
        more = source.read(count - len(data))
        if not more:
            break
        data += more
    return data


def _pieces(source: BinaryIO) -> Iterator[tuple[bytes, bool]]:
    """What `source` holds in pieces, each with whether it is the last. An empty source
    is one empty last piece."""
    current = _exactly(source, PIECE_BYTES)
    while True:
        following = _exactly(source, PIECE_BYTES) if len(current) == PIECE_BYTES else b""
        if not following:
            yield current, True
            return
        yield current, False
        current = following


def seal(source: BinaryIO, target: Sink, passphrase: str) -> int:
    """Seal all of `source` into `target`. The answer is how many bytes were sealed."""
    salt, prefix = os.urandom(SALT_BYTES), os.urandom(PREFIX_BYTES)
    header = MAGIC + salt + prefix
    cipher = AESGCM(_key(passphrase, salt))
    target.write(header)
    total = 0
    for index, (piece, last) in enumerate(_pieces(source)):
        if index >= MAX_PIECES:
            raise SealError("too large to seal")
        sealed = cipher.encrypt(_nonce(prefix, index, last), piece, header)
        target.write(struct.pack(">I", len(sealed)))
        target.write(sealed)
        total += len(piece)
    return total


def unseal(source: BinaryIO, target: Sink, passphrase: str) -> int:
    """Open all of `source` into `target`, or raise `SealError`. A piece is written only
    after it opened, but pieces before a broken one have been written by then: whoever
    reads `target` must go by whether this returned."""
    header = _exactly(source, HEADER_BYTES)
    if len(header) != HEADER_BYTES or not header.startswith(MAGIC):
        raise SealError("not a sealed file")
    salt = header[len(MAGIC) : len(MAGIC) + SALT_BYTES]
    prefix = header[len(MAGIC) + SALT_BYTES :]
    cipher = AESGCM(_key(passphrase, salt))
    total = index = 0
    while True:
        size = _exactly(source, 4)
        if len(size) != 4:
            raise SealError("the file ends before its last piece")
        (length,) = struct.unpack(">I", size)
        if not TAG_BYTES <= length <= PIECE_BYTES + TAG_BYTES:
            raise SealError("the file was changed")
        sealed = _exactly(source, length)
        if len(sealed) != length:
            raise SealError("the file ends before its last piece")
        # Which kind of piece this is cannot be read from the file: it is tried as one
        # that is not the last and then as the last, and the key decides.
        for last in (False, True):
            try:
                piece = cipher.decrypt(_nonce(prefix, index, last), sealed, header)
            except InvalidTag:
                continue
            break
        else:
            raise SealError("wrong passphrase, or the file was changed")
        target.write(piece)
        total += len(piece)
        if last:
            if source.read(1):
                raise SealError("there is more after the last piece")
            return total
        index += 1

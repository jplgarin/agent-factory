"""The sealed file of a backup (docs/BACKUP.md): what was sealed comes back whole with
the passphrase, and nothing comes back as whole from a file that was changed, cut short,
put together from pieces, or opened with another passphrase."""

import io
import os
import struct

import pytest

from integrations.crypto import sealed_stream
from integrations.crypto.sealed_stream import (
    HEADER_BYTES,
    MAGIC,
    PIECE_BYTES,
    TAG_BYTES,
    SealError,
    seal,
    unseal,
)

PASSPHRASE = "correct horse battery staple 42"
OTHER = "another passphrase of the same kind"


def sealed(plain: bytes, passphrase: str = PASSPHRASE) -> bytes:
    target = io.BytesIO()
    assert seal(io.BytesIO(plain), target, passphrase) == len(plain)
    return target.getvalue()


def opened(data: bytes, passphrase: str = PASSPHRASE) -> bytes:
    target = io.BytesIO()
    count = unseal(io.BytesIO(data), target, passphrase)
    assert count == len(target.getvalue())
    return target.getvalue()


def pieces(data: bytes) -> list[bytes]:
    """The sealed pieces of a file, each with its length in front."""
    found, at = [], HEADER_BYTES
    while at < len(data):
        (length,) = struct.unpack(">I", data[at : at + 4])
        found.append(data[at : at + 4 + length])
        at += 4 + length
    return found


@pytest.fixture
def small_pieces(monkeypatch: pytest.MonkeyPatch) -> int:
    """Pieces of 64 bytes, so that a file of several is small."""
    monkeypatch.setattr(sealed_stream, "PIECE_BYTES", 64)
    # And a key made quickly: these tests open a file hundreds of times.
    monkeypatch.setattr(sealed_stream, "SCRYPT_N", 2**4)
    return 64


@pytest.mark.parametrize("size", [0, 1, 63, 64, 65, 128, 129, 1000])
def test_what_was_sealed_comes_back_whole(small_pieces: int, size: int) -> None:
    plain = os.urandom(size)
    data = sealed(plain)
    assert opened(data) == plain
    # One piece for each 64 bytes begun, and one even for nothing at all.
    expected = max(1, -(-size // small_pieces))
    assert len(pieces(data)) == expected
    assert len(data) == HEADER_BYTES + size + expected * (4 + TAG_BYTES)


def test_a_piece_is_a_megabyte_and_a_large_file_is_sealed_in_several() -> None:
    assert PIECE_BYTES == 1024 * 1024
    plain = os.urandom(2 * PIECE_BYTES + 5)
    data = sealed(plain)
    assert len(pieces(data)) == 3
    assert opened(data) == plain


def test_a_sealed_file_shows_nothing_of_what_it_holds_and_is_never_the_same_twice() -> None:
    plain = b"PGDMP a dump of the database, with a subject line in it " * 50
    first, second = sealed(plain), sealed(plain)
    assert first.startswith(MAGIC)
    assert b"PGDMP" not in first
    assert b"subject" not in first
    # Another salt and another prefix each time, so nothing repeats.
    assert first[:HEADER_BYTES] != second[:HEADER_BYTES]
    assert first[HEADER_BYTES:] != second[HEADER_BYTES:]


def test_another_passphrase_opens_nothing() -> None:
    data = sealed(b"secret")
    target = io.BytesIO()
    with pytest.raises(SealError, match="wrong passphrase, or the file was changed"):
        unseal(io.BytesIO(data), target, OTHER)
    assert target.getvalue() == b""


def test_a_short_passphrase_is_refused_both_ways() -> None:
    with pytest.raises(SealError, match="fewer than 20 characters"):
        seal(io.BytesIO(b"x"), io.BytesIO(), "too short")
    with pytest.raises(SealError, match="fewer than 20 characters"):
        unseal(io.BytesIO(sealed(b"x")), io.BytesIO(), "too short")


def test_one_changed_bit_anywhere_is_noticed(small_pieces: int) -> None:
    plain = os.urandom(150)
    data = sealed(plain)
    for position in range(len(data)):
        changed = bytearray(data)
        changed[position] ^= 0x01
        with pytest.raises(SealError):
            opened(bytes(changed))


def test_a_file_cut_short_is_noticed_wherever_it_is_cut(small_pieces: int) -> None:
    data = sealed(os.urandom(150))
    for length in range(len(data)):
        with pytest.raises(SealError):
            opened(data[:length])
    # Cut exactly after a piece that is not the last: every piece left opens, and the
    # file is still refused, because none of them is the last.
    whole = pieces(data)
    cut = data[:HEADER_BYTES] + b"".join(whole[:-1])
    with pytest.raises(SealError, match="ends before its last piece"):
        opened(cut)


def test_pieces_cannot_be_moved_left_out_or_repeated(small_pieces: int) -> None:
    data = sealed(os.urandom(200))
    head, (one, two, three, four) = data[:HEADER_BYTES], pieces(data)
    for forged in (
        head + two + one + three + four,
        head + one + three + four,
        head + one + one + two + three + four,
        head + four,
        head + one + two + three + four + four,
    ):
        with pytest.raises(SealError):
            opened(forged)


def test_a_piece_of_another_file_does_not_open_even_under_the_same_passphrase(
    small_pieces: int,
) -> None:
    first, second = sealed(os.urandom(100)), sealed(os.urandom(100))
    forged = first[:HEADER_BYTES] + pieces(second)[0] + pieces(first)[1]
    with pytest.raises(SealError, match="wrong passphrase, or the file was changed"):
        opened(forged)
    # Nor the pieces of one under the header of the other.
    with pytest.raises(SealError):
        opened(second[:HEADER_BYTES] + first[HEADER_BYTES:])


def test_anything_after_the_last_piece_is_refused() -> None:
    data = sealed(b"all of it")
    with pytest.raises(SealError, match="more after the last piece"):
        opened(data + b"\x00")


@pytest.mark.parametrize(
    "data",
    [b"", b"AFBK", MAGIC, b"PGDMP" + bytes(40), b"AFBK2\n" + bytes(40)],
)
def test_what_is_no_sealed_file_is_refused_as_that(data: bytes) -> None:
    with pytest.raises(SealError, match="not a sealed file"):
        opened(data)


def test_a_piece_that_claims_an_impossible_length_is_refused_before_it_is_read() -> None:
    data = sealed(b"x")
    for length in (0, TAG_BYTES - 1, PIECE_BYTES + TAG_BYTES + 1, 2**32 - 1):
        forged = data[:HEADER_BYTES] + struct.pack(">I", length) + data[HEADER_BYTES + 4 :]
        with pytest.raises(SealError, match="the file was changed"):
            opened(forged)


def test_a_source_that_gives_its_bytes_a_few_at_a_time_is_read_whole(small_pieces: int) -> None:
    class Dribble(io.RawIOBase):
        def __init__(self, data: bytes) -> None:
            self._data = io.BytesIO(data)

        def read(self, size: int = -1) -> bytes:
            return self._data.read(min(size, 7) if size > 0 else 7)

    plain = os.urandom(300)
    target = io.BytesIO()
    seal(Dribble(plain), target, PASSPHRASE)  # type: ignore[arg-type]
    assert len(pieces(target.getvalue())) == 5
    out = io.BytesIO()
    unseal(Dribble(target.getvalue()), out, PASSPHRASE)  # type: ignore[arg-type]
    assert out.getvalue() == plain


def test_the_key_is_made_the_slow_way_from_the_passphrase() -> None:
    assert (sealed_stream.SCRYPT_N, sealed_stream.SCRYPT_R, sealed_stream.SCRYPT_P) == (2**15, 8, 1)
    assert (sealed_stream.KEY_BYTES, sealed_stream.SALT_BYTES) == (32, 16)


def test_a_file_of_more_pieces_than_the_counter_holds_is_not_sealed(
    small_pieces: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sealed_stream, "MAX_PIECES", 2)
    assert opened(sealed(os.urandom(128))) != b""
    with pytest.raises(SealError, match="too large to seal"):
        seal(io.BytesIO(os.urandom(129)), io.BytesIO(), PASSPHRASE)

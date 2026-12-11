"""The command that seals and opens a backup (docs/BACKUP.md)."""

import io

import pytest

from apps.backup.__main__ import PASSPHRASE_VARIABLE, main

PASSPHRASE = "correct horse battery staple 42"


def run(action: str, data: bytes) -> tuple[int, bytes]:
    target = io.BytesIO()
    return main([action], source=io.BytesIO(data), target=target), target.getvalue()


def test_what_is_sealed_is_opened_again(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(PASSPHRASE_VARIABLE, PASSPHRASE)
    code, sealed = run("seal", b"the dump")
    assert code == 0
    assert b"the dump" not in sealed
    assert run("open", sealed) == (0, b"the dump")
    # Checking a file opens all of it and gives none of it out.
    assert run("verify", sealed) == (0, b"")
    assert capsys.readouterr().err == "opens: 8 bytes\n"


def test_a_file_that_does_not_open_is_an_error_with_a_reason_and_no_content(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(PASSPHRASE_VARIABLE, PASSPHRASE)
    sealed = run("seal", b"the dump")[1]
    monkeypatch.setenv(PASSPHRASE_VARIABLE, "another passphrase, as long")
    for action in ("open", "verify"):
        assert run(action, sealed) == (1, b"")
        said = capsys.readouterr().err
        assert said == "refused: wrong passphrase, or the file was changed\n"
    assert run("open", b"not sealed at all")[0] == 1
    assert capsys.readouterr().err == "refused: not a sealed file\n"


def test_the_passphrase_comes_from_the_environment_and_from_nowhere_else(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(PASSPHRASE_VARIABLE, raising=False)
    assert run("seal", b"x") == (2, b"")
    assert capsys.readouterr().err == "AF_BACKUP_PASSWORD is not set\n"
    monkeypatch.setenv(PASSPHRASE_VARIABLE, PASSPHRASE)
    # No argument takes one, and nothing else is a command.
    for arguments in ([], ["seal", PASSPHRASE], ["--password", PASSPHRASE], ["delete"]):
        assert main(arguments, source=io.BytesIO(b"x"), target=io.BytesIO()) == 2
        said = capsys.readouterr().err
        assert said == "usage: python -m apps.backup seal|open|verify\n"
        assert PASSPHRASE not in said
    monkeypatch.setenv(PASSPHRASE_VARIABLE, "short")
    assert run("seal", b"x")[0] == 1
    assert "fewer than 20 characters" in capsys.readouterr().err

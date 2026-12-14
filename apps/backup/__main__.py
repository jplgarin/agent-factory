"""Seal what comes in, or open it (docs/BACKUP.md).

    python -m apps.backup seal    < plain   > sealed
    python -m apps.backup open    < sealed  > plain
    python -m apps.backup verify  < sealed

The passphrase is read from AF_BACKUP_PASSWORD and from nowhere else: not from an
argument, which other processes of the machine can see. `scripts/backup.sh` runs this in
a container with no network and nothing mounted.
"""

import os
import sys
from collections.abc import Sequence
from typing import BinaryIO

from integrations.crypto.sealed_stream import SealError, seal, unseal

PASSPHRASE_VARIABLE = "AF_BACKUP_PASSWORD"  # noqa: S105
ACTIONS = ("seal", "open", "verify")


class _Nowhere:
    """Takes what is written to it and keeps none of it."""

    def write(self, data: bytes) -> int:
        return len(data)


def main(
    argv: Sequence[str] | None = None,
    *,
    source: BinaryIO | None = None,
    target: BinaryIO | None = None,
) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1 or arguments[0] not in ACTIONS:
        print(f"usage: python -m apps.backup {'|'.join(ACTIONS)}", file=sys.stderr)
        return 2
    passphrase = os.environ.get(PASSPHRASE_VARIABLE, "")
    if not passphrase:
        print(f"{PASSPHRASE_VARIABLE} is not set", file=sys.stderr)
        return 2
    coming = source or sys.stdin.buffer
    going = target or sys.stdout.buffer
    try:
        if arguments[0] == "seal":
            seal(coming, going, passphrase)
        elif arguments[0] == "open":
            unseal(coming, going, passphrase)
        else:
            count = unseal(coming, _Nowhere(), passphrase)
            print(f"opens: {count} bytes", file=sys.stderr)
        going.flush()
    except SealError as error:
        # The reason, which is one of a fixed few. Never the passphrase or any content.
        print(f"refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

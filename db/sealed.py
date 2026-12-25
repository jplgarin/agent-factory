"""A sealed value as the columns of a row (ADR 0005).

What is in it was encrypted outside the database, with a key the database never sees.
"""

from typing import Any

from integrations.crypto.envelope import Envelope


def envelope_of(row: Any) -> Envelope:
    """The sealed value a row holds."""
    return Envelope(
        key_version=row.key_version,
        wrapped_key=bytes(row.wrapped_key),
        nonce=bytes(row.nonce),
        ciphertext=bytes(row.ciphertext),
    )


def envelope_columns(envelope: Envelope) -> dict[str, Any]:
    """A sealed value as the columns it is stored in."""
    return {
        "key_version": envelope.key_version,
        "wrapped_key": envelope.wrapped_key,
        "nonce": envelope.nonce,
        "ciphertext": envelope.ciphertext,
    }

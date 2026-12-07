"""Stored mailbox credentials and authorisations under way (ADR 0005, ADR 0007).

Everything here runs on a connection of one space's worker role. The secrets arrive already
encrypted: this module never sees a key or a plaintext.
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.space import Space
from db.models import MailboxAuthFlowRow, MailboxCredentialRow
from integrations.crypto.envelope import Envelope, KeyRing

CREDENTIALS_TABLE = "mailbox_credentials"
AUTH_FLOWS_TABLE = "mailbox_auth_flows"
GOOGLE_REFRESH_TOKEN = "google_refresh_token"  # noqa: S105 - the name of a kind of secret


@dataclass(frozen=True)
class StoredCredential:
    mailbox_id: str
    kind: str
    scopes: frozenset[str]
    envelope: Envelope
    updated_at: datetime
    refused_at: datetime | None


@dataclass(frozen=True)
class AuthFlow:
    """A consumed authorisation flow. `live` is false if it had expired by then."""

    id: UUID
    mailbox_id: str
    redirect_uri: str
    envelope: Envelope
    live: bool


def state_hash(state: str) -> bytes:
    """Flows are found by the hash of their state, so the table holds nothing a reader
    could send back to complete someone else's authorisation."""
    return hashlib.sha256(state.encode()).digest()


def _envelope(row: Any) -> Envelope:
    return Envelope(
        key_version=row.key_version,
        wrapped_key=bytes(row.wrapped_key),
        nonce=bytes(row.nonce),
        ciphertext=bytes(row.ciphertext),
    )


def _columns(envelope: Envelope) -> dict[str, Any]:
    return {
        "key_version": envelope.key_version,
        "wrapped_key": envelope.wrapped_key,
        "nonce": envelope.nonce,
        "ciphertext": envelope.ciphertext,
    }


async def store_credential(
    conn: AsyncConnection,
    *,
    space: Space,
    mailbox_id: str,
    kind: str,
    scopes: frozenset[str],
    envelope: Envelope,
) -> None:
    """Keep the credential of a mailbox, replacing the one it had. A mailbox that had been
    refused is usable again."""
    secret = _columns(envelope) | {"kind": kind, "scopes": " ".join(sorted(scopes))}
    await conn.execute(
        insert(MailboxCredentialRow)
        .values(space=space, mailbox_id=mailbox_id, **secret)
        .on_conflict_do_update(
            index_elements=[MailboxCredentialRow.space, MailboxCredentialRow.mailbox_id],
            set_=secret | {"updated_at": func.now(), "refused_at": None},
        )
    )


async def get_credential(
    conn: AsyncConnection, space: Space, mailbox_id: str
) -> StoredCredential | None:
    row = (
        await conn.execute(
            select(MailboxCredentialRow).where(
                MailboxCredentialRow.space == space, MailboxCredentialRow.mailbox_id == mailbox_id
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return StoredCredential(
        mailbox_id=row.mailbox_id,
        kind=row.kind,
        scopes=frozenset(row.scopes.split()),
        envelope=_envelope(row),
        updated_at=row.updated_at,
        refused_at=row.refused_at,
    )


async def refuse_credential(
    conn: AsyncConnection, space: Space, credential: StoredCredential
) -> bool:
    """Record that the provider refuses this credential, so that it is not tried again.
    False if the mailbox holds another credential by now: a new authorisation came in
    meanwhile, and the refusal was of the old one."""
    result = await conn.execute(
        update(MailboxCredentialRow)
        .where(
            MailboxCredentialRow.space == space,
            MailboxCredentialRow.mailbox_id == credential.mailbox_id,
            MailboxCredentialRow.updated_at == credential.updated_at,
            MailboxCredentialRow.refused_at.is_(None),
        )
        .values(refused_at=func.now())
    )
    return isinstance(result, CursorResult) and result.rowcount == 1


async def credential_states(conn: AsyncConnection, space: Space) -> dict[str, bool]:
    """For each mailbox of the space that holds a credential: whether it is refused."""
    rows = await conn.execute(
        select(MailboxCredentialRow.mailbox_id, MailboxCredentialRow.refused_at).where(
            MailboxCredentialRow.space == space
        )
    )
    return {mailbox_id: refused_at is not None for mailbox_id, refused_at in rows}


async def rewrap_credentials(conn: AsyncConnection, keys: KeyRing) -> int:
    """Put every credential of the space under the current key version and return how many
    were changed. The secrets themselves are not decrypted (ADR 0005, rotation)."""
    rows = await conn.execute(
        select(MailboxCredentialRow)
        .where(
            MailboxCredentialRow.space == keys.space,
            MailboxCredentialRow.key_version != keys.current_version,
        )
        .with_for_update()
    )
    changed = 0
    for row in rows:
        fresh = keys.rewrap(_envelope(row), table=CREDENTIALS_TABLE, record_id=row.mailbox_id)
        await conn.execute(
            update(MailboxCredentialRow)
            .where(
                MailboxCredentialRow.space == keys.space,
                MailboxCredentialRow.mailbox_id == row.mailbox_id,
            )
            .values(key_version=fresh.key_version, wrapped_key=fresh.wrapped_key)
        )
        changed += 1
    return changed


async def open_auth_flow(
    conn: AsyncConnection,
    *,
    space: Space,
    flow_id: UUID,
    mailbox_id: str,
    state: str,
    redirect_uri: str,
    envelope: Envelope,
    lifetime: timedelta,
) -> datetime:
    """Record an authorisation that has begun and return when it expires. The clock is the
    database's."""
    result = await conn.execute(
        insert(MailboxAuthFlowRow)
        .values(
            space=space,
            id=flow_id,
            mailbox_id=mailbox_id,
            state_hash=state_hash(state),
            redirect_uri=redirect_uri,
            expires_at=func.now() + lifetime,
            **_columns(envelope),
        )
        .returning(MailboxAuthFlowRow.expires_at)
    )
    return result.scalar_one()


async def consume_auth_flow(conn: AsyncConnection, space: Space, state: str) -> AuthFlow | None:
    """Take the flow that was begun with `state`, once. None if there is none or it was
    used already. A flow past its time is used up too, and comes back as not live."""
    row = (
        await conn.execute(
            update(MailboxAuthFlowRow)
            .where(
                MailboxAuthFlowRow.space == space,
                MailboxAuthFlowRow.state_hash == state_hash(state),
                MailboxAuthFlowRow.consumed_at.is_(None),
            )
            .values(consumed_at=func.now())
            .returning(
                MailboxAuthFlowRow.id,
                MailboxAuthFlowRow.mailbox_id,
                MailboxAuthFlowRow.redirect_uri,
                MailboxAuthFlowRow.key_version,
                MailboxAuthFlowRow.wrapped_key,
                MailboxAuthFlowRow.nonce,
                MailboxAuthFlowRow.ciphertext,
                (MailboxAuthFlowRow.expires_at > func.now()).label("live"),
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return AuthFlow(
        id=row.id,
        mailbox_id=row.mailbox_id,
        redirect_uri=row.redirect_uri,
        envelope=_envelope(row),
        live=row.live,
    )

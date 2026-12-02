"""The journal of tool calls (ADR 0001, decision 4).

Before a tool runs, the intent is stored under the call's idempotency key. After it answers,
the answer is stored under the same key. A repeated activity finds one of three things:
nothing (run the tool), the intent alone (the tool may or may not have run), or the answer
(return it without running the tool again).
"""

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.effect import ToolEffectStatus
from core.domain.space import Space
from db.models import ToolEffectRow

_ROW = ToolEffectRow


class EffectState(StrEnum):
    NEW = "new"
    STARTED = "started"
    FINISHED = "finished"


class EffectConflictError(Exception):
    """An idempotency key is being reused for another call: a bug in the caller."""


@dataclass(frozen=True)
class StoredOutput:
    output: str
    is_error: bool
    error_type: str | None
    untrusted: bool
    full_chars: int | None
    full_sha256: str | None


@dataclass(frozen=True)
class Claim:
    state: EffectState
    stored: StoredOutput | None = None


def arguments_hash(canonical_arguments: str) -> bytes:
    return hashlib.sha256(canonical_arguments.encode()).digest()


async def claim_effect(
    conn: AsyncConnection,
    *,
    space: Space,
    key: str,
    run_id: UUID,
    step_no: int,
    tool: str,
    arguments_sha256: bytes,
) -> Claim:
    """Write the intent to run one tool call, or report what an earlier attempt left."""
    inserted = await conn.execute(
        insert(_ROW)
        .values(
            space=space,
            idempotency_key=key,
            run_id=run_id,
            step_no=step_no,
            tool=tool,
            arguments_sha256=arguments_sha256,
            status=ToolEffectStatus.STARTED,
        )
        .on_conflict_do_nothing()
        .returning(_ROW.idempotency_key)
    )
    if inserted.one_or_none() is not None:
        return Claim(EffectState.NEW)
    row = (
        await conn.execute(
            select(
                _ROW.run_id,
                _ROW.tool,
                _ROW.arguments_sha256,
                _ROW.status,
                _ROW.output,
                _ROW.is_error,
                _ROW.error_type,
                _ROW.untrusted,
                _ROW.full_chars,
                _ROW.full_sha256,
            ).where(_ROW.space == space, _ROW.idempotency_key == key)
        )
    ).one_or_none()
    if row is None or (row.run_id, row.tool, bytes(row.arguments_sha256)) != (
        run_id,
        tool,
        arguments_sha256,
    ):
        raise EffectConflictError(f"idempotency key {key} belongs to another call")
    if row.status is ToolEffectStatus.STARTED:
        return Claim(EffectState.STARTED)
    return Claim(
        EffectState.FINISHED,
        StoredOutput(
            output=row.output,
            is_error=row.is_error,
            error_type=row.error_type,
            untrusted=row.untrusted,
            full_chars=row.full_chars,
            full_sha256=None if row.full_sha256 is None else bytes(row.full_sha256).hex(),
        ),
    )


async def finish_effect(
    conn: AsyncConnection, *, space: Space, key: str, result: StoredOutput
) -> None:
    """Store the answer of a tool call. The first answer stands: a finished entry never
    changes."""
    await conn.execute(
        update(_ROW)
        .where(
            _ROW.space == space,
            _ROW.idempotency_key == key,
            _ROW.status == ToolEffectStatus.STARTED,
        )
        .values(
            status=ToolEffectStatus.FINISHED,
            output=result.output,
            is_error=result.is_error,
            error_type=result.error_type,
            untrusted=result.untrusted,
            full_chars=result.full_chars,
            full_sha256=None if result.full_sha256 is None else bytes.fromhex(result.full_sha256),
            finished_at=func.now(),
        )
    )

"""Approvals in Postgres (SPEC 4.6, PLAN M4).

A worker opens an approval and may let it expire. Only the gateway's role can record the
owner's decision: `approval_decide` cannot be called by a worker's role, and no role may
update the table directly (docs/DATABASE.md).
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from core.domain.approval import Approval, ApprovalStatus
from core.domain.space import Space
from db.models import ApprovalRow

_COLUMNS = (
    ApprovalRow.id,
    ApprovalRow.space,
    ApprovalRow.task_id,
    ApprovalRow.run_id,
    ApprovalRow.payload,
    ApprovalRow.status,
    ApprovalRow.requested_at,
    ApprovalRow.expires_at,
    ApprovalRow.decided_by,
    ApprovalRow.decided_at,
)
_NOT_FOUND = "P0002"
_CONFLICT = "55000"


@dataclass(frozen=True)
class ApprovalRecord:
    """A stored approval with the tool call it is for."""

    approval: Approval
    call_id: str
    tool: str


class ApprovalNotFoundError(Exception):
    pass


class ApprovalConflictError(Exception):
    """The approval was already decided the other way, or has expired."""


def _sqlstate(error: DBAPIError) -> str | None:
    return getattr(error.orig, "sqlstate", None)


async def open_approval(
    conn: AsyncConnection, approval: Approval, *, call_id: str, tool: str
) -> None:
    """Store a pending approval. Opening the same approval again changes nothing."""
    if approval.status is not ApprovalStatus.PENDING:
        raise ValueError("an approval is opened as pending")
    await conn.execute(
        insert(ApprovalRow)
        .values(
            id=approval.id,
            space=approval.space,
            task_id=approval.task_id,
            run_id=approval.run_id,
            call_id=call_id,
            tool=tool,
            payload=approval.payload,
            status=ApprovalStatus.PENDING,
            requested_at=approval.requested_at,
            expires_at=approval.expires_at,
        )
        .on_conflict_do_nothing()
    )


async def expire_approval(conn: AsyncConnection, approval_id: UUID) -> ApprovalStatus:
    """Turn a pending approval into an expired one. Returns the status it has afterwards:
    an approval that was decided in the meantime keeps its decision."""
    try:
        status = await conn.scalar(text("SELECT approval_expire(:id)").bindparams(id=approval_id))
    except DBAPIError as error:
        if _sqlstate(error) == _NOT_FOUND:
            raise ApprovalNotFoundError(str(approval_id)) from None
        raise
    return ApprovalStatus(status)


async def decide_approval(
    conn: AsyncConnection, approval_id: UUID, *, approved: bool, decided_by: str
) -> ApprovalStatus:
    """Record the owner's decision. Works only on a connection of the gateway's role."""
    try:
        status = await conn.scalar(
            text("SELECT approval_decide(:id, :approved, :by)").bindparams(
                id=approval_id, approved=approved, by=decided_by
            )
        )
    except DBAPIError as error:
        if _sqlstate(error) == _NOT_FOUND:
            raise ApprovalNotFoundError(str(approval_id)) from None
        if _sqlstate(error) == _CONFLICT:
            raise ApprovalConflictError(str(error.orig).splitlines()[0]) from None
        raise
    return ApprovalStatus(status)


def _record(row: Any) -> ApprovalRecord:
    data = row._asdict()
    call_id, tool = data.pop("call_id"), data.pop("tool")
    return ApprovalRecord(Approval.model_validate(data), call_id, tool)


async def get_approval(
    conn: AsyncConnection, space: Space, approval_id: UUID
) -> ApprovalRecord | None:
    row = (
        await conn.execute(
            select(*_COLUMNS, ApprovalRow.call_id, ApprovalRow.tool).where(
                ApprovalRow.space == space, ApprovalRow.id == approval_id
            )
        )
    ).one_or_none()
    return None if row is None else _record(row)


async def list_approvals(
    conn: AsyncConnection, space: Space, *, pending_only: bool, limit: int
) -> list[ApprovalRecord]:
    """Approvals of the space, newest first."""
    statement = (
        select(*_COLUMNS, ApprovalRow.call_id, ApprovalRow.tool)
        .where(ApprovalRow.space == space)
        .order_by(ApprovalRow.requested_at.desc(), ApprovalRow.id)
        .limit(limit)
    )
    if pending_only:
        statement = statement.where(ApprovalRow.status == ApprovalStatus.PENDING)
    return [_record(row) for row in await conn.execute(statement)]

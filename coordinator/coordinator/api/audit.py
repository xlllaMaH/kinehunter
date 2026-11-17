"""Журнал аудита для администратора (6.21)."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import func, select

from coordinator.api.deps import RequireAdmin, SessionDep
from coordinator.api.schemas import AuditOut, AuditPage
from coordinator.db.models import AuditLog
from coordinator.domain.enums import OperationResult

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("", response_model=AuditPage, dependencies=[RequireAdmin])
async def list_audit(
    session: SessionDep,
    username: Annotated[str | None, Query(max_length=100)] = None,
    action: Annotated[str | None, Query(max_length=64)] = None,
    results: Annotated[list[OperationResult] | None, Query(alias="result")] = None,
    ts_from: datetime | None = None,
    ts_to: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuditPage:
    """Действия пользователей от новых к старым; фильтры: логин, действие, результат, время."""
    query = select(AuditLog)
    if username:
        query = query.where(AuditLog.username == username.strip().lower())
    if action:
        query = query.where(AuditLog.action == action)
    if results:
        query = query.where(AuditLog.result.in_(results))
    if ts_from is not None:
        query = query.where(AuditLog.ts >= ts_from)
    if ts_to is not None:
        query = query.where(AuditLog.ts <= ts_to)
    rows = (
        await session.scalars(
            query.order_by(AuditLog.ts.desc(), AuditLog.id.desc()).limit(limit).offset(offset)
        )
    ).all()
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    return AuditPage(
        items=[AuditOut.model_validate(r, from_attributes=True) for r in rows],
        total=int(total or 0),
        limit=limit,
        offset=offset,
    )

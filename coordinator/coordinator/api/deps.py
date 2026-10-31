"""Общие зависимости эндпоинтов."""

from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.session import get_session

# Одна сессия и одна транзакция на запрос: коммит при успехе, откат при исключении
SessionDep = Annotated[AsyncSession, Depends(get_session)]

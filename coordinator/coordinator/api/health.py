"""Проверка живости: Postgres (SELECT 1) и Redis (PING)."""

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import text

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

CHECK_TIMEOUT = 3  # секунд на одну проверку: зависшая зависимость не вешает /health

CheckResult = Literal["ok", "error"]


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    postgres: CheckResult
    redis: CheckResult


async def _check_postgres(request: Request) -> CheckResult:
    try:
        async with asyncio.timeout(CHECK_TIMEOUT):
            async with request.app.state.session_factory() as session:
                await session.execute(text("SELECT 1"))
    except Exception as exc:
        # в лог только тип ошибки: текст может содержать адрес и учётные данные
        logger.warning("health: postgres check failed: %s", type(exc).__name__)
        return "error"
    return "ok"


async def _check_redis(request: Request) -> CheckResult:
    try:
        async with asyncio.timeout(CHECK_TIMEOUT):
            await request.app.state.redis.ping()
    except Exception as exc:
        logger.warning("health: redis check failed: %s", type(exc).__name__)
        return "error"
    return "ok"


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={503: {"model": HealthResponse, "description": "Зависимость недоступна"}},
)
async def health(request: Request, response: Response) -> HealthResponse:
    postgres, redis = await asyncio.gather(_check_postgres(request), _check_redis(request))
    healthy = postgres == "ok" and redis == "ok"
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return HealthResponse(
        status="ok" if healthy else "degraded",
        postgres=postgres,
        redis=redis,
    )

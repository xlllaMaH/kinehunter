"""Общие зависимости эндпоинтов: сессия и проверка токена агента."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.api.errors import ApiError
from coordinator.db.models import Worker
from coordinator.db.repo import workers
from coordinator.db.session import get_session
from coordinator.security import hash_token, token_matches, worker_id_from_token

# Одна сессия и одна транзакция на запрос: коммит при успехе, откат при исключении
SessionDep = Annotated[AsyncSession, Depends(get_session)]

_BEARER = {"WWW-Authenticate": "Bearer"}
# Для несуществующего агента сравниваем с этим хешем: ответ не выдаёт, есть ли такой id
_DUMMY_HASH = hash_token("no-such-worker")


def _unauthorized(code: str, detail: str) -> ApiError:
    return ApiError(401, code, detail, headers=_BEARER)


def _bearer_token(authorization: str | None) -> str:
    if authorization is None:
        raise _unauthorized("missing_token", "authorization header is required")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized("invalid_token", "expected an Authorization: Bearer header")
    return token.strip()


def _old_token_matches(worker: Worker, token: str) -> bool:
    """Прежний токен после ротации, пока не истёк его короткий срок."""
    expires = worker.prev_token_expires_at
    return (
        worker.prev_token_hash is not None
        and expires is not None
        and expires > datetime.now(UTC)
        and token_matches(token, worker.prev_token_hash)
    )


async def authenticate_worker(
    session: AsyncSession, worker_id: int, authorization: str | None
) -> Worker:
    """Проверяет токен агента из заголовка Authorization и сверяет его с id из пути.

    Нет заголовка, токен чужого вида, неизвестный агент или не тот секрет это 401 с одним и тем
    же ответом. Верный токен другого агента это 403: агент не может действовать от чужого имени.
    Отключённый оператором агент аутентифицируется, но блоков не получает (это решает lease).
    """
    token = _bearer_token(authorization)
    token_worker_id = worker_id_from_token(token)
    if token_worker_id is None:
        raise _unauthorized("invalid_token", "invalid token")
    worker = await workers.get_by_id(session, token_worker_id)
    stored_hash = _DUMMY_HASH if worker is None else worker.token_hash
    if worker is None or not (
        token_matches(token, stored_hash) or _old_token_matches(worker, token)
    ):
        raise _unauthorized("invalid_token", "invalid token")
    if worker.id != worker_id:
        raise ApiError(403, "wrong_worker", "the token belongs to another worker")
    return worker


async def current_worker(
    worker_id: int,
    session: SessionDep,
    authorization: Annotated[str | None, Header()] = None,
) -> Worker:
    """Агент запроса: токен из заголовка, id из пути `/api/workers/{worker_id}/...`."""
    return await authenticate_worker(session, worker_id, authorization)


CurrentWorker = Annotated[Worker, Depends(current_worker)]

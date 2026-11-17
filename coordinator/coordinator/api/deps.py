"""Общие зависимости эндпоинтов: сессия и проверка токена агента."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Cookie, Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator import auth
from coordinator.api.errors import ApiError
from coordinator.db.models import Role, User, UserRole, Worker
from coordinator.db.repo import workers
from coordinator.db.session import get_session
from coordinator.domain.auth import AuthUser, has_role
from coordinator.domain.enums import RoleName
from coordinator.security import hash_token, secrets_match, token_matches, worker_id_from_token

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


async def load_user(session: AsyncSession, user_id: int, csrf: str = "") -> AuthUser | None:
    """Активный пользователь и его роли из базы (права проверяются по базе, не по токену)."""
    user = await session.get(User, user_id)
    if user is None or not user.is_active:
        return None
    roles = await session.scalars(
        select(Role.name)
        .join(UserRole, UserRole.role_id == Role.id)
        .where(UserRole.user_id == user_id)
    )
    return AuthUser(id=user.id, username=user.username, roles=frozenset(roles), csrf=csrf)


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def check_csrf(request: Request, claims: auth.TokenClaims) -> None:
    """Двойная отправка: на изменяющем запросе заголовок X-CSRF-Token должен совпасть и с cookie
    csrf_token, и со значением внутри подписанного токена входа. Чужая страница cookie прочитать
    не может, поэтому не может и подставить заголовок."""
    if request.method in SAFE_METHODS:
        return
    header = request.headers.get(auth.CSRF_HEADER)
    cookie = request.cookies.get(auth.CSRF_COOKIE)
    if (
        not header
        or not cookie
        or not secrets_match(header, cookie)
        or not secrets_match(header, claims.csrf)
    ):
        raise ApiError(403, "csrf_failed", "missing or invalid CSRF token")


async def current_user(
    request: Request,
    session: SessionDep,
    access_token: Annotated[str | None, Cookie()] = None,
) -> AuthUser:
    """Пользователь запроса по cookie входа. Нет cookie, чужой токен, просрочка и отключённый
    пользователь дают один и тот же 401."""
    settings = request.app.state.settings
    if settings.jwt_secret is None:
        raise ApiError(503, "auth_disabled", "login is not configured")
    if access_token is None:
        raise ApiError(401, "not_authenticated", "login required")
    try:
        claims = auth.read_token(settings, access_token)
    except auth.TokenError as exc:
        raise ApiError(401, "not_authenticated", "login required") from exc
    user = await load_user(session, claims.user_id, claims.csrf)
    if user is None:
        raise ApiError(401, "not_authenticated", "login required")
    request.state.audit_user = user  # аудит увидит и отказ по CSRF или роли
    check_csrf(request, claims)
    return user


CurrentUser = Annotated[AuthUser, Depends(current_user)]


def require_role(required: RoleName) -> Callable[[AuthUser], Awaitable[AuthUser]]:
    """Зависимость: пользователь вошёл и имеет роль не ниже `required` (admin включает operator,
    operator включает viewer). Нет входа это 401, мало прав это 403."""

    async def dependency(user: CurrentUser) -> AuthUser:
        if not has_role(user.roles, required):
            raise ApiError(403, "forbidden", f"the {required.value} role is required")
        return user

    return dependency


# Для декоратора эндпоинта: @router.post(..., dependencies=[RequireOperator])
RequireViewer = Depends(require_role(RoleName.VIEWER))
RequireOperator = Depends(require_role(RoleName.OPERATOR))
RequireAdmin = Depends(require_role(RoleName.ADMIN))

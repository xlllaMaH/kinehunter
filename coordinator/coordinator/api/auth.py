"""Вход и выход пользователей веб-интерфейса (6.18). Токен живёт в httpOnly cookie."""

import logging
import time
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Cookie, Request, Response
from redis.asyncio import Redis
from sqlalchemy import select

from coordinator import auth
from coordinator.api.deps import CurrentUser, SessionDep, load_user
from coordinator.api.errors import ApiError
from coordinator.api.schemas import LoginRequest, UserOut
from coordinator.config import Settings
from coordinator.db.models import User

logger = logging.getLogger("coordinator.auth")

router = APIRouter(prefix="/api/auth", tags=["auth"])

_BAD_LOGIN = ApiError(401, "invalid_credentials", "wrong username or password")


def _fail_key(request: Request, username: str) -> str:
    host = request.client.host if request.client else "unknown"
    return f"login:fail:{host}:{username}"


async def _locked(redis: Redis, key: str, limit: int) -> bool:
    try:
        return int(await redis.get(key) or 0) >= limit
    except Exception as exc:  # без Redis защита от подбора слабее, но вход работает
        logger.warning("login: cannot check the failure counter: %s", type(exc).__name__)
        return False


async def _count_failure(redis: Redis, key: str, lockout_s: int) -> None:
    try:
        await redis.incr(key)
        await redis.expire(key, lockout_s)
    except Exception as exc:
        logger.warning("login: cannot count the failure: %s", type(exc).__name__)


def set_login_cookie(
    response: Response, settings: Settings, token: str, csrf: str, max_age: int | None = None
) -> None:
    max_age = settings.jwt_ttl_s if max_age is None else max_age
    response.set_cookie(
        auth.ACCESS_COOKIE,
        token,
        max_age=max_age,
        httponly=True,  # скрипт страницы токен не прочтёт
        secure=settings.cookie_secure,
        samesite="strict",
        path="/",
    )
    # CSRF-токен страница читает сама и присылает в заголовке X-CSRF-Token (двойная отправка)
    response.set_cookie(
        auth.CSRF_COOKIE,
        csrf,
        max_age=max_age,
        httponly=False,
        secure=settings.cookie_secure,
        samesite="strict",
        path="/",
    )


@router.post("/login", response_model=UserOut)
async def login(
    body: LoginRequest, request: Request, response: Response, session: SessionDep
) -> UserOut:
    """Вход по логину и паролю: в ответ cookie с токеном. Любая причина отказа даёт одинаковый
    ответ, а после серии неудач вход с этого адреса на этот логин закрывается на время."""
    settings: Settings = request.app.state.settings
    if settings.jwt_secret is None:
        raise ApiError(503, "auth_disabled", "login is not configured")
    redis: Redis = request.app.state.redis
    username = body.username.strip().lower()
    request.state.audit_username = username  # пишется и при неудачном входе
    key = _fail_key(request, username)
    if await _locked(redis, key, settings.login_max_failures):
        raise ApiError(
            429,
            "too_many_attempts",
            "too many failed logins, try again later",
            headers={"Retry-After": str(settings.login_lockout_s)},
        )
    user = await session.scalar(select(User).where(User.username == username))
    valid = await auth.verify_password(None if user is None else user.password_hash, body.password)
    if user is None or not valid or not user.is_active:
        await _count_failure(redis, key, settings.login_lockout_s)
        raise _BAD_LOGIN
    if auth.needs_rehash(user.password_hash):
        user.password_hash = auth.hash_password(body.password)
    user.last_login_at = datetime.now(UTC)
    await session.flush()
    try:
        await redis.delete(key)
    except Exception as exc:
        logger.warning("login: cannot reset the failure counter: %s", type(exc).__name__)
    loaded = await load_user(session, user.id)
    assert loaded is not None
    request.state.audit_user = loaded
    csrf = auth.new_csrf_token()
    set_login_cookie(response, settings, auth.create_token(settings, user.id, csrf=csrf), csrf)
    return UserOut(
        id=loaded.id,
        username=loaded.username,
        roles=sorted(r.value for r in loaded.roles),
        csrf_token=csrf,
    )


@router.post("/logout", status_code=204)
async def logout(response: Response, _: CurrentUser) -> None:
    """Выход: cookie стирается (нужен вход и CSRF-токен). Токен короткоживущий и отдельно не
    отзывается."""
    response.delete_cookie(auth.ACCESS_COOKIE, path="/")
    response.delete_cookie(auth.CSRF_COOKIE, path="/")


@router.post("/refresh", response_model=UserOut)
async def refresh(
    request: Request,
    response: Response,
    user: CurrentUser,
    access_token: Annotated[str | None, Cookie()] = None,
) -> UserOut:
    """Продление сессии: новый токен с тем же CSRF-токеном и тем же временем входа. Вызывается,
    пока человек работает; дальше потолка `jwt_max_session_s` от ввода пароля продлить нельзя
    (401, нужен вход). Нужен действующий токен: просроченный не воскресить."""
    settings: Settings = request.app.state.settings
    assert access_token is not None  # CurrentUser уже проверил cookie
    claims = auth.read_token(settings, access_token)
    now = int(time.time())
    lifetime = auth.token_lifetime(settings, claims.auth_time, now)
    if lifetime <= 0:
        raise ApiError(401, "session_expired", "the session is too old, log in again")
    token = auth.create_token(
        settings, user.id, csrf=claims.csrf, now=now, auth_time=claims.auth_time
    )
    set_login_cookie(response, settings, token, claims.csrf, max_age=lifetime)
    return UserOut(
        id=user.id,
        username=user.username,
        roles=sorted(r.value for r in user.roles),
        csrf_token=claims.csrf,
    )


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser) -> UserOut:
    return UserOut(
        id=user.id,
        username=user.username,
        roles=sorted(r.value for r in user.roles),
        csrf_token=user.csrf,
    )

"""Пароли (argon2) и токены входа (JWT, HS256) пользователей веб-интерфейса.

Токен агента это другое: см. security.py. Здесь ничего не пишется в лог, а ошибки не содержат
ни пароля, ни токена.
"""

import asyncio
import secrets
import time
from dataclasses import dataclass

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from coordinator.config import Settings

ACCESS_COOKIE = "access_token"
CSRF_COOKIE = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
JWT_ALGORITHM = "HS256"
MIN_SECRET_LENGTH = 32

_hasher = PasswordHasher()
# Для несуществующего пользователя сверяем с этим хешем: время ответа не выдаёт, есть ли логин
_DUMMY_HASH = _hasher.hash("no-such-user-password")


class TokenError(Exception):
    """Токен недействителен: подделан, просрочен или не нашего вида."""


@dataclass(frozen=True)
class TokenClaims:
    user_id: int
    expires_at: int
    csrf: str
    # Когда пользователь ввёл пароль: продления его не сдвигают, от него считается потолок сессии
    auth_time: int


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def _verify(stored_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(stored_hash or _DUMMY_HASH, password) and stored_hash is not None
    except (VerificationError, InvalidHashError):
        return False


async def verify_password(stored_hash: str | None, password: str) -> bool:
    """Проверка пароля в потоке: argon2 намеренно тяжёлый и не должен вешать цикл событий.

    `None` вместо хеша (нет такого пользователя) всё равно тратит то же время.
    """
    return await asyncio.to_thread(_verify, stored_hash, password)


def needs_rehash(stored_hash: str) -> bool:
    return _hasher.check_needs_rehash(stored_hash)


def secret_of(settings: Settings) -> str | None:
    secret = settings.jwt_secret
    return None if secret is None else secret.get_secret_value()


def new_csrf_token() -> str:
    """Случайный CSRF-токен: попадает и в подписанный токен входа, и в cookie для страницы."""
    return secrets.token_urlsafe(24)


def token_lifetime(settings: Settings, auth_time: int, now: int) -> int:
    """Сколько секунд проживёт токен, выданный сейчас: обычный срок, но не дальше потолка сессии
    (от момента ввода пароля). Ноль или меньше значит, что сессию продлевать уже нельзя."""
    return min(settings.jwt_ttl_s, auth_time + settings.jwt_max_session_s - now)


def create_token(
    settings: Settings,
    user_id: int,
    *,
    csrf: str | None = None,
    now: float | None = None,
    auth_time: int | None = None,
) -> str:
    """Новый токен. Без `auth_time` это вход по паролю, с ним это продление прежней сессии."""
    secret = secret_of(settings)
    if secret is None:
        raise RuntimeError("JWT_SECRET is not configured")
    issued = int(time.time() if now is None else now)
    started = issued if auth_time is None else auth_time
    payload = {
        "sub": str(user_id),
        "iat": issued,
        "exp": issued + token_lifetime(settings, started, issued),
        "auth_time": started,
        "jti": secrets.token_urlsafe(8),
        "csrf": csrf or new_csrf_token(),
    }
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def read_token(settings: Settings, token: str) -> TokenClaims:
    """Проверяет подпись и срок. Алгоритм жёстко HS256: подмена на none или RS не пройдёт."""
    secret = secret_of(settings)
    if secret is None:
        raise TokenError("auth is not configured")
    try:
        data = jwt.decode(
            token,
            secret,
            algorithms=[JWT_ALGORITHM],
            options={"require": ["exp", "iat", "sub", "csrf"]},
        )
        return TokenClaims(
            user_id=int(data["sub"]),
            expires_at=int(data["exp"]),
            csrf=str(data["csrf"]),
            # у токенов, выданных до появления продления, поля нет: считаем от выдачи
            auth_time=int(data.get("auth_time", data["iat"])),
        )
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise TokenError("invalid token") from exc

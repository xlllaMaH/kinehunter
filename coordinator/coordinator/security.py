"""Токены агентов и общий ключ регистрации.

Токен имеет вид `{worker_id}.{случайная часть}`: по id быстро находится агент, а в базе лежит
только SHA-256 токена. Быстрого хеша достаточно, потому что токен случайный и длинный, а
не пароль, который придумал человек (для паролей пользователей нужен argon2).
"""

import hashlib
import hmac
import secrets

TOKEN_RANDOM_BYTES = 32


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_token(worker_id: int) -> tuple[str, str]:
    """Новый токен агента и его хеш для базы. Сам токен показывается агенту один раз."""
    token = f"{worker_id}.{secrets.token_urlsafe(TOKEN_RANDOM_BYTES)}"
    return token, hash_token(token)


def worker_id_from_token(token: str) -> int | None:
    """Id агента из токена или None, если токен не нашего вида. Подлинность не проверяет."""
    prefix, dot, rest = token.partition(".")
    if not dot or not rest or not prefix.isascii() or not prefix.isdigit():
        return None
    return int(prefix)


def token_matches(token: str, stored_hash: str | None) -> bool:
    """Сравнение за постоянное время. Нет сохранённого хеша значит токен не подходит."""
    if stored_hash is None:
        return False
    return hmac.compare_digest(hash_token(token), stored_hash)


def secrets_match(supplied: str, expected: str) -> bool:
    """Сравнение секретов за постоянное время, в том числе при разной длине и не-ASCII."""
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))

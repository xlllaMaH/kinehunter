"""Роли пользователей веб-интерфейса: чистая логика без БД и HTTP (6.18, 6.20).

Роли вложены: admin может всё, что operator, а operator всё, что viewer.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from coordinator.domain.enums import RoleName

_RANK = {RoleName.VIEWER: 1, RoleName.OPERATOR: 2, RoleName.ADMIN: 3}


@dataclass(frozen=True)
class AuthUser:
    """Вошедший пользователь: то, что нужно эндпоинтам. Хеша пароля тут нет."""

    id: int
    username: str
    roles: frozenset[RoleName]
    csrf: str = ""  # токен защиты от CSRF из токена входа


def best_rank(roles: Iterable[RoleName]) -> int:
    return max((_RANK[r] for r in roles), default=0)


def has_role(roles: Iterable[RoleName], required: RoleName) -> bool:
    """Достаточно ли ролей: старшая роль включает младшие."""
    return best_rank(roles) >= _RANK[required]

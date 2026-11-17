"""Защита от выхода за пределы мока: список разрешённых хостов и потолок RPS.

Потолок RPS зашит в код намеренно: его нельзя поднять ни конфигом, ни переменной окружения.
"""

import os
from collections.abc import Mapping
from urllib.parse import urlsplit

ALLOWED_TARGET_HOSTS_ENV = "ALLOWED_TARGET_HOSTS"
DEFAULT_ALLOWED_TARGET_HOSTS: frozenset[str] = frozenset({"mock"})

# Суммарный потолок запросов в секунду на цель. Только правка кода и ревью.
HARD_MAX_RPS = 100.0
# Потолок для любого хоста, кроме мока (настоящий сайт): ниже, чем для мока.
REAL_HOST_MAX_RPS = 50.0
MOCK_HOST = "mock"

_ALLOWED_SCHEMES = frozenset({"http", "https"})


class TargetNotAllowedError(Exception):
    """URL указывает на хост, которого нет в ALLOWED_TARGET_HOSTS."""


def get_allowed_hosts(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """Разрешённые хосты из env (через запятую). Пусто или не задано — только `mock`."""
    source = os.environ if env is None else env
    hosts = {h.strip().lower() for h in source.get(ALLOWED_TARGET_HOSTS_ENV, "").split(",")}
    hosts.discard("")
    return frozenset(hosts) or DEFAULT_ALLOWED_TARGET_HOSTS


def check_target_url(url: str, env: Mapping[str, str] | None = None) -> None:
    """Бросает TargetNotAllowedError, если url нельзя запрашивать."""
    parts = urlsplit(url)
    if parts.scheme not in _ALLOWED_SCHEMES:
        raise TargetNotAllowedError(f"scheme {parts.scheme!r} is not allowed")
    host = (parts.hostname or "").lower()
    if not host_is_allowed(host, get_allowed_hosts(env)):
        raise TargetNotAllowedError(f"host {host!r} is not in {ALLOWED_TARGET_HOSTS_ENV}")


def host_is_allowed(host: str, allowed: frozenset[str]) -> bool:
    """Точное совпадение или маска `*.домен`: только поддомены, строго по границе точки.

    `*.cdn.net` пропускает `edge-1.cdn.net` и `a.b.cdn.net`, но не `cdn.net` и не `evilcdn.net`.
    """
    if not host:
        return False
    if host in allowed:
        return True
    return any(
        entry.startswith("*.") and len(entry) > 2 and host.endswith(entry[1:]) for entry in allowed
    )


def is_mock_target(url: str) -> bool:
    """Цель это наш мок (хост `mock`), а не настоящий сайт."""
    return (urlsplit(url).hostname or "").lower() == MOCK_HOST


def rps_ceiling(url: str) -> float:
    """Потолок RPS для цели: мок получает HARD_MAX_RPS, любой другой хост REAL_HOST_MAX_RPS."""
    return HARD_MAX_RPS if is_mock_target(url) else min(HARD_MAX_RPS, REAL_HOST_MAX_RPS)


def clamp_rps(requested: float, ceiling: float = HARD_MAX_RPS) -> float:
    """Ограничивает запрошенный RPS потолком (не выше HARD_MAX_RPS, что бы ни передали)."""
    if requested <= 0:
        raise ValueError("rps must be positive")
    return min(requested, ceiling, HARD_MAX_RPS)

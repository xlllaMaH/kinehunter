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
    if host not in get_allowed_hosts(env):
        raise TargetNotAllowedError(f"host {host!r} is not in {ALLOWED_TARGET_HOSTS_ENV}")


def clamp_rps(requested: float) -> float:
    """Ограничивает запрошенный RPS потолком HARD_MAX_RPS."""
    if requested <= 0:
        raise ValueError("rps must be positive")
    return min(requested, HARD_MAX_RPS)

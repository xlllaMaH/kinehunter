"""Лимитер запросов к цели: токен-бакет со скоростью от координатора и потолком из кода.

Скорость берётся при каждом запросе из функции `rate` (доля общего лимита из последнего
heartbeat), поэтому изменение квоты действует сразу. Жёсткий потолок `HARD_MAX_RPS` зашит в
`shared.config` и сверху ограничивает любое значение: ни квота координатора, ни настройки его
не поднимут. Пока квота неизвестна (до первого heartbeat), агент идёт на малой стартовой
скорости. `pause_for` останавливает все запросы агента разом (ответ 429 с Retry-After).
Ожидающие обслуживаются по очереди.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable

from shared.config import HARD_MAX_RPS, clamp_rps

INITIAL_RPS = 5.0  # до первого heartbeat и вообще, пока квота неизвестна
MIN_RPS = 0.1  # квота ниже этого считается ошибкой: агент не должен замереть насовсем
_EPSILON = 1e-9


class RateLimiter:
    def __init__(
        self,
        rate: Callable[[], float | None],
        *,
        ceiling: float = HARD_MAX_RPS,
        burst_seconds: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._rate = rate
        self._ceiling = (
            ceiling  # для настоящего сайта ниже, чем для мока (shared.config.rps_ceiling)
        )
        self._burst_seconds = burst_seconds
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._tokens: float | None = None  # None: бакет ещё не заполнен
        self._updated = 0.0
        self._blocked_until = 0.0

    def current_rate(self) -> float:
        """Действующая скорость: квота координатора в пределах [MIN_RPS, HARD_MAX_RPS]."""
        quota = self._rate()
        value = INITIAL_RPS if quota is None or quota != quota else quota  # NaN тоже «неизвестно»
        return clamp_rps(max(value, MIN_RPS), self._ceiling)

    def pause_for(self, seconds: float) -> None:
        """Не выдавать токены `seconds` секунд (сервер попросил подождать)."""
        if seconds > 0:
            self._blocked_until = max(self._blocked_until, self._clock() + seconds)

    def _refill(self, rate: float, now: float) -> float:
        capacity = max(1.0, rate * self._burst_seconds)
        if self._tokens is None:
            self._tokens = capacity  # старт с полным бакетом: первые запросы не ждут
        else:
            self._tokens = min(capacity, self._tokens + (now - self._updated) * rate)
        self._updated = now
        return self._tokens

    async def acquire(self) -> None:
        """Возвращается, когда запрос разрешён. Ожидающие идут по очереди."""
        async with self._lock:
            while True:
                now = self._clock()
                if now < self._blocked_until:
                    await self._sleep(self._blocked_until - now)
                    continue
                rate = self.current_rate()
                tokens = self._refill(rate, now)
                # допуск на округление: при дробных скоростях не хватает 1e-16 до целого токена, а
                # часы не всегда способны сдвинуться на такую малость, и ожидание зациклилось бы
                if tokens >= 1.0 - _EPSILON:
                    self._tokens = max(0.0, tokens - 1.0)
                    return
                await self._sleep((1.0 - tokens) / rate)


__all__ = ["HARD_MAX_RPS", "INITIAL_RPS", "MIN_RPS", "RateLimiter"]

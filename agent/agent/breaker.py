"""Аварийный стоп агента: серия отказов останавливает запросы, потом агент осторожно поднимается.

Серия считается по ответам всего агента подряд. Любой ответ, кроме 429 и 403, серию сбрасывает
(ответ 5xx её не меняет: за перегрузку отвечает AIMD в лимитере). Серия из `MAX_429` ответов 429
или `MAX_403` ответов 403 размыкает предохранитель: все запросы агента ждут паузу, ничего не
уходит. По окончании паузы пропускается ровно один пробный запрос, остальные ждут его итога:
- проба прошла (ответ не 429 и не 403): предохранитель замыкается, работа идёт дальше, а темп
  снова набирает AIMD;
- проба снова получила 429 или 403: пауза удваивается (от `BASE_PAUSE_S` до `MAX_PAUSE_S`).
Остановка агента прерывает любое ожидание. Агент не обходит отказ: он ждёт и пробует тем же
самым запросом через паузу. 403 остаётся окончательным статусом отдельного видео (`forbidden`,
без повторов); предохранитель реагирует только на сплошную серию.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum

from agent.registration import wait_or_stop

logger = logging.getLogger("agent.breaker")

MAX_429 = 5
MAX_403 = 20
BASE_PAUSE_S = 60.0
MAX_PAUSE_S = 900.0


class BreakerState(StrEnum):
    CLOSED = "closed"  # всё в порядке
    OPEN = "open"  # серия отказов: ждём конца паузы
    PROBING = "probing"  # пауза прошла, идёт один пробный запрос


class AgentStoppingError(Exception):
    """Агент останавливается, пока предохранитель держал запросы."""


class Breaker:
    def __init__(
        self,
        stop: asyncio.Event,
        *,
        max_429: int = MAX_429,
        max_403: int = MAX_403,
        base_pause_s: float = BASE_PAUSE_S,
        max_pause_s: float = MAX_PAUSE_S,
        clock: Callable[[], float] = time.monotonic,
        pause: Callable[[asyncio.Event, float], Awaitable[bool]] = wait_or_stop,
    ) -> None:
        self._stop = stop
        self._max_429, self._max_403 = max_429, max_403
        self._base_pause, self._max_pause = base_pause_s, max_pause_s
        self._clock = clock
        self._pause = pause
        self.state = BreakerState.CLOSED
        self._streak_429 = 0
        self._streak_403 = 0
        self._trips = 0  # сколько раз подряд сработал без успешного возврата
        self._open_until = 0.0
        self._probe_done = asyncio.Event()

    @property
    def trips(self) -> int:
        return self._trips

    def _trip(self, reason: str) -> None:
        pause = min(self._max_pause, self._base_pause * 2**self._trips)
        self._trips += 1
        self._open_until = self._clock() + pause
        self._streak_429 = self._streak_403 = 0
        self.state = BreakerState.OPEN
        logger.warning(
            "emergency stop: %s; all requests wait %.0f s, then one probe (stop no. %d)",
            reason,
            pause,
            self._trips,
        )

    async def before_request(self) -> None:
        """Пропускает запрос, когда можно. Во время аварийной паузы ждёт; при остановке бросает."""
        while True:
            if self._stop.is_set():
                raise AgentStoppingError("the agent is stopping")
            if self.state is BreakerState.CLOSED:
                return
            if self.state is BreakerState.OPEN:
                remaining = self._open_until - self._clock()
                if remaining > 0:
                    if await self._pause(self._stop, remaining):
                        raise AgentStoppingError("the agent is stopping")
                    continue
                self.state = BreakerState.PROBING  # этот запрос и есть проба
                self._probe_done.clear()
                logger.info("emergency stop: sending a probe request")
                return
            # PROBING: проба уже в пути, остальные ждут её итога
            waiter = asyncio.ensure_future(self._probe_done.wait())
            stopper = asyncio.ensure_future(self._stop.wait())
            try:
                await asyncio.wait({waiter, stopper}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                waiter.cancel()
                stopper.cancel()

    def record(self, status: int | None) -> None:
        """Итог запроса: код ответа или `None` (обрыв связи)."""
        if self.state is BreakerState.PROBING:
            if status in (429, 403):
                self._trip(f"the probe got HTTP {status}")
            elif status is None:
                # обрыв связи не говорит ни о чём: пробуем ещё раз через ту же паузу
                self._open_until = self._clock() + self._base_pause
                self.state = BreakerState.OPEN
            else:
                self.state = BreakerState.CLOSED
                self._trips = 0
                self._streak_429 = self._streak_403 = 0
                logger.info("emergency stop lifted: the probe went through")
            self._probe_done.set()
            return
        if self.state is not BreakerState.CLOSED:
            return  # запросы, начатые до срабатывания, на счёт не влияют
        if status == 429:
            self._streak_429 += 1
            self._streak_403 = 0
            if self._streak_429 >= self._max_429:
                self._trip(f"{self._streak_429} answers HTTP 429 in a row")
        elif status == 403:
            self._streak_403 += 1
            self._streak_429 = 0
            if self._streak_403 >= self._max_403:
                self._trip(f"{self._streak_403} answers HTTP 403 in a row")
        elif status is not None and status < 500:
            self._streak_429 = self._streak_403 = 0


__all__ = [
    "MAX_403",
    "MAX_429",
    "AgentStoppingError",
    "Breaker",
    "BreakerState",
]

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

# AIMD для настоящего сайта: старт INITIAL_RPS, рост до потолка, быстрое снижение при перегрузке
INCREASE_PER_S = 0.5  # на сколько RPS в секунду растёт темп, пока цель отвечает нормально
DECREASE_FACTOR = 0.5
DECREASE_COOLDOWN_S = 2.0
AIMD_MIN_RPS = 0.5  # ниже не режем: агент не должен замереть, а аварийный стоп решает 4.23


class RateLimiter:
    def __init__(
        self,
        rate: Callable[[], float | None],
        *,
        ceiling: float = HARD_MAX_RPS,
        adaptive: bool = False,
        burst_seconds: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._rate = rate
        self._ceiling = ceiling  # для настоящего сайта ниже, чем для мока (`rps_ceiling`)
        self._adaptive = adaptive  # AIMD: свой темп поверх квоты координатора (настоящий сайт)
        self._aimd_rate = INITIAL_RPS
        self._last_decrease = float("-inf")
        self._burst_seconds = burst_seconds
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._tokens: float | None = None  # None: бакет ещё не заполнен
        self._updated = 0.0
        self._blocked_until = 0.0
        self._last_primary = float("-inf")  # когда последний раз просили токен для страниц

    def current_rate(self) -> float:
        """Действующая скорость: квота координатора в пределах [MIN_RPS, потолок].

        В адаптивном режиме (настоящий сайт) ещё и не выше текущего темпа AIMD.
        """
        quota = self._rate()
        value = INITIAL_RPS if quota is None or quota != quota else quota  # NaN тоже «неизвестно»
        rate = clamp_rps(max(value, MIN_RPS), self._ceiling)
        return min(rate, self._aimd_rate) if self._adaptive else rate

    @property
    def aimd_rate(self) -> float:
        """Текущий темп AIMD (действует только в адаптивном режиме)."""
        return self._aimd_rate

    def report(self, status: int | None) -> None:
        """Итог запроса: `None` обрыв связи, иначе код ответа. Подстраивает темп AIMD.

        429, 5xx и обрыв связи значат «цель не справляется»: темп режется вдвое (не чаще, чем раз
        в `DECREASE_COOLDOWN_S`, иначе пачка одновременных ошибок обрушила бы темп до пола).
        Любой другой ответ, включая 404 и 403, значит «цель отвечает»: темп растёт на
        `INCREASE_PER_S` в секунду (прибавка за ответ делится на текущий темп).
        """
        if not self._adaptive:
            return
        if status is None or status == 429 or status >= 500:
            now = self._clock()
            if now - self._last_decrease >= DECREASE_COOLDOWN_S:
                self._aimd_rate = max(AIMD_MIN_RPS, self._aimd_rate * DECREASE_FACTOR)
                self._last_decrease = now
        else:
            self._aimd_rate = min(
                float(self._ceiling), self._aimd_rate + INCREASE_PER_S / self._aimd_rate
            )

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

    def primary_idle_for(self) -> float:
        """Сколько секунд никто не просил токен для страниц (проверок id)."""
        return self._clock() - self._last_primary

    async def acquire(self, *, primary: bool = True) -> None:
        """Возвращается, когда запрос разрешён. Ожидающие идут по очереди.

        `primary=False` для запросов файлов (через `ShareLimiter`): они не считаются спросом
        страниц, иначе доля для файлов никогда бы не освобождалась.
        """
        if primary:
            self._last_primary = self._clock()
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


class ShareLimiter:
    """Доля общего лимита для скачивания файлов (5.17).

    У страниц и файлов один общий лимит цели. Пока идёт проверка id, файлам достаётся не больше
    доли `share` от текущей скорости: скачивание не вытесняет проверку. Когда страницы
    `IDLE_S` секунд не запрашивались (блок закончился, остались одни загрузки), доля снимается и
    файлам доступна вся скорость: хвост скачиваний не должен тянуться на трети лимита зря.
    Запрос файла проходит свой бакет и затем общий, поэтому вместе страницы и файлы никогда не
    выходят за общий лимит. Итоги запросов и просьбы подождать (429) уходят в общий лимитер:
    цель одна на всех.
    """

    IDLE_S = 2.0

    def __init__(
        self,
        parent: RateLimiter,
        share: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not 0 < share <= 1:
            raise ValueError("share must be in (0, 1]")
        self._parent = parent
        self._share = share
        self._own = RateLimiter(
            self.current_rate,
            ceiling=float(HARD_MAX_RPS),
            clock=clock,
            sleep=sleep,
        )

    @property
    def share(self) -> float:
        return self._share

    def current_rate(self) -> float:
        """Скорость, доступная файлам сейчас: доля, пока идёт проверка, иначе вся."""
        rate = self._parent.current_rate()
        return rate if self._parent.primary_idle_for() >= self.IDLE_S else rate * self._share

    async def acquire(self) -> None:
        await self._own.acquire()
        await self._parent.acquire(primary=False)

    def report(self, status: int | None) -> None:
        self._parent.report(status)

    def pause_for(self, seconds: float) -> None:
        self._parent.pause_for(seconds)


__all__ = [
    "AIMD_MIN_RPS",
    "DECREASE_COOLDOWN_S",
    "DECREASE_FACTOR",
    "HARD_MAX_RPS",
    "INCREASE_PER_S",
    "INITIAL_RPS",
    "MIN_RPS",
    "RateLimiter",
    "ShareLimiter",
]

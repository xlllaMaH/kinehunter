"""Буфер результатов блока: копит ответы проверок и отправляет их пачками через `progress`.

Проверки идут параллельно и заканчиваются вразнобой, поэтому `next_id` это не «последний
проверенный id», а граница без дыр: все id до неё уже в результатах. Именно с неё координатор
продолжит блок, если агент пропадёт. Результаты правее границы тоже отправляются (повтор
безвреден: статус не откатывается), но на границу не влияют.

Отправка по первому из двух условий: накопилось 100 результатов или прошло 5 секунд. Недоступный
координатор результаты не теряет: они остаются в буфере до следующей попытки. Потеря блока
(409) это `ChunkLostError`: результаты этого агента больше никому не нужны.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable

from shared.protocol import ItemResult

from agent.client import ConflictError, CoordinatorClient, TransientError

logger = logging.getLogger("agent.buffer")

FLUSH_COUNT = 100
FLUSH_SECONDS = 5.0
MAX_PER_CALL = 500  # столько результатов принимает один progress

FoundCallback = Callable[[list[ItemResult], dict[int, int]], Awaitable[None]]


class ChunkLostError(Exception):
    """Блок отдан другому агенту или закрыт: продолжать его бессмысленно."""


class ResultBuffer:
    def __init__(
        self,
        client: CoordinatorClient,
        chunk_id: int,
        *,
        end: int,
        next_id: int,
        flush_count: int = FLUSH_COUNT,
        flush_seconds: float = FLUSH_SECONDS,
        on_found: FoundCallback | None = None,
    ) -> None:
        self._client = client
        # Вызывается после доставленной пачки: сами результаты и external_id -> item_id найденных.
        # Ожидание внутри колбэка (полная очередь загрузки) притормаживает и отправку результатов.
        self._on_found = on_found
        self._chunk_id = chunk_id
        self._end = end
        self._flush_count = flush_count
        self._flush_seconds = flush_seconds
        self._pointer = next_id  # все id < pointer проверены
        self._done: set[int] = set()  # проверенные id правее границы
        self._pending: dict[int, ItemResult] = {}  # ещё не отправлены
        self._sent_pointer = next_id  # граница, о которой координатору уже известно
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()

    @property
    def next_id(self) -> int:
        """Граница без дыр: с этого id блок нужно продолжать."""
        return self._pointer

    @property
    def pending(self) -> int:
        return len(self._pending)

    @property
    def complete(self) -> bool:
        return self._pointer > self._end

    def add(self, result: ItemResult) -> None:
        """Запоминает результат проверки. Не ждёт сети: отправку делает flush."""
        self._pending[result.external_id] = result
        self._done.add(result.external_id)
        while self._pointer in self._done:
            self._done.remove(self._pointer)
            self._pointer += 1
        if len(self._pending) >= self._flush_count:
            self._wake.set()

    async def flush(self) -> bool:
        """Отправляет накопленное. True, если всё ушло (или слать нечего); False при сбое сети.

        Бросает ChunkLostError (409) и UnauthorizedError (токен отвергнут).
        """
        async with self._lock:
            if not self._pending and self._pointer == self._sent_pointer:
                return True
            results = list(self._pending.values())
            batches = [results[i : i + MAX_PER_CALL] for i in range(0, len(results), MAX_PER_CALL)]
            if not batches:
                batches = [[]]  # только граница сдвинулась: тоже сообщаем (продлевает аренду)
            pointer = self._pointer
            try:
                for batch in batches:
                    response = await self._client.progress(self._chunk_id, batch, pointer)
                    if self._on_found is not None and response.item_ids:
                        await self._on_found(batch, response.item_ids)
                    for result in batch:
                        # результат, обновлённый за время отправки, остаётся в буфере
                        if self._pending.get(result.external_id) is result:
                            del self._pending[result.external_id]
            except ConflictError as exc:
                raise ChunkLostError(
                    f"chunk {self._chunk_id} is no longer ours: {exc.code}"
                ) from exc
            except TransientError:
                logger.warning("progress failed: %d results stay in the buffer", len(self._pending))
                return False
            self._sent_pointer = pointer
            return True

    async def flush_all(self, *, attempts: int = 5, pause: float = 1.0) -> None:
        """Доотправляет всё перед закрытием блока; при стойком сбое бросает TransientError."""
        for attempt in range(attempts):
            if await self.flush():
                return
            await asyncio.sleep(pause * (attempt + 1))
        raise TransientError(f"could not deliver the results of chunk {self._chunk_id}")

    async def run(self, finished: asyncio.Event) -> None:
        """Фоновая отправка: по заполнению или раз в `flush_seconds`, пока блок не закончен."""
        while not finished.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self._flush_seconds)
            self._wake.clear()
            await self.flush()


__all__ = ["FLUSH_COUNT", "FLUSH_SECONDS", "MAX_PER_CALL", "ChunkLostError", "ResultBuffer"]

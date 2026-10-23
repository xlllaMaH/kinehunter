"""Нарезка диапазона id на блоки по `chunk_size`, отсчёт от начала диапазона.

`[5,2500]` при размере 1000 даёт `[5,1004]`, `[1005,2004]`, `[2005,2500]`: границы не выравниваются
по кратным числам, последний блок может быть короче. Блоки идут подряд, без пропусков и
пересечений. Бесконечный диапазон нарезается порциями через `next_chunks`.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice

from coordinator.domain.ranges import MAX_ID, IdRange

# jobs.chunk_size и range_chunks хранят размер в int32
MAX_CHUNK_SIZE = 2**31 - 1
# split_range для огромных конечных диапазонов не должен молча съесть память
MAX_CHUNKS_AT_ONCE = 100_000


class ChunkingError(ValueError):
    """Параметры нарезки неверны: сообщение можно показать пользователю."""


@dataclass(frozen=True)
class ChunkSpec:
    """Границы одного блока включительно. `next_id` нового блока всегда равен `start`."""

    start: int
    end: int

    @property
    def size(self) -> int:
        return self.end - self.start + 1


def _check_chunk_size(chunk_size: int) -> None:
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int):
        raise ChunkingError("chunk_size must be an integer")
    if not 0 < chunk_size <= MAX_CHUNK_SIZE:
        raise ChunkingError(f"chunk_size must be between 1 and {MAX_CHUNK_SIZE}, got {chunk_size}")


def chunk_count(id_range: IdRange, chunk_size: int) -> int | None:
    """Сколько блоков даст конечный диапазон; None для бесконечного."""
    _check_chunk_size(chunk_size)
    size = id_range.size
    return None if size is None else -(-size // chunk_size)


def iter_chunks(
    id_range: IdRange, chunk_size: int, from_id: int | None = None
) -> Iterator[ChunkSpec]:
    """Блоки по порядку, начиная с `from_id` (по умолчанию с начала диапазона).

    `from_id` это первый id, ещё не вошедший ни в один блок: так можно продолжить нарезку
    бесконечного задания после уже созданных блоков. Для конечного диапазона итератор
    заканчивается на его конце, для бесконечного идёт до потолка `MAX_ID`.
    """
    _check_chunk_size(chunk_size)
    limit = MAX_ID if id_range.end is None else id_range.end
    start = id_range.start if from_id is None else from_id
    if start < id_range.start or start > limit + 1:
        raise ChunkingError(f"from_id {start} is outside of the range {id_range}")
    while start <= limit:
        end = min(start + chunk_size - 1, limit)
        yield ChunkSpec(start, end)
        start = end + 1


def next_chunks(
    id_range: IdRange, chunk_size: int, count: int, from_id: int | None = None
) -> list[ChunkSpec]:
    """Следующие `count` блоков (меньше, если конечный диапазон закончился)."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ChunkingError("count must be a non-negative integer")
    return list(islice(iter_chunks(id_range, chunk_size, from_id), count))


def split_range(id_range: IdRange, chunk_size: int) -> list[ChunkSpec]:
    """Весь конечный диапазон целиком. Бесконечный и огромный режутся через next_chunks."""
    if id_range.is_infinite:
        raise ChunkingError("an infinite range cannot be split at once, use next_chunks")
    total = chunk_count(id_range, chunk_size)
    assert total is not None
    if total > MAX_CHUNKS_AT_ONCE:
        raise ChunkingError(
            f"range {id_range} gives {total} chunks (more than {MAX_CHUNKS_AT_ONCE}), "
            "use next_chunks"
        )
    return list(iter_chunks(id_range, chunk_size))

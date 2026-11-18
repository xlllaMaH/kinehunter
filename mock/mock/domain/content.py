"""Потоковая генерация байтов «видео»: детерминированно по (seed, id), без файлов на диске."""

import hashlib
from collections.abc import Iterator
from functools import lru_cache

from mock.domain.clips import clips

BLOCK_SIZE = 4096  # весь файл — последовательность таких блоков


def _block(seed: int, video_id: int, index: int, salt: str = "") -> bytes:
    # SHAKE-256 отдаёт блок любой длины за один вызов, это в разы быстрее цепочки sha256.
    # salt даёт другому варианту видео (например, 360p) своё содержимое; без него поток прежний.
    suffix = f":{salt}" if salt else ""
    return hashlib.shake_256(f"{seed}:{video_id}:{index}{suffix}".encode()).digest(BLOCK_SIZE)


def read_range(seed: int, video_id: int, offset: int, length: int, salt: str = "") -> bytes:
    """Байты файла [offset, offset + length). Начало файла для этого не читается."""
    if offset < 0 or length < 0:
        raise ValueError("offset and length must not be negative")
    if length == 0:
        return b""
    first, last = offset // BLOCK_SIZE, (offset + length - 1) // BLOCK_SIZE
    data = b"".join(_block(seed, video_id, i, salt) for i in range(first, last + 1))
    start = offset - first * BLOCK_SIZE
    return data[start : start + length]


def iter_content(
    seed: int,
    video_id: int,
    size: int,
    offset: int = 0,
    length: int | None = None,
    chunk_size: int = 64 * 1024,
    salt: str = "",
    clip: int | None = None,
) -> Iterator[bytes]:
    """Отдаёт файл размером `size` кусками; можно взять только часть (offset, length).

    С `clip` содержимое это настоящий mp4-ролик (clips.py), а не детерминированные байты.
    """
    end = size if length is None else min(size, offset + length)
    position = offset
    while position < end:
        step = min(chunk_size, end - position)
        if clip is None:
            yield read_range(seed, video_id, position, step, salt)
        else:
            yield clips()[clip][position : position + step]
        position += step


@lru_cache(maxsize=4096)
def expected_sha256(seed: int, video_id: int, size: int, clip: int | None = None) -> str:
    """Эталонный sha256 файла: считается при первом обращении, дальше берётся из кэша."""
    digest = hashlib.sha256()
    for chunk in iter_content(seed, video_id, size, clip=clip):
        digest.update(chunk)
    return digest.hexdigest()

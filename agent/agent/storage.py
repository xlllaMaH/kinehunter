"""Раскладка файлов на диске агента: `{storage}/{id // 1_000_000}/{id}/`.

Путь строится только из числового id, никогда из названия видео или адреса: название приходит
с чужой страницы и может содержать `../`. После построения проверяется, что путь остался внутри
корня хранилища (на случай символьных ссылок и ошибок в коде). Имена файлов внутри каталога
фиксированные. Запись атомарна: сначала `video.mp4.part`, после проверки `os.replace`.
"""

from dataclasses import dataclass
from pathlib import Path

DIR_BUCKET = 1_000_000  # столько id в одном каталоге верхнего уровня
VIDEO_NAME = "video.mp4"
PART_NAME = "video.mp4.part"
METADATA_NAME = "metadata.json"
VIDEO_TRACK_NAME = "video.track.part"
AUDIO_TRACK_NAME = "audio.track.part"


class StoragePathError(Exception):
    """Путь вышел за пределы хранилища или id не подходит для пути."""


@dataclass(frozen=True)
class ItemPaths:
    directory: Path
    video: Path
    part: Path
    metadata: Path
    video_track: Path  # временная дорожка видео перед склейкой со звуком
    audio_track: Path
    relative_video: str  # путь для координатора: от корня хранилища, через `/`


def item_paths(root: Path, external_id: int) -> ItemPaths:
    """Пути файлов видео. Каталог не создаётся: это делает скачивание перед записью."""
    if isinstance(external_id, bool) or not isinstance(external_id, int) or external_id < 0:
        raise StoragePathError(f"invalid id for a path: {external_id!r}")
    base = root.resolve()
    directory = (base / str(external_id // DIR_BUCKET) / str(external_id)).resolve()
    if not directory.is_relative_to(base) or directory == base:
        raise StoragePathError("the path leaves the storage")
    return ItemPaths(
        directory=directory,
        video=directory / VIDEO_NAME,
        part=directory / PART_NAME,
        metadata=directory / METADATA_NAME,
        video_track=directory / VIDEO_TRACK_NAME,
        audio_track=directory / AUDIO_TRACK_NAME,
        relative_video=directory.joinpath(VIDEO_NAME).relative_to(base).as_posix(),
    )


__all__ = [
    "DIR_BUCKET",
    "AUDIO_TRACK_NAME",
    "METADATA_NAME",
    "PART_NAME",
    "VIDEO_NAME",
    "VIDEO_TRACK_NAME",
    "ItemPaths",
    "StoragePathError",
    "item_paths",
]

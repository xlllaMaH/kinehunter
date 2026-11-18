"""Раскладка файлов на диске агента: `{storage}/{id // 1_000_000}/{id}/`.

Путь строится только из числового id, никогда из названия видео или адреса: название приходит
с чужой страницы и может содержать `../`. После построения проверяется, что путь остался внутри
корня хранилища (на случай символьных ссылок и ошибок в коде). Имена файлов внутри каталога
фиксированные. Запись атомарна: сначала `video.mp4.part`, после проверки `os.replace`.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("agent.storage")

DIR_BUCKET = 1_000_000  # столько id в одном каталоге верхнего уровня
VIDEO_NAME = "video.mp4"
PART_NAME = "video.mp4.part"
METADATA_NAME = "metadata.json"
POSTER_NAME = "poster.jpg"  # постер сайта (картинка любого из JPEG/PNG/WebP), 11.16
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
    poster: Path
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
        poster=directory / POSTER_NAME,
        video_track=directory / VIDEO_TRACK_NAME,
        audio_track=directory / AUDIO_TRACK_NAME,
        relative_video=directory.joinpath(VIDEO_NAME).relative_to(base).as_posix(),
    )


# Что остаётся после прерванного скачивания: частичный файл, временные дорожки и временный
# metadata.json. Готовые `video.mp4` и `metadata.json` сюда не входят.
PARTIAL_NAMES = (PART_NAME, VIDEO_TRACK_NAME, AUDIO_TRACK_NAME, METADATA_NAME + ".tmp")


@dataclass(frozen=True)
class CleanupReport:
    files: int = 0
    bytes: int = 0
    dirs: int = 0  # пустые каталоги видео, убранные следом


def cleanup_partials(root: Path) -> CleanupReport:
    """Удаляет недокачанное, оставшееся на диске от прошлого запуска агента (5.21).

    Решение: удалять, а не докачивать. После перезапуска очередь загрузок агента пуста, а
    координатор сам вернёт видео в работу (reaper и подбор брошенных загрузок), поэтому частичный
    файл без знания, чьё это скачивание и по какой дорожке, только копил бы место. Докачка внутри
    одного запуска, после обрыва связи, уже есть (5.20). Трогаются только известные имена в
    каталогах вида `{число}/{число}/`; готовые файлы, символьные ссылки и всё остальное остаются.
    Вызывать надо до запуска скачивающих циклов.
    """
    files = freed = dirs = 0
    if not root.is_dir():
        return CleanupReport()
    for bucket in sorted(p for p in root.iterdir() if p.name.isdigit() and p.is_dir()):
        for directory in sorted(p for p in bucket.iterdir() if p.name.isdigit() and p.is_dir()):
            for name in PARTIAL_NAMES:
                path = directory / name
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    size = path.stat().st_size
                    path.unlink()
                except OSError as exc:
                    logger.warning("cannot remove %s: %s", path, type(exc).__name__)
                    continue
                files += 1
                freed += size
            try:
                directory.rmdir()  # только пустой: с готовым видео каталог не тронется
                dirs += 1
            except OSError:
                pass
    return CleanupReport(files, freed, dirs)


__all__ = [
    "PARTIAL_NAMES",
    "CleanupReport",
    "cleanup_partials",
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

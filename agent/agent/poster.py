"""Оригинальный постер сайта как превью видео (11.16).

Страница видео содержит `twitter:image` (у настоящего Kinescope это обложка на CDN, выбранная
автором). Агент скачивает её тем же клиентом цели, что и страницы и сегменты: лимитер, проверка
хоста по `ALLOWED_TARGET_HOSTS` и аварийный стоп действуют. Постер необязателен: любой сбой
(хост не разрешён, не картинка, слишком большой) означает «постера нет», и заливка берёт кадр
ffmpeg. Картинка проверяется по заголовку файла, а не по тому, что назвал сервер.
"""

import asyncio
import logging
import os
from contextlib import suppress
from pathlib import Path

from agent.target import TargetClient

logger = logging.getLogger("agent.poster")

POSTER_MAX_BYTES = 2 * 1024 * 1024  # постер 1080p в JPEG это сотни КБ; больше это не превью

_JPEG = bytes([0xFF, 0xD8, 0xFF])
_PNG = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])


def sniff_image(data: bytes) -> str | None:
    """Тип картинки по заголовку файла (JPEG, PNG, WebP) или None, если это не она."""
    if data[:3] == _JPEG:
        return "image/jpeg"
    if data[:8] == _PNG:
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def read_poster(path: Path) -> tuple[bytes, str] | None:
    """Сохранённый постер и его тип; None, если файла нет или он не картинка."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    mime = sniff_image(data)
    if mime is None or not 0 < len(data) <= POSTER_MAX_BYTES:
        return None
    return data, mime


def _write_atomic(path: Path, data: bytes) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, path)


async def fetch_poster(target: TargetClient, url: str, dest: Path) -> bool:
    """Скачивает постер в `dest` (атомарно). True, если сохранилась настоящая картинка."""
    try:
        response = await target.get(url, max_bytes=POSTER_MAX_BYTES)
    except Exception as exc:  # noqa: BLE001 (постер необязателен: любой сбой значит «нет постера»)
        logger.info("poster was not fetched: %s", type(exc).__name__)
        return False
    if response.status != 200:
        logger.info("poster answered %d", response.status)
        return False
    if sniff_image(response.body) is None or not response.body:
        logger.info("the poster address did not return an image")
        return False
    try:
        await asyncio.to_thread(_write_atomic, dest, response.body)
    except OSError as exc:
        logger.warning("poster was not saved: %s", type(exc).__name__)
        with suppress(OSError):
            await asyncio.to_thread(dest.with_name(dest.name + ".tmp").unlink, True)
        return False
    return True

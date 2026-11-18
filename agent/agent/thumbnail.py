"""Превью видео (11.14): один кадр JPEG, который агент снимает ffmpeg и заливает рядом с видео.

Превью необязательно: нет ffmpeg, файл не mp4 (мок отдаёт случайные байты) или кадр не снялся, и
видео остаётся без превью (страница покажет значок). Ошибка превью никогда не мешает заливке видео.
Кадр берётся на первой секунде (на нулевой часто чёрный экран), у совсем коротких роликов с нуля.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

logger = logging.getLogger("agent.thumbnail")

THUMB_NAME = "thumb.jpg"
THUMB_WIDTH = 320  # высота подбирается по пропорциям (чётная: -2)
THUMB_TIMEOUT_S = 60.0
JPEG_MAGIC = b"\xff\xd8\xff"
MAX_THUMB_BYTES = 512 * 1024

# (команда) -> (код возврата, хвост stderr); подменяется в тестах
Runner = Callable[[list[str]], Awaitable[tuple[int, str]]]


async def run_ffmpeg(command: list[str]) -> tuple[int, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError:
        return 127, "ffmpeg is not installed"
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=THUMB_TIMEOUT_S)
    except BaseException:  # таймаут или отмена: процесс не должен остаться висеть
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise
    return process.returncode or 0, stderr.decode("utf-8", errors="replace").strip()[-200:]


def _command(video: Path, out: Path, seek: float) -> list[str]:
    return [
        *("ffmpeg", "-nostdin", "-y", "-loglevel", "error"),
        *("-ss", str(seek), "-i", str(video)),
        *("-frames:v", "1", "-vf", f"scale={THUMB_WIDTH}:-2", "-q:v", "5", "-f", "image2"),
        str(out),
    ]


def _remove(path: Path) -> None:
    with suppress(OSError):
        path.unlink()


def _valid(path: Path) -> bool:
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            head = stream.read(3)
    except OSError:
        return False
    return 0 < size <= MAX_THUMB_BYTES and head == JPEG_MAGIC


async def make_thumbnail(video: Path, out: Path, *, runner: Runner = run_ffmpeg) -> bool:
    """Снимает кадр в `out`. True, если получился настоящий JPEG; иначе файла не остаётся."""
    for seek in (1.0, 0.0):
        await asyncio.to_thread(_remove, out)
        try:
            code, tail = await runner(_command(video, out, seek))
        except Exception as exc:  # noqa: BLE001 (превью не должно ронять заливку)
            logger.warning("thumbnail failed: %s", type(exc).__name__)
            break
        if code == 127:
            logger.info("no thumbnails: ffmpeg is not installed")
            break
        if code == 0 and await asyncio.to_thread(_valid, out):
            return True
        logger.debug("thumbnail at %.0fs gave nothing (exit %d): %s", seek, code, tail)
    await asyncio.to_thread(_remove, out)
    return False

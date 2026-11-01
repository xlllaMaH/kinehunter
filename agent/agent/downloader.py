"""Скачивание одного видео: HLS по сегментам в `video.mp4.part`, проверка, `os.replace`, `done`.

Порядок для одной задачи:
1. `claim`: разрешение координатора (если файл качает другой агент или уже скачан, мы не качаем);
2. мастер-плейлист → лучший вариант → медиаплейлист → сегменты по порядку, каждый через клиент
   цели (хост проверяется, лимитер действует), байты пишутся в `.part`, sha256 считается потоком;
3. проверка: размер на диске равен записанному, sha256 перечитанного файла равен потоковому;
4. `os.replace` в `video.mp4`, затем `metadata.json` (тоже атомарно);
5. `done` с путём от корня хранилища, размером и sha256.

Временные сбои сегмента (429, 5xx, обрыв) повторяются с паузой, остальные статусы (в том числе
401 и 403, которые мы не обходим) прекращают загрузку. Недокачанный `.part` удаляется. Если файл
и метаданные уже лежат на диске (агент упал между `os.replace` и `done`), качать заново не нужно:
после проверки сразу отправляется `done`.
"""

import asyncio
import hashlib
import json
import logging
import os
import random
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO

import httpx

from agent.checker import parse_retry_after
from agent.client import CoordinatorClient, CoordinatorError, TransientError, UnauthorizedError
from agent.downloadq import DownloadJob
from agent.hls import PlaylistError, best_variant, parse_master, parse_media
from agent.ratelimit import RateLimiter
from agent.registration import wait_or_stop
from agent.storage import ItemPaths, StoragePathError, item_paths
from agent.target import (
    ResponseTooLargeError,
    TargetClient,
    TargetNotAllowedError,
    TargetUnavailableError,
    TooManyRedirectsError,
)

logger = logging.getLogger("agent.download")

MAX_ATTEMPTS = 4
BACKOFF_BASE_S = 0.5
BACKOFF_MAX_S = 30.0
HASH_CHUNK = 1024 * 1024


class DownloadOutcome(StrEnum):
    COMPLETED = "completed"
    SKIPPED = "skipped"  # claim не выдан: файл качает другой агент или уже скачан
    FAILED = "failed"
    STOPPED = "stopped"  # агент останавливают, недокачанное удалено
    ABORTED = "aborted"  # координатор недоступен или токен отвергнут


class DownloadFailedError(Exception):
    """Скачать не удалось окончательно (повторы кончились или статус, который не повторяют)."""


class _StoppedError(Exception):
    pass


@dataclass
class DownloadContext:
    client: CoordinatorClient
    target: TargetClient
    limiter: RateLimiter
    storage: Path
    stop: asyncio.Event
    pause: Callable[[asyncio.Event, float], Awaitable[bool]] = wait_or_stop
    rng: random.Random = field(default_factory=random.Random)
    max_attempts: int = MAX_ATTEMPTS
    # item_id -> скачано байт: heartbeat сообщает это координатору
    progress: dict[int, int] = field(default_factory=dict)

    def backoff(self, attempt: int) -> float:
        base = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2**attempt)
        return float(base + self.rng.uniform(0, base / 4))


@dataclass(frozen=True)
class FetchedFile:
    size: int
    sha256: str


# --- сеть -----------------------------------------------------------------------------------


async def _retry_pause(ctx: DownloadContext, attempt: int, retry_after: float | None) -> None:
    """Пауза перед повтором; просьба сервера подождать молчит все запросы агента."""
    if ctx.stop.is_set():
        raise _StoppedError
    if retry_after is not None:
        ctx.limiter.pause_for(retry_after)
    elif await ctx.pause(ctx.stop, ctx.backoff(attempt)):
        raise _StoppedError


async def _get_playlist(ctx: DownloadContext, url: str) -> tuple[str, str]:
    """Текст плейлиста и его адрес после редиректов. Временные сбои повторяются."""
    for attempt in range(ctx.max_attempts):
        retry_after: float | None = None
        try:
            response = await ctx.target.get(url)
        except (TargetUnavailableError, ResponseTooLargeError, TooManyRedirectsError) as exc:
            error = type(exc).__name__
        else:
            if response.status == 200:
                return response.text, response.url
            if response.status != 429 and response.status < 500:
                raise DownloadFailedError(f"playlist: HTTP {response.status}")
            error = f"HTTP {response.status}"
            retry_after = parse_retry_after(response.headers.get("retry-after"))
        if attempt + 1 == ctx.max_attempts:
            raise DownloadFailedError(f"playlist: {error} after {ctx.max_attempts} attempts")
        await _retry_pause(ctx, attempt, retry_after)
    raise AssertionError("unreachable")


async def _write_segment(
    ctx: DownloadContext, url: str, out: BinaryIO, digest: "hashlib._Hash", written: int
) -> tuple[int, "hashlib._Hash"]:
    """Один сегмент в файл с повторами: новая позиция и хеш, продолженный этим сегментом.

    Перед каждой попыткой файл усекается до `written`, а хеш берётся от копии: частично
    пришедший сегмент не попадает ни в файл, ни в sha256.
    """
    for attempt in range(ctx.max_attempts):
        out.seek(written)
        out.truncate()
        retry_after: float | None = None
        try:
            async with ctx.target.stream(url) as response:
                if response.status_code == 200:
                    attempt_digest, position = digest.copy(), written
                    async for chunk in response.aiter_bytes():
                        out.write(chunk)
                        attempt_digest.update(chunk)
                        position += len(chunk)
                    return position, attempt_digest
                if response.status_code != 429 and response.status_code < 500:
                    raise DownloadFailedError(f"segment: HTTP {response.status_code}")
                error = f"HTTP {response.status_code}"
                retry_after = parse_retry_after(response.headers.get("retry-after"))
        except (TargetUnavailableError, httpx.TransportError, TooManyRedirectsError) as exc:
            error = type(exc).__name__
        if attempt + 1 == ctx.max_attempts:
            raise DownloadFailedError(f"segment: {error} after {ctx.max_attempts} attempts")
        await _retry_pause(ctx, attempt, retry_after)
    raise AssertionError("unreachable")


async def fetch_to_part(
    ctx: DownloadContext, job: DownloadJob, part: Path, *, on_bytes: Callable[[int], None]
) -> FetchedFile:
    """Мастер → лучший вариант → сегменты по порядку в `part`. Размер и sha256 считаются потоком."""
    master_text, master_url = await _get_playlist(ctx, job.manifest_url)
    try:
        variant = best_variant(parse_master(master_text, master_url))
        media_text, media_url = await _get_playlist(ctx, variant.url)
        segments = parse_media(media_text, media_url)
    except PlaylistError as exc:
        raise DownloadFailedError(f"playlist: {exc}") from exc
    digest, written = hashlib.sha256(), 0
    with part.open("wb") as out:
        for url in segments:
            if ctx.stop.is_set():
                raise _StoppedError
            written, digest = await _write_segment(ctx, url, out, digest, written)
            on_bytes(written)
    return FetchedFile(written, digest.hexdigest())


# --- диск -----------------------------------------------------------------------------------


def hash_file(path: Path) -> tuple[int, str]:
    """(размер, sha256) файла, прочитанного с диска заново."""
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as stream:
        while chunk := stream.read(HASH_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def _write_atomic(path: Path, data: bytes) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, path)


def finalize(paths: ItemPaths, fetched: FetchedFile, job: DownloadJob) -> None:
    """Проверяет `.part` (размер, sha256 перечитанного файла), переносит и пишет метаданные.

    Любое расхождение это `DownloadFailedError`, `.part` остаётся вызывающему на удаление.
    """
    if fetched.size == 0:
        raise DownloadFailedError("the downloaded file is empty")
    size, sha256 = hash_file(paths.part)
    if size != fetched.size:
        raise DownloadFailedError(f"size mismatch: wrote {fetched.size}, found {size} on disk")
    if sha256 != fetched.sha256:
        raise DownloadFailedError("sha256 mismatch between the stream and the file on disk")
    os.replace(paths.part, paths.video)
    metadata = {
        "external_id": job.external_id,
        "item_id": job.item_id,
        "title": job.title,
        "source": job.manifest_url,
        "size": size,
        "sha256": sha256,
    }
    _write_atomic(paths.metadata, json.dumps(metadata, ensure_ascii=False, indent=2).encode())


def existing_file(paths: ItemPaths) -> FetchedFile | None:
    """Готовый файл с прошлого запуска, если он цел и совпадает с метаданными."""
    try:
        recorded = json.loads(paths.metadata.read_text(encoding="utf-8"))
        size, sha256 = hash_file(paths.video)
    except (OSError, ValueError):
        return None
    if recorded.get("size") == size and recorded.get("sha256") == sha256 and size > 0:
        return FetchedFile(size, sha256)
    return None


def _remove(path: Path) -> None:
    with suppress(OSError):
        path.unlink()


# --- задача целиком -------------------------------------------------------------------------


async def process_download(ctx: DownloadContext, job: DownloadJob) -> DownloadOutcome:
    try:
        claim = await ctx.client.claim_download(job.item_id)
    except (TransientError, UnauthorizedError) as exc:
        logger.warning("download %d: claim failed: %s", job.external_id, type(exc).__name__)
        return DownloadOutcome.ABORTED
    except CoordinatorError as exc:
        logger.warning("download %d: claim refused: %s", job.external_id, exc)
        return DownloadOutcome.FAILED
    if not claim.granted or claim.download_id is None:
        return DownloadOutcome.SKIPPED

    try:
        paths = item_paths(ctx.storage, job.external_id)
        paths.directory.mkdir(parents=True, exist_ok=True)
        fetched = existing_file(paths)
        if fetched is None:
            try:
                fetched = await fetch_to_part(
                    ctx,
                    job,
                    paths.part,
                    on_bytes=lambda n: ctx.progress.__setitem__(job.item_id, n),
                )
                finalize(paths, fetched, job)
            finally:
                _remove(paths.part)
    except _StoppedError:
        return DownloadOutcome.STOPPED
    except (DownloadFailedError, StoragePathError, TargetNotAllowedError, OSError) as exc:
        logger.warning("download %d failed: %s", job.external_id, exc)
        return DownloadOutcome.FAILED
    finally:
        ctx.progress.pop(job.item_id, None)

    try:
        await ctx.client.download_done(
            claim.download_id, paths.relative_video, fetched.size, fetched.sha256
        )
    except (TransientError, UnauthorizedError):
        logger.warning("download %d: could not report done, the file stays", job.external_id)
        return DownloadOutcome.ABORTED
    except CoordinatorError as exc:
        logger.warning("download %d: done refused: %s", job.external_id, exc)
        return DownloadOutcome.FAILED
    return DownloadOutcome.COMPLETED


__all__ = [
    "DownloadContext",
    "DownloadFailedError",
    "DownloadOutcome",
    "FetchedFile",
    "existing_file",
    "fetch_to_part",
    "finalize",
    "hash_file",
    "process_download",
]

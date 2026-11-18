"""Скачивание одного видео: HLS в `video.mp4.part`, проверка, `os.replace`, `done`.

Порядок для одной задачи:
1. `claim`: разрешение координатора (если файл качает другой агент или уже скачан, мы не качаем);
2. мастер-плейлист → лучший вариант (не выше `max_height`) → медиаплейлисты видео и звука →
   запросы за кусками через клиент цели (хост проверяется, лимитер действует);
   - одна дорожка (мок): байты пишутся прямо в `.part`, sha256 считается потоком;
   - видео и звук раздельно (настоящий сайт): две дорожки во временные файлы, затем локальная
     склейка ffmpeg `-c copy` в `.part`, sha256 считается от готового файла;
3. проверка: размер на диске равен записанному, sha256 перечитанного файла равен посчитанному;
4. `os.replace` в `video.mp4`, затем `metadata.json` (тоже атомарно);
5. `done` с путём от корня хранилища, размером и sha256.

Временные сбои (429, 5xx, обрыв, недобор байт) повторяются с паузой, остальные статусы (в том
числе 401 и 403, которые мы не обходим) прекращают загрузку. Недокачанное удаляется. Если файл
и метаданные уже лежат на диске (агент упал между `os.replace` и `done`), качать заново не нужно:
после проверки сразу отправляется `done`. Зашифрованные потоки отвергаются разбором плейлиста.
"""

import asyncio
import hashlib
import json
import logging
import os
import random
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO

import httpx

from agent import metrics
from agent.checker import parse_retry_after
from agent.client import CoordinatorClient, CoordinatorError, TransientError, UnauthorizedError
from agent.downloadq import DownloadJob
from agent.hls import (
    DEFAULT_BLOCK_BYTES,
    Fetch,
    PlaylistError,
    best_variant,
    choose_audio,
    parse_master_full,
    parse_media_playlist,
    plan_fetches,
)
from agent.poster import fetch_poster
from agent.ratelimit import RateLimiter, ShareLimiter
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

MAX_ATTEMPTS = 8
BACKOFF_BASE_S = 0.5
BACKOFF_MAX_S = 30.0
HASH_CHUNK = 1024 * 1024
DEFAULT_MAX_HEIGHT = 1080
MUX_TIMEOUT_S = 1800.0

Mux = Callable[[Path, Path, Path], Awaitable[None]]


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


async def ffmpeg_mux(video: Path, audio: Path, out: Path) -> None:
    """Склейка видео и звука без перекодирования: `ffmpeg -c copy`."""
    command = [
        *("ffmpeg", "-nostdin", "-y", "-loglevel", "error"),
        *("-i", str(video), "-i", str(audio)),
        *("-map", "0:v:0", "-map", "1:a:0", "-c", "copy"),
        *("-fflags", "+bitexact", "-movflags", "+faststart", "-f", "mp4", str(out)),
    ]
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError as exc:
        raise DownloadFailedError("ffmpeg is not installed") from exc
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=MUX_TIMEOUT_S)
    except BaseException:  # таймаут или отмена: процесс не должен остаться висеть
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise
    if process.returncode != 0:
        tail = stderr.decode("utf-8", errors="replace").strip()[-300:]
        raise DownloadFailedError(f"ffmpeg failed (exit {process.returncode}): {tail}")


@dataclass
class DownloadContext:
    client: CoordinatorClient
    target: TargetClient
    limiter: RateLimiter | ShareLimiter
    storage: Path
    stop: asyncio.Event
    pause: Callable[[asyncio.Event, float], Awaitable[bool]] = wait_or_stop
    rng: random.Random = field(default_factory=random.Random)
    max_attempts: int = MAX_ATTEMPTS
    max_height: int | None = DEFAULT_MAX_HEIGHT  # качество не выше этой высоты кадра
    block_bytes: int = DEFAULT_BLOCK_BYTES  # размер одного запроса за диапазоном
    mux: Mux = ffmpeg_mux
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
    metrics.RETRIES.labels("download").inc()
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
            error = str(exc) or type(exc).__name__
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


def _resume_headers(fetch: Fetch, received: int) -> dict[str, str] | None:
    """Заголовок Range: исходный диапазон блока или то, что осталось после обрыва."""
    if fetch.start is not None:
        return {"Range": f"bytes={fetch.start + received}-{fetch.end}"}
    return {"Range": f"bytes={received}-"} if received else None


_CONTENT_RANGE = re.compile(r"\s*bytes\s+(\d+)-\d+/(?:\d+|\*)\s*")


def _content_range_start(headers: httpx.Headers) -> int | None:
    """Первый байт из `Content-Range: bytes a-b/total`, если заголовок есть и понятен."""
    match = _CONTENT_RANGE.fullmatch(headers.get("content-range", ""))
    return int(match.group(1)) if match else None


async def _write_fetch(
    ctx: DownloadContext, fetch: Fetch, out: BinaryIO, digest: "hashlib._Hash", written: int
) -> tuple[int, "hashlib._Hash"]:
    """Один запрос в файл с повторами: новая позиция и хеш, продолженный этим куском.

    Обрыв посреди тела не выбрасывает уже пришедшее (5.20): повтор просит только недостающее
    через Range и дописывает его, а хеш продолжается с принятого. Начать кусок заново приходится,
    если сервер на запрос остатка ответил 200 (целый сегмент, Range не понял), отдал не тот
    диапазон или 416: файл усекается до начала куска, хеш берётся от копии на этот момент.
    Ответ 200 на запрос диапазона у блока большого файла значит «Range не понят» и отдаёт файл
    целиком: качать нечем, повторять бессмысленно.
    """
    block_start = written  # с какого места файла начинается этот запрос
    part_digest = digest.copy()  # хеш начала файла и всего, что принято по этому запросу
    received = 0  # сколько байт этого запроса уже в файле

    def start_over() -> None:
        nonlocal part_digest, received
        out.seek(block_start)
        out.truncate()
        part_digest, received = digest.copy(), 0

    for attempt in range(ctx.max_attempts):
        out.seek(block_start + received)
        out.truncate()
        headers = _resume_headers(fetch, received)
        want_first = (fetch.start or 0) + received  # с какого байта должен начаться ответ
        retry_after: float | None = None
        error = ""
        try:
            async with ctx.target.stream(fetch.url, headers) as response:
                status = response.status_code
                take = False  # тело этого ответа годится: пишем его
                if headers is not None and status == 200:
                    if fetch.start is not None:
                        raise DownloadFailedError("the server ignored the range request")
                    start_over()  # сегмент целиком: Range не поняли, берём тело с начала
                    take = True
                elif (headers is not None and status == 206) or (headers is None and status == 200):
                    first = _content_range_start(response.headers) if headers else None
                    if first is not None and first != want_first:
                        start_over()
                        error = "the server answered another range"
                    else:
                        take = True
                elif status == 416:
                    start_over()
                    error = "range not satisfiable"
                elif status != 429 and status < 500:
                    raise DownloadFailedError(f"segment: HTTP {status}")
                else:
                    error = f"HTTP {status}"
                    retry_after = parse_retry_after(response.headers.get("retry-after"))
                if take:
                    async for chunk in response.aiter_bytes():
                        out.write(chunk)
                        metrics.DOWNLOAD_BYTES.inc(len(chunk))
                        part_digest.update(chunk)
                        received += len(chunk)
                    if fetch.expected is None or received == fetch.expected:
                        return block_start + received, part_digest
                    error = f"short read ({received} of {fetch.expected} bytes)"
        except (TargetUnavailableError, httpx.TransportError, TooManyRedirectsError) as exc:
            error = str(exc) or type(exc).__name__
        if attempt + 1 == ctx.max_attempts:
            raise DownloadFailedError(f"segment: {error} after {ctx.max_attempts} attempts")
        await _retry_pause(ctx, attempt, retry_after)
    raise AssertionError("unreachable")


async def _download_track(
    ctx: DownloadContext,
    playlist_url: str,
    target: Path,
    *,
    done_before: int,
    on_bytes: Callable[[int], None],
) -> FetchedFile:
    """Дорожка по её медиаплейлисту в `target`. Размер и sha256 считаются потоком."""
    text, final_url = await _get_playlist(ctx, playlist_url)
    try:
        fetches = plan_fetches(parse_media_playlist(text, final_url), ctx.block_bytes)
    except PlaylistError as exc:
        raise DownloadFailedError(f"playlist: {exc}") from exc
    digest, written = hashlib.sha256(), 0
    with target.open("wb") as out:
        for fetch in fetches:
            if ctx.stop.is_set():
                raise _StoppedError
            written, digest = await _write_fetch(ctx, fetch, out, digest, written)
            on_bytes(done_before + written)
    return FetchedFile(written, digest.hexdigest())


async def fetch_to_part(
    ctx: DownloadContext, job: DownloadJob, paths: ItemPaths, *, on_bytes: Callable[[int], None]
) -> FetchedFile:
    """Мастер → лучший вариант → дорожки → `paths.part`. Возвращает размер и sha256 готового."""
    master_text, master_url = await _get_playlist(ctx, job.manifest_url)
    try:
        master = parse_master_full(master_text, master_url)
        variant = best_variant(master.variants, ctx.max_height)
    except PlaylistError as exc:
        raise DownloadFailedError(f"playlist: {exc}") from exc
    audio = choose_audio(master, variant)
    if audio is None:
        # одна дорожка: байты сразу в итоговый файл, хеш потоком
        return await _download_track(ctx, variant.url, paths.part, done_before=0, on_bytes=on_bytes)

    video = await _download_track(
        ctx, variant.url, paths.video_track, done_before=0, on_bytes=on_bytes
    )
    await _download_track(
        ctx, audio.url, paths.audio_track, done_before=video.size, on_bytes=on_bytes
    )
    if ctx.stop.is_set():
        raise _StoppedError
    try:
        await ctx.mux(paths.video_track, paths.audio_track, paths.part)
    finally:
        _remove(paths.video_track)
        _remove(paths.audio_track)
    size, sha256 = await asyncio.to_thread(hash_file, paths.part)
    return FetchedFile(size, sha256)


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
                    paths,
                    on_bytes=lambda n: ctx.progress.__setitem__(job.item_id, n),
                )
                await asyncio.to_thread(finalize, paths, fetched, job)
            finally:
                for leftover in (paths.part, paths.video_track, paths.audio_track):
                    _remove(leftover)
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
    if job.poster_url:
        # Постер сайта станет превью. Он необязателен и после done: сбой ничего не портит, заливка
        # возьмёт кадр ffmpeg. Идёт тем же клиентом цели (лимитер, проверка хоста).
        await fetch_poster(ctx.target, job.poster_url, paths.poster)
    return DownloadOutcome.COMPLETED


__all__ = [
    "DEFAULT_MAX_HEIGHT",
    "DownloadContext",
    "DownloadFailedError",
    "DownloadOutcome",
    "FetchedFile",
    "existing_file",
    "ffmpeg_mux",
    "fetch_to_part",
    "finalize",
    "hash_file",
    "process_download",
]

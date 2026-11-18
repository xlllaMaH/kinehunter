"""Очередь и цикл заливки видео в S3 (11.05).

Видео попадает в очередь двумя путями: сразу после скачивания (`download_loop`) и сканером тома,
который находит готовые видео без метки `uploaded.json` (после перезапуска, после сбоя хранилища).
Заливка идемпотентна (HEAD, `uploader.upload_item`), поэтому повтор безвреден. Метка пишется после
того, как хранилище приняло файл и координатор записал это. Локальная копия удаляется только по
`DELETE_LOCAL_AFTER_UPLOAD` и только когда копия в хранилище проверена, а координатор знает о ней.
"""

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from functools import partial
from pathlib import Path

from agent import metrics
from agent.client import CoordinatorClient, CoordinatorError, TransientError, UnauthorizedError
from agent.registration import wait_or_stop
from agent.s3 import S3Client
from agent.storage import METADATA_NAME, POSTER_NAME, VIDEO_NAME, item_paths
from agent.uploader import UploadError, UploadResult, upload_item, video_key

logger = logging.getLogger("agent.upload")

UPLOADED_NAME = "uploaded.json"
# Версия метки: 2 добавила превью. Метки старее перепроверяются, чтобы снять превью у видео,
# которые были залиты раньше (повторная заливка видео не нужна: оно уже лежит в хранилище)
MARKER_VERSION = 2
MAX_ATTEMPTS = 5
BACKOFF_BASE_S = 5.0
BACKOFF_MAX_S = 120.0


class UploadOutcome(StrEnum):
    UPLOADED = "uploaded"  # залито и записано у координатора
    ALREADY = "already"  # в хранилище уже лежало то же видео
    UNRECORDED = "unrecorded"  # залито, но координатор не знает такого файла (задание удалено)
    FAILED = "failed"  # не вышло после повторов: подберёт следующий проход сканера
    STOPPED = "stopped"  # агент останавливается


class UploadQueue:
    """Видео, которые ждут заливки. Одно и то же не стоит в очереди дважды."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[int] = asyncio.Queue()
        self._pending: set[int] = set()

    def __len__(self) -> int:
        return len(self._pending)

    def add(self, external_id: int) -> bool:
        if external_id in self._pending:
            return False
        self._pending.add(external_id)
        self._queue.put_nowait(external_id)
        return True

    async def get(self) -> int:
        return await self._queue.get()

    def done(self, external_id: int) -> None:
        self._pending.discard(external_id)
        self._queue.task_done()


@dataclass
class UploadContext:
    client: CoordinatorClient
    s3: S3Client
    storage: Path
    stop: asyncio.Event
    delete_local: bool = False
    thumbnails: bool = True
    max_attempts: int = MAX_ATTEMPTS
    backoff_s: float = BACKOFF_BASE_S
    pause: Callable[[asyncio.Event, float], Awaitable[bool]] = wait_or_stop
    # external_id -> идёт заливка: для метрик и страницы агента
    active: set[int] = field(default_factory=set)

    def delay(self, attempt: int) -> float:
        return float(min(BACKOFF_MAX_S, self.backoff_s * 2**attempt))


def _read_json(path: Path) -> dict[str, object] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def scan_unuploaded(root: Path, *, leftovers: bool = False) -> list[int]:
    """Номера готовых видео, которых нет в хранилище: нет метки или метка от другого файла.

    С `leftovers` (включено удаление локальных копий) сюда попадают и уже залитые видео, чья копия
    ещё лежит на томе (залиты, пока удаление было выключено): заливка проверит их в хранилище
    (`HEAD`, повторно ничего не отправляется) и сотрёт локальную копию.
    """
    found: list[int] = []
    if not root.is_dir():
        return found
    for bucket in sorted(p for p in root.iterdir() if p.name.isdigit() and p.is_dir()):
        for directory in sorted(p for p in bucket.iterdir() if p.name.isdigit() and p.is_dir()):
            if not (directory / VIDEO_NAME).is_file():
                continue
            metadata = _read_json(directory / METADATA_NAME)
            if metadata is None:
                continue  # скачивание не дописало metadata.json: файл ещё не готов
            marker = _read_json(directory / UPLOADED_NAME)
            # метка «координатор не знает файл» перепроверяется: это могла быть гонка с done
            if leftovers or (
                marker is None
                or marker.get("sha256") != metadata.get("sha256")
                or marker.get("recorded") is False
                or marker.get("v") != MARKER_VERSION
            ):
                found.append(int(directory.name))
    return found


def _write_marker(root: Path, external_id: int, result: UploadResult, *, recorded: bool) -> None:
    path = item_paths(root, external_id).directory / UPLOADED_NAME
    payload = {
        "key": result.key,
        "size": result.size,
        "sha256": result.sha256,
        "uploaded_at": datetime.now(UTC).isoformat(),
        "recorded": recorded,
        "thumb": result.thumb_key,
        "v": MARKER_VERSION,
    }
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temp, path)


def _delete_local(root: Path, external_id: int) -> None:
    """Убирает локальную копию (видео, метаданные, метку) и пустой каталог."""
    directory = item_paths(root, external_id).directory
    for name in (VIDEO_NAME, METADATA_NAME, UPLOADED_NAME, POSTER_NAME):
        with suppress(OSError):
            (directory / name).unlink()
    with suppress(OSError):
        directory.rmdir()


async def _attempt(
    ctx: UploadContext, external_id: int, *, final: bool
) -> tuple[UploadOutcome, bool]:
    """Одна попытка. Возвращает (исход, можно ли повторить при неудаче).

    `final`: последняя попытка. Ответ 404 «такого файла нет» до неё считается возможной гонкой
    (координатор мог ещё не закоммитить `done`) и повторяется; на последней файл признаётся
    неизвестным координатору (например, задание удалено).
    """
    try:
        result = await upload_item(ctx.s3, ctx.storage, external_id, thumbnails=ctx.thumbnails)
    except UploadError as exc:
        logger.warning("upload %d failed: %s", external_id, exc)
        return UploadOutcome.FAILED, exc.retryable
    recorded = True
    try:
        await ctx.client.upload_done(
            external_id, result.key, result.size, result.sha256, thumb_key=result.thumb_key
        )
    except (TransientError, UnauthorizedError) as exc:
        logger.warning("upload %d: could not report to the coordinator: %s", external_id, exc)
        return UploadOutcome.FAILED, True
    except CoordinatorError as exc:
        if exc.status != 404:
            logger.warning("upload %d: the coordinator refused: %s", external_id, exc)
            return UploadOutcome.FAILED, False
        if not final:
            return UploadOutcome.FAILED, True
        # координатор такого файла не знает (задание удалено): объект в хранилище остаётся
        logger.warning("upload %d: the coordinator does not know the file", external_id)
        recorded = False
    if not result.skipped:
        metrics.UPLOAD_BYTES.inc(result.size)
    await asyncio.to_thread(_write_marker, ctx.storage, external_id, result, recorded=recorded)
    if ctx.delete_local and recorded:
        await asyncio.to_thread(_delete_local, ctx.storage, external_id)
    if not recorded:
        return UploadOutcome.UNRECORDED, False
    return (UploadOutcome.ALREADY if result.skipped else UploadOutcome.UPLOADED), False


async def process_upload(ctx: UploadContext, external_id: int) -> UploadOutcome:
    """Заливает видео с повторами и паузами между ними; на остановку отвечает сразу."""
    started = time.monotonic()
    outcome = await _with_retries(ctx, external_id)
    if outcome is not UploadOutcome.STOPPED:
        metrics.UPLOADS.labels(outcome.value).inc()
        metrics.UPLOAD_DURATION.observe(time.monotonic() - started)
    return outcome


async def _with_retries(ctx: UploadContext, external_id: int) -> UploadOutcome:
    outcome = UploadOutcome.FAILED
    for attempt in range(ctx.max_attempts):
        if ctx.stop.is_set():
            return UploadOutcome.STOPPED
        ctx.active.add(external_id)
        try:
            outcome, retryable = await _attempt(
                ctx, external_id, final=attempt + 1 == ctx.max_attempts
            )
        finally:
            ctx.active.discard(external_id)
        if outcome is not UploadOutcome.FAILED or not retryable:
            return outcome
        if attempt + 1 < ctx.max_attempts and not await ctx.pause(ctx.stop, ctx.delay(attempt)):
            return UploadOutcome.STOPPED
    return outcome


async def upload_loop(ctx: UploadContext, queue: UploadQueue) -> None:
    while not ctx.stop.is_set():
        getter = asyncio.ensure_future(queue.get())
        stopper = asyncio.ensure_future(ctx.stop.wait())
        try:
            await asyncio.wait({getter, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopper.cancel()
            if not getter.done():
                getter.cancel()
        if not getter.done() or getter.cancelled():
            return
        external_id = getter.result()
        try:
            outcome = await process_upload(ctx, external_id)
        except Exception as exc:  # неожиданная ошибка не должна убить цикл
            logger.exception("upload %d crashed: %s", external_id, type(exc).__name__)
            outcome = UploadOutcome.FAILED
        finally:
            queue.done(external_id)
        logger.info("upload %d: %s", external_id, outcome.value)


async def rescan_loop(
    root: Path,
    queue: UploadQueue,
    stop: asyncio.Event,
    *,
    interval_s: float,
    leftovers: bool = False,
) -> None:
    """Сразу и затем периодически ставит в очередь готовые видео, которых нет в хранилище."""
    while not stop.is_set():
        pending = await asyncio.to_thread(partial(scan_unuploaded, root, leftovers=leftovers))
        added = sum(queue.add(external_id) for external_id in pending)
        if added:
            logger.info("%d video(s) wait for the upload to S3", added)
        if not await wait_or_stop(stop, interval_s):
            return


__all__ = [
    "UPLOADED_NAME",
    "UploadContext",
    "UploadOutcome",
    "UploadQueue",
    "process_upload",
    "rescan_loop",
    "scan_unuploaded",
    "upload_loop",
    "video_key",
]

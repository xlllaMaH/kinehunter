"""Обработка одного блока: проверка id от `next_id` до `end`, не больше `threads` одновременно.

Для каждого id запрашивается `/{id}/master.m3u8`; ответ превращается в статус через `checker`,
для найденных читается страница (название и адрес манифеста). Временные сбои (429, 5xx, обрыв
связи) повторяются с паузой, а 429 ещё и приостанавливает все запросы агента через лимитер.
Результаты уходят в буфер, он сам отправляет их пачками.

Чем заканчивается блок:
- COMPLETED: все id проверены, результаты доставлены, блок закрыт через `complete`;
- STOPPED: агент останавливают. Блок остаётся за ним, он продолжит с границы без дыр;
- CANCELLED: координатор велел бросить блок (задание останавливают), блок возвращён через `fail`;
- LOST: блок отдан другому (409), результаты больше не нужны;
- ABORTED: сбой связи с координатором или отвергнутый токен; блок остаётся за агентом.
"""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum

from shared.protocol import ChunkLease, ItemResult
from shared.statuses import ItemStatus

from agent import metrics
from agent.buffer import FLUSH_COUNT, FLUSH_SECONDS, ChunkLostError, ResultBuffer
from agent.checker import Verdict, classify_manifest, give_up
from agent.client import CoordinatorClient, CoordinatorError, TransientError, UnauthorizedError
from agent.downloadq import DownloadJob, DownloadQueue
from agent.extractor import extract_page
from agent.heartbeat import AgentState
from agent.ratelimit import RateLimiter
from agent.registration import wait_or_stop
from agent.runtime import AdjustableLimit
from agent.target import TargetClient, TargetResponse, TargetUnavailableError

logger = logging.getLogger("agent.block")

MAX_ATTEMPTS = 4
BACKOFF_BASE_S = 0.5
BACKOFF_MAX_S = 30.0


class BlockOutcome(StrEnum):
    COMPLETED = "completed"
    STOPPED = "stopped"
    CANCELLED = "cancelled"
    LOST = "lost"
    ABORTED = "aborted"


@dataclass
class BlockContext:
    client: CoordinatorClient
    target: TargetClient
    limiter: RateLimiter
    state: AgentState
    base_url: str
    stop: asyncio.Event
    pause: Callable[[asyncio.Event, float], Awaitable[bool]] = wait_or_stop
    rng: random.Random = field(default_factory=random.Random)
    max_attempts: int = MAX_ATTEMPTS
    flush_count: int = FLUSH_COUNT
    flush_seconds: float = FLUSH_SECONDS
    downloads: DownloadQueue | None = None  # найденные видео ставятся сюда после доставки пачки

    def backoff(self, attempt: int) -> float:
        base = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2**attempt)
        return base + self.rng.uniform(0, base / 4)


async def _fetch(ctx: BlockContext, url: str) -> tuple[TargetResponse | None, Verdict | None]:
    """Один запрос с повторами временных сбоев. Ответ (если был) и вердикт по нему."""
    verdict: Verdict | None = None
    response: TargetResponse | None = None
    for attempt in range(ctx.max_attempts):
        try:
            response = await ctx.target.get(url)
            verdict = classify_manifest(response)
        except TargetUnavailableError:
            response, verdict = (
                None,
                Verdict(ItemStatus.RETRY_WAIT, 0, retry=True, error="target unavailable"),
            )
        if not verdict.retry:
            return response, verdict
        if attempt + 1 == ctx.max_attempts:
            break
        metrics.RETRIES.labels("id").inc()
        delay = verdict.retry_after_s if verdict.retry_after_s is not None else ctx.backoff(attempt)
        if verdict.status is ItemStatus.RATE_LIMITED:
            ctx.limiter.pause_for(delay)  # просили подождать: молчат все запросы агента
        elif await ctx.pause(ctx.stop, delay):
            break  # агент останавливается: не ждём
    return response, give_up(verdict) if verdict is not None else None


async def check_id(ctx: BlockContext, external_id: int) -> ItemResult:
    """Проверяет один id: манифест, а для найденного ещё и страница (название, адреса)."""
    manifest_url = f"{ctx.base_url}/{external_id}/master.m3u8"
    _, verdict = await _fetch(ctx, manifest_url)
    assert verdict is not None
    metrics.IDS_CHECKED.labels(verdict.status.value).inc()
    http_status = verdict.http_status if 100 <= verdict.http_status <= 599 else None
    if verdict.status is not ItemStatus.FOUND:
        return ItemResult(
            external_id=external_id,
            status=verdict.status,
            http_status=http_status,
            error=verdict.error,
        )
    page_url = f"{ctx.base_url}/{external_id}"
    title: str | None = None
    file_url = manifest_url
    poster_url: str | None = None
    page, page_verdict = await _fetch_page(ctx, page_url)
    if page is not None and page_verdict is not None and page.status == 200:
        info = extract_page(page.text, page.url)
        title = info.title
        file_url = info.manifest_url or manifest_url
        poster_url = info.poster_url
        page_url = page.url
    return ItemResult(
        external_id=external_id,
        status=ItemStatus.FOUND,
        http_status=http_status,
        title=title,
        page_url=page_url[:2048],
        file_url=file_url[:2048],
        poster_url=poster_url,
    )


async def _fetch_page(ctx: BlockContext, url: str) -> tuple[TargetResponse | None, Verdict | None]:
    """Страница видео: повторы те же, но тело 200 не обязано быть плейлистом."""
    response: TargetResponse | None = None
    for attempt in range(ctx.max_attempts):
        try:
            response = await ctx.target.get(url)
        except TargetUnavailableError:
            response = None
        retryable = response is None or response.status == 429 or response.status >= 500
        if not retryable:
            break
        if attempt + 1 != ctx.max_attempts:
            metrics.RETRIES.labels("page").inc()
        if attempt + 1 == ctx.max_attempts or await ctx.pause(ctx.stop, ctx.backoff(attempt)):
            return None, None  # страница не получена: найденное видео останется без названия
    assert response is not None
    return response, Verdict(ItemStatus.FOUND, response.status)


async def _run_checks(
    ctx: BlockContext, chunk: ChunkLease, buffer: ResultBuffer
) -> BlockOutcome | None:
    """Раздаёт id по проверкам, не больше `threads` одновременно. None: все id раздано."""
    # предел читается из состояния при каждом id: смена threads по heartbeat действует сразу (5.23)
    semaphore = AdjustableLimit(lambda: ctx.state.threads)

    async def one(external_id: int) -> None:
        try:
            buffer.add(await check_id(ctx, external_id))
        finally:
            semaphore.release()

    async with asyncio.TaskGroup() as checks:
        for external_id in range(buffer.next_id, chunk.end + 1):
            if ctx.stop.is_set():
                return BlockOutcome.STOPPED
            if ctx.state.cancel_requested:
                return BlockOutcome.CANCELLED
            await semaphore.acquire()
            checks.create_task(one(external_id))
    return None


async def _queue_found(
    ctx: BlockContext, results: list[ItemResult], item_ids: dict[int, int]
) -> None:
    """Найденные видео пачки встают в очередь загрузки (ждёт, если она полна)."""
    if ctx.downloads is None:
        return
    for result in results:
        item_id = item_ids.get(result.external_id)
        if result.status is ItemStatus.FOUND and item_id is not None and result.file_url:
            await ctx.downloads.put(
                DownloadJob(
                    item_id, result.external_id, result.file_url, result.title, result.poster_url
                )
            )


async def process_block(ctx: BlockContext, chunk: ChunkLease) -> BlockOutcome:
    # Команда отмены относилась к прежнему блоку, а флаг остаётся взведённым до следующего
    # heartbeat: без сброса новый блок сразу отменился бы (после остановки одного задания и запуска
    # другого). Если отмена касается и этого блока, координатор повторит её в ближайшем heartbeat.
    ctx.state.cancel_requested = False
    buffer = ResultBuffer(
        ctx.client,
        chunk.chunk_id,
        end=chunk.end,
        next_id=chunk.next_id,
        flush_count=ctx.flush_count,
        flush_seconds=ctx.flush_seconds,
        on_found=lambda results, item_ids: _queue_found(ctx, results, item_ids),
    )
    finished = asyncio.Event()
    early: BlockOutcome | None = None
    lost = rejected = False
    try:
        async with asyncio.TaskGroup() as group:
            flusher = group.create_task(buffer.run(finished))

            async def checks() -> None:
                nonlocal early
                try:
                    early = await _run_checks(ctx, chunk, buffer)
                finally:
                    finished.set()
                    flusher.cancel()

            group.create_task(checks())
    except* ChunkLostError:
        lost = True  # в except* нельзя return: причину отмечаем, решаем ниже
    except* UnauthorizedError:
        rejected = True
    if lost:
        return BlockOutcome.LOST
    if rejected:
        logger.warning("block %d: the token was rejected, the block stays ours", chunk.chunk_id)
        return BlockOutcome.ABORTED

    try:
        await buffer.flush_all()
    except ChunkLostError:
        return BlockOutcome.LOST
    except (TransientError, UnauthorizedError):
        logger.warning("block %d: could not deliver the results, it stays ours", chunk.chunk_id)
        return BlockOutcome.ABORTED

    if early is BlockOutcome.CANCELLED:
        await _release(ctx, chunk)
        return BlockOutcome.CANCELLED
    if early is not None:
        return early
    return await _complete(ctx, chunk)


async def _complete(ctx: BlockContext, chunk: ChunkLease) -> BlockOutcome:
    try:
        await ctx.client.complete(chunk.chunk_id)
    except CoordinatorError as exc:
        if exc.status == 409 and exc.code == "chunk_not_owned":
            return BlockOutcome.LOST
        logger.warning("block %d: complete failed: %s", chunk.chunk_id, exc)
        return BlockOutcome.ABORTED
    except TransientError:
        return BlockOutcome.ABORTED
    return BlockOutcome.COMPLETED


async def _release(ctx: BlockContext, chunk: ChunkLease) -> None:
    """Блок брошен по команде координатора: возвращаем его, причина попадёт в журнал событий."""
    try:
        await ctx.client.fail(chunk.chunk_id, "cancelled by the coordinator", cancelled=True)
    except (CoordinatorError, TransientError) as exc:
        logger.warning("block %d: could not hand the block back: %s", chunk.chunk_id, exc)

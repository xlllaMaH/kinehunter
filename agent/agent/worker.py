"""Рабочий цикл агента: взять блок (lease), обработать, закрыть, повторять до остановки.

Цикл не умирает от сбоев: недоступный координатор, отвергнутый токен (heartbeat зарегистрирует
агента заново), пауза, пустая очередь, потерянный блок или неожиданная ошибка при обработке
дают паузу и следующую попытку. Агент на паузе (`pause` в ответе на heartbeat) или с малым
местом на диске новых блоков не берёт, но блок в работе доделывает. Блок, который агент уже
держал (после перезапуска), приходит из lease снова с сохранённой границы.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from shared.protocol import ChunkLease

from agent.blockproc import BlockContext, BlockOutcome, process_block
from agent.client import CoordinatorClient, CoordinatorError, TransientError, UnauthorizedError
from agent.heartbeat import AgentState
from agent.registration import wait_or_stop

logger = logging.getLogger("agent.worker")

PAUSED_POLL_S = 1.0  # как часто смотреть, не сняли ли паузу
LOW_DISK_POLL_S = 5.0  # как часто смотреть, не освободилось ли место
ERROR_PAUSE_S = 2.0  # пауза после сбоя связи или неожиданной ошибки
AFTER_BLOCK_PAUSE_S = 1.0  # после потерянного или прерванного блока: не крутиться вхолостую

Process = Callable[[BlockContext, ChunkLease], Awaitable[BlockOutcome]]


async def work_loop(
    client: CoordinatorClient,
    ctx: BlockContext,
    state: AgentState,
    stop: asyncio.Event,
    *,
    process: Process = process_block,
    pause: Callable[[asyncio.Event, float], Awaitable[bool]] = wait_or_stop,
    disk_is_low: Callable[[], Awaitable[bool]] | None = None,
) -> None:
    low_disk_reported = False
    while not stop.is_set():
        if state.paused:
            await pause(stop, PAUSED_POLL_S)
            continue
        # Мало места: новый блок не берём (найденные видеозаписи некуда складывать). Текущий блок
        # и скачивание уже идущих загрузок это не останавливает. Как только место появилось,
        # цикл продолжает сам.
        if disk_is_low is not None and await disk_is_low():
            if not low_disk_reported:
                logger.warning("not enough free disk space: no new blocks until it is freed")
                low_disk_reported = True
            await pause(stop, LOW_DISK_POLL_S)
            continue
        if low_disk_reported:
            logger.info("disk space is back to normal: taking blocks again")
            low_disk_reported = False
        try:
            lease = await client.lease()
        except UnauthorizedError:
            logger.info("lease rejected: waiting for the heartbeat to register the agent again")
            await pause(stop, PAUSED_POLL_S)
            continue
        except TransientError:
            logger.warning("lease failed: coordinator unavailable")
            await pause(stop, ERROR_PAUSE_S)
            continue
        except CoordinatorError as exc:
            logger.warning("lease failed: %s", exc)
            await pause(stop, ERROR_PAUSE_S)
            continue
        if lease.chunk is None:
            await pause(stop, lease.wait_s or ERROR_PAUSE_S)
            continue

        chunk = lease.chunk
        logger.info(
            "block %d [%d, %d] from %d", chunk.chunk_id, chunk.start, chunk.end, chunk.next_id
        )
        try:
            outcome = await process(ctx, chunk)
        except Exception as exc:  # неожиданная ошибка не должна убить агента
            logger.exception("block %d failed unexpectedly: %s", chunk.chunk_id, type(exc).__name__)
            await _hand_back(client, chunk, f"agent error: {type(exc).__name__}")
            await pause(stop, ERROR_PAUSE_S)
            continue
        logger.info("block %d: %s", chunk.chunk_id, outcome.value)
        if outcome in (BlockOutcome.LOST, BlockOutcome.ABORTED, BlockOutcome.CANCELLED):
            await pause(stop, AFTER_BLOCK_PAUSE_S)


async def _hand_back(client: CoordinatorClient, chunk: ChunkLease, reason: str) -> None:
    try:
        await client.fail(chunk.chunk_id, reason)
    except (CoordinatorError, TransientError) as exc:
        logger.warning("block %d: could not hand the block back: %s", chunk.chunk_id, exc)

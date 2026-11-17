"""SSE: живые цифры для фронта (6.16).

Агрегатор раз в 2 секунды кладёт снимок в Redis и рассылает его в канал pub/sub; здесь каждое
подключение получает последний снимок сразу, а дальше все новые. Пока новых нет, раз в
`KEEPALIVE_S` секунд уходит комментарий-пинг: прокси не рвут молчащее соединение.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis

from coordinator.api.deps import RequireViewer
from coordinator.api.errors import ApiError
from coordinator.services import aggregate

logger = logging.getLogger("coordinator.stream")

router = APIRouter(prefix="/api", tags=["stream"])

KEEPALIVE_S = 15.0
POLL_S = 1.0
# Каждый подписчик держит своё соединение Redis; пул у координатора на 50 соединений
MAX_STREAMS = 20
RETRY_MS = 3000


def sse_message(event: str, data: object) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def events(
    redis: Redis,
    is_disconnected: Callable[[], Awaitable[bool]],
    *,
    keepalive_s: float = KEEPALIVE_S,
    poll_s: float = POLL_S,
) -> AsyncIterator[str]:
    """Поток сообщений SSE до отключения клиента."""
    pubsub = redis.pubsub()
    await pubsub.subscribe(aggregate.CHANNEL)
    try:
        yield f"retry: {RETRY_MS}\n\n"
        snapshot = await aggregate.load_snapshot(redis)
        if snapshot is not None:
            yield sse_message("snapshot", snapshot)
        silent = 0.0
        while not await is_disconnected():
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=poll_s)
            if message is not None:
                silent = 0.0
                yield f"event: snapshot\ndata: {message['data']}\n\n"
                continue
            silent += poll_s
            if silent >= keepalive_s:
                silent = 0.0
                yield ": ping\n\n"
            await asyncio.sleep(0)
    finally:
        await pubsub.aclose()


@router.get("/stream", dependencies=[RequireViewer])
async def stream(request: Request) -> StreamingResponse:
    """Живые цифры (задания, агенты, скорость, ETA) потоком Server-Sent Events."""
    state = request.app.state
    if getattr(state, "streams", 0) >= MAX_STREAMS:
        raise ApiError(503, "too_many_streams", "too many open streams, try again later")

    async def counted() -> AsyncIterator[str]:
        state.streams = getattr(state, "streams", 0) + 1
        try:
            async for chunk in events(state.redis, request.is_disconnected):
                yield chunk
        finally:
            state.streams -= 1

    return StreamingResponse(
        counted(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

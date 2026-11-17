"""Живое состояние агентов в Redis: снимок из heartbeat с коротким временем жизни.

Redis хранит только то, что можно потерять: исчез агент, исчез и снимок через TTL, а источник
истины (статус и `last_heartbeat`) остаётся в Postgres.
"""

import json
import logging
from datetime import UTC, datetime
from typing import Any

from redis.asyncio import Redis

logger = logging.getLogger(__name__)


def worker_key(worker_id: int) -> str:
    return f"worker:{worker_id}:live"


async def save_worker_snapshot(
    redis: Redis, worker_id: int, snapshot: dict[str, Any], ttl_s: int
) -> bool:
    """Кладёт снимок агента с TTL. Недоступный Redis не должен ронять heartbeat: вернёт False."""
    payload = {**snapshot, "ts": datetime.now(UTC).isoformat()}
    try:
        await redis.set(worker_key(worker_id), json.dumps(payload), ex=ttl_s)
    except Exception as exc:
        # в лог только тип ошибки: текст может содержать адрес и учётные данные
        logger.warning("live: cannot save worker snapshot: %s", type(exc).__name__)
        return False
    return True


async def load_worker_snapshot(redis: Redis, worker_id: int) -> dict[str, Any] | None:
    raw = await redis.get(worker_key(worker_id))
    return None if raw is None else json.loads(raw)


NEW_TOKEN_TTL_S = 600


def new_token_key(worker_id: int) -> str:
    return f"worker:{worker_id}:new_token"


async def stash_new_token(redis: Redis, worker_id: int, token: str) -> None:
    """Новый токен ждёт, пока агент заберёт его в ответе на heartbeat (токен только в Redis)."""
    await redis.set(new_token_key(worker_id), token, ex=NEW_TOKEN_TTL_S)


async def pending_new_token(redis: Redis, worker_id: int) -> str | None:
    try:
        raw = await redis.get(new_token_key(worker_id))
    except Exception as exc:
        logger.warning("live: cannot read pending token: %s", type(exc).__name__)
        return None
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


async def drop_new_token(redis: Redis, worker_id: int) -> None:
    try:
        await redis.delete(new_token_key(worker_id))
    except Exception as exc:
        logger.warning("live: cannot drop pending token: %s", type(exc).__name__)

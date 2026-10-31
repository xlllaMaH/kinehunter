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
        logger.warning("live: cannot save worker snapshot: %s", type(exc).__name__)
        return False
    return True


async def load_worker_snapshot(redis: Redis, worker_id: int) -> dict[str, Any] | None:
    raw = await redis.get(worker_key(worker_id))
    return None if raw is None else json.loads(raw)

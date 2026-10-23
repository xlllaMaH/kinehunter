import pytest
from coordinator.redis import create_redis
from redis.asyncio import BlockingConnectionPool
from redis.exceptions import RedisError

URL = "redis://:s3cret-pass@localhost:6379/0"


async def test_client_uses_a_bounded_pool_with_decoded_responses() -> None:
    client = create_redis(URL, max_connections=7)
    try:
        pool = client.connection_pool
        # обычный ConnectionPool при нехватке соединений падает, а не ждёт
        assert isinstance(pool, BlockingConnectionPool)
        assert pool.max_connections == 7
        assert pool.timeout == 5
        assert pool.connection_kwargs["decode_responses"] is True
        assert pool.connection_kwargs["health_check_interval"] == 30
    finally:
        await client.aclose()


async def test_client_has_timeouts_so_a_dead_redis_cannot_hang_requests() -> None:
    client = create_redis(URL)
    try:
        kwargs = client.connection_pool.connection_kwargs
        assert kwargs["socket_connect_timeout"] == 2
        assert kwargs["socket_timeout"] == 2
    finally:
        await client.aclose()


async def test_client_creation_does_not_connect() -> None:
    # хоста нет, но create_redis не должен ходить в сеть: подключение ленивое
    client = create_redis("redis://nonexistent.invalid:6379/0")
    await client.aclose()


async def test_unreachable_redis_fails_fast_with_a_redis_error() -> None:
    client = create_redis("redis://127.0.0.1:1/0")
    try:
        with pytest.raises(RedisError):
            await client.ping()
    finally:
        await client.aclose()


async def test_closing_the_client_closes_its_pool() -> None:
    client = create_redis(URL)
    pool = client.connection_pool
    await client.aclose()
    assert pool._in_use_connections == set()  # type: ignore[attr-defined]
    assert pool._available_connections == []  # type: ignore[attr-defined]

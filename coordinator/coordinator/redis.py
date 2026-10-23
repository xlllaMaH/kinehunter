"""Async-клиент Redis с пулом соединений: создаётся и закрывается lifespan приложения."""

from redis.asyncio import BlockingConnectionPool, Redis


def create_redis(url: str, *, max_connections: int = 50) -> Redis:
    # Blocking: при исчерпании пула запрос ждёт свободное соединение, а не падает
    # с MaxConnectionsError (обычный ConnectionPool падает сразу)
    pool = BlockingConnectionPool.from_url(
        url,
        max_connections=max_connections,
        timeout=5,
        decode_responses=True,
        # таймауты: зависший Redis не должен вешать запрос и /health бесконечно
        socket_connect_timeout=2,
        socket_timeout=2,
        # соединения, умершие при рестарте Redis, проверяются перед использованием
        health_check_interval=30,
    )
    # клиент владеет пулом: aclose() закрывает и его
    return Redis.from_pool(pool)

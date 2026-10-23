import asyncio
import logging
from typing import Any

import httpx
import pytest
from coordinator.api import health
from fastapi import FastAPI

SECRET = "s3cret-pass"


class FakeSession:
    def __init__(self, error: Exception | None, delay: float) -> None:
        self.error = error
        self.delay = delay
        self.statements: list[str] = []

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error


class FakeRedis:
    def __init__(self, error: Exception | None, delay: float) -> None:
        self.error = error
        self.delay = delay
        self.pings = 0

    async def ping(self) -> bool:
        self.pings += 1
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return True


def make_client(
    *,
    pg_error: Exception | None = None,
    redis_error: Exception | None = None,
    pg_delay: float = 0,
    redis_delay: float = 0,
) -> tuple[httpx.AsyncClient, FakeSession, FakeRedis]:
    app = FastAPI()
    app.include_router(health.router)
    session = FakeSession(pg_error, pg_delay)
    redis = FakeRedis(redis_error, redis_delay)
    app.state.session_factory = lambda: session
    app.state.redis = redis
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return client, session, redis


async def test_health_is_ok_when_both_dependencies_answer() -> None:
    client, session, redis = make_client()
    async with client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "postgres": "ok", "redis": "ok"}
    assert session.statements == ["SELECT 1"]
    assert redis.pings == 1


async def test_health_is_503_and_names_postgres_when_it_is_down() -> None:
    client, _, _ = make_client(pg_error=ConnectionRefusedError("db down"))
    async with client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "postgres": "error", "redis": "ok"}


async def test_health_is_503_and_names_redis_when_it_is_down() -> None:
    client, _, _ = make_client(redis_error=ConnectionError("redis down"))
    async with client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "postgres": "ok", "redis": "error"}


async def test_health_reports_both_failures() -> None:
    client, _, _ = make_client(pg_error=OSError("x"), redis_error=OSError("y"))
    async with client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "postgres": "error", "redis": "error"}


async def test_health_does_not_hang_on_a_stuck_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(health, "CHECK_TIMEOUT", 0.05)
    client, _, _ = make_client(pg_delay=5, redis_delay=5)
    async with client:
        response = await asyncio.wait_for(client.get("/health"), timeout=2)
    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "postgres": "error", "redis": "error"}


async def test_health_checks_run_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _, _ = make_client(pg_delay=0.2, redis_delay=0.2)
    async with client:
        started = asyncio.get_running_loop().time()
        response = await client.get("/health")
        elapsed = asyncio.get_running_loop().time() - started
    assert response.status_code == 200
    assert elapsed < 0.35


async def test_health_never_leaks_connection_details(caplog: pytest.LogCaptureFixture) -> None:
    error = ConnectionError(f"postgresql+asyncpg://user:{SECRET}@db.internal:5432/videodisc")
    client, _, _ = make_client(pg_error=error, redis_error=error)
    with caplog.at_level(logging.WARNING, logger=health.logger.name):
        async with client:
            response = await client.get("/health")
    assert SECRET not in response.text
    assert "db.internal" not in response.text
    assert SECRET not in caplog.text
    assert "ConnectionError" in caplog.text

"""Общие фикстуры интеграционных тестов: Postgres и Redis в testcontainers.

Контейнеры поднимаются один раз на сессию. Каждый тестовый модуль получает свою чистую базу с
применёнными миграциями (`migrated`), а каждый тест, которому нужна сессия, работает в
транзакции, откатываемой в конце (`session`).
Без Docker все эти тесты пропускаются.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from coordinator.config import get_settings
from coordinator.db.session import create_engine, create_session_factory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = ROOT / "coordinator" / "alembic.ini"


@dataclass(frozen=True)
class Stack:
    database_url: str
    redis_url: str


@pytest.fixture(scope="session")
def stack() -> Iterator[Stack]:
    try:
        import docker

        docker.from_env().ping()
    except Exception:
        pytest.skip("Docker is not available")

    from testcontainers.community.postgres import PostgresContainer
    from testcontainers.community.redis import RedisContainer

    with (
        PostgresContainer("postgres:16", driver="asyncpg") as postgres,
        RedisContainer("redis:7") as redis,
    ):
        host = redis.get_container_host_ip()
        port = redis.get_exposed_port(6379)
        yield Stack(
            database_url=postgres.get_connection_url(),
            redis_url=f"redis://{host}:{port}/0",
        )


def _create_database(admin_url: str, name: str) -> None:
    async def run() -> None:
        engine = create_engine(admin_url).execution_options(isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as conn:
                await conn.execute(text(f'CREATE DATABASE "{name}"'))
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.fixture(scope="module")
def migrated(stack: Stack, request: pytest.FixtureRequest) -> Iterator[Stack]:
    """Чистая база модуля с применёнными миграциями. Alembic берёт URL из окружения, как в проде."""
    name = "t_" + re.sub(r"\W", "_", request.module.__name__.lower())
    _create_database(stack.database_url, name)
    database_url = stack.database_url.rsplit("/", 1)[0] + "/" + name
    with pytest.MonkeyPatch.context() as env:
        env.setenv("DATABASE_URL", database_url)
        env.setenv("REDIS_URL", stack.redis_url)
        get_settings.cache_clear()
        command.upgrade(Config(str(ALEMBIC_INI)), "head")
        yield Stack(database_url=database_url, redis_url=stack.redis_url)
        get_settings.cache_clear()


@pytest.fixture
async def session(migrated: Stack) -> AsyncIterator[AsyncSession]:
    """Сессия в открытой транзакции: всё, что тест записал, откатывается в конце."""
    engine = create_engine(migrated.database_url)
    try:
        async with create_session_factory(engine)() as db:
            await db.begin()
            yield db
            await db.rollback()
    finally:
        await engine.dispose()

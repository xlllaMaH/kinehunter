"""Интеграция на настоящих Postgres и Redis (testcontainers): миграции, /health, seed.

Нужен Docker. Без него тесты пропускаются, поэтому CI-раннер без Docker остаётся зелёным.
Отдельно: `pytest -m integration` или `pytest -m "not integration"`.
"""

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from coordinator.config import Settings, get_settings
from coordinator.db.models import Base
from coordinator.db.session import create_engine, create_session_factory
from coordinator.main import create_app
from coordinator.seed import ADMIN_USERNAME, load_workers, run_seed
from sqlalchemy import text

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = ROOT / "coordinator" / "alembic.ini"
PASSWORD = "integration-pass"


@dataclass(frozen=True)
class Stack:
    database_url: str
    redis_url: str


@pytest.fixture(scope="module")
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


@pytest.fixture(scope="module")
def migrated(stack: Stack) -> Iterator[Stack]:
    """Чистая база с применёнными миграциями. Alembic берёт URL из окружения, как в проде."""
    with pytest.MonkeyPatch.context() as env:
        env.setenv("DATABASE_URL", stack.database_url)
        env.setenv("REDIS_URL", stack.redis_url)
        get_settings.cache_clear()
        command.upgrade(Config(str(ALEMBIC_INI)), "head")
        yield stack
        get_settings.cache_clear()


def query(url: str, sql: str) -> list[tuple[object, ...]]:
    async def run() -> list[tuple[object, ...]]:
        engine = create_engine(url)
        try:
            async with engine.connect() as conn:
                return [tuple(row) for row in (await conn.execute(text(sql))).all()]
        finally:
            await engine.dispose()

    return asyncio.run(run())


def table_names(url: str) -> set[str]:
    rows = query(
        url, "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
    )
    return {str(row[0]) for row in rows}


def test_migration_on_a_clean_database_creates_every_model_table(migrated: Stack) -> None:
    assert table_names(migrated.database_url) == {*Base.metadata.tables, "alembic_version"}
    assert query(migrated.database_url, "SELECT version_num FROM alembic_version") == [("0001",)]


def test_migrations_and_models_have_no_drift(migrated: Stack) -> None:
    # alembic check бросает исключение, если autogenerate нашёл бы расхождения
    command.check(Config(str(ALEMBIC_INI)))


def test_downgrade_removes_everything_and_upgrade_restores_it(migrated: Stack) -> None:
    config = Config(str(ALEMBIC_INI))
    command.downgrade(config, "base")
    assert table_names(migrated.database_url) == {"alembic_version"}
    command.upgrade(config, "head")
    assert table_names(migrated.database_url) == {*Base.metadata.tables, "alembic_version"}


async def health_response(database_url: str, redis_url: str) -> httpx.Response:
    settings = Settings(database_url=database_url, redis_url=redis_url)  # type: ignore[arg-type]
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/health")


async def test_health_is_ok_with_real_postgres_and_redis(migrated: Stack) -> None:
    response = await health_response(migrated.database_url, migrated.redis_url)
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "postgres": "ok", "redis": "ok"}


async def test_health_is_503_when_redis_is_unreachable(migrated: Stack) -> None:
    response = await health_response(migrated.database_url, "redis://127.0.0.1:1/0")
    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "postgres": "ok", "redis": "error"}


async def test_health_is_503_when_postgres_is_unreachable(migrated: Stack) -> None:
    dead = "postgresql+asyncpg://u:p@127.0.0.1:1/db"
    response = await health_response(dead, migrated.redis_url)
    assert response.status_code == 503
    assert response.json() == {"status": "degraded", "postgres": "error", "redis": "ok"}


async def test_seed_is_idempotent_and_keeps_the_admin_password(migrated: Stack) -> None:
    workers = load_workers(ROOT / "stand.yaml")
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    try:

        async def seed_once(password: str) -> bool:
            async with factory() as session, session.begin():
                return await run_seed(session, password=password, workers=workers)

        async def scalar(sql: str) -> object:
            async with factory() as session:
                return await session.scalar(text(sql))

        assert await seed_once(PASSWORD) is True
        first_hash = await scalar(
            f"SELECT password_hash FROM users WHERE username='{ADMIN_USERNAME}'"
        )
        assert await seed_once("another-password") is False

        assert await scalar("SELECT count(*) FROM roles") == 3
        assert await scalar("SELECT count(*) FROM users") == 1
        assert await scalar("SELECT count(*) FROM user_roles") == 1
        assert await scalar("SELECT count(*) FROM workers") == 3
        assert await scalar("SELECT sum(threads) FROM workers") == 112
        assert (
            await scalar("SELECT r.name FROM user_roles ur JOIN roles r ON r.id = ur.role_id")
            == "admin"
        )
        assert (
            await scalar(f"SELECT password_hash FROM users WHERE username='{ADMIN_USERNAME}'")
            == first_hash
        )
        assert str(first_hash).startswith("$argon2id$")
        assert PASSWORD not in str(first_hash)
    finally:
        await engine.dispose()

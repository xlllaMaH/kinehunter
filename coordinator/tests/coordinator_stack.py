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
from itertools import count
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from coordinator.config import Settings, get_settings
from coordinator.db.session import create_engine, create_session_factory
from coordinator.main import create_app
from fastapi import FastAPI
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


TEMPLATE_DATABASE = "t_migrated_template"


def _create_database(admin_url: str, name: str, template: str | None = None) -> None:
    async def run() -> None:
        engine = create_engine(admin_url).execution_options(isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as conn:
                suffix = f' TEMPLATE "{template}"' if template else ""
                await conn.execute(text(f'CREATE DATABASE "{name}"{suffix}'))
        finally:
            await engine.dispose()

    asyncio.run(run())


def _database_url(stack: Stack, name: str) -> str:
    return stack.database_url.rsplit("/", 1)[0] + "/" + name


@pytest.fixture(scope="session")
def migrated_template(stack: Stack) -> str:
    """Шаблонная база: миграции применяются один раз на весь прогон, модули копируют её.

    Применение всех миграций заново для каждого тестового модуля занимало около 40% прогона.
    `CREATE DATABASE ... TEMPLATE` копирует готовую схему за доли секунды.
    """
    _create_database(stack.database_url, TEMPLATE_DATABASE)
    with pytest.MonkeyPatch.context() as env:
        env.setenv("DATABASE_URL", _database_url(stack, TEMPLATE_DATABASE))
        env.setenv("REDIS_URL", stack.redis_url)
        get_settings.cache_clear()
        command.upgrade(Config(str(ALEMBIC_INI)), "head")
        get_settings.cache_clear()
    return TEMPLATE_DATABASE


@pytest.fixture(scope="module")
def migrated(
    stack: Stack, migrated_template: str, request: pytest.FixtureRequest
) -> Iterator[Stack]:
    """Чистая база модуля с миграциями (копия шаблона). Alembic берёт URL из окружения."""
    name = "t_" + re.sub(r"\W", "_", request.module.__name__.lower())
    _create_database(stack.database_url, name, template=migrated_template)
    database_url = _database_url(stack, name)
    with pytest.MonkeyPatch.context() as env:
        env.setenv("DATABASE_URL", database_url)
        env.setenv("REDIS_URL", stack.redis_url)
        get_settings.cache_clear()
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


ENROLLMENT_KEY = "test-enrollment-key"
JWT_SECRET = "test-only-jwt-secret-0123456789abcdef0123456789"


PASSWORD = "correct horse battery"
ADMIN_USERNAME = "fixture-admin"


@dataclass
class Api:
    """Настоящее приложение (lifespan, Postgres, Redis) и HTTP-клиент к нему.

    Клиент по умолчанию уже вошёл как администратор и шлёт CSRF-токен, поэтому тесты заданий и
    агентов не думают про вход. Тесты входа и прав начинают с `anonymous(api)` или `sign_in`.
    """

    client: httpx.AsyncClient
    app: FastAPI
    stack: Stack


async def make_user(
    api: Api, username: str, roles: tuple[str, ...] = ("viewer",), *, active: bool = True
) -> int:
    """Создаёт пользователя с паролем PASSWORD и ролями (справочник ролей заводится при этом)."""
    from coordinator import auth

    engine = create_engine(api.stack.database_url)
    try:
        async with engine.begin() as conn:
            for role in ("viewer", "operator", "admin"):
                await conn.execute(
                    text("INSERT INTO roles (name) VALUES (:r) ON CONFLICT DO NOTHING"), {"r": role}
                )
            row = await conn.execute(
                text(
                    "INSERT INTO users (username, password_hash, is_active) "
                    "VALUES (:u, :h, :a) ON CONFLICT (username) DO NOTHING RETURNING id"
                ),
                {"u": username, "h": auth.hash_password(PASSWORD), "a": active},
            )
            created = row.scalar()
            if created is None:  # пользователь уже был: берём его
                created = await conn.scalar(
                    text("SELECT id FROM users WHERE username = :u"), {"u": username}
                )
            for role in roles:
                await conn.execute(
                    text(
                        "INSERT INTO user_roles (user_id, role_id) "
                        "SELECT :u, id FROM roles WHERE name = :r ON CONFLICT DO NOTHING"
                    ),
                    {"u": created, "r": role},
                )
            return int(created)
    finally:
        await engine.dispose()


def anonymous(api: Api) -> None:
    """Выйти: убрать cookie и заголовок CSRF у тестового клиента."""
    api.client.cookies.clear()
    api.client.headers.pop("X-CSRF-Token", None)


async def sign_in(api: Api, username: str, roles: tuple[str, ...]) -> None:
    """Войти как пользователь с данными ролями (создаётся при необходимости)."""
    await make_user(api, username, roles)
    anonymous(api)
    response = await api.client.post(
        "/api/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    api.client.headers["X-CSRF-Token"] = response.json()["csrf_token"]


@pytest.fixture
async def api(migrated: Stack) -> AsyncIterator[Api]:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=migrated.database_url,  # type: ignore[arg-type]
        redis_url=migrated.redis_url,  # type: ignore[arg-type]
        agent_enrollment_key=ENROLLMENT_KEY,  # type: ignore[arg-type]
        jwt_secret=JWT_SECRET,  # type: ignore[arg-type]
        cookie_secure=False,  # тестовый клиент ходит по http
        configure_logs=False,  # перехват логов pytest не трогаем
        reaper_enabled=False,  # тесты сами задают аренды и сроки: фоновая уборка им бы мешала
        producer_enabled=False,  # и фоновое создание блоков тоже
        aggregator_enabled=False,  # цифры в тестах считаются по требованию
        metrics_enabled=False,  # снимки в тестах пишутся по требованию
        lifecycle_enabled=False,  # переходы pausing/stopping тесты вызывают сами
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        await app.state.redis.flushdb()  # Redis один на сессию: тест начинает с пустого
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            api_obj = Api(client=client, app=app, stack=migrated)
            await sign_in(api_obj, ADMIN_USERNAME, ("admin",))
            yield api_obj


_keys = count(1)


def fresh_key() -> str:
    """Новый idempotency_key: каждый вызов в тесте это отдельный запрос, а не повтор прежнего."""
    return f"test-{next(_keys)}"

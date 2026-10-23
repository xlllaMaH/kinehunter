import pytest
from coordinator.config import Settings
from coordinator.main import app, create_app
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

DB_URL = "postgresql+asyncpg://user:s3cret-pass@localhost:5432/db"


def make_settings() -> Settings:
    return Settings(database_url=DB_URL, redis_url="redis://localhost:6379/0")  # type: ignore[arg-type]


def test_module_level_app_is_importable_without_env() -> None:
    # импорт не читает настройки: DATABASE_URL нужен только при старте
    assert isinstance(app, FastAPI)


async def test_lifespan_puts_connections_into_app_state() -> None:
    application = create_app(make_settings())
    async with application.router.lifespan_context(application):
        assert isinstance(application.state.engine, AsyncEngine)
        assert isinstance(application.state.session_factory, async_sessionmaker)
        assert application.state.redis is not None
        assert application.state.session_factory.kw["bind"] is application.state.engine


async def test_lifespan_closes_connections_on_shutdown() -> None:
    application = create_app(make_settings())
    async with application.router.lifespan_context(application):
        redis = application.state.redis
        engine = application.state.engine
    # после выхода пулы пусты, а повторное закрытие безопасно
    assert redis.connection_pool._available_connections == []
    assert redis.connection_pool._in_use_connections == set()
    await engine.dispose()


async def test_lifespan_closes_connections_when_the_app_fails_while_running() -> None:
    application = create_app(make_settings())
    state = {}
    with pytest.raises(RuntimeError, match="boom"):
        async with application.router.lifespan_context(application):
            state["redis"] = application.state.redis
            raise RuntimeError("boom")
    assert state["redis"].connection_pool._in_use_connections == set()


async def test_lifespan_reads_settings_from_env_when_not_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator.config import get_settings

    monkeypatch.setenv("DATABASE_URL", DB_URL)
    get_settings.cache_clear()
    try:
        application = create_app()
        async with application.router.lifespan_context(application):
            assert application.state.engine.url.database == "db"
    finally:
        get_settings.cache_clear()

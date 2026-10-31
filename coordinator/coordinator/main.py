"""Приложение FastAPI: lifespan открывает и закрывает подключения к Postgres и Redis."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from coordinator.api import errors, health, workers
from coordinator.config import Settings, get_settings
from coordinator.db.session import create_engine, create_session_factory
from coordinator.redis import create_redis


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # настройки читаются при старте, а не при импорте: модуль импортируется и без env
        cfg = settings or get_settings()
        engine = create_engine(cfg.database_url.get_secret_value())
        redis = create_redis(cfg.redis_url.get_secret_value())
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)
        app.state.redis = redis
        app.state.settings = cfg
        try:
            yield
        finally:
            await redis.aclose()
            await engine.dispose()

    application = FastAPI(title="Video discovery coordinator", lifespan=lifespan)
    errors.install(application)
    application.include_router(health.router)
    application.include_router(workers.router)
    application.include_router(workers.agent_router)
    return application


app = create_app()

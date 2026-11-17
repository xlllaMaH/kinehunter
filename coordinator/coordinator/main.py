"""Приложение FastAPI: lifespan держит подключения к Postgres и Redis и фоновые задачи."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from coordinator.api import audit, auth, errors, health, jobs, stream, worker_admin, workers
from coordinator.audit import audit_middleware
from coordinator.background.aggregator import aggregator_loop
from coordinator.background.lifecycle import lifecycle_loop
from coordinator.background.metrics import metrics_loop
from coordinator.background.producer import producer_loop
from coordinator.background.reaper import reaper_loop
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
        stop = asyncio.Event()
        factory = app.state.session_factory
        background = []
        if cfg.reaper_enabled:
            background.append(asyncio.create_task(reaper_loop(factory, cfg, stop)))
        if cfg.producer_enabled:
            background.append(asyncio.create_task(producer_loop(factory, cfg, stop)))
        if cfg.lifecycle_enabled:
            background.append(asyncio.create_task(lifecycle_loop(factory, cfg, stop)))
        if cfg.aggregator_enabled:
            background.append(asyncio.create_task(aggregator_loop(factory, redis, cfg, stop)))
        if cfg.metrics_enabled:
            background.append(asyncio.create_task(metrics_loop(factory, redis, cfg, stop)))
        try:
            yield
        finally:
            stop.set()
            for task in background:
                with suppress(asyncio.CancelledError):
                    await task
            await redis.aclose()
            await engine.dispose()

    application = FastAPI(title="Video discovery coordinator", lifespan=lifespan)
    errors.install(application)
    application.middleware("http")(audit_middleware)
    application.include_router(health.router)
    application.include_router(audit.router)
    application.include_router(auth.router)
    application.include_router(jobs.router)
    application.include_router(stream.router)
    application.include_router(worker_admin.router)
    application.include_router(workers.router)
    application.include_router(workers.agent_router)
    return application


app = create_app()

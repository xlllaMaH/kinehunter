"""Приложение FastAPI: lifespan держит подключения к Postgres и Redis и фоновые задачи."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from urllib.parse import urlsplit

from fastapi import FastAPI

from coordinator.api import (
    audit,
    auth,
    errors,
    health,
    jobs,
    media,
    metrics,
    prometheus_sd,
    servers,
    stream,
    terminal,
    worker_admin,
    workers,
)
from coordinator.audit import audit_middleware
from coordinator.background.aggregator import aggregator_loop
from coordinator.background.lifecycle import lifecycle_loop
from coordinator.background.metrics import metrics_loop
from coordinator.background.producer import producer_loop
from coordinator.background.reaper import reaper_loop
from coordinator.config import Settings, get_settings
from coordinator.db.session import create_engine, create_session_factory
from coordinator.prom import http_metrics_middleware
from coordinator.redis import create_redis
from coordinator.services.servers import fail_interrupted_deploys
from shared import logs

logger = logging.getLogger("coordinator.main")


def secret_values(cfg: Settings) -> list[str]:
    """Секреты из настроек: ни один из них не должен попасть в лог, где бы он ни встретился."""
    values: list[str] = []
    for secret in (
        cfg.database_url,
        cfg.redis_url,
        cfg.agent_enrollment_key,
        cfg.jwt_secret,
        cfg.credentials_key,
    ):
        if secret is not None:
            values.append(secret.get_secret_value())
    # пароль из адреса подключения отдельно: в лог он может попасть без остального адреса
    for url in values[:2]:
        password = urlsplit(url).password
        if password:
            values.append(password)
    return values


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # настройки читаются при старте, а не при импорте: модуль импортируется и без env
        cfg = settings or get_settings()
        if cfg.configure_logs:
            logs.configure_logging(service="coordinator", level=cfg.log_level)
        logs.register_secrets(secret_values(cfg))
        engine = create_engine(cfg.database_url.get_secret_value())
        redis = create_redis(cfg.redis_url.get_secret_value())
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)
        app.state.redis = redis
        app.state.settings = cfg
        app.state.deploy_tasks = set()
        stop = asyncio.Event()
        factory = app.state.session_factory
        try:
            await fail_interrupted_deploys(factory)
        except Exception as exc:  # БД ещё недоступна или не мигрирована: запуск от этого не зависит
            logger.warning("cannot mark interrupted deploys: %s", type(exc).__name__)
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
            for deploy in list(app.state.deploy_tasks):
                deploy.cancel()
            for deploy in list(app.state.deploy_tasks):
                with suppress(asyncio.CancelledError):
                    await deploy
            for task in background:
                with suppress(asyncio.CancelledError):
                    await task
            await redis.aclose()
            await engine.dispose()

    application = FastAPI(title="Video discovery coordinator", lifespan=lifespan)
    errors.install(application)
    application.middleware("http")(audit_middleware)
    application.middleware("http")(http_metrics_middleware)
    application.include_router(health.router)
    application.include_router(metrics.router)
    application.include_router(prometheus_sd.router)
    application.include_router(audit.router)
    application.include_router(auth.router)
    application.include_router(jobs.router)
    application.include_router(media.router)
    application.include_router(servers.router)
    application.include_router(terminal.router)
    application.include_router(stream.router)
    application.include_router(worker_admin.router)
    application.include_router(workers.router)
    application.include_router(workers.agent_router)
    return application


app = create_app()

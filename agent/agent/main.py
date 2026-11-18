"""Точка входа агента: настройки, логи, регистрация, корректная остановка по SIGINT и SIGTERM."""

import asyncio
import logging
import signal
import ssl
import sys
from contextlib import suppress

import httpx
from pydantic import ValidationError
from shared.config import HARD_MAX_RPS, is_mock_target, rps_ceiling
from shared.protocol import ResourceSnapshot

from agent import metrics
from agent.blockproc import BlockContext
from agent.breaker import Breaker
from agent.client import CoordinatorClient
from agent.config import AgentSettings, load_settings
from agent.downloader import DownloadContext
from agent.downloadloop import active_downloads, download_loop
from agent.downloadq import DownloadQueue
from agent.heartbeat import AgentState, heartbeat_loop
from agent.pickup import pickup_loop
from agent.ratelimit import RateLimiter, ShareLimiter
from agent.registration import RegistrationRefusedError, agent_version, register
from agent.resources import DiskGuard, ResourceCollector
from agent.runtime import until_stopped
from agent.storage import cleanup_partials
from agent.target import TargetClient, make_http_client
from agent.uploader import build_s3_client
from agent.uploadloop import UploadContext, UploadQueue, rescan_loop, upload_loop
from agent.worker import work_loop
from shared import logs

logger = logging.getLogger("agent")

HTTP_TIMEOUT_S = 10.0


def configure_logging(level: str, *, service: str = "agent") -> None:
    """JSON-логи с маскированием секретов (6.22), httpx приглушён: он печатает адреса."""
    logs.configure_logging(service=service, level=level)


def coordinator_tls(settings: AgentSettings) -> ssl.SSLContext | bool:
    """Проверка сертификата координатора (6.23).

    С `COORDINATOR_CA_FILE` доверяем только этому сертификату и никаким другим; без него обычная
    проверка по системным центрам. Проверку имени и срока сертификата отключать нельзя.
    """
    if settings.coordinator_url.startswith("http://"):
        logger.warning(
            "coordinator URL is not HTTPS: the agent token and results travel unencrypted"
        )
        return True
    if settings.coordinator_ca_file is None:
        return True
    return ssl.create_default_context(cafile=str(settings.coordinator_ca_file))


def install_stop_handlers(stop: asyncio.Event) -> None:
    """SIGINT и SIGTERM переводят агента в остановку: он дорабатывает текущее и выходит."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        # Windows не поддерживает add_signal_handler: там остаётся обычный KeyboardInterrupt
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)


def make_limiter(state: AgentState, ceiling: float) -> RateLimiter:
    """Лимитер цели: квота координатора и потолок, а поверх них AIMD (5.18).

    Темп режется вдвое на 429, 5xx и обрывах и плавно растёт, пока цель отвечает. Так агент
    реагирует на перегрузку и настоящего сайта, и мока (сценарий `rate_limit_storm`).
    """
    return RateLimiter(lambda: state.rps_quota, ceiling=ceiling, adaptive=True)


async def serve(
    settings: AgentSettings,
    stop: asyncio.Event,
    *,
    http: httpx.AsyncClient | None = None,
    target_http: httpx.AsyncClient | None = None,
) -> None:
    """Работа агента до сигнала остановки: регистрация, затем параллельно heartbeat и блоки.

    `http` (координатор) и `target_http` (цель) позволяют подставить клиентов, например в тестах
    без сети; по умолчанию создаются свои.
    """
    logger.info(
        "agent %s started: coordinator=%s target=%s threads=%d",
        settings.worker_name,
        settings.coordinator_url,
        settings.target_base_url,
        settings.threads,
    )
    settings.storage_path.mkdir(parents=True, exist_ok=True)
    cleaned = await asyncio.to_thread(cleanup_partials, settings.storage_path)
    if cleaned.files:
        logger.info(
            "removed %d unfinished download file(s) left by the previous run (%.1f MB)",
            cleaned.files,
            cleaned.bytes / 1_000_000,
        )
    owns_http = http is None
    http = http or httpx.AsyncClient(
        base_url=settings.coordinator_url,
        timeout=httpx.Timeout(HTTP_TIMEOUT_S),
        verify=coordinator_tls(settings),
    )
    try:
        client = CoordinatorClient(http, enrollment_key=settings.enrollment_key.get_secret_value())
        limit_bytes = settings.storage_limit_mb * 1024 * 1024
        collector = ResourceCollector(settings.storage_path, limit_bytes)
        disk_guard = DiskGuard(
            settings.storage_path, settings.min_free_space_mb * 1024 * 1024, limit_bytes
        )
        registered = await until_stopped(
            register(client, settings, stop, resources=collector.snapshot_async), stop
        )
        if registered is None:
            return  # остановили, пока координатор был недоступен
        state = AgentState(threads=settings.threads)

        async def reregister() -> object:
            return await register(client, settings, stop, resources=collector.snapshot_async)

        ceiling = rps_ceiling(settings.target_base_url)
        limiter = make_limiter(state, ceiling)
        http_target = target_http or make_http_client(
            # имя агента получает только мок (учёт запросов по агентам), настоящий сайт нет
            worker_id=settings.worker_name if is_mock_target(settings.target_base_url) else None
        )
        # аварийный стоп только для настоящего сайта: на моке 403 обычное дело
        breaker = Breaker(stop) if ceiling < HARD_MAX_RPS else None
        # страницы идут через общий лимитер, файлы ещё и через свою долю: скачивание не вытесняет
        # проверку id (5.17). Соединения и аварийный стоп у обоих общие.
        target = TargetClient(http_target, limiter=limiter, breaker=breaker)
        files_limiter = ShareLimiter(limiter, settings.download_rps_share)
        files_target = TargetClient(http_target, limiter=files_limiter, breaker=breaker)
        queue = DownloadQueue(settings.download_queue_limit)
        ctx = BlockContext(
            client=client,
            target=target,
            limiter=limiter,
            state=state,
            base_url=settings.target_base_url,
            stop=stop,
            downloads=queue,
        )
        download_ctx = DownloadContext(
            client=client,
            target=files_target,
            limiter=files_limiter,
            storage=settings.storage_path,
            stop=stop,
            max_height=settings.download_max_height,
        )
        metrics.set_active_downloads_source(lambda: len(download_ctx.progress))
        # Заливка в S3 (этап 11): включается, только если настроено хранилище
        s3_http = None
        upload_queue = UploadQueue()
        upload_ctx: UploadContext | None = None
        if settings.s3_enabled:
            s3_http = httpx.AsyncClient(verify=coordinator_tls(settings))
            s3_client = build_s3_client(settings, s3_http)
            if s3_client is not None:
                upload_ctx = UploadContext(
                    client=client,
                    s3=s3_client,
                    storage=settings.storage_path,
                    stop=stop,
                    delete_local=settings.delete_local_after_upload,
                    thumbnails=settings.upload_thumbnails,
                )
                metrics.set_upload_queue_source(lambda: len(upload_queue))
                logger.info("uploads to S3 are on (bucket %s)", settings.s3_bucket)

        async def recorded_resources() -> ResourceSnapshot:
            snapshot = await collector.snapshot_async()
            metrics.record_resources(snapshot)
            return snapshot

        refused: RegistrationRefusedError | None = None
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(
                    heartbeat_loop(
                        client,
                        state,
                        stop,
                        resources=recorded_resources,
                        downloads=lambda: active_downloads(download_ctx),
                        reregister=reregister,
                    )
                )
                group.create_task(
                    work_loop(client, ctx, state, stop, disk_is_low=disk_guard.is_low_async)
                )
                for _ in range(settings.download_workers):
                    group.create_task(
                        download_loop(
                            download_ctx,
                            queue,
                            on_completed=upload_queue.add if upload_ctx else None,
                        )
                    )
                if upload_ctx is not None:
                    for _ in range(settings.upload_workers):
                        group.create_task(upload_loop(upload_ctx, upload_queue))
                    group.create_task(
                        rescan_loop(
                            settings.storage_path,
                            upload_queue,
                            stop,
                            interval_s=settings.upload_rescan_s,
                            leftovers=settings.delete_local_after_upload,
                        )
                    )
                group.create_task(
                    pickup_loop(
                        client,
                        queue,
                        stop,
                        workers=settings.download_workers,
                        active=lambda: len(download_ctx.progress),
                        interval_s=settings.pickup_interval_s,
                    )
                )
        except* RegistrationRefusedError as group_error:
            refused = group_error.exceptions[0]  # type: ignore[assignment]
        finally:
            if target_http is None:
                await target.aclose()
            if s3_http is not None:
                await s3_http.aclose()
        if refused is not None:
            raise refused
    finally:
        if owns_http:
            await http.aclose()
        logger.info("agent %s stopped", settings.worker_name)


async def run(settings: AgentSettings) -> None:
    stop = asyncio.Event()
    install_stop_handlers(stop)
    await serve(settings, stop)


def main() -> int:
    try:
        settings = load_settings()
    except ValidationError as exc:
        # Только имена полей и причины: значения (в том числе ключ регистрации) не печатаем
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        print(f"agent: invalid configuration: {problems}", file=sys.stderr)  # noqa: T201
        return 2
    configure_logging(settings.log_level, service=f"agent:{settings.worker_name}")
    logs.register_secret(settings.enrollment_key.get_secret_value())
    if settings.s3_secret is not None:
        logs.register_secret(settings.s3_secret.get_secret_value())
    metrics.serve_metrics(
        settings.metrics_port, worker=settings.worker_name, version=agent_version()
    )
    try:
        with suppress(KeyboardInterrupt):
            asyncio.run(run(settings))
    except RegistrationRefusedError as exc:
        logger.error("%s", exc)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())

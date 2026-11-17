"""Метрики Prometheus координатора (8.01).

Две части. Счётчики запросов живут в процессе и растут сами (middleware). Остальные цифры
(очередь блоков, агенты, скорость заданий) считаются в момент опроса из Postgres и снимка в Redis:
для этого на каждый опрос собирается свой пустой реестр, так что исчезнувшее задание или агент
пропадает из ответа, а не висит старым значением.
"""

import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Request, Response
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from redis.asyncio import Redis
from shared.statuses import ChunkStatus, JobStatus, WorkerStatus
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.audit import route_template
from coordinator.db.models import Job, RangeChunk, Worker
from coordinator.services import aggregate

# Реестр процесса: только то, что растёт между опросами
PROCESS_REGISTRY = CollectorRegistry()

HTTP_REQUESTS = Counter(
    "vd_http_requests_total",
    "HTTP-запросы к координатору",
    ["method", "route", "status"],
    registry=PROCESS_REGISTRY,
)
HTTP_DURATION = Histogram(
    "vd_http_request_duration_seconds",
    "Длительность обработки запроса координатором",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
    registry=PROCESS_REGISTRY,
)

# Запрос без найденного маршрута (сканеры, опечатки) идёт одной меткой, чтобы не плодить ряды
UNMATCHED = "unmatched"
# Сам опрос метрик в статистику запросов не входит
METRICS_PATH = "/metrics"


async def http_metrics_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    if request.url.path == METRICS_PATH:
        return await call_next(request)
    started = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        route = route_template(request) or UNMATCHED
        HTTP_REQUESTS.labels(request.method, route, str(status_code)).inc()
        HTTP_DURATION.labels(request.method, route).observe(time.perf_counter() - started)


def _gauge(registry: CollectorRegistry, name: str, doc: str, labels: list[str]) -> Gauge:
    return Gauge(name, doc, labels, registry=registry)


async def _db_metrics(registry: CollectorRegistry, session: AsyncSession, now: float) -> None:
    chunks = _gauge(registry, "vd_chunks", "Блоки диапазона по статусу", ["status"])
    counts = dict(
        (
            await session.execute(
                select(RangeChunk.status, func.count()).group_by(RangeChunk.status)
            )
        ).all()
    )
    for status in ChunkStatus:
        chunks.labels(status.value).set(counts.get(status, 0))

    # с какого момента самый старый свободный блок ждёт агента (после возврата в очередь
    # updated_at обновляется, значит это время ожидания именно в очереди)
    oldest = await session.scalar(
        select(func.min(RangeChunk.updated_at)).where(RangeChunk.status == ChunkStatus.PENDING)
    )
    age = _gauge(
        registry,
        "vd_chunks_oldest_pending_age_seconds",
        "Сколько секунд ждёт самый старый свободный блок (0, если очередь пуста)",
        [],
    )
    age.set(0 if oldest is None else max(0.0, now - oldest.timestamp()))

    jobs = _gauge(registry, "vd_jobs", "Задания по статусу", ["status"])
    job_counts = dict(
        (await session.execute(select(Job.status, func.count()).group_by(Job.status))).all()
    )
    for job_status in JobStatus:
        jobs.labels(job_status.value).set(job_counts.get(job_status, 0))

    workers = _gauge(registry, "vd_workers", "Агенты по статусу", ["status"])
    heartbeat_age = _gauge(
        registry,
        "vd_worker_heartbeat_age_seconds",
        "Сколько секунд назад агент присылал heartbeat",
        ["worker"],
    )
    rows = (await session.execute(select(Worker.name, Worker.status, Worker.last_heartbeat))).all()
    worker_counts: dict[WorkerStatus, int] = {}
    for name, status, last in rows:
        worker_counts[status] = worker_counts.get(status, 0) + 1
        if last is not None:
            heartbeat_age.labels(name).set(max(0.0, now - last.timestamp()))
    for worker_status in WorkerStatus:
        workers.labels(worker_status.value).set(worker_counts.get(worker_status, 0))


def _snapshot_metrics(registry: CollectorRegistry, snapshot: dict[str, Any] | None) -> None:
    """Скорость и ход заданий из расчётного снимка агрегатора (его считает отдельный цикл)."""
    ids_per_s = _gauge(registry, "vd_job_ids_per_second", "Скорость проверки id", ["job_id"])
    bytes_per_s = _gauge(registry, "vd_job_bytes_per_second", "Скорость скачивания", ["job_id"])
    processed = _gauge(registry, "vd_job_ids_processed", "Проверено id", ["job_id"])
    items = _gauge(registry, "vd_job_items", "Элементы задания по статусу", ["job_id", "status"])
    total = _gauge(registry, "vd_ids_per_second", "Суммарная скорость проверки id", [])
    total_bytes = _gauge(registry, "vd_bytes_per_second", "Суммарная скорость скачивания", [])
    fresh = _gauge(registry, "vd_snapshot_fresh", "1, если расчётный снимок агрегатора свеж", [])
    fresh.set(0 if snapshot is None else 1)
    if snapshot is None:
        return
    for job in snapshot.get("jobs", []):
        job_id = str(job["id"])
        ids_per_s.labels(job_id).set(job["ids_per_s"])
        bytes_per_s.labels(job_id).set(job["bytes_per_s"])
        processed.labels(job_id).set(job["ids_processed"])
        for status, count in (job.get("items") or {}).items():
            items.labels(job_id, status).set(count)
    totals = snapshot.get("totals", {})
    total.set(totals.get("ids_per_s", 0))
    total_bytes.set(totals.get("bytes_per_s", 0))


async def collect_scrape_registry(
    session: AsyncSession, redis: Redis, *, now: float | None = None
) -> CollectorRegistry:
    """Свежий реестр с цифрами из БД и Redis на момент опроса."""
    now = time.time() if now is None else now
    registry = CollectorRegistry()
    await _db_metrics(registry, session, now)
    try:
        snapshot = await aggregate.load_snapshot(redis)
    except Exception:
        snapshot = None  # недоступный Redis не должен ронять опрос: метрики из БД всё равно нужны
    _snapshot_metrics(registry, snapshot)
    return registry

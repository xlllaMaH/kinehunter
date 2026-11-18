"""Метрики Prometheus агента (8.02).

Своя пара счётчиков живёт в одном реестре процесса, отдаёт их маленький HTTP-сервер на
`METRICS_PORT` (внутри сети compose, наружу порт не публикуется). Лейбл `worker` Prometheus
ставит сам из описания цели; для подписи в графиках есть ещё `vd_agent_info{worker, version}`.
Ни токенов, ни адресов в метриках нет: только числа и короткие метки.
"""

import logging
from collections.abc import Callable

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, start_http_server
from shared.protocol import ResourceSnapshot

logger = logging.getLogger("agent.metrics")

REGISTRY = CollectorRegistry()

TARGET_REQUESTS = Counter(
    "vd_agent_target_requests_total",
    "Запросы агента к цели по коду ответа (error: обрыв связи, тайм-аут)",
    ["status"],
    registry=REGISTRY,
)
TARGET_DURATION = Histogram(
    "vd_agent_target_request_duration_seconds",
    "Время от отправки запроса к цели до заголовков ответа",
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
    registry=REGISTRY,
)
IDS_CHECKED = Counter(
    "vd_agent_ids_checked_total",
    "Проверенные id по итогу (found, not_found, forbidden, rate_limited, retry_wait, failed...)",
    ["status"],
    registry=REGISTRY,
)
RETRIES = Counter(
    "vd_agent_retries_total",
    "Повторы запросов к цели: id (проверка id), page (страница), download (файлы)",
    ["kind"],
    registry=REGISTRY,
)
DOWNLOAD_BYTES = Counter(
    "vd_agent_download_bytes_total",
    "Скачано байт (тела сегментов, записанные в файл)",
    registry=REGISTRY,
)
DOWNLOADS = Counter(
    "vd_agent_downloads_total",
    "Завершённые загрузки по итогу",
    ["outcome"],
    registry=REGISTRY,
)
ACTIVE_DOWNLOADS = Gauge("vd_agent_active_downloads", "Загрузок идёт сейчас", registry=REGISTRY)
UPLOADS = Counter(
    "vd_agent_uploads_total",
    "Заливки видео в S3 по итогу (uploaded, already, unrecorded, failed)",
    ["outcome"],
    registry=REGISTRY,
)
UPLOAD_BYTES = Counter(
    "vd_agent_upload_bytes_total",
    "Залито в S3 байт (только то, что реально отправлено; уже лежавшее не считается)",
    registry=REGISTRY,
)
UPLOAD_QUEUE = Gauge(
    "vd_agent_upload_queue",
    "Видео ждут заливки в S3 (в очереди и в работе)",
    registry=REGISTRY,
)
UPLOAD_DURATION = Histogram(
    "vd_agent_upload_duration_seconds",
    "Время одной заливки видео в S3 вместе с повторами",
    buckets=(0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600),
    registry=REGISTRY,
)
INFO = Gauge(
    "vd_agent_info",
    "Имя агента и версия (значение всегда 1)",
    ["worker", "version"],
    registry=REGISTRY,
)

# Ресурсы из последнего снимка heartbeat: то же, что видит координатор
_RESOURCES = {
    "cpu_percent": Gauge("vd_agent_cpu_percent", "Загрузка CPU, %", registry=REGISTRY),
    "memory_used": Gauge(
        "vd_agent_memory_used_bytes", "Память агента/контейнера", registry=REGISTRY
    ),
    "memory_total": Gauge("vd_agent_memory_total_bytes", "Лимит памяти", registry=REGISTRY),
    "disk_used": Gauge("vd_agent_disk_used_bytes", "Занято под файлы агента", registry=REGISTRY),
    "disk_total": Gauge("vd_agent_disk_total_bytes", "Объём места агента", registry=REGISTRY),
    "disk_free": Gauge("vd_agent_disk_free_bytes", "Свободно агенту", registry=REGISTRY),
    "open_files": Gauge("vd_agent_open_files", "Открытых файлов у процесса", registry=REGISTRY),
}


def record_resources(snapshot: ResourceSnapshot | None) -> None:
    """Переносит снимок ресурсов в gauge-метрики (то, чего не удалось снять, не трогаем)."""
    if snapshot is None:
        return
    for field, gauge in _RESOURCES.items():
        value = getattr(snapshot, field)
        if value is not None:
            gauge.set(value)


def set_active_downloads_source(source: Callable[[], int]) -> None:
    ACTIVE_DOWNLOADS.set_function(source)


def set_upload_queue_source(source: Callable[[], int]) -> None:
    UPLOAD_QUEUE.set_function(source)


def serve_metrics(port: int, *, worker: str, version: str) -> None:
    """Запускает HTTP-сервер метрик в потоке. Порт 0 выключает его."""
    INFO.labels(worker, version).set(1)
    if port == 0:
        return
    start_http_server(port, registry=REGISTRY)
    logger.info("metrics are served on port %d", port)

"""Снимок ресурсов агента для heartbeat: CPU, нагрузка, память, диск, сеть, ввод-вывод.

Любая часть снимка, которую не удалось получить (контейнер, Windows, нет прав), становится None,
а не ошибкой: heartbeat не должен падать из-за метрик. Память в контейнере берётся из cgroup,
если там задан лимит: на стенде у агентов 256 МБ, 512 МБ и 1 ГБ, а `psutil` показал бы память
хозяина. «Uptime» это время работы процесса агента: по нему видны перезапуски.
"""

import asyncio
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psutil
from shared.protocol import ResourceSnapshot

logger = logging.getLogger("agent.resources")

CGROUP_MEMORY_MAX = Path("/sys/fs/cgroup/memory.max")
CGROUP_MEMORY_CURRENT = Path("/sys/fs/cgroup/memory.current")


def _safe[T](read: Callable[[], T]) -> T | None:
    try:
        return read()
    except Exception as exc:
        logger.debug("metric unavailable: %s", type(exc).__name__)
        return None


def read_cgroup_memory(
    max_path: Path = CGROUP_MEMORY_MAX, current_path: Path = CGROUP_MEMORY_CURRENT
) -> tuple[int, int] | None:
    """(занято, лимит) контейнера по cgroup v2 или None, если лимита нет (`max`) или нет cgroup."""
    try:
        limit_text = max_path.read_text(encoding="ascii").strip()
        used = int(current_path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    if limit_text == "max":
        return None
    try:
        limit = int(limit_text)
    except ValueError:
        return None
    return (used, limit) if limit > 0 and used >= 0 else None


@dataclass(frozen=True)
class DiskUsage:
    total: int
    used: int
    free: int


def directory_size(path: Path) -> int:
    """Сколько байт занимают файлы каталога (вместе с вложенными). Исчезнувший во время обхода
    файл (например, .part, переименованный в готовый) просто не считается."""
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda _e: None):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def disk_usage(storage_path: Path, limit_bytes: int = 0) -> DiskUsage | None:
    """Диск хранилища с учётом лимита агента (STORAGE_LIMIT_MB).

    Без лимита, а также когда лимит не меньше самого диска, это сам диск. С лимитом агент считает
    своим диском `limit` байт: занято столько, сколько весят файлы в хранилище, свободно `limit`
    минус занятое, но не больше, чем есть на настоящем диске. От этой цифры работают порог места,
    решение координатора о блоках и полоски на странице агентов. None, если диск не удалось
    измерить."""
    real = _safe(lambda: psutil.disk_usage(str(_existing_parent(storage_path))))
    if real is None:
        return None
    if limit_bytes <= 0 or limit_bytes >= real.total:
        return DiskUsage(real.total, real.used, real.free)
    used = min(limit_bytes, directory_size(storage_path))
    return DiskUsage(limit_bytes, used, min(real.free, limit_bytes - used))


def _existing_parent(path: Path) -> Path:
    """Ближайший существующий каталог: диск считается и до того, как хранилище создано."""
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def _open_files() -> int | None:
    process = psutil.Process()
    for name in ("num_fds", "num_handles"):  # Linux/macOS и Windows
        counter = getattr(process, name, None)
        if counter is not None:
            return int(counter())
    return None


class ResourceCollector:
    def __init__(self, storage_path: Path, storage_limit_bytes: int = 0) -> None:
        self._storage_path = storage_path
        self._storage_limit = storage_limit_bytes
        self._process = psutil.Process()
        self._started = self._process.create_time()
        self.prime()

    def prime(self) -> None:
        """Первый вызов cpu_percent всегда 0.0: он только запоминает точку отсчёта."""
        _safe(lambda: psutil.cpu_percent(interval=None))

    def snapshot(self) -> ResourceSnapshot:
        memory = _safe(psutil.virtual_memory)
        swap = _safe(psutil.swap_memory)
        disk = disk_usage(self._storage_path, self._storage_limit)
        net = _safe(psutil.net_io_counters)
        disk_io = _safe(psutil.disk_io_counters)
        load = _safe(psutil.getloadavg)
        cgroup = read_cgroup_memory()
        memory_used = memory.total - memory.available if memory else None
        memory_total = memory.total if memory else None
        if cgroup is not None:
            memory_used, memory_total = cgroup
        return ResourceSnapshot(
            cpu_percent=_safe(lambda: psutil.cpu_percent(interval=None)),
            load_avg=(load[0], load[1], load[2]) if load else None,
            memory_used=memory_used,
            memory_total=memory_total,
            swap_used=swap.used if swap else None,
            swap_total=swap.total if swap else None,
            disk_used=disk.used if disk else None,
            disk_total=disk.total if disk else None,
            disk_free=disk.free if disk else None,
            net_bytes_sent=net.bytes_sent if net else None,
            net_bytes_recv=net.bytes_recv if net else None,
            disk_read_bytes=disk_io.read_bytes if disk_io else None,
            disk_write_bytes=disk_io.write_bytes if disk_io else None,
            open_files=_safe(_open_files),
            uptime_seconds=max(0.0, time.time() - self._started),
        )

    async def snapshot_async(self) -> ResourceSnapshot:
        """Снимок в потоке: чтение системных счётчиков не должно тормозить цикл событий."""
        return await asyncio.to_thread(self.snapshot)


class DiskGuard:
    """Хватает ли места под новые файлы: свободно не меньше порога (5.22).

    Координатор тоже не выдаёт блок агенту с малым местом (5.14), но он знает о диске по прошлому
    heartbeat. Агент смотрит на диск сам прямо перед очередным блоком. Если место определить не
    удалось, считаем, что его хватает: сбой метрики не должен останавливать работу.
    """

    def __init__(
        self, storage_path: Path, min_free_bytes: int, storage_limit_bytes: int = 0
    ) -> None:
        self._storage_path = storage_path
        self._min_free = min_free_bytes
        self._storage_limit = storage_limit_bytes

    @property
    def min_free_bytes(self) -> int:
        return self._min_free

    def free_bytes(self) -> int | None:
        usage = disk_usage(self._storage_path, self._storage_limit)
        return None if usage is None else usage.free

    def is_low(self) -> bool:
        free = self.free_bytes()
        return free is not None and free < self._min_free

    async def is_low_async(self) -> bool:
        return await asyncio.to_thread(self.is_low)

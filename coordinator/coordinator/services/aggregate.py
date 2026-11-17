"""Живые цифры для дашборда: скорость, ETA и счётчики раз в 2 секунды (6.15).

Постоянное состояние остаётся в Postgres, а здесь только то, что можно потерять: расчётный
снимок лежит в Redis с коротким TTL и уходит подписчикам через pub/sub (SSE, 6.16). Скорость
считается по разнице счётчиков между проходами и сглаживается.
"""

import json
import time
from typing import Any

from redis.asyncio import Redis
from shared.statuses import ChunkStatus, DownloadStatus, JobStatus, WorkerStatus
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Download, File, Item, Job, RangeChunk, Worker
from coordinator.db.repo.jobs import progress_for
from coordinator.domain.speed import ema, eta_seconds, rate
from coordinator.services import live

SNAPSHOT_KEY = "live:snapshot"
CHANNEL = "live:updates"
# Снимок живёт несколько проходов: остановился координатор, и цифры сами пропали
SNAPSHOT_TTL_S = 10

# Задания, про которые показываем живые цифры
ACTIVE_JOBS = (JobStatus.RUNNING, JobStatus.PAUSING, JobStatus.PAUSED, JobStatus.STOPPING)


def state_key(job_id: int) -> str:
    return f"job:{job_id}:agg"


async def _bytes_downloaded(session: AsyncSession, job_id: int) -> tuple[int, int]:
    """(скачано файлов, их общий размер в байтах) по заданию."""
    row = (
        await session.execute(
            select(func.count(File.id), func.coalesce(func.sum(File.size), 0))
            .select_from(File)
            .join(Download, Download.id == File.download_id)
            .join(Item, Item.id == Download.item_id)
            .where(Item.job_id == job_id)
        )
    ).one()
    return int(row[0]), int(row[1])


async def _job_entry(
    session: AsyncSession, redis: Redis, job: Job, progress: Any, now: float
) -> dict[str, Any]:
    files, size = await _bytes_downloaded(session, job.id)
    ids = progress.ids_processed
    previous = await redis.hgetall(state_key(job.id))
    speed = bytes_speed = 0.0
    if previous:
        dt = now - float(previous["ts"])
        speed = ema(float(previous["speed"]), rate(ids - int(previous["ids"]), dt))
        bytes_speed = ema(float(previous["bspeed"]), rate(size - int(previous["bytes"]), dt))
    await redis.hset(
        state_key(job.id),
        mapping={"ts": now, "ids": ids, "bytes": size, "speed": speed, "bspeed": bytes_speed},
    )
    await redis.expire(state_key(job.id), 60)
    total = None if job.range_end is None else job.range_end - job.range_start + 1
    remaining = None if total is None else max(0, total - ids)
    found = sum(
        n
        for s, n in progress.items.items()
        if s not in ("not_found", "pending", "checking", "forbidden", "retry_wait")
    )
    return {
        "id": job.id,
        "name": job.name,
        "status": job.status.value,
        "ids_total": total,
        "ids_processed": ids,
        "percent": None if total is None else round(100 * min(ids, total) / total, 2),
        "ids_per_s": round(speed, 2),
        "eta_s": eta_seconds(remaining, speed),
        "found": found,
        "items": progress.items,
        "chunks": progress.chunks,
        "files": files,
        "bytes": size,
        "bytes_per_s": round(bytes_speed, 1),
    }


async def _work_by_worker(
    session: AsyncSession, job_names: dict[int, str]
) -> dict[int, list[dict[str, Any]]]:
    """Чем занят каждый агент: по заданиям, у которых он держит блок или качает файл.

    Для блока считаем, сколько id в нём уже пройдено; для загрузок число и скачанные байты.
    Берутся только активные задания (`job_names`): про остановленные на дашборде не пишем.
    """
    work: dict[int, dict[int, dict[str, Any]]] = {}

    def entry(worker_id: int, job_id: int) -> dict[str, Any]:
        return work.setdefault(worker_id, {}).setdefault(
            job_id,
            {
                "job_id": job_id,
                "job_name": job_names[job_id],
                "chunks": [],
                "downloads": 0,
                "bytes_done": 0,
            },
        )

    chunks = await session.execute(
        select(
            RangeChunk.leased_by,
            RangeChunk.job_id,
            RangeChunk.start,
            RangeChunk.end,
            RangeChunk.next_id,
        )
        .where(RangeChunk.status == ChunkStatus.LEASED, RangeChunk.job_id.in_(job_names))
        .order_by(RangeChunk.start)
    )
    for worker_id, job_id, start, end, next_id in chunks.all():
        if worker_id is None:
            continue
        entry(worker_id, job_id)["chunks"].append(
            {"start": start, "end": end, "ids_done": next_id - start, "ids_total": end - start + 1}
        )
    downloads = await session.execute(
        select(
            Download.worker_id,
            Item.job_id,
            func.count(Download.id),
            func.coalesce(func.sum(Download.bytes_done), 0),
        )
        .join(Item, Item.id == Download.item_id)
        .where(Download.status == DownloadStatus.DOWNLOADING, Item.job_id.in_(job_names))
        .group_by(Download.worker_id, Item.job_id)
    )
    for worker_id, job_id, count, done in downloads.all():
        if worker_id is None:
            continue
        item = entry(worker_id, job_id)
        item["downloads"] = int(count)
        item["bytes_done"] = int(done)
    return {w: sorted(jobs.values(), key=lambda e: e["job_id"]) for w, jobs in work.items()}


async def _worker_entries(
    session: AsyncSession, redis: Redis, job_names: dict[int, str]
) -> list[dict[str, Any]]:
    entries = []
    work = await _work_by_worker(session, job_names)
    for w in (await session.scalars(select(Worker).order_by(Worker.name))).all():
        snapshot = await live.load_worker_snapshot(redis, w.id)
        entries.append(
            {
                "id": w.id,
                "name": w.name,
                "status": w.status.value,
                "threads": w.threads,
                "last_heartbeat": None
                if w.last_heartbeat is None
                else w.last_heartbeat.isoformat(),
                "disk_free": w.disk_free,
                "resources": snapshot and snapshot.get("resources"),
                "downloads": 0 if not snapshot else len(snapshot.get("downloads") or []),
                "leased_chunks": 0 if not snapshot else snapshot.get("leased_chunks", 0),
                "work": work.get(w.id, []),
            }
        )
    return entries


async def collect(
    session: AsyncSession, redis: Redis, *, now: float | None = None
) -> dict[str, Any]:
    """Собирает расчётный снимок (задания и агенты) и обновляет состояние скорости."""
    now = time.time() if now is None else now
    jobs = list(
        (
            await session.scalars(select(Job).where(Job.status.in_(ACTIVE_JOBS)).order_by(Job.id))
        ).all()
    )
    progress = await progress_for(session, [j.id for j in jobs])
    entries = [await _job_entry(session, redis, j, progress[j.id], now) for j in jobs]
    workers = await _worker_entries(session, redis, {j.id: j.name for j in jobs})
    return {
        "ts": now,
        "jobs": entries,
        "workers": workers,
        "totals": {
            "ids_per_s": round(sum(e["ids_per_s"] for e in entries), 2),
            "bytes_per_s": round(sum(e["bytes_per_s"] for e in entries), 1),
            "workers_online": sum(1 for w in workers if w["status"] == WorkerStatus.ONLINE.value),
            "jobs_running": sum(1 for e in entries if e["status"] == JobStatus.RUNNING.value),
        },
    }


async def publish(redis: Redis, snapshot: dict[str, Any]) -> None:
    """Кладёт снимок в Redis с TTL и рассылает подписчикам."""
    payload = json.dumps(snapshot, separators=(",", ":"))
    await redis.set(SNAPSHOT_KEY, payload, ex=SNAPSHOT_TTL_S)
    await redis.publish(CHANNEL, payload)


async def load_snapshot(redis: Redis) -> dict[str, Any] | None:
    raw = await redis.get(SNAPSHOT_KEY)
    return None if raw is None else json.loads(raw)

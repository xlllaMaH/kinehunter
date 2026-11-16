"""Итоговая проверка MVP-1 (4.19): задание 0–999 против мока в compose, затем сверка с эталоном.

    make up && make seed && make e2e

Скрипт создаёт задание, ждёт, пока все блоки станут `done`, а найденные видео `completed`, и
проверяет: каждому найденному видео в БД соответствует файл на диске агента, размер и sha256 равны
эталону `/_admin/expected`, лишних файлов и недокачанных `.part` нет, остальные исходы мока
файла не получили. Код выхода 0, если всё сошлось.
"""

import asyncio
import json
import logging
import subprocess
import sys
import time
from pathlib import Path

import httpx
from coordinator.config import get_settings
from coordinator.db.session import create_engine, create_session_factory
from shared.statuses import ChunkStatus, ItemStatus, JobStatus
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).parent))
from coordinator.domain.ranges import IdRange, parse_range  # noqa: E402
from create_job import create_job  # noqa: E402

logger = logging.getLogger("e2e")

MOCK_URL = "http://localhost:8001"
RANGE = "[0,999]"
TIMEOUT_S = 300.0
UNFINISHED = (ItemStatus.FOUND, ItemStatus.DOWNLOAD_QUEUED, ItemStatus.DOWNLOADING)


WORKERS = ("worker-01", "worker-02", "worker-03")


def _in_range(path: str, id_range: IdRange) -> bool:
    """Путь вида `{корзина}/{id}/файл` относится к id нашего диапазона (чужие прогоны не мешают)."""
    parts = path.split("/")
    return len(parts) >= 3 and parts[1].isdigit() and int(parts[1]) in id_range


def disk_files(id_range: IdRange) -> tuple[dict[str, str], list[str]]:
    """(путь → sha256 для video.mp4, лишние файлы) в хранилищах всех агентов вместе.

    Учитываются только файлы id из `id_range`: на дисках остаётся то, что скачали прежние
    запуски и ручные проверки.
    """
    # смотрим только корзины (каталоги верхнего уровня), в которые попадает диапазон: sha256 всех
    # файлов всех запусков считать долго; несуществующая корзина не ошибка
    last = id_range.start if id_range.end is None else id_range.end
    buckets = " ".join(f"./{b}" for b in range(id_range.start // 1_000_000, last // 1_000_000 + 1))
    command = (
        f"cd /data && find {buckets} -type f -name video.mp4 -exec sha256sum {{}} + 2>/dev/null; "
        f"echo ---; find {buckets} -type f ! -name video.mp4 ! -name metadata.json 2>/dev/null; "
        "true"
    )
    files: dict[str, str] = {}
    extras: list[str] = []
    for worker in WORKERS:
        out = subprocess.run(
            ["docker", "compose", "exec", "-T", worker, "sh", "-c", command],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        good, _, extra = out.partition("---\n")
        for line in good.splitlines():
            sha, _, path = line.partition("  ")
            if _in_range(path.removeprefix("./"), id_range):
                files[path.removeprefix("./")] = sha
        extras += [
            p.removeprefix("./")
            for p in extra.splitlines()
            if p and _in_range(p.removeprefix("./"), id_range)
        ]
    return files, extras


async def wait_until_done(session_factory, job_id: int) -> None:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + TIMEOUT_S
    while time.monotonic() < deadline:
        async with session_factory() as session:
            open_chunks = await session.scalar(
                text("SELECT count(*) FROM range_chunks WHERE job_id = :j AND status <> :s"),
                {"j": job_id, "s": ChunkStatus.DONE.value},
            )
            unfinished = await session.scalar(
                text("SELECT count(*) FROM items WHERE job_id = :j AND status = ANY(:st)"),
                {"j": job_id, "st": [s.value for s in UNFINISHED]},
            )
        if open_chunks == 0 and unfinished == 0:
            return
        await asyncio.sleep(2)
    raise TimeoutError(f"job {job_id} did not finish in {TIMEOUT_S:.0f} s")


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    engine = create_engine(get_settings().database_url.get_secret_value())
    factory = create_session_factory(engine)
    problems: list[str] = []
    try:
        async with factory() as session, session.begin():
            job_id, chunks = await create_job(
                session,
                parse_range(RANGE),
                chunk_size=100,
                name="e2e mvp-1",
                status=JobStatus.RUNNING,
                first_chunks=1,
            )
        logger.info("job %d: %d chunks, waiting", job_id, chunks)
        await wait_until_done(factory, job_id)

        async with factory() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT i.external_id, i.status, f.path, f.size, f.sha256 FROM items i "
                        "LEFT JOIN downloads d ON d.item_id = i.id AND d.status = 'completed' "
                        "LEFT JOIN files f ON f.download_id = d.id WHERE i.job_id = :j"
                    ),
                    {"j": job_id},
                )
            ).all()
        by_id = {r.external_id: r for r in rows}
        disk, extra = disk_files(parse_range(RANGE))
        problems += [f"unexpected file on disk: {p}" for p in extra]

        found = 0
        async with httpx.AsyncClient(base_url=MOCK_URL, timeout=10, trust_env=False) as mock:
            for video_id in range(1000):
                truth = (await mock.get(f"/_admin/expected/{video_id}")).json()
                item = by_id.get(video_id)
                if item is None:
                    problems.append(f"{video_id}: no item")
                    continue
                if truth["outcome"] != "found":
                    if item.path is not None or item.status == ItemStatus.COMPLETED:
                        problems.append(f"{video_id}: got a file for outcome {truth['outcome']}")
                    continue
                found += 1
                if item.status != ItemStatus.COMPLETED or item.path is None:
                    problems.append(f"{video_id}: status {item.status}, no file")
                elif (item.size, item.sha256) != (truth["size"], truth["sha256"]):
                    problems.append(f"{video_id}: size/sha256 in the database differ from truth")
                elif disk.get(item.path) != truth["sha256"]:
                    problems.append(f"{video_id}: file on disk differs from truth")
        extra_files = set(disk) - {r.path for r in rows if r.path}
        problems += [f"file without a record: {p}" for p in sorted(extra_files)]
        logger.info("found %d videos, %d files on disk", found, len(disk))
    finally:
        await engine.dispose()

    print(json.dumps({"ok": not problems, "problems": problems[:20]}, ensure_ascii=False))  # noqa: T201
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

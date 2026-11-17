"""Проверка MVP-2 (5.26–5.31) на стенде: три агента, отказы агентов, сбои мока и координатора.

    make up && make seed && make e2e2                 # все сценарии
    make e2e2 ARGS="kill-agent storm"                 # выбранные

Каждый сценарий начинает с чистого состояния (останавливает прежние задания, сбрасывает мок,
поднимает упавших агентов), создаёт своё задание, вносит отказ и проверяет итог. Код выхода 0,
если все выбранные сценарии прошли. Сценарии идут минуты: это приёмка, а не часть `make test`.
"""

import argparse
import asyncio
import json
import logging
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
from coordinator.config import get_settings
from coordinator.db.session import create_engine, create_session_factory
from shared.statuses import ItemStatus
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).parent))
from coordinator.domain.ranges import IdRange  # noqa: E402
from coordinator.services.jobs import create_job  # noqa: E402
from e2e_mvp1 import disk_files  # noqa: E402

logger = logging.getLogger("e2e2")

ROOT = Path(__file__).resolve().parent.parent
MOCK_URL = "http://localhost:8001"
WORKERS = ("worker-01", "worker-02", "worker-03")
UNFINISHED = (ItemStatus.FOUND, ItemStatus.DOWNLOAD_QUEUED, ItemStatus.DOWNLOADING)


class Stand:
    """Поднятый стенд: база, мок и docker compose."""

    def __init__(self, factory: Any, mock: httpx.AsyncClient) -> None:
        self.factory = factory
        self.mock = mock

    # --- docker -----------------------------------------------------------------------------

    async def compose(self, *args: str, check: bool = True) -> str:
        """`docker compose ...` в корне проекта. Цель агентов не берём из .env: по умолчанию мок."""
        env = {**__import__("os").environ, "TARGET_BASE_URL": ""}

        def run() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["docker", "compose", *args],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

        done = await asyncio.to_thread(run)
        if check and done.returncode != 0:
            raise RuntimeError(f"docker compose {' '.join(args)} failed: {done.stderr[-300:]}")
        return done.stdout

    async def exec_in(self, service: str, command: str) -> str:
        return await self.compose("exec", "-T", service, "sh", "-c", command)

    # --- база -------------------------------------------------------------------------------

    async def rows(self, query: str, **params: object) -> list[Any]:
        async with self.factory() as session:
            return list((await session.execute(text(query), params)).all())

    async def scalar(self, query: str, **params: object) -> Any:
        async with self.factory() as session:
            return await session.scalar(text(query), params)

    async def execute(self, query: str, **params: object) -> None:
        async with self.factory() as session, session.begin():
            await session.execute(text(query), params)

    # --- мок --------------------------------------------------------------------------------

    async def scenario(self, name: str) -> None:
        response = await self.mock.put("/_admin/scenario", json={"scenario": name})
        response.raise_for_status()

    async def stats(self) -> dict[str, Any]:
        return (await self.mock.get("/_admin/stats")).json()

    # --- состояние --------------------------------------------------------------------------

    async def reset(self) -> None:
        """Чистое начало сценария: прежние задания остановлены, мок спокоен, все агенты живы."""
        await self.execute("UPDATE jobs SET status = 'stopped' WHERE status = 'running'")
        await self.compose("up", "-d", "--wait", "coordinator", "proxy", "toxiproxy", *WORKERS)
        # хранилище worker-03 это tmpfs на 500 МБ: видео прежних сценариев копились бы в нём и
        # занимали место следующим. Чистим только если это действительно tmpfs.
        await self.exec_in(
            "worker-03", "grep -q ' /data tmpfs ' /proc/mounts && rm -rf /data/* /data/.[!.]*; true"
        )
        (await self.mock.post("/_admin/reset")).raise_for_status()
        await self.scenario("normal")
        await self.wait_workers_online()

    async def wait_workers_online(self, within_s: float = 60.0) -> None:
        deadline = time.monotonic() + within_s
        while time.monotonic() < deadline:
            online = await self.scalar(
                "SELECT count(*) FROM workers WHERE status = 'online' AND name = ANY(:n) "
                "AND last_heartbeat > now() - interval '8 seconds'",
                n=list(WORKERS),
            )
            if online == len(WORKERS):
                return
            await asyncio.sleep(1)
        raise TimeoutError("not all agents are online")

    async def new_job(
        self, start: int, end: int | None, chunk_size: int, name: str, first_chunks: int = 6
    ) -> int:
        async with self.factory() as session, session.begin():
            job, chunks = await create_job(
                session,
                IdRange(start, end),
                chunk_size=chunk_size,
                name=name,
                first_chunks=first_chunks,
                autostart=True,
            )
            job_id = job.id
        logger.info("  job %d: [%d, %s], %d chunks", job_id, start, end or "inf", chunks)
        return job_id

    async def stop_job(self, job_id: int) -> None:
        await self.execute("UPDATE jobs SET status = 'stopped' WHERE id = :j", j=job_id)

    async def job_is_done(self, job_id: int) -> bool:
        open_chunks = await self.scalar(
            "SELECT count(*) FROM range_chunks WHERE job_id = :j AND status <> 'done'", j=job_id
        )
        unfinished = await self.scalar(
            "SELECT count(*) FROM items WHERE job_id = :j AND status = ANY(:s)",
            j=job_id,
            s=[s.value for s in UNFINISHED],
        )
        return open_chunks == 0 and unfinished == 0

    async def wait_job_done(self, job_id: int, within_s: float) -> None:
        deadline = time.monotonic() + within_s
        while time.monotonic() < deadline:
            if await self.job_is_done(job_id):
                return
            await asyncio.sleep(2)
        raise TimeoutError(f"job {job_id} did not finish in {within_s:.0f} s")


async def poll(check: Callable[[], Awaitable[bool]], within_s: float, every_s: float = 2.0) -> bool:
    """Ждёт, пока `check` не вернёт True; False, если не дождались за `within_s`."""
    deadline = time.monotonic() + within_s
    while time.monotonic() < deadline:
        if await check():
            return True
        await asyncio.sleep(every_s)
    return False


Scenario = Callable[[Stand], Awaitable[list[str]]]
SCENARIOS: dict[str, tuple[str, Scenario]] = {}


def scenario(name: str, task: str) -> Callable[[Scenario], Scenario]:
    def register(func: Scenario) -> Scenario:
        SCENARIOS[name] = (task, func)
        return func

    return register


# --- 5.26 ---------------------------------------------------------------------------------


@scenario("all-agents", "5.26")
async def all_agents_work(stand: Stand) -> list[str]:
    """Пока есть работа, блоки получают все три агента."""
    job = await stand.new_job(2_000_000, 2_001_199, chunk_size=100, name="e2e2 all agents")
    await stand.wait_job_done(job, within_s=300)
    problems: list[str] = []
    held = {
        r.name: r.chunks
        for r in await stand.rows(
            "SELECT w.name, count(*) AS chunks FROM range_chunks c "
            "JOIN workers w ON w.id = c.leased_by WHERE c.job_id = :j GROUP BY w.name",
            j=job,
        )
    }
    logger.info("  blocks by agent: %s", dict(sorted(held.items())))
    for worker in WORKERS:
        if held.get(worker, 0) < 1:
            problems.append(f"{worker} got no blocks while there was work")
    items = await stand.scalar("SELECT count(*) FROM items WHERE job_id = :j", j=job)
    if items != 1200:
        problems.append(f"expected 1200 items, got {items}")
    return problems


# --- 5.27 ---------------------------------------------------------------------------------


async def wait_for_chunk(
    stand: Stand, job: int, worker: str, *, progressed: int, within_s: float
) -> Any:
    """Блок задания, который держит `worker` и уже прошёл не меньше `progressed` id."""
    deadline = time.monotonic() + within_s
    while time.monotonic() < deadline:
        rows = await stand.rows(
            "SELECT c.id, c.start, c.next_id FROM range_chunks c "
            "JOIN workers w ON w.id = c.leased_by "
            "WHERE c.job_id = :j AND c.status = 'leased' AND w.name = :w "
            "AND c.next_id >= c.start + :p ORDER BY c.id LIMIT 1",
            j=job,
            w=worker,
            p=progressed,
        )
        if rows:
            return rows[0]
        await asyncio.sleep(1)
    raise TimeoutError(f"{worker} never held a block with {progressed} ids done")


def manifest_requests(stats: dict[str, Any], external_id: int) -> int:
    """Сколько раз мок получил запрос манифеста этого id (всех статусов)."""
    kinds = stats["ids"].get(str(external_id), {})
    return sum(kinds.get("manifest", {}).values())


def was_downloaded(stats: dict[str, Any], external_id: int) -> bool:
    """Видео скачивалось (хоть раз просили медиаплейлист): манифест у него запрашивали и при
    скачивании, поэтому по числу запросов манифеста проверки id для него не посчитать."""
    return "media_playlist" in stats["ids"].get(str(external_id), {})


@scenario("kill-agent", "5.27")
async def kill_agent(stand: Stand) -> list[str]:
    """Убили агента посреди блока: блок заканчивает другой, проверенное заново не проверяется."""
    start, end = 3_000_000, 3_002_999
    job = await stand.new_job(start, end, chunk_size=1000, name="e2e2 kill agent")
    victim = await wait_for_chunk(stand, job, "worker-02", progressed=60, within_s=120)
    boundary = victim.next_id
    logger.info("  killing worker-02 in block %d at id %d", victim.id, boundary)
    await stand.compose("kill", "worker-02")
    try:
        await stand.wait_job_done(job, within_s=480)
    finally:
        await stand.compose("up", "-d", "--wait", "worker-02")

    problems: list[str] = []
    block = (
        await stand.rows(
            "SELECT c.status, c.attempt, w.name FROM range_chunks c "
            "LEFT JOIN workers w ON w.id = c.leased_by WHERE c.id = :c",
            c=victim.id,
        )
    )[0]
    logger.info(
        "  the block ended as %s by %s, attempt %d", block.status, block.name, block.attempt
    )
    if block.status != "done" or block.name == "worker-02":
        problems.append(f"the block was not finished by another agent: {tuple(block)}")
    if block.attempt < 2:
        problems.append("the block was never handed over (attempt < 2)")

    stats = await stand.stats()
    plain = [i for i in range(start, end + 1) if not was_downloaded(stats, i)]
    before = [i for i in plain if victim.start <= i < boundary and manifest_requests(stats, i) != 1]
    if before:
        problems.append(
            f"{len(before)} ids before the saved boundary were not checked exactly once"
        )
        for i in before[:5]:
            by_worker = {
                name: sum(part["ids"].get(str(i), {}).get("manifest", {}).values())
                for name, part in stats["workers"].items()
            }
            logger.info(
                "  id %d (boundary %d): %s %s", i, boundary, by_worker, stats["ids"][str(i)]
            )
    too_many = [i for i in plain if manifest_requests(stats, i) > 2]
    if too_many:
        problems.append(f"{len(too_many)} ids were requested more than twice")
        for i in too_many[:5]:
            by_worker = {
                name: sum(part["ids"].get(str(i), {}).get("manifest", {}).values())
                for name, part in stats["workers"].items()
            }
            logger.info("  id %d requested by %s (statuses %s)", i, by_worker, stats["ids"][str(i)])
        attempts = await stand.rows(
            "SELECT c.id, c.start, c.attempt, w.name FROM range_chunks c "
            "LEFT JOIN workers w ON w.id = c.leased_by WHERE c.job_id = :j ORDER BY c.id",
            j=job,
        )
        logger.info("  blocks: %s", [tuple(r) for r in attempts])
    redone = sum(1 for i in plain if i >= boundary and manifest_requests(stats, i) == 2)
    logger.info("  ids checked twice (the window after the last progress): %d", redone)

    never = [i for i in range(start, end + 1) if manifest_requests(stats, i) == 0]
    if never:
        problems.append(f"{len(never)} ids were never checked")
    failed = await stand.scalar(
        "SELECT count(*) FROM items WHERE job_id = :j AND status = 'failed'", j=job
    )
    if failed:
        problems.append(f"{failed} items ended as failed")
    doubles = await stand.scalar(
        "SELECT count(*) FROM (SELECT d.item_id FROM downloads d JOIN items i ON i.id = d.item_id "
        "WHERE i.job_id = :j AND d.status = 'completed' GROUP BY d.item_id HAVING count(*) > 1) t",
        j=job,
    )
    if doubles:
        problems.append(f"{doubles} videos were downloaded more than once")
    return problems


# --- 5.28 ---------------------------------------------------------------------------------


@scenario("cut-download", "5.28")
async def cut_download(stand: Stand) -> list[str]:
    """Обрывы посреди тела: загрузки докачиваются через Range, файлы совпадают с эталоном."""
    start, end = 4_000_000, 4_000_599
    id_range = IdRange(start, end)
    await stand.scenario("slow_network")  # задержки, медленные тела и 5% обрывов посреди тела
    job = await stand.new_job(start, end, chunk_size=100, name="e2e2 cut download")
    await stand.wait_job_done(job, within_s=900)
    await stand.scenario("normal")

    rows = await stand.rows(
        "SELECT i.external_id, i.status, f.path, f.size, f.sha256 FROM items i "
        "LEFT JOIN downloads d ON d.item_id = i.id AND d.status = 'completed' "
        "LEFT JOIN files f ON f.download_id = d.id WHERE i.job_id = :j",
        j=job,
    )
    by_id = {r.external_id: r for r in rows}
    disk, extra = await asyncio.to_thread(disk_files, id_range)
    problems = [f"unexpected file on disk: {p}" for p in extra]
    found = 0
    for video_id in range(start, end + 1):
        truth = (await stand.mock.get(f"/_admin/expected/{video_id}")).json()
        item = by_id.get(video_id)
        if item is None:
            problems.append(f"{video_id}: no item")
        elif truth["outcome"] != "found":
            if item.path is not None:
                problems.append(f"{video_id}: got a file for outcome {truth['outcome']}")
        else:
            found += 1
            if item.status != ItemStatus.COMPLETED or item.path is None:
                problems.append(f"{video_id}: status {item.status}, no file")
            elif (item.size, item.sha256) != (truth["size"], truth["sha256"]):
                problems.append(f"{video_id}: size/sha256 in the database differ from truth")
            elif disk.get(item.path) != truth["sha256"]:
                problems.append(f"{video_id}: file on disk differs from truth")

    segments: dict[str, int] = {}
    for per_id in (await stand.stats())["ids"].values():
        for status, count in per_id.get("segment", {}).items():
            segments[status] = segments.get(status, 0) + count
    logger.info("  %d videos, segment answers: %s", found, dict(sorted(segments.items())))
    if segments.get("206", 0) == 0:
        problems.append("no segment was resumed with a Range: the scenario did not cut anything")
    return problems


# --- 5.29 ---------------------------------------------------------------------------------


async def measure_rps(stand: Stand, seconds: float) -> float:
    """Суммарный RPS всех агентов к моку за окно (все запросы, в том числе отказы 429)."""
    before = (await stand.stats())["total"]
    started = time.monotonic()
    await asyncio.sleep(seconds)
    after = (await stand.stats())["total"]
    return (after - before) / (time.monotonic() - started)


@scenario("storm", "5.29")
async def rate_limit_storm(stand: Stand) -> list[str]:
    """Шторм 429: суммарный RPS резко падает, после шторма восстанавливается."""
    job = await stand.new_job(5_000_000, None, chunk_size=2000, name="e2e2 storm")
    await asyncio.sleep(45)  # агенты разгоняются
    baseline = await measure_rps(stand, 15)
    await stand.scenario("rate_limit_storm")
    storm = [await measure_rps(stand, 15), await measure_rps(stand, 15)]
    await stand.scenario("normal")
    recovery = [await measure_rps(stand, 15) for _ in range(5)]
    await stand.stop_job(job)
    logger.info(
        "  rps: baseline %.1f, storm %s, recovery %s",
        baseline,
        [round(v, 1) for v in storm],
        [round(v, 1) for v in recovery],
    )

    problems: list[str] = []
    if baseline < 10:
        problems.append(f"the baseline is too low to judge ({baseline:.1f} rps)")
    if max(storm) > baseline * 0.5:
        problems.append(
            f"the storm did not slow the agents down: {max(storm):.1f} vs {baseline:.1f}"
        )
    if min(recovery[-2:]) < baseline * 0.8:
        problems.append(f"the rate did not recover: {recovery[-2:]} vs baseline {baseline:.1f}")
    if recovery[0] >= baseline * 0.8:
        problems.append("the recovery was not gradual (the rate came back at once)")
    return problems


# --- 5.30 ---------------------------------------------------------------------------------


async def blocks_taken(stand: Stand, job: int, worker: str) -> int:
    return int(
        await stand.scalar(
            "SELECT count(*) FROM range_chunks c JOIN workers w ON w.id = c.leased_by "
            "WHERE c.job_id = :j AND w.name = :w",
            j=job,
            w=worker,
        )
    )


async def holds_a_block(stand: Stand, job: int, worker: str) -> bool:
    return bool(
        await stand.scalar(
            "SELECT count(*) FROM range_chunks c JOIN workers w ON w.id = c.leased_by "
            "WHERE c.job_id = :j AND w.name = :w AND c.status = 'leased'",
            j=job,
            w=worker,
        )
    )


@scenario("disk-full", "5.30")
async def disk_full(stand: Stand) -> list[str]:
    """worker-03 заполнил tmpfs: блоков не берёт, остальные работают; освободили место: вернулся."""
    job = await stand.new_job(6_000_000, None, chunk_size=200, name="e2e2 disk full")
    await asyncio.sleep(20)
    # оставляем свободными ~40 МБ: ниже порога стенда в 100 МБ
    await stand.exec_in(
        "worker-03",
        "free=$(df -m /data | tail -1 | awk '{print $4}'); "
        "dd if=/dev/zero of=/data/fill bs=1M count=$((free - 40)) 2>/dev/null",
    )
    try:

        async def finished_its_block() -> bool:
            return not await holds_a_block(stand, job, "worker-03")

        await poll(finished_its_block, within_s=90)  # доделывает блок, который уже в работе
        full_before = await blocks_taken(stand, job, "worker-03")
        others_before = sum([await blocks_taken(stand, job, w) for w in WORKERS[:2]])
        await asyncio.sleep(50)
        full_after = await blocks_taken(stand, job, "worker-03")
        others_after = sum([await blocks_taken(stand, job, w) for w in WORKERS[:2]])
        logger.info(
            "  while full: worker-03 %d -> %d blocks, the others %d -> %d",
            full_before,
            full_after,
            others_before,
            others_after,
        )
    finally:
        await stand.exec_in("worker-03", "rm -f /data/fill")

    problems: list[str] = []
    if full_after != full_before:
        problems.append("worker-03 took a block while its disk was full")
    if others_after - others_before < 2:
        problems.append("the other agents did not keep working")

    async def took_a_new_block() -> bool:
        return await blocks_taken(stand, job, "worker-03") > full_after

    if not await poll(took_a_new_block, within_s=60):
        problems.append("worker-03 did not come back after the space was freed")
    await stand.stop_job(job)
    return problems


# --- 5.31 ---------------------------------------------------------------------------------


@scenario("coordinator-restart", "5.31")
async def coordinator_restart(stand: Stand) -> list[str]:
    """Координатор недоступен посреди задания: агенты копят результаты, задание дойдёт до конца."""
    start, end = 1_200_000, 1_201_999
    job = await stand.new_job(start, end, chunk_size=500, name="e2e2 coordinator restart")
    await asyncio.sleep(15)
    logger.info("  stopping the coordinator for 25 s")
    await stand.compose("stop", "coordinator")
    await asyncio.sleep(25)
    await stand.compose("up", "-d", "--wait", "coordinator")
    await stand.wait_job_done(job, within_s=420)

    problems: list[str] = []
    total = end - start + 1
    items = await stand.scalar("SELECT count(*) FROM items WHERE job_id = :j", j=job)
    if items != total:
        problems.append(f"expected {total} items, got {items}")
    by_status = {
        r.status: r.n
        for r in await stand.rows(
            "SELECT status, count(*) AS n FROM items WHERE job_id = :j GROUP BY status", j=job
        )
    }
    logger.info("  items: %s", dict(sorted(by_status.items())))
    if by_status.get("failed"):
        problems.append(f"{by_status['failed']} items ended as failed")
    stats = await stand.stats()
    unchecked = [i for i in range(start, end + 1) if manifest_requests(stats, i) == 0]
    if unchecked:
        problems.append(f"{len(unchecked)} ids were never requested from the mock")
    return problems


# --- запуск ---------------------------------------------------------------------------------


async def main(names: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    chosen = names or list(SCENARIOS)
    unknown = [n for n in chosen if n not in SCENARIOS]
    if unknown:
        print(f"unknown scenarios: {unknown}; known: {list(SCENARIOS)}")  # noqa: T201
        return 2

    engine = create_engine(get_settings().database_url.get_secret_value())
    results: dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(base_url=MOCK_URL, timeout=15, trust_env=False) as mock:
            stand = Stand(create_session_factory(engine), mock)
            for name in chosen:
                task, func = SCENARIOS[name]
                logger.info("== %s (%s)", name, task)
                started = time.monotonic()
                try:
                    await stand.reset()
                    problems = await func(stand)
                except Exception as exc:
                    problems = [f"crashed: {type(exc).__name__}: {exc}"]
                results[name] = {
                    "task": task,
                    "ok": not problems,
                    "seconds": round(time.monotonic() - started),
                    "problems": problems[:10],
                }
                logger.info(
                    "   %s in %ds", "PASS" if not problems else "FAIL", results[name]["seconds"]
                )
            await stand.reset()  # оставляем стенд спокойным
    finally:
        await engine.dispose()

    print(json.dumps(results, ensure_ascii=False, indent=2))  # noqa: T201
    return 0 if all(r["ok"] for r in results.values()) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("scenarios", nargs="*", help=f"какие сценарии: {', '.join(SCENARIOS)}")
    sys.exit(asyncio.run(main(parser.parse_args().scenarios)))

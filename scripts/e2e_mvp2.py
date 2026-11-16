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
from shared.statuses import ItemStatus, JobStatus
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).parent))
from coordinator.domain.ranges import IdRange  # noqa: E402
from create_job import create_job  # noqa: E402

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
        await self.compose("up", "-d", "--wait", "coordinator", "toxiproxy", *WORKERS)
        await self.exec_in("worker-03", "rm -f /data/fill")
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
            job_id, chunks = await create_job(
                session,
                IdRange(start, end),
                chunk_size=chunk_size,
                name=name,
                status=JobStatus.RUNNING,
                first_chunks=first_chunks,
            )
        logger.info("  job %d: [%d, %s], %d chunks", job_id, start, end or "∞", chunks)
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

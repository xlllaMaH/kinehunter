"""Агент целиком: настоящий координатор (Postgres, Redis) и мок как цель, без сети."""

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path

import httpx
import pytest
from agent.config import AgentSettings
from agent.main import serve
from agent.target import make_http_client
from coordinator.db.session import create_engine
from coordinator_stack import ENROLLMENT_KEY, Api
from mock.config import Settings as MockSettings
from mock.config import get_settings as mock_get_settings
from mock.domain.catalog import Outcome, resolve
from mock.domain.ids import slug_for, uuid_for
from mock.main import app as mock_app
from mock.middleware.stats import STATS
from shared.protocol import ItemResult
from shared.statuses import ItemStatus
from sqlalchemy import text

pytestmark = pytest.mark.integration

MOCK = MockSettings(seed=11, found_ratio=0.3, min_size=2_000, max_size=20_000)
BASE = "http://mock:8001"
EXPECTED_STATUS = {
    Outcome.FOUND: ItemStatus.FOUND,
    Outcome.NO_DOWNLOAD: ItemStatus.NOT_FOUND,  # у такого видео манифеста нет
    Outcome.FORBIDDEN: ItemStatus.FORBIDDEN,
    Outcome.UNAUTHORIZED: ItemStatus.FORBIDDEN,
    Outcome.NOT_FOUND: ItemStatus.NOT_FOUND,
}
FOUND_OR_LATER = {
    s.value
    for s in (
        ItemStatus.FOUND,
        ItemStatus.DOWNLOAD_QUEUED,
        ItemStatus.DOWNLOADING,
        ItemStatus.COMPLETED,
    )
}


@pytest.fixture
def mock_target() -> Iterator[httpx.AsyncClient]:
    mock_app.dependency_overrides[mock_get_settings] = lambda: MOCK
    STATS.reset()
    yield make_http_client(transport=httpx.ASGITransport(app=mock_app))
    mock_app.dependency_overrides.clear()
    STATS.reset()


@pytest.fixture(autouse=True)
async def quiet_queue(api: Api) -> AsyncIterator[None]:
    await sql(
        api, "UPDATE range_chunks SET status = 'done', leased_by = NULL, lease_expires_at = NULL"
    )
    api.app.state.settings = api.app.state.settings.model_copy(
        update={"heartbeat_interval_s": 0.2, "total_rps": 100.0, "lease_idle_wait_s": 0.2}
    )
    yield


async def sql(api: Api, query: str, **params: object) -> list[tuple[object, ...]]:
    engine = create_engine(api.stack.database_url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(query), params)
            return [tuple(r) for r in result.all()] if result.returns_rows else []
    finally:
        await engine.dispose()


def agent_settings(tmp_path: Path, name: str, threads: int = 8) -> AgentSettings:
    return AgentSettings(
        worker_name=name,
        coordinator_url="http://test",
        threads=threads,
        storage_path=tmp_path / name,
        target_base_url=BASE,
        AGENT_ENROLLMENT_KEY=ENROLLMENT_KEY,  # type: ignore[call-arg]
    )


async def add_job(api: Api, end: int, chunk_size: int) -> int:
    job_id = int(
        (
            await sql(
                api,
                "INSERT INTO jobs (name, range_start, range_end, status, chunk_size) "
                "VALUES ('e2e', 0, :e, 'running', :c) RETURNING id",
                e=end,
                c=chunk_size,
            )
        )[0][0]  # type: ignore[arg-type]
    )
    for start in range(0, end + 1, chunk_size):
        await sql(
            api,
            'INSERT INTO range_chunks (job_id, start, "end", next_id) VALUES (:j, :s, :e, :s)',
            j=job_id,
            s=start,
            e=min(start + chunk_size - 1, end),
        )
    return job_id


async def eventually(check: Callable[[], Awaitable[bool]], seconds: float = 40) -> None:
    """Ждёт, пока `check` вернёт True; по истечении времени тест падает."""
    for _ in range(int(seconds / 0.05)):
        if await check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"the condition was not met in {seconds} s")


async def wait_until_done(api: Api, job_id: int, seconds: float = 40) -> None:
    async def all_done() -> bool:
        left = await sql(
            api,
            "SELECT count(*) FROM range_chunks WHERE job_id = :j AND status <> 'done'",
            j=job_id,
        )
        return left == [(0,)]

    await eventually(all_done, seconds)


async def stored(api: Api, job_id: int) -> dict[int, tuple[str, int | None, str | None]]:
    rows = await sql(
        api,
        "SELECT i.external_id, i.status, i.http_status, m.title FROM items i "
        "LEFT JOIN media_metadata m ON m.item_id = i.id WHERE i.job_id = :j",
        j=job_id,
    )
    return {int(r[0]): (str(r[1]), r[2], r[3]) for r in rows}  # type: ignore[arg-type]


def clean(title: str) -> str:
    """Название так, как его хранит координатор: разбор страницы схлопывает пробелы и обрезает
    края, затем протокол вырезает управляющие символы."""
    collapsed = re.sub(r"\s+", " ", title).strip()
    return ItemResult(external_id=1, status=ItemStatus.FOUND, title=collapsed).title or ""


async def run_agent_until_done(
    api: Api, tmp_path: Path, mock_target: httpx.AsyncClient, job_id: int, name: str = "e2e-agent"
) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(
        serve(agent_settings(tmp_path, name), stop, http=api.client, target_http=mock_target)
    )
    try:
        await wait_until_done(api, job_id)
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=10)


async def test_the_agent_checks_a_whole_job_and_the_results_match_the_mock(
    api: Api, tmp_path: Path, mock_target: httpx.AsyncClient
) -> None:
    job_id = await add_job(api, end=399, chunk_size=100)
    await run_agent_until_done(api, tmp_path, mock_target, job_id)

    items = await stored(api, job_id)
    assert sorted(items) == list(range(400))  # ни одного id не пропущено
    for external_id, (status, http_status, title) in items.items():
        entry = resolve(external_id, MOCK)
        if entry.outcome is Outcome.FOUND:
            # агент качает найденное параллельно с проверкой: любой шаг пути к completed
            assert status in FOUND_OR_LATER, external_id
            assert http_status == 200 and title == clean(entry.title), external_id
        else:
            assert status == EXPECTED_STATUS[entry.outcome].value, external_id
            assert title is None
    assert any(i[0] in FOUND_OR_LATER for i in items.values())  # проверка осмысленна

    assert await sql(
        api, "SELECT status, count(*) FROM range_chunks WHERE job_id = :j GROUP BY status", j=job_id
    ) == [("done", 4)]
    assert await sql(
        api,
        "SELECT count(*) FROM events WHERE job_id = :j AND operation = 'chunk.complete'",
        j=job_id,
    ) == [(4,)]


async def test_every_id_is_checked_exactly_once(
    api: Api, tmp_path: Path, mock_target: httpx.AsyncClient
) -> None:
    job_id = await add_job(api, end=199, chunk_size=50)
    await run_agent_until_done(api, tmp_path, mock_target, job_id)
    stats = (await mock_target.get(f"{BASE}/_admin/stats")).json()["ids"]
    for external_id in range(200):
        manifest = stats[str(external_id)].get("manifest", {})
        # у найденного видео манифест читает ещё и скачивание: проверка плюс загрузка
        allowed = 2 if resolve(external_id, MOCK).outcome is Outcome.FOUND else 1
        checked = sum(manifest.values())
        assert 1 <= checked <= allowed, f"id {external_id} requested {manifest}"
        if allowed == 1:
            assert checked == 1


async def test_found_items_keep_the_addresses_of_the_page_and_the_manifest(
    api: Api, tmp_path: Path, mock_target: httpx.AsyncClient
) -> None:
    job_id = await add_job(api, end=99, chunk_size=100)
    await run_agent_until_done(api, tmp_path, mock_target, job_id)
    found = next(i for i in range(100) if resolve(i, MOCK).outcome is Outcome.FOUND)
    rows = await sql(
        api,
        "SELECT m.page_url, m.file_url FROM media_metadata m JOIN items i ON i.id = m.item_id "
        "WHERE i.job_id = :j AND i.external_id = :e",
        j=job_id,
        e=found,
    )
    assert rows == [
        (f"{BASE}/{slug_for(MOCK.seed, found)}", f"{BASE}/{uuid_for(MOCK.seed, found)}/master.m3u8")
    ]


async def test_a_stopped_and_restarted_agent_finishes_the_job_without_gaps(
    api: Api, tmp_path: Path, mock_target: httpx.AsyncClient
) -> None:
    job_id = await add_job(api, end=599, chunk_size=300)
    stop = asyncio.Event()
    task = asyncio.create_task(
        serve(
            agent_settings(tmp_path, "e2e-restart"), stop, http=api.client, target_http=mock_target
        )
    )

    async def started() -> bool:
        return len(await stored(api, job_id)) >= 40  # блок начат, но не закончен

    await eventually(started, 20)
    stop.set()
    await asyncio.wait_for(task, timeout=10)
    partial = len(await stored(api, job_id))
    assert 0 < partial < 600
    leased = await sql(
        api, "SELECT count(*) FROM range_chunks WHERE job_id = :j AND status = 'leased'", j=job_id
    )
    assert leased[0][0] >= 1  # остановленный агент не отдал блок: он продолжит его сам

    await run_agent_until_done(api, tmp_path, mock_target, job_id, name="e2e-restart")
    items = await stored(api, job_id)
    assert sorted(items) == list(range(600))
    stats = (await mock_target.get(f"{BASE}/_admin/stats")).json()["ids"]
    # найденные видео читают манифест и при скачивании, поэтому повторы ищем среди остальных
    repeated = [
        i
        for i in range(600)
        if resolve(i, MOCK).outcome is not Outcome.FOUND
        and sum(stats[str(i)].get("manifest", {}).values()) > 1
    ]
    assert len(repeated) <= 16  # повторно проверены лишь id, бывшие в работе в момент остановки


async def test_an_agent_with_a_single_thread_still_finishes(
    api: Api, tmp_path: Path, mock_target: httpx.AsyncClient
) -> None:
    job_id = await add_job(api, end=59, chunk_size=60)
    stop = asyncio.Event()
    task = asyncio.create_task(
        serve(
            agent_settings(tmp_path, "e2e-single", threads=1),
            stop,
            http=api.client,
            target_http=mock_target,
        )
    )
    try:
        await wait_until_done(api, job_id)
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=10)
    assert len(await stored(api, job_id)) == 60

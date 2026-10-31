"""Клиент агента против настоящего координатора: приложение, Postgres, Redis."""

import asyncio
from pathlib import Path

import httpx
import pytest
from agent.client import (
    ConflictError,
    CoordinatorClient,
    TransientError,
    UnauthorizedError,
)
from agent.config import AgentSettings
from agent.main import serve
from agent.registration import RegistrationRefusedError, agent_version
from coordinator.db.session import create_engine
from coordinator_stack import ENROLLMENT_KEY, Api
from shared.protocol import ActiveDownload, ItemResult, ResourceSnapshot
from shared.statuses import ItemStatus
from sqlalchemy import text

pytestmark = pytest.mark.integration

SHA = "d" * 64


async def sql(api: Api, query: str, **params: object) -> list[tuple[object, ...]]:
    engine = create_engine(api.stack.database_url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(query), params)
            return [tuple(r) for r in result.all()] if result.returns_rows else []
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
async def quiet_queue(api: Api) -> None:
    await sql(
        api, "UPDATE range_chunks SET status = 'done', leased_by = NULL, lease_expires_at = NULL"
    )


def client_for(api: Api, key: str = ENROLLMENT_KEY) -> CoordinatorClient:
    # тот же клиент httpx, что и у приложения: запросы идут в него без сети
    return CoordinatorClient(api.client, enrollment_key=key)


async def add_job(api: Api, end: int = 199, chunk_size: int = 100) -> int:
    job_id = int(
        (
            await sql(
                api,
                "INSERT INTO jobs (name, range_start, range_end, status, chunk_size) "
                "VALUES ('client-job', 0, :e, 'running', :c) RETURNING id",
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


async def test_the_whole_agent_path_through_the_client(api: Api) -> None:
    job_id = await add_job(api)
    client = client_for(api)

    registration = await client.register("client-agent", 8, version="0.1")
    assert registration.worker_id == client.worker_id
    assert client.heartbeat_interval_s == 5.0

    beat = await client.heartbeat(
        ResourceSnapshot(cpu_percent=3.0), [ActiveDownload(item_id=1, bytes_done=5)]
    )
    assert beat.threads == 8 and beat.commands == [] and beat.rps_quota > 0

    lease = await client.lease()
    assert lease.chunk is not None and lease.wait_s is None
    chunk = lease.chunk
    assert (chunk.start, chunk.end, chunk.next_id) == (0, 99, 0)

    results = [
        ItemResult(external_id=i, status=ItemStatus.NOT_FOUND, http_status=404) for i in range(100)
    ]
    results[5] = ItemResult(
        external_id=5,
        status=ItemStatus.FOUND,
        http_status=200,
        title="Название\x00",
        page_url="http://mock/5",
    )
    assert (await client.progress(chunk.chunk_id, results, 100)).ok
    assert (await client.complete(chunk.chunk_id)).ok

    item_id = (
        await sql(api, "SELECT id FROM items WHERE job_id = :j AND external_id = 5", j=job_id)
    )[0][0]
    claim = await client.claim_download(int(item_id))  # type: ignore[arg-type]
    assert claim.granted and claim.download_id is not None
    assert (await client.download_done(claim.download_id, "0/5/video.mp4", 77, SHA)).ok

    assert await sql(
        api,
        "SELECT status, count(*) FROM items WHERE job_id = :j GROUP BY status ORDER BY status",
        j=job_id,
    ) == [("completed", 1), ("not_found", 99)]
    assert await sql(api, "SELECT title FROM media_metadata") == [("Название",)]
    assert await sql(api, "SELECT path, size FROM files") == [("0/5/video.mp4", 77)]


async def test_a_wrong_enrollment_key_is_an_authorization_error(api: Api) -> None:
    client = client_for(api, key="wrong")
    with pytest.raises(UnauthorizedError) as info:
        await client.register("client-denied", 4)
    assert info.value.code == "bad_enrollment_key"
    assert client.worker_id is None


async def test_an_old_token_is_an_authorization_error_after_re_registration(api: Api) -> None:
    first, second = client_for(api), client_for(api)
    await first.register("client-rotate", 4)
    await second.register("client-rotate", 4)  # тот же агент: токен заменён
    with pytest.raises(UnauthorizedError):
        await first.lease()
    assert (await second.lease()).wait_s is not None


async def test_a_lost_block_is_a_conflict(api: Api) -> None:
    await add_job(api, end=99, chunk_size=100)
    old, new = client_for(api), client_for(api)
    await old.register("client-old", 4)
    await new.register("client-new", 4)
    leased = (await old.lease()).chunk
    assert leased is not None
    await sql(
        api,
        "UPDATE range_chunks SET lease_expires_at = clock_timestamp() - interval '1 second' "
        "WHERE id = :i",
        i=leased.chunk_id,
    )
    assert (await new.lease()).chunk is not None  # блок перехвачен
    with pytest.raises(ConflictError) as info:
        await old.progress(leased.chunk_id, [], 10)
    assert info.value.code == "chunk_not_owned"


async def test_complete_before_the_block_is_finished_is_a_conflict(api: Api) -> None:
    await add_job(api, end=99, chunk_size=100)
    client = client_for(api)
    await client.register("client-early", 4)
    chunk = (await client.lease()).chunk
    assert chunk is not None
    with pytest.raises(ConflictError) as info:
        await client.complete(chunk.chunk_id)
    assert info.value.code == "chunk_incomplete"


async def test_with_nothing_to_do_the_client_is_told_to_wait(api: Api) -> None:
    client = client_for(api)
    await client.register("client-idle", 4)
    lease = await client.lease()
    assert lease.chunk is None and lease.wait_s == 5.0


async def test_a_failed_block_goes_back_and_another_client_finishes_it(api: Api) -> None:
    await add_job(api, end=99, chunk_size=100)
    first, second = client_for(api), client_for(api)
    await first.register("client-fail-a", 4)
    await second.register("client-fail-b", 4)
    chunk = (await first.lease()).chunk
    assert chunk is not None
    await first.progress(
        chunk.chunk_id,
        [ItemResult(external_id=i, status=ItemStatus.NOT_FOUND) for i in range(40)],
        40,
    )
    assert (await first.fail(chunk.chunk_id, "out of disk")).ok
    resumed = (await second.lease()).chunk
    assert resumed is not None and (resumed.chunk_id, resumed.next_id) == (chunk.chunk_id, 40)


async def test_an_unreachable_coordinator_raises_a_transient_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async def no_sleep(seconds: float) -> None:
        return None

    http = httpx.AsyncClient(transport=httpx.MockTransport(refuse), base_url="http://nowhere")
    client = CoordinatorClient(http, enrollment_key="x", attempts=2, sleep=no_sleep)
    with pytest.raises(TransientError):
        await client.register("client-lonely", 4)


# --- регистрация при старте агента ----------------------------------------------------------


def agent_settings(
    tmp_path: Path, key: str = ENROLLMENT_KEY, name: str = "boot-agent"
) -> AgentSettings:
    return AgentSettings(
        worker_name=name,
        coordinator_url="http://test",
        threads=12,
        storage_path=tmp_path / "data",
        AGENT_ENROLLMENT_KEY=key,  # type: ignore[call-arg]
    )


async def wait_for_rows(api: Api, query: str, wait_s: float = 5.0) -> list[tuple[object, ...]]:
    deadline = asyncio.get_running_loop().time() + wait_s
    while True:
        rows = await sql(api, query)
        if rows or asyncio.get_running_loop().time() > deadline:
            return rows
        await asyncio.sleep(0.05)


async def test_the_agent_registers_itself_when_it_starts(api: Api, tmp_path: Path) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(serve(agent_settings(tmp_path), stop, http=api.client))
    rows = await wait_for_rows(
        api,
        "SELECT name, threads, status, version, token_hash IS NOT NULL FROM workers "
        "WHERE name = 'boot-agent'",
    )
    assert rows == [("boot-agent", 12, "online", agent_version(), True)]
    assert not task.done()  # зарегистрировался и работает дальше
    stop.set()
    await asyncio.wait_for(task, timeout=3)


async def test_an_agent_with_a_wrong_key_is_refused_and_creates_nothing(
    api: Api, tmp_path: Path
) -> None:
    settings = agent_settings(tmp_path, key="wrong-key", name="boot-intruder")
    with pytest.raises(RegistrationRefusedError) as info:
        await serve(settings, asyncio.Event(), http=api.client)
    assert "bad_enrollment_key" in str(info.value)
    assert "wrong-key" not in str(info.value)
    assert await sql(api, "SELECT count(*) FROM workers WHERE name = 'boot-intruder'") == [(0,)]


async def test_a_restarted_agent_registers_again_and_keeps_its_row(
    api: Api, tmp_path: Path
) -> None:
    for _ in range(2):
        stop = asyncio.Event()
        task = asyncio.create_task(
            serve(agent_settings(tmp_path, name="boot-restart"), stop, http=api.client)
        )
        await wait_for_rows(api, "SELECT 1 FROM workers WHERE name = 'boot-restart'")
        await asyncio.sleep(0.2)
        stop.set()
        await asyncio.wait_for(task, timeout=3)
    assert await sql(
        api, "SELECT count(*), max(threads) FROM workers WHERE name = 'boot-restart'"
    ) == [(1, 12)]

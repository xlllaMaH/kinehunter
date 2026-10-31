"""Итоговые тесты этапа 3: путь агента целиком, параллельные lease и повтор progress."""

import asyncio

import pytest
from coordinator.db.repo import chunks
from coordinator.db.session import create_engine, create_session_factory
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from sqlalchemy import text

pytestmark = pytest.mark.integration

SHA = "c" * 64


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
    """Блоки от других тестов файла не мешают: агенты видят только блоки своего теста."""
    await sql(
        api, "UPDATE range_chunks SET status = 'done', leased_by = NULL, lease_expires_at = NULL"
    )


class Agent:
    """Агент, каким его видит координатор: имя, токен и вызовы API."""

    def __init__(self, api: Api, name: str) -> None:
        self.api, self.name = api, name
        self.worker_id = 0
        self.headers: dict[str, str] = {}

    async def register(self) -> "Agent":
        response = await self.api.client.post(
            "/api/workers/register",
            json={"idempotency_key": fresh_key(), "name": self.name, "threads": 8, "version": "t"},
            headers={"X-Enrollment-Key": ENROLLMENT_KEY},
        )
        assert response.status_code == 200
        data = response.json()
        self.worker_id = data["worker_id"]
        self.headers = {"Authorization": f"Bearer {data['token']}"}
        return self

    async def call(self, action: str, key: str | None = None, **body: object):  # type: ignore[no-untyped-def]
        return await self.api.client.post(
            f"/api/workers/{self.worker_id}/{action}",
            json={"idempotency_key": key or fresh_key()} | body,
            headers=self.headers,
        )


async def make_job(api: Api, end: int, chunk_size: int, name: str = "flow") -> int:
    job_id = int(
        (
            await sql(
                api,
                "INSERT INTO jobs (name, range_start, range_end, status, chunk_size) "
                "VALUES (:n, 0, :e, 'running', :c) RETURNING id",
                n=name,
                e=end,
                c=chunk_size,
            )
        )[0][0]  # type: ignore[arg-type]
    )
    start = 0
    while start <= end:
        stop = min(start + chunk_size - 1, end)
        await sql(
            api,
            'INSERT INTO range_chunks (job_id, start, "end", next_id) VALUES (:j, :s, :e, :s)',
            j=job_id,
            s=start,
            e=stop,
        )
        start = stop + 1
    return job_id


def not_found(ids: range) -> list[dict[str, object]]:
    return [{"external_id": i, "status": "not_found", "http_status": 404} for i in ids]


# --- 3.22: register, lease, progress, complete ---------------------------------------------


async def test_the_whole_agent_path_leaves_the_right_rows_in_the_database(api: Api) -> None:
    job_id = await make_job(api, end=299, chunk_size=100)
    agent = await Agent(api, "flow-agent").register()

    beat = await agent.call("heartbeat", resources={"cpu_percent": 5.0})
    assert beat.status_code == 200 and beat.json()["commands"] == []

    done_blocks = []
    while True:
        lease = (await agent.call("lease")).json()
        if lease["chunk"] is None:
            break
        chunk = lease["chunk"]
        results = not_found(range(chunk["start"], chunk["end"] + 1))
        if chunk["start"] == 100:  # в среднем блоке нашлось видео
            results[7] = {
                "external_id": 107,
                "status": "found",
                "http_status": 200,
                "title": "Видео\x00 107",
                "page_url": "http://mock/107",
                "file_url": "http://mock/107/f.mp4",
                "size": 4096,
            }
        progress = await agent.call(
            "progress", chunk_id=chunk["chunk_id"], results=results, next_id=chunk["end"] + 1
        )
        assert progress.status_code == 200
        complete = await agent.call("complete", chunk_id=chunk["chunk_id"])
        assert complete.status_code == 200
        done_blocks.append((chunk["start"], chunk["end"]))

    assert done_blocks == [(0, 99), (100, 199), (200, 299)]
    assert lease["wait_s"] == 5.0  # блоки кончились: агента просят подождать

    assert await sql(
        api,
        "SELECT status, count(*), min(attempt), max(attempt) FROM range_chunks "
        "WHERE job_id = :j GROUP BY status",
        j=job_id,
    ) == [("done", 3, 1, 1)]
    assert await sql(
        api,
        "SELECT status, count(*) FROM items WHERE job_id = :j GROUP BY status ORDER BY status",
        j=job_id,
    ) == [("found", 1), ("not_found", 299)]
    assert await sql(
        api,
        "SELECT m.title, m.page_url, m.size FROM media_metadata m "
        "JOIN items i ON i.id = m.item_id WHERE i.job_id = :j",
        j=job_id,
    ) == [("Видео 107", "http://mock/107", 4096)]
    assert await sql(
        api,
        "SELECT operation, count(*) FROM events WHERE job_id = :j GROUP BY operation",
        j=job_id,
    ) == [("chunk.complete", 3)]
    assert await sql(api, "SELECT status FROM workers WHERE id = :i", i=agent.worker_id) == [
        ("online",)
    ]


async def test_two_agents_share_a_job_without_overlap(api: Api) -> None:
    job_id = await make_job(api, end=599, chunk_size=100)
    first = await Agent(api, "flow-share-a").register()
    second = await Agent(api, "flow-share-b").register()
    taken: dict[str, list[int]] = {first.name: [], second.name: []}

    async def work(agent: Agent) -> None:
        while True:
            chunk = (await agent.call("lease")).json()["chunk"]
            if chunk is None:
                return
            ids = range(chunk["start"], chunk["end"] + 1)
            await agent.call(
                "progress", chunk_id=chunk["chunk_id"], results=not_found(ids), next_id=ids.stop
            )
            await agent.call("complete", chunk_id=chunk["chunk_id"])
            taken[agent.name].append(chunk["start"])
            await asyncio.sleep(0)

    await asyncio.gather(work(first), work(second))
    all_starts = sorted(taken[first.name] + taken[second.name])
    assert all_starts == [0, 100, 200, 300, 400, 500]  # каждый блок выполнен ровно один раз
    assert await sql(
        api, "SELECT count(*), count(DISTINCT external_id) FROM items WHERE job_id = :j", j=job_id
    ) == [(600, 600)]


async def test_a_second_agent_finishes_the_block_the_first_one_gave_up(api: Api) -> None:
    job_id = await make_job(api, end=99, chunk_size=100)
    first = await Agent(api, "flow-quit-a").register()
    second = await Agent(api, "flow-quit-b").register()
    chunk = (await first.call("lease")).json()["chunk"]
    await first.call(
        "progress", chunk_id=chunk["chunk_id"], results=not_found(range(0, 40)), next_id=40
    )
    assert (
        await first.call("fail", chunk_id=chunk["chunk_id"], reason="out of disk")
    ).status_code == 200

    resumed = (await second.call("lease")).json()["chunk"]
    assert (resumed["chunk_id"], resumed["next_id"]) == (chunk["chunk_id"], 40)  # с того же места
    await second.call(
        "progress", chunk_id=resumed["chunk_id"], results=not_found(range(40, 100)), next_id=100
    )
    assert (await second.call("complete", chunk_id=resumed["chunk_id"])).status_code == 200
    assert await sql(
        api, "SELECT count(*) FROM items WHERE job_id = :j AND status = 'not_found'", j=job_id
    ) == [(100,)]
    assert await sql(
        api, "SELECT status, attempt, leased_by FROM range_chunks WHERE job_id = :j", j=job_id
    ) == [("done", 2, second.worker_id)]


async def test_the_download_part_of_the_path(api: Api) -> None:
    job_id = await make_job(api, end=9, chunk_size=10)
    agent = await Agent(api, "flow-download").register()
    chunk = (await agent.call("lease")).json()["chunk"]
    found = {"external_id": 3, "status": "found", "http_status": 200, "page_url": "http://m/3"}
    await agent.call(
        "progress",
        chunk_id=chunk["chunk_id"],
        results=[*not_found(range(0, 3)), found, *not_found(range(4, 10))],
        next_id=10,
    )
    item_id = (
        await sql(api, "SELECT id FROM items WHERE job_id = :j AND external_id = 3", j=job_id)
    )[0][0]
    claim = (await agent.call("downloads/claim", item_id=item_id)).json()
    assert claim["granted"] is True
    done = await agent.call(
        "downloads/done",
        download_id=claim["download_id"],
        path="0/3/video.mp4",
        size=77,
        sha256=SHA,
    )
    assert done.status_code == 200
    assert await sql(api, "SELECT status FROM items WHERE id = :i", i=item_id) == [("completed",)]
    assert await sql(
        api, "SELECT path, size, sha256 FROM files WHERE download_id = :d", d=claim["download_id"]
    ) == [("0/3/video.mp4", 77, SHA)]


# --- 3.23: 20 параллельных lease -----------------------------------------------------------


async def test_twenty_parallel_leases_over_http_never_give_a_block_twice(api: Api) -> None:
    agents = [await Agent(api, f"par-http-{i}").register() for i in range(20)]
    await make_job(api, end=14_999, chunk_size=1000)  # 15 блоков на 20 агентов
    responses = await asyncio.gather(*(agent.call("lease") for agent in agents))
    assert all(r.status_code == 200 for r in responses)
    chunk_ids = [r.json()["chunk"]["chunk_id"] for r in responses if r.json()["chunk"] is not None]
    assert len(chunk_ids) == 15  # все блоки розданы
    assert len(set(chunk_ids)) == 15  # и ни один не дважды
    waiting = [r for r in responses if r.json()["chunk"] is None]
    assert len(waiting) == 5 and all(r.json()["wait_s"] == 5.0 for r in waiting)
    owners = await sql(
        api, "SELECT count(DISTINCT leased_by), count(*) FROM range_chunks WHERE status = 'leased'"
    )
    assert owners == [(15, 15)]  # у каждого блока свой владелец


async def test_twenty_parallel_leases_in_the_repository_with_more_blocks_than_agents(
    api: Api,
) -> None:
    agents = [await Agent(api, f"par-repo-{i}").register() for i in range(20)]
    await make_job(api, end=29_999, chunk_size=1000)  # 30 блоков на 20 агентов
    engine = create_engine(api.stack.database_url)
    factory = create_session_factory(engine)

    async def take(worker_id: int) -> int | None:
        async with factory() as session, session.begin():
            chunk = await chunks.lease(session, worker_id=worker_id)
            return None if chunk is None else chunk.id

    try:
        got = await asyncio.gather(*(take(a.worker_id) for a in agents))
    finally:
        await engine.dispose()
    assert None not in got  # блоков хватает всем
    assert len(set(got)) == 20


async def test_repeated_rounds_of_parallel_leases_drain_the_queue_exactly(api: Api) -> None:
    agents = [await Agent(api, f"par-drain-{i}").register() for i in range(20)]
    await make_job(api, end=49_999, chunk_size=1000)  # 50 блоков
    seen: list[int] = []
    for _ in range(4):
        responses = await asyncio.gather(*(a.call("lease") for a in agents))
        round_ids = [r.json()["chunk"]["chunk_id"] for r in responses if r.json()["chunk"]]
        seen.extend(round_ids)
        # агенты закончили блоки: закрываем их, чтобы следующий раунд брал новые
        for agent, response in zip(agents, responses, strict=True):
            chunk = response.json()["chunk"]
            if chunk is not None:
                await agent.call(
                    "progress",
                    chunk_id=chunk["chunk_id"],
                    results=[],
                    next_id=chunk["end"] + 1,
                )
                await agent.call("complete", chunk_id=chunk["chunk_id"])
    assert len(seen) == 50 and len(set(seen)) == 50


# --- 3.24: повторный progress --------------------------------------------------------------


async def progress_state(api: Api, job_id: int, chunk_id: int) -> tuple[object, ...]:
    items = await sql(
        api,
        "SELECT count(*), max(updated_at)::text, string_agg(DISTINCT status, ',') "
        "FROM items WHERE job_id = :j",
        j=job_id,
    )
    chunk = await sql(
        api, "SELECT next_id, status, leased_by FROM range_chunks WHERE id = :i", i=chunk_id
    )
    return (*items[0], *chunk[0])


async def test_a_repeated_progress_with_the_same_key_changes_nothing(api: Api) -> None:
    job_id = await make_job(api, end=99, chunk_size=100)
    agent = await Agent(api, "again-same-key").register()
    chunk = (await agent.call("lease")).json()["chunk"]
    body = {
        "chunk_id": chunk["chunk_id"],
        "results": not_found(range(0, 60)),
        "next_id": 60,
    }
    first = await agent.call("progress", key="the-key", **body)
    state = await progress_state(api, job_id, chunk["chunk_id"])
    again = await agent.call("progress", key="the-key", **body)
    assert first.status_code == again.status_code == 200
    assert again.content == first.content
    assert again.headers["idempotent-replayed"] == "true"
    assert await progress_state(api, job_id, chunk["chunk_id"]) == state


async def test_a_repeated_progress_with_a_new_key_also_changes_nothing(api: Api) -> None:
    # агент не получил ответ и после перезапуска прислал те же данные под новым ключом
    job_id = await make_job(api, end=99, chunk_size=100)
    agent = await Agent(api, "again-new-key").register()
    chunk = (await agent.call("lease")).json()["chunk"]
    body = {
        "chunk_id": chunk["chunk_id"],
        "results": not_found(range(0, 60)),
        "next_id": 60,
    }
    await agent.call("progress", **body)
    state = await progress_state(api, job_id, chunk["chunk_id"])
    again = await agent.call("progress", **body)
    assert again.status_code == 200
    assert "idempotent-replayed" not in again.headers  # запрос выполнился заново
    assert await progress_state(api, job_id, chunk["chunk_id"]) == state  # но данные те же


async def test_a_stale_progress_resent_later_does_not_roll_anything_back(api: Api) -> None:
    job_id = await make_job(api, end=99, chunk_size=100)
    agent = await Agent(api, "again-stale").register()
    chunk = (await agent.call("lease")).json()["chunk"]
    early = {"chunk_id": chunk["chunk_id"], "results": not_found(range(0, 30)), "next_id": 30}
    late = {"chunk_id": chunk["chunk_id"], "results": not_found(range(30, 100)), "next_id": 100}
    await agent.call("progress", **early)
    await agent.call("progress", **late)
    state = await progress_state(api, job_id, chunk["chunk_id"])
    assert state[0] == 100 and state[3] == 100  # 100 элементов, next_id на конце
    await agent.call("progress", **early)  # старое сообщение пришло с опозданием
    assert await progress_state(api, job_id, chunk["chunk_id"]) == state


async def test_a_repeated_progress_does_not_roll_a_finished_item_back(api: Api) -> None:
    job_id = await make_job(api, end=99, chunk_size=100)
    agent = await Agent(api, "again-status").register()
    chunk = (await agent.call("lease")).json()["chunk"]
    found = {"external_id": 5, "status": "found", "http_status": 200, "page_url": "http://m/5"}
    await agent.call("progress", chunk_id=chunk["chunk_id"], results=[found], next_id=6)
    await sql(
        api,
        "UPDATE items SET status = 'completed' WHERE job_id = :j AND external_id = 5",
        j=job_id,
    )
    stale = {"external_id": 5, "status": "checking"}
    await agent.call("progress", chunk_id=chunk["chunk_id"], results=[stale], next_id=6)
    assert await sql(
        api, "SELECT status FROM items WHERE job_id = :j AND external_id = 5", j=job_id
    ) == [("completed",)]

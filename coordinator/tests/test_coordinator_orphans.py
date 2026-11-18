import pytest
from coordinator.db.repo import downloads
from coordinator.db.repo.downloads import ClaimOutcome, Orphan
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from shared.statuses import DownloadStatus
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

URL = "http://mock:8001/{0}/master.m3u8"


async def scalar(session: AsyncSession, sql: str, **params: object) -> object:
    return await session.scalar(text(sql), params)


async def make_job(session: AsyncSession, status: str = "running") -> int:
    return int(
        await scalar(
            session,
            "INSERT INTO jobs (name, range_start, status) VALUES ('j', 0, :s) RETURNING id",
            s=status,
        )  # type: ignore[arg-type]
    )


async def make_item(
    session: AsyncSession,
    job: int,
    external_id: int,
    status: str,
    *,
    file_url: str | None = "auto",
    poster_url: str | None = None,
    age_s: int = 0,
) -> int:
    item_id = int(
        await scalar(
            session,
            "INSERT INTO items (job_id, external_id, status, updated_at) "
            "VALUES (:j, :e, :s, clock_timestamp() - make_interval(secs => :a)) RETURNING id",
            j=job,
            e=external_id,
            s=status,
            a=age_s,
        )  # type: ignore[arg-type]
    )
    url = URL.format(external_id) if file_url == "auto" else file_url
    await session.execute(
        text(
            "INSERT INTO media_metadata (item_id, title, page_url, file_url, poster_url) "
            "VALUES (:i, :t, 'http://p', :f, :p)"
        ),
        {"i": item_id, "t": f"title {external_id}", "f": url, "p": poster_url},
    )
    return item_id


async def make_worker(session: AsyncSession, name: str) -> int:
    return int(
        await scalar(
            session, "INSERT INTO workers (name, threads) VALUES (:n, 4) RETURNING id", n=name
        )  # type: ignore[arg-type]
    )


async def pick(
    session: AsyncSession, limit: int = 10, older: float = 300, worker: int | None = None
) -> list[Orphan]:
    """Что получил бы агент `worker` (по умолчанию новый агент: задания без списка открыты всем)."""
    if worker is None:
        worker = await make_worker(
            session, f"picker-{await scalar(session, 'SELECT gen_random_uuid()')}"
        )
    return await downloads.orphans(session, worker_id=worker, limit=limit, found_older_than_s=older)


# --- что считается сиротой ------------------------------------------------------------------


async def test_a_queued_item_is_an_orphan_at_once_with_its_url_and_title(
    session: AsyncSession,
) -> None:
    job = await make_job(session)
    item = await make_item(session, job, 42, "download_queued")
    assert await pick(session) == [Orphan(item, 42, URL.format(42), "title 42")]


async def test_an_orphan_carries_the_poster_address_for_the_agent_that_picks_it_up(
    session: AsyncSession,
) -> None:
    job = await make_job(session)
    item = await make_item(
        session, job, 43, "download_queued", poster_url="http://mock:8001/posters/x/poster.jpg"
    )
    [orphan] = await pick(session)
    assert orphan.item_id == item
    assert orphan.poster_url == "http://mock:8001/posters/x/poster.jpg"


async def test_a_found_item_becomes_an_orphan_only_after_it_has_been_waiting_long(
    session: AsyncSession,
) -> None:
    job = await make_job(session)
    await make_item(session, job, 1, "found", age_s=10)  # ещё в очереди у нашедшего
    old = await make_item(session, job, 2, "found", age_s=400)
    assert [o.item_id for o in await pick(session, older=300)] == [old]


async def test_only_items_of_running_jobs_are_given_out(session: AsyncSession) -> None:
    running = await make_job(session)
    wanted = await make_item(session, running, 1, "download_queued")
    for status in ("paused", "pausing", "stopped", "stopping", "completed", "failed", "created"):
        await make_item(session, await make_job(session, status), 1, "download_queued")
    assert [o.item_id for o in await pick(session)] == [wanted]


async def test_a_job_with_an_agent_list_gives_its_orphans_only_to_listed_agents(
    session: AsyncSession,
) -> None:
    """Агент не из списка задания не получает его видео: он мог бы не скачать их (другая цель)
    и сжёг бы попытки элемента."""
    listed, stranger = await make_worker(session, "listed"), await make_worker(session, "stranger")
    restricted, open_job = await make_job(session), await make_job(session)
    await session.execute(
        text("INSERT INTO job_workers (job_id, worker_id) VALUES (:j, :w)"),
        {"j": restricted, "w": listed},
    )
    mine = await make_item(session, restricted, 1, "download_queued")
    anyones = await make_item(session, open_job, 2, "download_queued")
    assert [o.item_id for o in await pick(session, worker=listed)] == [mine, anyones]
    assert [o.item_id for o in await pick(session, worker=stranger)] == [anyones]


async def test_items_being_downloaded_or_done_or_without_a_file_are_skipped(
    session: AsyncSession,
) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    busy = await make_item(session, job, 1, "download_queued")
    done = await make_item(session, job, 2, "download_queued")
    await make_item(session, job, 3, "download_queued", file_url=None)
    free = await make_item(session, job, 4, "download_queued")
    for item, status in ((busy, "downloading"), (done, "completed")):
        await session.execute(
            text("INSERT INTO downloads (item_id, worker_id, status) VALUES (:i, :w, :s)"),
            {"i": item, "w": worker, "s": status},
        )
    assert [o.item_id for o in await pick(session)] == [free]


async def test_a_failed_attempt_does_not_hide_the_item(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    item = await make_item(session, job, 1, "download_queued")
    await session.execute(
        text("INSERT INTO downloads (item_id, worker_id, status) VALUES (:i, :w, 'failed')"),
        {"i": item, "w": worker},
    )
    assert [o.item_id for o in await pick(session)] == [item]


async def test_other_statuses_are_never_orphans(session: AsyncSession) -> None:
    job = await make_job(session)
    for ext, status in enumerate(
        ("pending", "checking", "not_found", "forbidden", "completed", "skipped", "failed"), 1
    ):
        await make_item(session, job, ext, status, age_s=10_000)
    assert await pick(session) == []


async def test_the_limit_and_the_order_are_respected(session: AsyncSession) -> None:
    job = await make_job(session)
    ids = [await make_item(session, job, ext, "download_queued") for ext in (5, 6, 7, 8)]
    assert [o.item_id for o in await pick(session, limit=3)] == ids[:3]


async def test_an_orphan_can_be_claimed_and_then_stops_being_one(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    item = await make_item(session, job, 1, "download_queued")
    claim = await downloads.claim(session, item_id=item, worker_id=worker)
    assert claim.outcome is ClaimOutcome.GRANTED
    assert await pick(session) == []


# --- лимит попыток у потерянной загрузки ----------------------------------------------------


async def lose_download(session: AsyncSession, item: int, worker: int, max_attempts: int) -> None:
    claim = await downloads.claim(session, item_id=item, worker_id=worker)
    assert claim.download_id is not None
    await session.execute(
        text("UPDATE downloads SET updated_at = clock_timestamp() - interval '10 min' WHERE id=:i"),
        {"i": claim.download_id},
    )
    await downloads.fail_stale(session, stale_for_s=60, max_attempts=max_attempts)


async def test_a_lost_download_is_retried_until_the_attempts_run_out(
    session: AsyncSession,
) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    item = await make_item(session, job, 1, "found")

    statuses = []
    for _ in range(3):
        await lose_download(session, item, worker, max_attempts=3)
        statuses.append(await scalar(session, "SELECT status FROM items WHERE id=:i", i=item))
    assert statuses == ["download_queued", "download_queued", "failed"]
    failed = await scalar(
        session, "SELECT count(*) FROM downloads WHERE status = :s", s=DownloadStatus.FAILED.value
    )
    assert failed == 3
    assert await pick(session) == []  # item стал failed: больше не раздаётся


async def test_one_attempt_is_enough_to_fail_with_max_attempts_one(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    item = await make_item(session, job, 1, "found")
    await lose_download(session, item, worker, max_attempts=1)
    assert await scalar(session, "SELECT status FROM items WHERE id=:i", i=item) == "failed"


async def test_fail_stale_refuses_a_zero_attempt_limit(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        await downloads.fail_stale(session, stale_for_s=60, max_attempts=0)


# --- HTTP-ручка -----------------------------------------------------------------------------


async def sql(api: Api, query: str, **params: object) -> list[tuple[object, ...]]:
    from coordinator.db.session import create_engine

    engine = create_engine(api.stack.database_url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(query), params)
            return [tuple(r) for r in result.all()] if result.returns_rows else []
    finally:
        await engine.dispose()


async def register(api: Api, name: str) -> tuple[int, dict[str, str]]:
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": "r", "name": name, "threads": 4},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], {"Authorization": f"Bearer {data['token']}"}


async def orphan_item(api: Api) -> int:
    job = int(
        (
            await sql(
                api,
                "INSERT INTO jobs (name, range_start, status) VALUES ('q-job', 0, 'running') "
                "RETURNING id",
            )
        )[0][0]  # type: ignore[arg-type]
    )
    item = int(
        (
            await sql(
                api,
                "INSERT INTO items (job_id, external_id, status) VALUES (:j, 77, "
                "'download_queued') RETURNING id",
                j=job,
            )
        )[0][0]  # type: ignore[arg-type]
    )
    await sql(
        api,
        "INSERT INTO media_metadata (item_id, title, page_url, file_url) "
        "VALUES (:i, 'Lost one', 'http://p', 'http://mock:8001/77/master.m3u8')",
        i=item,
    )
    return item


async def ask(api: Api, worker_id: int, headers: dict[str, str], **body: object):  # type: ignore[no-untyped-def]
    return await api.client.post(
        f"/api/workers/{worker_id}/downloads/queued",
        json={"idempotency_key": fresh_key()} | body,
        headers=headers,
    )


async def test_the_endpoint_hands_an_orphan_to_an_idle_agent(api: Api) -> None:
    await sql(api, "DELETE FROM jobs")
    worker_id, headers = await register(api, "q-worker")
    item = await orphan_item(api)
    response = await ask(api, worker_id, headers)
    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "item_id": item,
                "external_id": 77,
                "manifest_url": "http://mock:8001/77/master.m3u8",
                "title": "Lost one",
                "poster_url": None,
            }
        ]
    }


async def test_the_endpoint_passes_the_poster_address_to_the_agent(api: Api) -> None:
    await sql(api, "DELETE FROM jobs")
    worker_id, headers = await register(api, "q-poster")
    item = await orphan_item(api)
    await sql(
        api,
        "UPDATE media_metadata SET poster_url = 'http://mock:8001/posters/u/poster.jpg' "
        "WHERE item_id = :i",
        i=item,
    )
    body = (await ask(api, worker_id, headers)).json()
    assert body["items"][0]["poster_url"] == "http://mock:8001/posters/u/poster.jpg"


async def test_the_endpoint_gives_nothing_to_a_disabled_or_a_full_agent(api: Api) -> None:
    await sql(api, "DELETE FROM jobs")
    worker_id, headers = await register(api, "q-limited")
    await orphan_item(api)
    await sql(api, "UPDATE workers SET status = 'disabled' WHERE id = :i", i=worker_id)
    assert (await ask(api, worker_id, headers)).json() == {"items": []}
    await sql(
        api, "UPDATE workers SET status = 'online', disk_free = 1000 WHERE id = :i", i=worker_id
    )
    assert (await ask(api, worker_id, headers)).json() == {"items": []}
    await sql(api, "UPDATE workers SET disk_free = NULL WHERE id = :i", i=worker_id)
    assert len((await ask(api, worker_id, headers)).json()["items"]) == 1


async def test_the_endpoint_needs_the_agent_token_and_validates_the_limit(api: Api) -> None:
    worker_id, headers = await register(api, "q-auth")
    url = f"/api/workers/{worker_id}/downloads/queued"
    anonymous = await api.client.post(url, json={"idempotency_key": fresh_key()})
    assert anonymous.status_code == 401
    for bad in (0, 51, -1):
        response = await ask(api, worker_id, headers, limit=bad)
        assert response.status_code == 422, bad

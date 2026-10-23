import asyncio

import pytest
from coordinator.db.repo import downloads
from coordinator.db.repo.downloads import ClaimOutcome, DoneOutcome
from coordinator.db.session import create_engine, create_session_factory
from coordinator_stack import Stack
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SHA = "a" * 64
OTHER_SHA = "b" * 64


async def make_item(session: AsyncSession, status: str = "found") -> int:
    job_id = await session.scalar(
        text("INSERT INTO jobs (name, range_start, status) VALUES ('j', 0, 'running') RETURNING id")
    )
    item_id = await session.scalar(
        text("INSERT INTO items (job_id, external_id, status) VALUES (:j, 1, :s) RETURNING id"),
        {"j": job_id, "s": status},
    )
    assert item_id is not None
    return int(item_id)


async def make_worker(session: AsyncSession, name: str) -> int:
    worker_id = await session.scalar(
        text("INSERT INTO workers (name, threads) VALUES (:n, 4) RETURNING id"), {"n": name}
    )
    assert worker_id is not None
    return int(worker_id)


async def scalar(session: AsyncSession, sql: str, **params: object) -> object:
    return await session.scalar(text(sql), params)


async def count(session: AsyncSession, table: str, where: str = "true", **params: object) -> int:
    return int(await scalar(session, f"SELECT count(*) FROM {table} WHERE {where}", **params))  # type: ignore[arg-type]


async def item_status(session: AsyncSession, item_id: int) -> object:
    return await scalar(session, "SELECT status FROM items WHERE id = :i", i=item_id)


async def finish(
    session: AsyncSession, download_id: int, worker: int, **over: object
) -> DoneOutcome:
    args: dict[str, object] = {"path": "a/1.mp4", "size": 10, "sha256": SHA} | over
    return await downloads.done(session, download_id=download_id, worker_id=worker, **args)  # type: ignore[arg-type]


# --- claim ----------------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["found", "download_queued"])
async def test_claim_is_granted_for_a_downloadable_item(session: AsyncSession, status: str) -> None:
    item, worker = await make_item(session, status), await make_worker(session, "a")
    result = await downloads.claim(session, item_id=item, worker_id=worker)
    assert result.granted and result.outcome is ClaimOutcome.GRANTED
    assert result.download_id is not None
    assert (
        await scalar(session, "SELECT worker_id FROM downloads WHERE id = :i", i=result.download_id)
        == worker
    )
    assert (
        await scalar(session, "SELECT status FROM downloads WHERE id = :i", i=result.download_id)
        == "downloading"
    )
    assert await item_status(session, item) == "downloading"


async def test_a_second_worker_gets_busy(session: AsyncSession) -> None:
    item = await make_item(session)
    first, second = await make_worker(session, "a"), await make_worker(session, "b")
    granted = await downloads.claim(session, item_id=item, worker_id=first)
    refused = await downloads.claim(session, item_id=item, worker_id=second)
    assert refused.outcome is ClaimOutcome.BUSY and not refused.granted
    assert refused.download_id == granted.download_id
    assert await count(session, "downloads", "item_id = :i", i=item) == 1


async def test_a_repeated_claim_of_the_same_worker_returns_the_same_download(
    session: AsyncSession,
) -> None:
    item, worker = await make_item(session), await make_worker(session, "a")
    first = await downloads.claim(session, item_id=item, worker_id=worker)
    again = await downloads.claim(session, item_id=item, worker_id=worker)
    assert again.granted and again.download_id == first.download_id
    assert await count(session, "downloads", "item_id = :i", i=item) == 1


@pytest.mark.parametrize(
    "status",
    [
        "pending",
        "checking",
        "not_found",
        "forbidden",
        "rate_limited",
        "failed",
        "cancelled",
        "skipped",
    ],
)
async def test_an_item_without_a_file_is_not_downloadable(
    session: AsyncSession, status: str
) -> None:
    item, worker = await make_item(session, status), await make_worker(session, "a")
    result = await downloads.claim(session, item_id=item, worker_id=worker)
    assert result.outcome is ClaimOutcome.NOT_DOWNLOADABLE
    assert await count(session, "downloads") == 0
    assert await item_status(session, item) == status


async def test_an_unknown_item(session: AsyncSession) -> None:
    worker = await make_worker(session, "a")
    result = await downloads.claim(session, item_id=987654321, worker_id=worker)
    assert result.outcome is ClaimOutcome.UNKNOWN_ITEM


async def test_a_completed_item_is_not_downloaded_again(session: AsyncSession) -> None:
    item = await make_item(session)
    first, second = await make_worker(session, "a"), await make_worker(session, "b")
    claim = await downloads.claim(session, item_id=item, worker_id=first)
    assert claim.download_id is not None
    await finish(session, claim.download_id, first)
    for worker in (first, second):
        again = await downloads.claim(session, item_id=item, worker_id=worker)
        assert again.outcome is ClaimOutcome.ALREADY_COMPLETED
    assert await count(session, "downloads", "item_id = :i", i=item) == 1


async def test_a_completed_download_blocks_claim_even_if_the_item_was_rolled_back(
    session: AsyncSession,
) -> None:
    item, worker = await make_item(session), await make_worker(session, "a")
    claim = await downloads.claim(session, item_id=item, worker_id=worker)
    assert claim.download_id is not None
    await finish(session, claim.download_id, worker)
    await session.execute(
        text("UPDATE items SET status = 'download_queued' WHERE id = :i"), {"i": item}
    )
    again = await downloads.claim(session, item_id=item, worker_id=worker)
    assert again.outcome is ClaimOutcome.ALREADY_COMPLETED


async def test_after_the_reaper_fails_a_download_another_worker_can_take_it(
    session: AsyncSession,
) -> None:
    item = await make_item(session)
    lost, rescuer = await make_worker(session, "lost"), await make_worker(session, "rescuer")
    old = await downloads.claim(session, item_id=item, worker_id=lost)
    assert (
        await downloads.claim(session, item_id=item, worker_id=rescuer)
    ).outcome is ClaimOutcome.BUSY
    # так делает reaper: загрузка пропавшего агента failed, элемент снова в очереди
    await session.execute(
        text("UPDATE downloads SET status = 'failed' WHERE id = :i"), {"i": old.download_id}
    )
    await session.execute(
        text("UPDATE items SET status = 'download_queued' WHERE id = :i"), {"i": item}
    )
    new = await downloads.claim(session, item_id=item, worker_id=rescuer)
    assert new.granted and new.download_id != old.download_id
    assert await count(session, "downloads", "item_id = :i", i=item) == 2  # история попыток


async def test_a_failed_attempt_with_the_item_still_downloading_can_be_retaken(
    session: AsyncSession,
) -> None:
    item = await make_item(session)
    lost, rescuer = await make_worker(session, "lost"), await make_worker(session, "rescuer")
    old = await downloads.claim(session, item_id=item, worker_id=lost)
    await session.execute(
        text("UPDATE downloads SET status = 'failed' WHERE id = :i"), {"i": old.download_id}
    )
    assert await item_status(session, item) == "downloading"
    assert (await downloads.claim(session, item_id=item, worker_id=rescuer)).granted


async def test_ten_workers_claiming_at_once_give_exactly_one_download(migrated: Stack) -> None:
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    async with factory() as db, db.begin():
        item = await make_item(db)
        workers = [await make_worker(db, f"dl-{i}") for i in range(10)]

    async def claim(worker: int) -> ClaimOutcome:
        async with factory() as db, db.begin():
            return (await downloads.claim(db, item_id=item, worker_id=worker)).outcome

    try:
        outcomes = await asyncio.gather(*(claim(w) for w in workers))
        assert outcomes.count(ClaimOutcome.GRANTED) == 1
        assert outcomes.count(ClaimOutcome.BUSY) == 9
        async with factory() as db:
            assert await count(db, "downloads", "item_id = :i", i=item) == 1
    finally:
        async with factory() as db, db.begin():
            await db.execute(text("DELETE FROM jobs WHERE name = 'j'"))
            await db.execute(text("DELETE FROM workers WHERE name LIKE 'dl-%'"))
        await engine.dispose()


# --- done -----------------------------------------------------------------------------------


async def test_done_stores_the_file_and_completes_the_item(session: AsyncSession) -> None:
    item, worker = await make_item(session), await make_worker(session, "a")
    claim = await downloads.claim(session, item_id=item, worker_id=worker)
    assert claim.download_id is not None
    assert await finish(session, claim.download_id, worker, size=1234) is DoneOutcome.COMPLETED
    state = (
        await session.execute(
            text("SELECT status, bytes_done FROM downloads WHERE id = :i"), {"i": claim.download_id}
        )
    ).one()
    assert (state.status, state.bytes_done) == ("completed", 1234)
    file = (
        await session.execute(
            text("SELECT worker_id, path, size, sha256 FROM files WHERE download_id = :i"),
            {"i": claim.download_id},
        )
    ).one()
    assert (file.worker_id, file.path, file.size, file.sha256) == (worker, "a/1.mp4", 1234, SHA)
    assert await item_status(session, item) == "completed"


async def test_a_repeated_done_with_the_same_file_changes_nothing(session: AsyncSession) -> None:
    item, worker = await make_item(session), await make_worker(session, "a")
    claim = await downloads.claim(session, item_id=item, worker_id=worker)
    assert claim.download_id is not None
    await finish(session, claim.download_id, worker)
    assert await finish(session, claim.download_id, worker) is DoneOutcome.ALREADY_COMPLETED
    assert await count(session, "files", "download_id = :i", i=claim.download_id) == 1


@pytest.mark.parametrize("override", [{"sha256": OTHER_SHA}, {"size": 11}, {"path": "other.mp4"}])
async def test_a_repeated_done_with_a_different_file_is_a_conflict(
    session: AsyncSession, override: dict[str, object]
) -> None:
    item, worker = await make_item(session), await make_worker(session, "a")
    claim = await downloads.claim(session, item_id=item, worker_id=worker)
    assert claim.download_id is not None
    await finish(session, claim.download_id, worker)
    assert await finish(session, claim.download_id, worker, **override) is DoneOutcome.CONFLICT
    assert await count(session, "files", "download_id = :i", i=claim.download_id) == 1


async def test_done_from_another_worker_is_refused(session: AsyncSession) -> None:
    item = await make_item(session)
    owner, intruder = await make_worker(session, "owner"), await make_worker(session, "intruder")
    claim = await downloads.claim(session, item_id=item, worker_id=owner)
    assert claim.download_id is not None
    assert await finish(session, claim.download_id, intruder) is DoneOutcome.NOT_OWNER
    assert await count(session, "files") == 0
    assert await item_status(session, item) == "downloading"


async def test_done_for_an_unknown_download(session: AsyncSession) -> None:
    worker = await make_worker(session, "a")
    assert await finish(session, 987654321, worker) is DoneOutcome.NOT_FOUND


async def test_done_after_the_reaper_failed_the_download_is_refused(session: AsyncSession) -> None:
    item, worker = await make_item(session), await make_worker(session, "a")
    claim = await downloads.claim(session, item_id=item, worker_id=worker)
    assert claim.download_id is not None
    await session.execute(
        text("UPDATE downloads SET status = 'failed' WHERE id = :i"), {"i": claim.download_id}
    )
    assert await finish(session, claim.download_id, worker) is DoneOutcome.NOT_ACTIVE
    assert await count(session, "files") == 0


async def test_the_old_owner_cannot_finish_after_a_takeover(session: AsyncSession) -> None:
    item = await make_item(session)
    old, new = await make_worker(session, "old"), await make_worker(session, "new")
    stale = await downloads.claim(session, item_id=item, worker_id=old)
    assert stale.download_id is not None
    await session.execute(
        text("UPDATE downloads SET status = 'failed' WHERE id = :i"), {"i": stale.download_id}
    )
    taken = await downloads.claim(session, item_id=item, worker_id=new)
    assert taken.download_id is not None
    assert await finish(session, stale.download_id, old) is DoneOutcome.NOT_ACTIVE
    assert await finish(session, taken.download_id, new) is DoneOutcome.COMPLETED
    assert await count(session, "files") == 1

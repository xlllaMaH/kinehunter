import asyncio

import pytest
from coordinator.db.models import Item, MediaMetadata
from coordinator.db.repo import items
from coordinator.db.repo.items import UpsertStats
from coordinator.db.session import create_engine, create_session_factory
from coordinator_stack import Stack
from mock.domain.catalog import TRICKY_TITLES
from shared.protocol import ItemResult
from shared.statuses import ItemStatus
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

S = ItemStatus


def result(external_id: int, status: ItemStatus, **fields: object) -> ItemResult:
    return ItemResult(external_id=external_id, status=status, **fields)  # type: ignore[arg-type]


async def make_job(session: AsyncSession) -> int:
    job_id = await session.scalar(
        text("INSERT INTO jobs (name, range_start, status) VALUES ('j', 0, 'running') RETURNING id")
    )
    assert job_id is not None
    return int(job_id)


async def item(session: AsyncSession, job_id: int, external_id: int) -> Item:
    session.expire_all()
    found = await session.scalar(
        select(Item).where(Item.job_id == job_id, Item.external_id == external_id)
    )
    assert found is not None
    return found


async def test_new_results_create_items(session: AsyncSession) -> None:
    job = await make_job(session)
    stats = await items.upsert_many(
        session,
        job,
        [
            result(1, S.NOT_FOUND, http_status=404),
            result(2, S.FOUND, http_status=200),
            result(3, S.FORBIDDEN, http_status=403, error="403 Forbidden"),
        ],
    )
    assert stats == UpsertStats(inserted=3, updated=0, ignored=0)
    one = await item(session, job, 1)
    assert (one.status, one.http_status, one.error) == (S.NOT_FOUND, 404, None)
    three = await item(session, job, 3)
    assert (three.status, three.http_status, three.error) == (S.FORBIDDEN, 403, "403 Forbidden")


async def test_repeating_the_same_batch_changes_nothing(session: AsyncSession) -> None:
    job = await make_job(session)
    batch = [result(1, S.NOT_FOUND, http_status=404), result(2, S.FOUND, http_status=200)]
    await items.upsert_many(session, job, batch)
    before = (await item(session, job, 1)).updated_at
    assert await items.upsert_many(session, job, batch) == UpsertStats(0, 0, 2)
    assert (await item(session, job, 1)).updated_at == before
    count = await session.scalar(select(func.count()).select_from(Item).where(Item.job_id == job))
    assert count == 2


async def test_a_more_mature_status_replaces_the_stored_one(session: AsyncSession) -> None:
    job = await make_job(session)
    await items.upsert_many(session, job, [result(1, S.RATE_LIMITED, http_status=429)])
    stats = await items.upsert_many(session, job, [result(1, S.NOT_FOUND, http_status=404)])
    assert stats == UpsertStats(0, 1, 0)
    stored = await item(session, job, 1)
    assert (stored.status, stored.http_status) == (S.NOT_FOUND, 404)


async def test_the_status_never_rolls_back(session: AsyncSession) -> None:
    job = await make_job(session)
    await items.upsert_many(session, job, [result(1, S.FOUND, http_status=200)])
    await session.execute(text("UPDATE items SET status = 'completed' WHERE external_id = 1"))
    for stale in (S.CHECKING, S.RATE_LIMITED, S.RETRY_WAIT, S.FOUND, S.NOT_FOUND, S.PENDING):
        assert await items.upsert_many(session, job, [result(1, stale)]) == UpsertStats(0, 0, 1)
    assert (await item(session, job, 1)).status is S.COMPLETED


async def test_a_late_stale_result_does_not_overwrite_data(session: AsyncSession) -> None:
    job = await make_job(session)
    await items.upsert_many(session, job, [result(1, S.NOT_FOUND, http_status=404)])
    await items.upsert_many(session, job, [result(1, S.RATE_LIMITED, http_status=429, error="x")])
    stored = await item(session, job, 1)
    assert (stored.status, stored.http_status, stored.error) == (S.NOT_FOUND, 404, None)


async def test_a_retry_that_finds_the_page_fixes_a_failed_item(session: AsyncSession) -> None:
    job = await make_job(session)
    await items.upsert_many(session, job, [result(1, S.FAILED, error="timeout")])
    await items.upsert_many(session, job, [result(1, S.NOT_FOUND, http_status=404)])
    stored = await item(session, job, 1)
    assert (stored.status, stored.error) == (S.NOT_FOUND, None)  # старая ошибка не остаётся


async def test_results_of_a_cancelled_item_are_ignored(session: AsyncSession) -> None:
    job = await make_job(session)
    await items.upsert_many(session, job, [result(1, S.CANCELLED)])
    assert await items.upsert_many(session, job, [result(1, S.CHECKING)]) == UpsertStats(0, 0, 1)
    assert (await item(session, job, 1)).status is S.CANCELLED


async def test_same_maturity_with_a_different_status_keeps_the_first(session: AsyncSession) -> None:
    job = await make_job(session)
    await items.upsert_many(session, job, [result(1, S.NOT_FOUND, http_status=404)])
    assert await items.upsert_many(session, job, [result(1, S.FOUND)]) == UpsertStats(0, 0, 1)
    assert (await item(session, job, 1)).status is S.NOT_FOUND


async def test_duplicates_inside_one_batch_do_not_break_the_upsert(session: AsyncSession) -> None:
    job = await make_job(session)
    batch = [result(1, S.CHECKING), result(1, S.NOT_FOUND, http_status=404), result(1, S.CHECKING)]
    stats = await items.upsert_many(session, job, batch)
    assert stats == UpsertStats(inserted=1, updated=0, ignored=0)
    assert (await item(session, job, 1)).status is S.NOT_FOUND  # зрелейший, а не последний


async def test_an_empty_batch_is_a_no_op(session: AsyncSession) -> None:
    job = await make_job(session)
    assert await items.upsert_many(session, job, []) == UpsertStats(0, 0, 0)


async def test_the_same_id_in_another_job_is_a_different_item(session: AsyncSession) -> None:
    first, second = await make_job(session), await make_job(session)
    await items.upsert_many(session, first, [result(1, S.NOT_FOUND)])
    assert await items.upsert_many(session, second, [result(1, S.FOUND)]) == UpsertStats(1, 0, 0)


async def test_metadata_is_stored_for_found_pages(session: AsyncSession) -> None:
    job = await make_job(session)
    await items.upsert_many(
        session,
        job,
        [
            result(
                7,
                S.FOUND,
                http_status=200,
                title="Урок 1",
                page_url="http://mock/7",
                file_url="http://mock/7/file.mp4",
                mime="video/mp4",
                size=123,
            ),
            result(8, S.NOT_FOUND, http_status=404),
        ],
    )
    meta = await session.scalars(select(MediaMetadata))
    rows = {m.page_url: m for m in meta.all() if m.page_url.startswith("http://mock/7")}
    only = rows["http://mock/7"]
    assert (only.title, only.file_url, only.mime, only.size) == (
        "Урок 1",
        "http://mock/7/file.mp4",
        "video/mp4",
        123,
    )
    item_id = (await item(session, job, 8)).id
    assert (
        await session.scalar(select(MediaMetadata).where(MediaMetadata.item_id == item_id)) is None
    )


async def test_every_tricky_mock_title_reaches_postgres(session: AsyncSession) -> None:
    job = await make_job(session)
    batch = [
        result(i, S.FOUND, title=title, page_url=f"http://mock/{i}")
        for i, title in enumerate(TRICKY_TITLES)
    ]
    assert (await items.upsert_many(session, job, batch)).inserted == len(TRICKY_TITLES)
    stored = await session.scalar(
        select(func.count())
        .select_from(MediaMetadata)
        .join(Item, Item.id == MediaMetadata.item_id)
        .where(Item.job_id == job)
    )
    assert stored == len(TRICKY_TITLES)


async def test_a_new_result_does_not_wipe_known_metadata(session: AsyncSession) -> None:
    job = await make_job(session)
    await items.upsert_many(
        session,
        job,
        [
            result(
                1, S.FOUND, title="Название", page_url="http://mock/1", file_url="http://f", size=5
            )
        ],
    )
    await items.upsert_many(session, job, [result(1, S.DOWNLOAD_QUEUED, page_url="http://mock/1")])
    stored = await session.scalar(
        select(MediaMetadata).join(Item).where(Item.job_id == job, Item.external_id == 1)
    )
    assert stored is not None
    assert (stored.title, stored.file_url, stored.size) == ("Название", "http://f", 5)


async def test_a_stale_result_does_not_touch_metadata(session: AsyncSession) -> None:
    job = await make_job(session)
    await items.upsert_many(
        session, job, [result(1, S.DOWNLOAD_QUEUED, title="Верное", page_url="http://mock/1")]
    )
    await items.upsert_many(
        session, job, [result(1, S.FOUND, title="Устаревшее", page_url="http://mock/other")]
    )
    stored = await session.scalar(
        select(MediaMetadata).join(Item).where(Item.job_id == job, Item.external_id == 1)
    )
    assert stored is not None and (stored.title, stored.page_url) == ("Верное", "http://mock/1")


async def test_a_big_batch_passes_the_parameter_limit(session: AsyncSession) -> None:
    job = await make_job(session)
    batch = [result(i, S.NOT_FOUND, http_status=404) for i in range(7000)]
    assert (await items.upsert_many(session, job, batch)).inserted == 7000


async def test_concurrent_writers_of_the_same_ids_keep_the_most_mature(migrated: Stack) -> None:
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    async with factory() as db, db.begin():
        job = await make_job(db)
    ids = range(200)

    async def write(status: ItemStatus) -> None:
        async with factory() as db, db.begin():
            await items.upsert_many(db, job, [result(i, status) for i in ids])

    try:
        await asyncio.gather(
            write(S.CHECKING), write(S.RATE_LIMITED), write(S.NOT_FOUND), write(S.RETRY_WAIT)
        )
        async with factory() as db:
            statuses = (await db.scalars(select(Item.status).where(Item.job_id == job))).all()
        assert len(statuses) == 200
        assert set(statuses) == {S.NOT_FOUND}  # зрелейший выигрывает при любом порядке
    finally:
        async with factory() as db, db.begin():
            await db.execute(text("DELETE FROM jobs WHERE id = :i"), {"i": job})
        await engine.dispose()

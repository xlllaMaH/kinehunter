import asyncio

import pytest
from coordinator.background.reaper import REAPER_LOCK_ID, ReapResult, reap
from coordinator.config import Settings
from coordinator.db.repo import chunks, downloads, items, workers
from coordinator.db.repo.chunks import Reclaimed
from coordinator.db.repo.downloads import ClaimOutcome, DoneOutcome
from coordinator.db.session import create_engine, create_session_factory
from coordinator.domain.chunking import ChunkSpec
from coordinator_stack import Stack
from shared.statuses import ChunkStatus, DownloadStatus, ItemStatus, WorkerStatus
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SHA = "a" * 64


def settings(**over: object) -> Settings:
    base = {"database_url": "postgresql+asyncpg://u:p@h/d", "heartbeat_interval_s": 5.0}
    return Settings(_env_file=None, **(base | over))  # type: ignore[arg-type, call-arg]


async def scalar(session: AsyncSession, sql: str, **params: object) -> object:
    return await session.scalar(text(sql), params)


async def make_job(session: AsyncSession, status: str = "running") -> int:
    return int(
        await scalar(
            session,
            "INSERT INTO jobs (name, range_start, range_end, status) "
            "VALUES ('j', 0, 9999, :s) RETURNING id",
            s=status,
        )  # type: ignore[arg-type]
    )


async def make_worker(session: AsyncSession, name: str, status: str = "online") -> int:
    return int(
        await scalar(
            session,
            "INSERT INTO workers (name, threads, status) VALUES (:n, 4, :s) RETURNING id",
            n=name,
            s=status,
        )  # type: ignore[arg-type]
    )


async def silent_for(session: AsyncSession, worker_id: int, seconds: int) -> None:
    await session.execute(
        text(
            "UPDATE workers SET last_heartbeat = clock_timestamp() - make_interval(secs => :s) "
            "WHERE id = :i"
        ),
        {"s": seconds, "i": worker_id},
    )


async def leased_chunk(
    session: AsyncSession, job: int, worker: int, start: int = 0, expired: bool = True
) -> int:
    await chunks.create_many(session, job, [ChunkSpec(start, start + 999)])
    chunk = await chunks.lease(session, worker_id=worker)
    assert chunk is not None
    if expired:
        await session.execute(
            text(
                "UPDATE range_chunks SET lease_expires_at = clock_timestamp() - interval '1 s' "
                "WHERE id = :i"
            ),
            {"i": chunk.id},
        )
    return chunk.id


async def chunk_row(session: AsyncSession, chunk_id: int) -> tuple[object, ...]:
    row = (
        await session.execute(
            text(
                "SELECT status, leased_by, lease_expires_at, next_id, attempt "
                "FROM range_chunks WHERE id = :i"
            ),
            {"i": chunk_id},
        )
    ).one()
    return tuple(row)


# --- агенты без heartbeat -------------------------------------------------------------------


async def test_a_silent_agent_goes_offline_and_a_fresh_one_stays(session: AsyncSession) -> None:
    quiet, fresh = await make_worker(session, "quiet"), await make_worker(session, "fresh")
    await silent_for(session, quiet, 11)
    await silent_for(session, fresh, 3)
    gone = await workers.mark_silent_offline(session, silent_for_s=10)
    assert gone == [(quiet, "quiet")]
    assert await scalar(session, "SELECT status FROM workers WHERE id=:i", i=quiet) == "offline"
    assert await scalar(session, "SELECT status FROM workers WHERE id=:i", i=fresh) == "online"


async def test_disabled_offline_and_never_seen_agents_are_left_alone(session: AsyncSession) -> None:
    disabled = await make_worker(session, "disabled", "disabled")
    offline = await make_worker(session, "offline", "offline")
    never = await make_worker(session, "never")  # last_heartbeat пуст: ещё не присылал
    await silent_for(session, disabled, 999)
    await silent_for(session, offline, 999)
    assert await workers.mark_silent_offline(session, silent_for_s=10) == []
    statuses = {
        row[0]: row[1]
        for row in (await session.execute(text("SELECT id, status FROM workers"))).all()
    }
    assert statuses[disabled] == "disabled"
    assert statuses[offline] == "offline"
    assert statuses[never] == "online"


async def test_a_silent_agent_comes_back_online_with_its_next_heartbeat(
    session: AsyncSession,
) -> None:
    worker = await make_worker(session, "w")
    await silent_for(session, worker, 60)
    await workers.mark_silent_offline(session, silent_for_s=10)
    assert await workers.touch_heartbeat(session, worker) is WorkerStatus.ONLINE


# --- блоки с истёкшей арендой ---------------------------------------------------------------


async def test_an_expired_block_goes_back_to_pending_and_keeps_its_progress(
    session: AsyncSession,
) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    chunk_id = await leased_chunk(session, job, worker)
    await chunks.renew(session, chunk_id=chunk_id, worker_id=worker, next_id=400)
    await session.execute(
        text("UPDATE range_chunks SET lease_expires_at = clock_timestamp() - interval '1 s'")
    )

    reclaimed = await chunks.reclaim_expired(session, max_attempts=3)
    assert reclaimed == [Reclaimed(chunk_id, job, 0, 999, worker, failed=False)]
    status, leased_by, expires, next_id, attempt = await chunk_row(session, chunk_id)
    assert (status, leased_by, expires) == (ChunkStatus.PENDING.value, None, None)
    assert (next_id, attempt) == (400, 1)  # продолжат с 400, попытка прежняя


async def test_the_reclaimed_block_goes_to_another_agent_from_the_saved_place(
    session: AsyncSession,
) -> None:
    job = await make_job(session)
    first, second = await make_worker(session, "a"), await make_worker(session, "b")
    chunk_id = await leased_chunk(session, job, first)
    await chunks.renew(session, chunk_id=chunk_id, worker_id=first, next_id=250)
    await session.execute(
        text("UPDATE range_chunks SET lease_expires_at = clock_timestamp() - interval '1 s'")
    )
    await chunks.reclaim_expired(session, max_attempts=3)
    taken = await chunks.lease(session, worker_id=second)
    assert taken is not None
    assert (taken.id, taken.leased_by, taken.next_id, taken.attempt) == (chunk_id, second, 250, 2)


async def test_blocks_with_a_live_lease_and_other_statuses_are_not_touched(
    session: AsyncSession,
) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    alive = await leased_chunk(session, job, worker, 0, expired=False)
    await chunks.create_many(session, job, [ChunkSpec(1000, 1999)])
    assert await chunks.reclaim_expired(session, max_attempts=3) == []
    assert (await chunk_row(session, alive))[0] == ChunkStatus.LEASED.value


async def test_a_block_that_used_up_its_attempts_becomes_failed(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    chunk_id = await leased_chunk(session, job, worker)
    await session.execute(text("UPDATE range_chunks SET attempt = 3"))
    reclaimed = await chunks.reclaim_expired(session, max_attempts=3)
    assert [(r.chunk_id, r.failed, r.worker_id) for r in reclaimed] == [(chunk_id, True, worker)]
    status, leased_by, expires, _, _ = await chunk_row(session, chunk_id)
    assert (status, expires) == (ChunkStatus.FAILED.value, None)
    assert leased_by == worker  # кто держал, остаётся видно


async def test_a_block_of_a_stopped_job_is_returned_too(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    chunk_id = await leased_chunk(session, job, worker)
    await session.execute(text("UPDATE jobs SET status = 'stopping'"))
    assert [r.chunk_id for r in await chunks.reclaim_expired(session, max_attempts=3)] == [chunk_id]


async def test_a_block_being_renewed_right_now_is_skipped(migrated: Stack) -> None:
    """Агент, продлевающий аренду в этот момент, держит строку: reaper её не отбирает."""
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    try:
        async with factory() as setup, setup.begin():
            job, worker = await make_job(setup), await make_worker(setup, "w-lock")
            chunk_id = await leased_chunk(setup, job, worker)
        async with factory() as agent, agent.begin():
            await agent.execute(
                text("SELECT id FROM range_chunks WHERE id = :i FOR UPDATE"), {"i": chunk_id}
            )
            async with factory() as reaper, reaper.begin():
                assert await chunks.reclaim_expired(reaper, max_attempts=3) == []
        async with factory() as check, check.begin():
            assert (await chunk_row(check, chunk_id))[0] == ChunkStatus.LEASED.value
            await check.execute(text("DELETE FROM jobs WHERE id = :i"), {"i": job})
            await check.execute(text("DELETE FROM workers WHERE id = :i"), {"i": worker})
    finally:
        await engine.dispose()


# --- застрявшие проверки --------------------------------------------------------------------


async def add_item(session: AsyncSession, job: int, external_id: int, status: str) -> None:
    await session.execute(
        text("INSERT INTO items (job_id, external_id, status) VALUES (:j, :e, :s)"),
        {"j": job, "e": external_id, "s": status},
    )


async def item_status(session: AsyncSession, job: int, external_id: int) -> object:
    return await scalar(
        session,
        "SELECT status FROM items WHERE job_id = :j AND external_id = :e",
        j=job,
        e=external_id,
    )


async def test_checking_items_of_the_block_go_back_to_pending_and_results_stay(
    session: AsyncSession,
) -> None:
    job, other = await make_job(session), await make_job(session)
    for ext, status in ((1, "checking"), (2, "found"), (3, "not_found"), (5000, "checking")):
        await add_item(session, job, ext, status)
    await add_item(session, other, 1, "checking")  # чужое задание

    count = await items.reset_checking(session, job_id=job, start=0, end=999, to=ItemStatus.PENDING)
    assert count == 1
    assert await item_status(session, job, 1) == "pending"
    assert await item_status(session, job, 2) == "found"
    assert await item_status(session, job, 3) == "not_found"
    assert await item_status(session, job, 5000) == "checking"  # вне блока
    assert await item_status(session, other, 1) == "checking"


async def test_checking_items_of_a_failed_block_become_failed(session: AsyncSession) -> None:
    job = await make_job(session)
    await add_item(session, job, 7, "checking")
    await items.reset_checking(session, job_id=job, start=0, end=999, to=ItemStatus.FAILED)
    assert await item_status(session, job, 7) == "failed"


async def test_reset_checking_refuses_other_targets(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="pending or to failed"):
        await items.reset_checking(session, job_id=1, start=0, end=1, to=ItemStatus.FOUND)


# --- потерянные загрузки --------------------------------------------------------------------


async def make_item(session: AsyncSession, status: str = "found") -> int:
    job = await make_job(session)
    return int(
        await scalar(
            session,
            "INSERT INTO items (job_id, external_id, status) VALUES (:j, 1, :s) RETURNING id",
            j=job,
            s=status,
        )  # type: ignore[arg-type]
    )


async def age_download(session: AsyncSession, download_id: int, seconds: int) -> None:
    await session.execute(
        text(
            "UPDATE downloads SET updated_at = clock_timestamp() - make_interval(secs => :s) "
            "WHERE id = :i"
        ),
        {"s": seconds, "i": download_id},
    )


async def test_a_download_that_nobody_reports_becomes_failed_and_the_item_is_requeued(
    session: AsyncSession,
) -> None:
    item, worker = await make_item(session), await make_worker(session, "w")
    granted = await downloads.claim(session, item_id=item, worker_id=worker)
    assert granted.download_id is not None
    await age_download(session, granted.download_id, 120)

    lost = await downloads.fail_stale(session, stale_for_s=60, max_attempts=3)
    assert lost == [(granted.download_id, item, worker)]
    assert await scalar(session, "SELECT status FROM downloads") == DownloadStatus.FAILED.value
    assert (
        await scalar(session, "SELECT status FROM items WHERE id=:i", i=item) == "download_queued"
    )


async def test_a_fresh_download_is_not_touched(session: AsyncSession) -> None:
    item, worker = await make_item(session), await make_worker(session, "w")
    await downloads.claim(session, item_id=item, worker_id=worker)
    assert await downloads.fail_stale(session, stale_for_s=60, max_attempts=3) == []
    assert await scalar(session, "SELECT status FROM downloads") == "downloading"


async def test_a_heartbeat_report_keeps_a_download_alive_and_records_progress(
    session: AsyncSession,
) -> None:
    item, worker = await make_item(session), await make_worker(session, "w")
    granted = await downloads.claim(session, item_id=item, worker_id=worker)
    assert granted.download_id is not None
    await age_download(session, granted.download_id, 120)

    assert await downloads.touch_active(session, worker_id=worker, reported=[(item, 5000)]) == 1
    assert await downloads.fail_stale(session, stale_for_s=60, max_attempts=3) == []
    assert await scalar(session, "SELECT bytes_done FROM downloads") == 5000
    # прогресс не откатывается назад, даже если пришёл меньший (запоздавший) отчёт
    await downloads.touch_active(session, worker_id=worker, reported=[(item, 100)])
    assert await scalar(session, "SELECT bytes_done FROM downloads") == 5000


async def test_a_report_from_another_agent_or_for_a_finished_download_changes_nothing(
    session: AsyncSession,
) -> None:
    item = await make_item(session)
    owner, other = await make_worker(session, "owner"), await make_worker(session, "other")
    granted = await downloads.claim(session, item_id=item, worker_id=owner)
    assert granted.download_id is not None
    await age_download(session, granted.download_id, 120)
    assert await downloads.touch_active(session, worker_id=other, reported=[(item, 1)]) == 0
    assert await downloads.touch_active(session, worker_id=owner, reported=[(999_999, 1)]) == 0
    assert len(await downloads.fail_stale(session, stale_for_s=60, max_attempts=3)) == 1
    assert await downloads.touch_active(session, worker_id=owner, reported=[(item, 1)]) == 0


async def test_after_a_lost_download_another_agent_can_take_the_file(
    session: AsyncSession,
) -> None:
    item = await make_item(session)
    old, new = await make_worker(session, "old"), await make_worker(session, "new")
    first = await downloads.claim(session, item_id=item, worker_id=old)
    assert first.download_id is not None
    await age_download(session, first.download_id, 120)
    await downloads.fail_stale(session, stale_for_s=60, max_attempts=3)

    second = await downloads.claim(session, item_id=item, worker_id=new)
    assert second.outcome is ClaimOutcome.GRANTED
    assert second.download_id != first.download_id
    # опоздавший старый агент получает отказ, а не портит новую загрузку
    late = await downloads.done(
        session, download_id=first.download_id, worker_id=old, path="p", size=1, sha256=SHA
    )
    assert late is DoneOutcome.NOT_ACTIVE


# --- целый проход ---------------------------------------------------------------------------


async def test_one_pass_does_everything_and_writes_events(session: AsyncSession) -> None:
    job = await make_job(session)
    dead, alive = await make_worker(session, "dead"), await make_worker(session, "alive")
    await silent_for(session, dead, 60)
    await silent_for(session, alive, 1)
    chunk_id = await leased_chunk(session, job, dead)
    await add_item(session, job, 5, "checking")
    item = await make_item(session)
    granted = await downloads.claim(session, item_id=item, worker_id=dead)
    assert granted.download_id is not None
    await age_download(session, granted.download_id, 120)

    result = await reap(session, settings())
    assert result == ReapResult(
        workers_offline=["dead"],
        chunks_returned=1,
        chunks_failed=0,
        items_reset=1,
        downloads_failed=1,
    )
    assert not result.idle
    assert (await chunk_row(session, chunk_id))[0] == ChunkStatus.PENDING.value
    assert await item_status(session, job, 5) == "pending"
    operations = {
        row[0] for row in (await session.execute(text("SELECT operation FROM events"))).all()
    }
    assert operations == {"worker_offline", "chunk_reclaimed", "download_lost"}
    # второй проход ничего не находит
    assert (await reap(session, settings())).idle


async def test_an_empty_pass_is_idle_and_quiet(session: AsyncSession) -> None:
    assert (await reap(session, settings())).idle
    assert await scalar(session, "SELECT count(*) FROM events") == 0


async def test_a_failed_block_is_reported_as_failed_with_its_items(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    await leased_chunk(session, job, worker)
    await add_item(session, job, 3, "checking")
    await session.execute(text("UPDATE range_chunks SET attempt = 3"))
    result = await reap(session, settings(chunk_max_attempts=3))
    assert (result.chunks_returned, result.chunks_failed, result.items_reset) == (0, 1, 1)
    assert await item_status(session, job, 3) == "failed"
    assert (
        await scalar(session, "SELECT level FROM events WHERE operation = 'chunk_failed'")
        == "error"
    )


async def test_the_offline_threshold_follows_the_settings(session: AsyncSession) -> None:
    worker = await make_worker(session, "w")
    await silent_for(session, worker, 12)
    assert settings(worker_offline_after_missed=2).worker_offline_after_s == 10
    # 12 секунд тишины: при трёх пропусках по 5 секунд (15 с) агент ещё online
    assert (await reap(session, settings(worker_offline_after_missed=3))).idle
    assert (await reap(session, settings(worker_offline_after_missed=2))).workers_offline == ["w"]


async def test_only_one_reaper_works_at_a_time(migrated: Stack) -> None:
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    try:
        async with factory() as holder, holder.begin():
            await holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": REAPER_LOCK_ID})
            async with factory() as second, second.begin():
                assert (await reap(second, settings())).idle  # заняли: проход пропущен
    finally:
        await engine.dispose()


# --- фоновый цикл ---------------------------------------------------------------------------


async def test_the_background_loop_returns_a_dead_agents_block_by_itself(migrated: Stack) -> None:
    from coordinator.main import create_app

    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=migrated.database_url,  # type: ignore[arg-type]
        redis_url=migrated.redis_url,  # type: ignore[arg-type]
        reaper_enabled=True,
        reaper_interval_s=0.05,
        reaper_startup_grace_s=0,
    )
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    app = create_app(cfg)
    try:
        async with factory() as setup, setup.begin():
            job, worker = await make_job(setup), await make_worker(setup, "w-loop")
            chunk_id = await leased_chunk(setup, job, worker)
        async with app.router.lifespan_context(app):
            for _ in range(60):
                async with factory() as check:
                    status = (await chunk_row(check, chunk_id))[0]
                if status == ChunkStatus.PENDING.value:
                    break
                await asyncio.sleep(0.05)
        assert status == ChunkStatus.PENDING.value
        async with factory() as cleanup, cleanup.begin():
            await cleanup.execute(text("DELETE FROM jobs WHERE id = :i"), {"i": job})
            await cleanup.execute(text("DELETE FROM workers WHERE id = :i"), {"i": worker})
    finally:
        await engine.dispose()


async def test_the_first_pass_waits_for_the_startup_grace(migrated: Stack) -> None:
    from coordinator.background.reaper import reaper_loop

    cfg = settings(reaper_interval_s=0.05, reaper_startup_grace_s=0.5)
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    passes: list[float] = []

    async def noting_reap(session: AsyncSession, cfg: Settings) -> ReapResult:
        passes.append(asyncio.get_running_loop().time())
        return ReapResult()

    stop = asyncio.Event()
    import coordinator.background.reaper as module

    original = module.reap
    module.reap = noting_reap  # type: ignore[assignment]
    started = asyncio.get_running_loop().time()
    try:
        task = asyncio.create_task(reaper_loop(factory, cfg, stop))
        await asyncio.sleep(0.8)
        stop.set()
        await task
    finally:
        module.reap = original
        await engine.dispose()
    assert passes, "no pass at all"
    assert passes[0] - started >= 0.45  # не раньше стартовой паузы


async def test_stopping_during_the_grace_ends_the_loop_without_a_pass(migrated: Stack) -> None:
    from coordinator.background.reaper import reaper_loop

    cfg = settings(reaper_interval_s=0.05, reaper_startup_grace_s=30)
    engine = create_engine(migrated.database_url)
    try:
        stop = asyncio.Event()
        task = asyncio.create_task(reaper_loop(create_session_factory(engine), cfg, stop))
        await asyncio.sleep(0.1)
        stop.set()
        await asyncio.wait_for(task, timeout=2)
    finally:
        await engine.dispose()

"""Автозавершение и стоп-условия (6.08)."""

import pytest
from coordinator.background.lifecycle import tick_once
from coordinator_stack import Api
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def create(api: Api, **over: object) -> int:
    payload = {"name": "f", "range_end": 299, "chunk_size": 100, "autostart": True} | over
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def sql(api: Api, query: str, **params: object) -> None:
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(text(query), params)


async def tick(api: Api) -> None:
    await tick_once(api.app.state.session_factory)


async def status_of(api: Api, job_id: int) -> str:
    return str((await api.client.get(f"/api/jobs/{job_id}")).json()["status"])


async def started_ago(api: Api, job_id: int, minutes: int) -> None:
    await sql(
        api,
        "UPDATE jobs SET started_at = now() - make_interval(mins => :m) WHERE id = :j",
        m=minutes,
        j=job_id,
    )


async def set_next_id(api: Api, job_id: int, start: int, next_id: int) -> None:
    await sql(
        api,
        "UPDATE range_chunks SET next_id = :n WHERE job_id = :j AND start = :s",
        n=next_id,
        j=job_id,
        s=start,
    )


async def set_item_status(
    api: Api, job_id: int, status: str, external_id: int | None = None
) -> None:
    await sql(
        api,
        "UPDATE items SET status = :s WHERE job_id = :j "
        "AND (CAST(:e AS bigint) IS NULL OR external_id = :e)",
        s=status,
        j=job_id,
        e=external_id,
    )


async def close_all_chunks(api: Api, job_id: int, status: str = "done") -> None:
    await sql(
        api,
        'UPDATE range_chunks SET status = :s, next_id = "end" + 1 WHERE job_id = :j',
        s=status,
        j=job_id,
    )


async def add_items(api: Api, job_id: int, first: int, last: int, status: str) -> None:
    await sql(
        api,
        "INSERT INTO items (job_id, external_id, status) "
        "SELECT :j, g, :s FROM generate_series(CAST(:a AS bigint), CAST(:b AS bigint)) g",
        j=job_id,
        s=status,
        a=first,
        b=last,
    )


async def test_a_job_with_all_chunks_done_completes(api: Api) -> None:
    job_id = await create(api)
    await tick(api)
    assert await status_of(api, job_id) == "running"  # блоки ещё не закрыты
    await close_all_chunks(api, job_id)
    await tick(api)
    card = (await api.client.get(f"/api/jobs/{job_id}")).json()
    assert card["status"] == "completed"
    assert card["finished_at"] is not None


async def test_a_found_video_still_downloading_keeps_the_job_running(api: Api) -> None:
    job_id = await create(api, name="f-dl")
    await close_all_chunks(api, job_id)
    await add_items(api, job_id, 5, 5, "downloading")
    await tick(api)
    assert await status_of(api, job_id) == "running"
    await set_item_status(api, job_id, "completed")
    await tick(api)
    assert await status_of(api, job_id) == "completed"


async def test_a_failed_chunk_makes_the_job_failed(api: Api) -> None:
    job_id = await create(api, name="f-fail")
    await close_all_chunks(api, job_id)
    await sql(
        api, "UPDATE range_chunks SET status = 'failed' WHERE job_id = :j AND start = 100", j=job_id
    )
    await tick(api)
    assert await status_of(api, job_id) == "failed"


async def test_an_infinite_job_and_a_partly_cut_job_do_not_complete(api: Api) -> None:
    infinite = await create(api, name="f-inf", range_end=None, first_chunks=2)
    await close_all_chunks(api, infinite)
    partly = await create(api, name="f-part", range_end=10**9, first_chunks=2)
    await close_all_chunks(api, partly)  # закрыты все нарезанные блоки, но не весь диапазон
    await tick(api)
    assert await status_of(api, infinite) == "running"
    assert await status_of(api, partly) == "running"


async def test_stop_conditions_are_off_by_default(api: Api) -> None:
    job_id = await create(api, name="f-off")
    await add_items(api, job_id, 0, 99, "not_found")
    await set_next_id(api, job_id, 0, 100)
    await tick(api)
    assert await status_of(api, job_id) == "running"


async def test_time_limit_stops_the_job(api: Api) -> None:
    job_id = await create(api, name="f-time", limits={"max_runtime_s": 60})
    await tick(api)
    assert await status_of(api, job_id) == "running"
    await started_ago(api, job_id, 2)
    await tick(api)
    assert await status_of(api, job_id) == "stopped"


async def test_id_limit_stops_the_job(api: Api) -> None:
    job_id = await create(api, name="f-ids", limits={"max_ids": 150})
    await sql(
        api,
        "UPDATE range_chunks SET status = 'done', next_id = \"end\" + 1 "
        "WHERE job_id = :j AND start = 0",
        j=job_id,
    )
    await tick(api)
    assert await status_of(api, job_id) == "running"  # 100 из 150
    await set_next_id(api, job_id, 100, 160)
    await tick(api)
    assert await status_of(api, job_id) == "stopped"


async def test_missing_in_a_row_stops_the_job(api: Api) -> None:
    job_id = await create(api, name="f-miss", limits={"max_missing_in_a_row": 50})
    # обработаны id 0..99, из них найден 70, значит подряд отсутствуют только 71..99 (29)
    await add_items(api, job_id, 0, 99, "not_found")
    await set_item_status(api, job_id, "completed", 70)
    await set_next_id(api, job_id, 0, 100)
    await tick(api)
    assert await status_of(api, job_id) == "running"
    await set_item_status(api, job_id, "not_found")
    await tick(api)
    assert await status_of(api, job_id) == "stopped"


async def test_a_stopped_job_can_be_resumed_after_the_limit_is_lifted(api: Api) -> None:
    job_id = await create(api, name="f-lift", limits={"max_runtime_s": 60})
    await started_ago(api, job_id, 2)
    await tick(api)
    assert await status_of(api, job_id) == "stopped"
    await api.client.patch(f"/api/jobs/{job_id}", json={"limits": {"max_runtime_s": None}})
    assert (await api.client.post(f"/api/jobs/{job_id}/resume")).json()["status"] == "running"
    await tick(api)
    assert await status_of(api, job_id) == "running"

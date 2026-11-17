"""Журнал событий задания (6.11)."""

from datetime import datetime

import pytest
from coordinator_stack import Api
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def create(api: Api, **over: object) -> int:
    payload = {"name": "ev", "range_end": 99, "chunk_size": 50, "autostart": True} | over
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def add_event(api: Api, job_id: int, ts: str, **cols: object) -> None:
    values = {"level": "info", "result": "success", "operation": "x"} | cols
    names = ", ".join(values)
    params = ", ".join(f":{k}" for k in values)
    sql = f"INSERT INTO events (ts, job_id, {names}) VALUES (:ts, :j, {params})"
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(text(sql), {"ts": datetime.fromisoformat(ts), "j": job_id} | values)


async def get(api: Api, job_id: int, **params: object) -> dict[str, object]:
    response = await api.client.get(f"/api/jobs/{job_id}/events", params=params)  # type: ignore[arg-type]
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


async def test_the_journal_starts_with_the_job_lifecycle_newest_first(api: Api) -> None:
    job_id = await create(api)
    await api.client.post(f"/api/jobs/{job_id}/pause")
    body = await get(api, job_id)
    ops = [e["operation"] for e in body["items"]]  # type: ignore[index]
    assert ops[:2] == ["job.paused", "job.pausing"]
    assert ops[-1] == "job.created"
    assert body["total"] == len(ops)


async def test_filters(api: Api) -> None:
    job_id = await create(api, name="ev-f", autostart=False)
    await add_event(
        api,
        job_id,
        "2030-01-01T00:00:00Z",
        operation="chunk_failed",
        level="error",
        result="failure",
        external_id=7,
    )
    await add_event(
        api, job_id, "2030-01-02T00:00:00Z", operation="chunk_reclaimed", level="warning"
    )
    await add_event(
        api,
        job_id,
        "2030-01-03T00:00:00Z",
        operation="chunk_reclaimed",
        level="warning",
        external_id=9,
    )

    def ops(body: dict[str, object]) -> list[str]:
        return [e["operation"] for e in body["items"]]  # type: ignore[index]

    assert ops(await get(api, job_id, operation="chunk_reclaimed")) == ["chunk_reclaimed"] * 2
    assert ops(await get(api, job_id, level="error")) == ["chunk_failed"]
    both = await get(api, job_id, level=["error", "warning"])
    assert both["total"] == 3
    assert ops(await get(api, job_id, result="failure")) == ["chunk_failed"]
    assert ops(await get(api, job_id, external_id=9)) == ["chunk_reclaimed"]
    window = await get(api, job_id, ts_from="2030-01-02T00:00:00Z", ts_to="2030-01-02T23:59:59Z")
    assert window["total"] == 1
    # самое новое событие первым
    assert ops(await get(api, job_id, limit=3))[0] == "chunk_reclaimed"


async def test_paging_and_isolation_between_jobs(api: Api) -> None:
    job_id = await create(api, name="ev-p", autostart=False)
    other = await create(api, name="ev-other", autostart=False)
    for day in range(1, 6):
        await add_event(api, job_id, f"2031-01-0{day}T00:00:00Z", operation=f"op{day}")
    await add_event(api, other, "2031-02-01T00:00:00Z", operation="foreign")
    page = await get(api, job_id, limit=2, offset=1)
    assert [e["operation"] for e in page["items"]] == ["op4", "op3"]  # type: ignore[index]
    assert page["total"] == 6  # пять добавленных и job.created
    foreign = await get(api, job_id, operation="foreign")
    assert foreign["total"] == 0


async def test_bad_input_and_unknown_job(api: Api) -> None:
    job_id = await create(api, name="ev-bad", autostart=False)
    url = f"/api/jobs/{job_id}/events"
    assert (await api.client.get(url, params={"level": "loud"})).status_code == 422
    assert (await api.client.get(url, params={"limit": 0})).status_code == 422
    assert (await api.client.get(url, params={"ts_from": "yesterday"})).status_code == 422
    assert (await api.client.get("/api/jobs/987654321/events")).status_code == 404

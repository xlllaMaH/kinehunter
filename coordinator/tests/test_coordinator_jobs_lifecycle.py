"""Жизненный цикл задания (6.24): pause -> resume -> stop и запрет выхода из completed."""

import pytest
from coordinator.background.lifecycle import tick_once
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def create(api: Api, **over: object) -> int:
    payload = {"name": "life", "range_end": 299, "chunk_size": 100} | over
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def sql(api: Api, query: str, **params: object) -> None:
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(text(query), params)


async def status_of(api: Api, job_id: int) -> str:
    return str((await api.client.get(f"/api/jobs/{job_id}")).json()["status"])


async def act(api: Api, job_id: int, action: str) -> int:
    return (await api.client.post(f"/api/jobs/{job_id}/{action}")).status_code


async def register(api: Api, name: str) -> tuple[int, dict[str, str]]:
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": fresh_key(), "name": name, "threads": 4},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], {"Authorization": f"Bearer {data['token']}"}


async def agent_post(api: Api, wid: int, headers: dict[str, str], path: str, **body: object):  # type: ignore[no-untyped-def]
    return await api.client.post(
        f"/api/workers/{wid}/{path}", json={"idempotency_key": fresh_key()} | body, headers=headers
    )


async def finish(api: Api, wid: int, headers: dict[str, str], chunk: dict[str, int]) -> None:
    """Агент проходит блок до конца и закрывает его."""
    await agent_post(
        api,
        wid,
        headers,
        "progress",
        chunk_id=chunk["chunk_id"],
        results=[],
        next_id=chunk["end"] + 1,
    )
    done = await agent_post(api, wid, headers, "complete", chunk_id=chunk["chunk_id"])
    assert done.status_code == 200, done.text


async def test_pause_resume_stop_resume_and_finish_with_a_working_agent(api: Api) -> None:
    job_id = await create(api, autostart=True)
    await sql(api, "UPDATE jobs SET status = 'stopped' WHERE id <> :j", j=job_id)
    wid, headers = await register(api, "life-agent")
    chunk = (await agent_post(api, wid, headers, "lease")).json()["chunk"]
    assert chunk["start"] == 0

    # pause: идущий блок дорабатывается, новый не выдаётся
    assert await act(api, job_id, "pause") == 200
    assert await status_of(api, job_id) == "pausing"
    await finish(api, wid, headers, chunk)
    await tick_once(api.app.state.session_factory)
    assert await status_of(api, job_id) == "paused"
    assert (await agent_post(api, wid, headers, "lease")).json()["chunk"] is None

    # resume: блоки снова выдаются, со следующего свободного
    assert await act(api, job_id, "resume") == 200
    second = (await agent_post(api, wid, headers, "lease")).json()["chunk"]
    assert second["start"] == 100

    # stop: cancel в heartbeat, блок возвращается с сохранённым местом
    await agent_post(
        api, wid, headers, "progress", chunk_id=second["chunk_id"], results=[], next_id=130
    )
    assert await act(api, job_id, "stop") == 200
    assert await status_of(api, job_id) == "stopping"
    assert "cancel" in (await agent_post(api, wid, headers, "heartbeat")).json()["commands"]
    await agent_post(
        api, wid, headers, "fail", chunk_id=second["chunk_id"], reason="stop", cancelled=True
    )
    await tick_once(api.app.state.session_factory)
    assert await status_of(api, job_id) == "stopped"

    # resume после stop: продолжение с 130, остальное доделывается, задание завершается
    assert await act(api, job_id, "resume") == 200
    again = (await agent_post(api, wid, headers, "lease")).json()["chunk"]
    assert (again["chunk_id"], again["next_id"]) == (second["chunk_id"], 130)
    await finish(api, wid, headers, again)
    last = (await agent_post(api, wid, headers, "lease")).json()["chunk"]
    assert last["start"] == 200
    await finish(api, wid, headers, last)
    await tick_once(api.app.state.session_factory)
    assert await status_of(api, job_id) == "completed"


# что должно получиться при каждом действии из каждого статуса: код ответа и статус после него
EXPECTED: dict[str, dict[str, tuple[int, str]]] = {
    "created": {
        "start": (200, "running"),
        "pause": (409, "created"),
        "resume": (409, "created"),
        "stop": (200, "stopped"),
    },
    "running": {
        "start": (200, "running"),
        "pause": (200, "paused"),
        "resume": (200, "running"),
        "stop": (200, "stopped"),
    },
    "paused": {
        "start": (409, "paused"),
        "pause": (200, "paused"),
        "resume": (200, "running"),
        "stop": (200, "stopped"),
    },
    "stopped": {
        "start": (409, "stopped"),
        "pause": (409, "stopped"),
        "resume": (200, "running"),
        "stop": (200, "stopped"),
    },
    "completed": {
        "start": (409, "completed"),
        "pause": (409, "completed"),
        "resume": (409, "completed"),
        "stop": (409, "completed"),
    },
    "failed": {
        "start": (409, "failed"),
        "pause": (409, "failed"),
        "resume": (409, "failed"),
        "stop": (409, "failed"),
    },
}


@pytest.mark.parametrize(
    ("status", "action"), [(s, a) for s, actions in EXPECTED.items() for a in actions]
)
async def test_every_action_from_every_status(api: Api, status: str, action: str) -> None:
    job_id = await create(api, name=f"matrix-{status}-{action}")
    await sql(api, "UPDATE jobs SET status = :s WHERE id = :j", s=status, j=job_id)
    code, after = EXPECTED[status][action]
    assert await act(api, job_id, action) == code
    assert await status_of(api, job_id) == after


@pytest.mark.parametrize("final", ["completed", "failed"])
async def test_a_finished_job_never_comes_back_to_running(api: Api, final: str) -> None:
    job_id = await create(api, name=f"final-{final}", autostart=True)
    await sql(api, "UPDATE jobs SET status = :s WHERE id = :j", s=final, j=job_id)
    for action in ("start", "resume", "pause", "stop"):
        response = await api.client.post(f"/api/jobs/{job_id}/{action}")
        assert response.status_code == 409
        assert response.json()["code"] == "invalid_transition"
    changed = await api.client.patch(f"/api/jobs/{job_id}", json={"name": "revive"})
    assert changed.status_code == 409
    assert (await api.client.post(f"/api/jobs/{job_id}/items/retry")).status_code == 409
    assert await status_of(api, job_id) == final
    # и ни один блок такого задания агенту не выдаётся
    wid, headers = await register(api, f"final-agent-{final}")
    await sql(api, "UPDATE jobs SET status = 'stopped' WHERE id <> :j", j=job_id)
    assert (await agent_post(api, wid, headers, "lease")).json()["chunk"] is None


async def test_a_double_click_is_harmless(api: Api) -> None:
    job_id = await create(api, name="double", autostart=True)
    for _ in range(3):
        assert await act(api, job_id, "pause") == 200
    assert await status_of(api, job_id) == "paused"
    for _ in range(3):
        assert await act(api, job_id, "resume") == 200
    assert await status_of(api, job_id) == "running"

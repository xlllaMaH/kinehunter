import pytest
from coordinator.db.session import create_engine
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from sqlalchemy import text

pytestmark = pytest.mark.integration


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
    """Блоки от других тестов файла не мешают: lease выдаст блок именно этого теста."""
    await sql(
        api, "UPDATE range_chunks SET status = 'done', leased_by = NULL, lease_expires_at = NULL"
    )


async def register(api: Api, name: str) -> tuple[int, dict[str, str]]:
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": "r", "name": name, "threads": 4},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], {"Authorization": f"Bearer {data['token']}"}


async def leased(api: Api, name: str) -> tuple[int, dict[str, str], int, int]:
    """Агент с арендованным блоком [0, 999]: (worker, headers, chunk, job)."""
    worker_id, headers = await register(api, name)
    job_id = int(
        (
            await sql(
                api,
                "INSERT INTO jobs (name, range_start, status) "
                "VALUES ('cl-job', 0, 'running') RETURNING id",
            )
        )[0][0]  # type: ignore[arg-type]
    )
    await sql(
        api,
        'INSERT INTO range_chunks (job_id, start, "end", next_id) VALUES (:j, 0, 999, 0)',
        j=job_id,
    )
    response = await api.client.post(
        f"/api/workers/{worker_id}/lease", json={"idempotency_key": "l"}, headers=headers
    )
    return worker_id, headers, response.json()["chunk"]["chunk_id"], job_id


async def post(api: Api, worker_id: int, headers: dict[str, str], action: str, **body: object):  # type: ignore[no-untyped-def]
    return await api.client.post(
        f"/api/workers/{worker_id}/{action}",
        json={"idempotency_key": fresh_key()} | body,
        headers=headers,
    )


async def finish_block(api: Api, worker_id: int, headers: dict[str, str], chunk_id: int) -> None:
    response = await api.client.post(
        f"/api/workers/{worker_id}/progress",
        json={"idempotency_key": "p", "chunk_id": chunk_id, "results": [], "next_id": 1000},
        headers=headers,
    )
    assert response.status_code == 200


async def chunk_state(api: Api, chunk_id: int) -> tuple[object, ...]:
    return (
        await sql(
            api,
            "SELECT status, leased_by, lease_expires_at, next_id, attempt "
            "FROM range_chunks WHERE id = :i",
            i=chunk_id,
        )
    )[0]


async def events_of(api: Api, chunk_id: int) -> list[tuple[object, ...]]:
    return await sql(
        api,
        "SELECT operation, result, level, worker_id, job_id, error_code, message, details "
        "FROM events WHERE chunk_id = :i ORDER BY id",
        i=chunk_id,
    )


# --- complete -------------------------------------------------------------------------------


async def test_a_finished_block_is_closed_as_done(api: Api) -> None:
    worker_id, headers, chunk_id, job_id = await leased(api, "cl-done")
    await finish_block(api, worker_id, headers, chunk_id)
    response = await post(api, worker_id, headers, "complete", chunk_id=chunk_id)
    assert response.status_code == 200 and response.json() == {"ok": True}
    status, owner, expires, next_id, _ = await chunk_state(api, chunk_id)
    assert (status, owner, expires, next_id) == ("done", worker_id, None, 1000)
    events = await events_of(api, chunk_id)
    assert [(e[0], e[1], e[3], e[4]) for e in events] == [
        ("chunk.complete", "success", worker_id, job_id)
    ]


async def test_a_block_cannot_be_closed_before_it_is_fully_processed(api: Api) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, "cl-early")
    response = await post(api, worker_id, headers, "complete", chunk_id=chunk_id)
    assert response.status_code == 409
    assert response.json()["code"] == "chunk_incomplete"
    assert (await chunk_state(api, chunk_id))[0] == "leased"
    assert await events_of(api, chunk_id) == []


async def test_a_repeated_complete_is_harmless_and_logged_once(api: Api) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, "cl-twice")
    await finish_block(api, worker_id, headers, chunk_id)
    for _ in range(3):
        assert (
            await post(api, worker_id, headers, "complete", chunk_id=chunk_id)
        ).status_code == 200
    assert len(await events_of(api, chunk_id)) == 1


async def test_someone_elses_block_cannot_be_completed(api: Api) -> None:
    owner_id, owner_headers, chunk_id, _ = await leased(api, "cl-owner")
    await finish_block(api, owner_id, owner_headers, chunk_id)
    intruder_id, intruder_headers = await register(api, "cl-intruder")
    response = await post(api, intruder_id, intruder_headers, "complete", chunk_id=chunk_id)
    assert response.status_code == 409 and response.json()["code"] == "chunk_not_owned"
    assert (await chunk_state(api, chunk_id))[0] == "leased"


async def test_complete_after_a_takeover_is_a_conflict(api: Api) -> None:
    old_id, old_headers, chunk_id, _ = await leased(api, "cl-old")
    await finish_block(api, old_id, old_headers, chunk_id)
    new_id, new_headers = await register(api, "cl-new")
    await sql(
        api,
        "UPDATE range_chunks SET lease_expires_at = clock_timestamp() - interval '1 second' "
        "WHERE id = :i",
        i=chunk_id,
    )
    await api.client.post(
        f"/api/workers/{new_id}/lease", json={"idempotency_key": "l"}, headers=new_headers
    )
    assert (await post(api, old_id, old_headers, "complete", chunk_id=chunk_id)).status_code == 409


async def test_an_unknown_block_cannot_be_completed(api: Api) -> None:
    worker_id, headers = await register(api, "cl-unknown")
    response = await post(api, worker_id, headers, "complete", chunk_id=987654321)
    assert response.status_code == 409


# --- fail -----------------------------------------------------------------------------------


async def test_a_failed_block_goes_back_to_the_queue_with_its_progress(api: Api) -> None:
    worker_id, headers, chunk_id, job_id = await leased(api, "cl-retry")
    await api.client.post(
        f"/api/workers/{worker_id}/progress",
        json={"idempotency_key": "p", "chunk_id": chunk_id, "results": [], "next_id": 300},
        headers=headers,
    )
    response = await post(api, worker_id, headers, "fail", chunk_id=chunk_id, reason="disk full")
    assert response.status_code == 200
    status, owner, expires, next_id, attempt = await chunk_state(api, chunk_id)
    assert (status, owner, expires, next_id, attempt) == ("pending", None, None, 300, 1)
    (event,) = await events_of(api, chunk_id)
    assert event[:7] == (
        "chunk.fail",
        "failure",
        "warning",
        worker_id,
        job_id,
        "chunk_failed",
        "disk full",
    )
    assert event[7] == {"outcome": "retry", "attempt": 1}


async def test_another_agent_picks_up_the_returned_block_from_the_saved_position(api: Api) -> None:
    first_id, first_headers, chunk_id, _ = await leased(api, "cl-first")
    await api.client.post(
        f"/api/workers/{first_id}/progress",
        json={"idempotency_key": "p", "chunk_id": chunk_id, "results": [], "next_id": 400},
        headers=first_headers,
    )
    await post(api, first_id, first_headers, "fail", chunk_id=chunk_id, reason="crash")
    second_id, second_headers = await register(api, "cl-second")
    taken = await api.client.post(
        f"/api/workers/{second_id}/lease", json={"idempotency_key": "l"}, headers=second_headers
    )
    chunk = taken.json()["chunk"]
    assert (chunk["chunk_id"], chunk["next_id"]) == (chunk_id, 400)
    assert (await chunk_state(api, chunk_id))[4] == 2  # вторая попытка


async def test_a_block_that_keeps_failing_is_marked_failed_after_the_last_attempt(api: Api) -> None:
    api.app.state.settings = api.app.state.settings.model_copy(update={"chunk_max_attempts": 2})
    worker_id, headers, chunk_id, _ = await leased(api, "cl-poison")
    await post(api, worker_id, headers, "fail", chunk_id=chunk_id, reason="boom 1")
    assert (await chunk_state(api, chunk_id))[0] == "pending"
    again = await api.client.post(
        f"/api/workers/{worker_id}/lease", json={"idempotency_key": "l2"}, headers=headers
    )
    assert again.json()["chunk"]["chunk_id"] == chunk_id
    await post(api, worker_id, headers, "fail", chunk_id=chunk_id, reason="boom 2")
    status, _, expires, _, attempt = await chunk_state(api, chunk_id)
    assert (status, expires, attempt) == ("failed", None, 2)
    levels = [(e[2], e[7]["outcome"]) for e in await events_of(api, chunk_id)]  # type: ignore[index]
    assert levels == [("warning", "retry"), ("error", "failed")]
    third = await api.client.post(
        f"/api/workers/{worker_id}/lease", json={"idempotency_key": "l3"}, headers=headers
    )
    assert third.json()["chunk"] is None  # failed блок больше не выдаётся


async def test_a_fail_reason_is_cleaned_and_required(api: Api) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, "cl-reason")
    empty = await post(api, worker_id, headers, "fail", chunk_id=chunk_id, reason="\x00")
    assert empty.status_code == 422
    ok = await post(api, worker_id, headers, "fail", chunk_id=chunk_id, reason="bad\x00 thing")
    assert ok.status_code == 200
    assert (await events_of(api, chunk_id))[0][6] == "bad thing"


async def test_someone_elses_block_cannot_be_failed(api: Api) -> None:
    _, _, chunk_id, _ = await leased(api, "cl-fail-owner")
    intruder_id, intruder_headers = await register(api, "cl-fail-intruder")
    response = await post(api, intruder_id, intruder_headers, "fail", chunk_id=chunk_id, reason="x")
    assert response.status_code == 409 and response.json()["code"] == "chunk_not_owned"
    assert (await chunk_state(api, chunk_id))[:2][0] == "leased"
    assert await events_of(api, chunk_id) == []


async def test_failing_a_block_twice_is_a_conflict_for_the_second_call(api: Api) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, "cl-fail-twice")
    assert (
        await post(api, worker_id, headers, "fail", chunk_id=chunk_id, reason="x")
    ).status_code == 200
    assert (
        await post(api, worker_id, headers, "fail", chunk_id=chunk_id, reason="x")
    ).status_code == 409


@pytest.mark.parametrize("action", ["complete", "fail"])
async def test_both_routes_need_the_token_of_the_same_agent(api: Api, action: str) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, f"cl-auth-{action}")
    other_id, other_headers = await register(api, f"cl-auth-other-{action}")
    body = {"chunk_id": chunk_id} | ({"reason": "x"} if action == "fail" else {})
    assert (await post(api, worker_id, {}, action, **body)).status_code == 401
    assert (await post(api, worker_id, other_headers, action, **body)).status_code == 403
    assert (await chunk_state(api, chunk_id))[0] == "leased"
    assert other_id != worker_id and headers != other_headers


# --- отмена по команде координатора не тратит попытку ---------------------------------------


async def test_a_cancelled_block_goes_back_without_spending_an_attempt(api: Api) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, "cl-cancel")
    assert (await chunk_state(api, chunk_id))[4] == 1  # выдача заняла одну попытку
    response = await post(
        api, worker_id, headers, "fail", chunk_id=chunk_id, reason="stop", cancelled=True
    )
    assert response.status_code == 200
    status, leased_by, expires, _, attempt = await chunk_state(api, chunk_id)
    assert (status, leased_by, expires, attempt) == ("pending", None, None, 0)


async def test_many_cancellations_never_make_the_block_failed(api: Api) -> None:
    api.app.state.settings = api.app.state.settings.model_copy(update={"chunk_max_attempts": 2})
    worker_id, headers, chunk_id, _ = await leased(api, "cl-cancel-many")
    for round_number in range(5):  # больше, чем попыток: обычные сбои давно сделали бы блок failed
        await post(
            api, worker_id, headers, "fail", chunk_id=chunk_id, reason="stop", cancelled=True
        )
        again = await api.client.post(
            f"/api/workers/{worker_id}/lease",
            json={"idempotency_key": f"again-{round_number}"},
            headers=headers,
        )
        assert again.json()["chunk"]["chunk_id"] == chunk_id
    assert (await chunk_state(api, chunk_id))[0] == "leased"


async def test_a_cancellation_is_logged_as_info_and_not_as_a_failure(api: Api) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, "cl-cancel-log")
    await post(api, worker_id, headers, "fail", chunk_id=chunk_id, reason="stop", cancelled=True)
    operation, result, level, *_ = (await events_of(api, chunk_id))[0]
    assert (operation, result, level) == ("chunk.cancelled", "success", "info")


async def test_a_real_failure_still_spends_the_attempt(api: Api) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, "cl-real-fail")
    await post(api, worker_id, headers, "fail", chunk_id=chunk_id, reason="boom")
    assert (await chunk_state(api, chunk_id))[4] == 1  # попытка осталась потраченной

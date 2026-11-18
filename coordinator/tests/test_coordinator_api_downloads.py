import asyncio

import pytest
from coordinator.db.session import create_engine
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from sqlalchemy import text

pytestmark = pytest.mark.integration

SHA = "a" * 64


async def sql(api: Api, query: str, **params: object) -> list[tuple[object, ...]]:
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


async def make_item(api: Api, status: str = "found") -> tuple[int, int]:
    """Новое задание с одним элементом: (item_id, job_id)."""
    job_id = int(
        (
            await sql(
                api,
                "INSERT INTO jobs (name, range_start, status) "
                "VALUES ('dl-job', 0, 'running') RETURNING id",
            )
        )[0][0]  # type: ignore[arg-type]
    )
    item_id = int(
        (
            await sql(
                api,
                "INSERT INTO items (job_id, external_id, status) VALUES (:j, 42, :s) RETURNING id",
                j=job_id,
                s=status,
            )
        )[0][0]  # type: ignore[arg-type]
    )
    return item_id, job_id


async def claim(api: Api, worker_id: int, headers: dict[str, str], item_id: int):  # type: ignore[no-untyped-def]
    return await api.client.post(
        f"/api/workers/{worker_id}/downloads/claim",
        json={"idempotency_key": fresh_key(), "item_id": item_id},
        headers=headers,
    )


async def done(api: Api, worker_id: int, headers: dict[str, str], download_id: int, **over):  # type: ignore[no-untyped-def]
    body = {
        "idempotency_key": fresh_key(),
        "download_id": download_id,
        "path": "42/42/video.mp4",
        "size": 1234,
        "sha256": SHA,
    } | over
    return await api.client.post(
        f"/api/workers/{worker_id}/downloads/done", json=body, headers=headers
    )


# --- claim ----------------------------------------------------------------------------------


async def test_a_found_item_can_be_claimed(api: Api) -> None:
    worker_id, headers = await register(api, "dl-claim")
    item_id, _ = await make_item(api)
    response = await claim(api, worker_id, headers, item_id)
    assert response.status_code == 200
    data = response.json()
    assert data["granted"] is True and data["download_id"] is not None
    row = (
        await sql(
            api,
            "SELECT d.worker_id, d.status, i.status FROM downloads d "
            "JOIN items i ON i.id = d.item_id WHERE d.id = :i",
            i=data["download_id"],
        )
    )[0]
    assert row == (worker_id, "downloading", "downloading")


async def test_a_second_agent_is_told_the_file_is_taken(api: Api) -> None:
    first_id, first_headers = await register(api, "dl-first")
    second_id, second_headers = await register(api, "dl-second")
    item_id, _ = await make_item(api)
    assert (await claim(api, first_id, first_headers, item_id)).json()["granted"] is True
    refused = await claim(api, second_id, second_headers, item_id)
    assert refused.status_code == 200
    assert refused.json() == {"granted": False, "download_id": None}


async def test_the_same_agent_claiming_again_gets_the_same_download(api: Api) -> None:
    worker_id, headers = await register(api, "dl-repeat")
    item_id, _ = await make_item(api)
    first = (await claim(api, worker_id, headers, item_id)).json()
    again = (await claim(api, worker_id, headers, item_id)).json()
    assert again == first


@pytest.mark.parametrize("status", ["pending", "not_found", "forbidden", "failed", "cancelled"])
async def test_an_item_without_a_file_is_a_conflict(api: Api, status: str) -> None:
    worker_id, headers = await register(api, f"dl-no-file-{status}")
    item_id, _ = await make_item(api, status)
    response = await claim(api, worker_id, headers, item_id)
    assert response.status_code == 409
    assert response.json()["code"] == "not_downloadable"


async def test_an_unknown_item_is_404(api: Api) -> None:
    worker_id, headers = await register(api, "dl-unknown")
    response = await claim(api, worker_id, headers, 987654321)
    assert response.status_code == 404 and response.json()["code"] == "unknown_item"


async def test_ten_agents_claiming_one_file_at_once_give_exactly_one_grant(api: Api) -> None:
    agents = [await register(api, f"dl-race-{i}") for i in range(10)]
    item_id, _ = await make_item(api)
    responses = await asyncio.gather(*(claim(api, wid, h, item_id) for wid, h in agents))
    granted = [r.json()["granted"] for r in responses]
    assert granted.count(True) == 1 and granted.count(False) == 9
    assert (await sql(api, "SELECT count(*) FROM downloads WHERE item_id = :i", i=item_id))[0][
        0
    ] == 1


# --- done -----------------------------------------------------------------------------------


async def test_a_finished_download_stores_the_file_and_completes_the_item(api: Api) -> None:
    worker_id, headers = await register(api, "dl-done")
    item_id, job_id = await make_item(api)
    download_id = (await claim(api, worker_id, headers, item_id)).json()["download_id"]
    response = await done(api, worker_id, headers, download_id)
    assert response.status_code == 200 and response.json() == {"ok": True}
    file = (
        await sql(
            api,
            "SELECT path, size, sha256, worker_id FROM files WHERE download_id = :i",
            i=download_id,
        )
    )[0]
    assert file == ("42/42/video.mp4", 1234, SHA, worker_id)
    states = (
        await sql(
            api,
            "SELECT d.status, d.bytes_done, i.status FROM downloads d "
            "JOIN items i ON i.id = d.item_id WHERE d.id = :i",
            i=download_id,
        )
    )[0]
    assert states == ("completed", 1234, "completed")
    event = (
        await sql(
            api,
            "SELECT operation, result, worker_id, job_id, external_id FROM events "
            "WHERE job_id = :j AND operation = 'download.done'",
            j=job_id,
        )
    )[0]
    assert event == ("download.done", "success", worker_id, job_id, 42)


async def test_a_repeated_done_is_harmless_and_logged_once(api: Api) -> None:
    worker_id, headers = await register(api, "dl-done-twice")
    item_id, job_id = await make_item(api)
    download_id = (await claim(api, worker_id, headers, item_id)).json()["download_id"]
    for _ in range(3):
        assert (await done(api, worker_id, headers, download_id)).status_code == 200
    assert (await sql(api, "SELECT count(*) FROM files WHERE download_id = :i", i=download_id))[0][
        0
    ] == 1
    events = await sql(
        api,
        "SELECT count(*) FROM events WHERE job_id = :j AND operation = 'download.done'",
        j=job_id,
    )
    assert events[0][0] == 1


async def test_a_completed_file_is_not_claimed_again(api: Api) -> None:
    first_id, first_headers = await register(api, "dl-again-a")
    second_id, second_headers = await register(api, "dl-again-b")
    item_id, _ = await make_item(api)
    download_id = (await claim(api, first_id, first_headers, item_id)).json()["download_id"]
    await done(api, first_id, first_headers, download_id)
    for worker_id, headers in ((first_id, first_headers), (second_id, second_headers)):
        assert (await claim(api, worker_id, headers, item_id)).json()["granted"] is False


async def test_another_worker_cannot_finish_the_download(api: Api) -> None:
    owner_id, owner_headers = await register(api, "dl-owner")
    intruder_id, intruder_headers = await register(api, "dl-intruder")
    item_id, _ = await make_item(api)
    download_id = (await claim(api, owner_id, owner_headers, item_id)).json()["download_id"]
    response = await done(api, intruder_id, intruder_headers, download_id)
    assert response.status_code == 409 and response.json()["code"] == "download_not_owned"
    assert (await sql(api, "SELECT count(*) FROM files WHERE download_id = :i", i=download_id))[0][
        0
    ] == 0


async def test_a_download_the_reaper_failed_cannot_be_finished(api: Api) -> None:
    worker_id, headers = await register(api, "dl-failed")
    item_id, _ = await make_item(api)
    download_id = (await claim(api, worker_id, headers, item_id)).json()["download_id"]
    await sql(api, "UPDATE downloads SET status = 'failed' WHERE id = :i", i=download_id)
    response = await done(api, worker_id, headers, download_id)
    assert response.status_code == 409 and response.json()["code"] == "download_not_active"


async def test_finishing_with_another_file_is_a_conflict(api: Api) -> None:
    worker_id, headers = await register(api, "dl-conflict")
    item_id, _ = await make_item(api)
    download_id = (await claim(api, worker_id, headers, item_id)).json()["download_id"]
    await done(api, worker_id, headers, download_id)
    response = await done(api, worker_id, headers, download_id, sha256="b" * 64)
    assert response.status_code == 409 and response.json()["code"] == "download_conflict"


async def test_an_unknown_download_is_404(api: Api) -> None:
    worker_id, headers = await register(api, "dl-no-such")
    response = await done(api, worker_id, headers, 987654321)
    assert response.status_code == 404 and response.json()["code"] == "unknown_download"


@pytest.mark.parametrize(
    "override",
    [{"sha256": "A" * 64}, {"sha256": "a" * 63}, {"size": -1}, {"path": ""}, {"path": "\x00"}],
)
async def test_an_invalid_done_is_rejected(api: Api, override: dict[str, object]) -> None:
    worker_id, headers = await register(api, "dl-invalid")
    item_id, _ = await make_item(api)
    download_id = (await claim(api, worker_id, headers, item_id)).json()["download_id"]
    assert (await done(api, worker_id, headers, download_id, **override)).status_code == 422
    assert (await sql(api, "SELECT count(*) FROM files WHERE download_id = :i", i=download_id))[0][
        0
    ] == 0


async def test_the_path_is_cleaned_of_control_characters(api: Api) -> None:
    worker_id, headers = await register(api, "dl-path")
    item_id, _ = await make_item(api)
    download_id = (await claim(api, worker_id, headers, item_id)).json()["download_id"]
    assert (
        await done(api, worker_id, headers, download_id, path="a/b\x00c.mp4")
    ).status_code == 200
    stored = await sql(api, "SELECT path FROM files WHERE download_id = :i", i=download_id)
    assert stored == [("a/bc.mp4",)]


@pytest.mark.parametrize("route", ["claim", "done"])
async def test_both_routes_need_the_token_of_the_same_agent(api: Api, route: str) -> None:
    worker_id, headers = await register(api, f"dl-auth-{route}")
    other_id, other_headers = await register(api, f"dl-auth-other-{route}")
    item_id, _ = await make_item(api)
    body = {"idempotency_key": "k", "item_id": item_id}
    if route == "done":
        body = {"idempotency_key": "k", "download_id": 1, "path": "p", "size": 1, "sha256": SHA}
    url = f"/api/workers/{worker_id}/downloads/{route}"
    assert (await api.client.post(url, json=body)).status_code == 401
    assert (await api.client.post(url, json=body, headers=other_headers)).status_code == 403
    assert (await sql(api, "SELECT count(*) FROM downloads WHERE item_id = :i", i=item_id))[0][
        0
    ] == 0
    assert other_id != worker_id and headers != other_headers


# --- uploads/done (11.07) -------------------------------------------------------------------


async def completed_download(
    api: Api, worker_id: int, headers: dict[str, str], item_id: int
) -> int:
    download_id = (await claim(api, worker_id, headers, item_id)).json()["download_id"]
    assert (await done(api, worker_id, headers, download_id)).status_code == 200
    return int(download_id)


async def upload_done(api: Api, worker_id: int, headers: dict[str, str], **over):  # type: ignore[no-untyped-def]
    body = {
        "idempotency_key": fresh_key(),
        "external_id": 42,
        "key": "42/video.mp4",
        "size": 1234,
        "sha256": SHA,
    } | over
    return await api.client.post(
        f"/api/workers/{worker_id}/uploads/done", json=body, headers=headers
    )


async def test_an_uploaded_file_gets_its_s3_key_and_time(api: Api) -> None:
    worker_id, headers = await register(api, "up-ok")
    item_id, _ = await make_item(api)
    download_id = await completed_download(api, worker_id, headers, item_id)
    assert (
        await sql(
            api, "SELECT s3_key, uploaded_at FROM files WHERE download_id = :d", d=download_id
        )
    )[0] == (None, None)
    response = await upload_done(api, worker_id, headers)
    assert response.status_code == 200
    key, at = (
        await sql(
            api, "SELECT s3_key, uploaded_at FROM files WHERE download_id = :d", d=download_id
        )
    )[0]
    assert key == "42/video.mp4" and at is not None


async def test_upload_done_is_idempotent(api: Api) -> None:
    worker_id, headers = await register(api, "up-repeat")
    item_id, _ = await make_item(api)
    await completed_download(api, worker_id, headers, item_id)
    assert (await upload_done(api, worker_id, headers)).status_code == 200
    assert (await upload_done(api, worker_id, headers)).status_code == 200


async def test_the_same_video_from_two_jobs_is_marked_in_both(api: Api) -> None:
    worker_id, headers = await register(api, "up-two-jobs")
    first, _ = await make_item(api)
    second, _ = await make_item(api)
    await completed_download(api, worker_id, headers, first)
    await completed_download(api, worker_id, headers, second)
    assert (await upload_done(api, worker_id, headers)).status_code == 200
    rows = await sql(api, "SELECT count(*) FROM files WHERE s3_key = '42/video.mp4'")
    assert rows[0][0] >= 2


async def test_upload_of_an_unknown_file_is_404(api: Api) -> None:
    worker_id, headers = await register(api, "up-unknown")
    response = await upload_done(api, worker_id, headers, external_id=777_777_777)
    assert response.status_code == 404 and response.json()["code"] == "unknown_file"


async def test_other_bytes_do_not_match_the_file(api: Api) -> None:
    worker_id, headers = await register(api, "up-mismatch")
    item_id, _ = await make_item(api)
    await completed_download(api, worker_id, headers, item_id)
    for over in ({"sha256": "b" * 64}, {"size": 1}):
        response = await upload_done(api, worker_id, headers, **over)
        assert response.status_code == 404


async def test_upload_done_needs_the_agent_token(api: Api) -> None:
    worker_id, _ = await register(api, "up-auth")
    response = await upload_done(api, worker_id, {})
    assert response.status_code in {401, 403}


async def test_upload_done_records_the_thumbnail_and_a_repeat_without_it_keeps_it(api: Api) -> None:
    worker_id, headers = await register(api, "up-thumb")
    item_id, _ = await make_item(api)
    download_id = await completed_download(api, worker_id, headers, item_id)
    assert (await upload_done(api, worker_id, headers, thumb_key="42/thumb.jpg")).status_code == 200
    query = "SELECT thumb_key FROM files WHERE download_id = :d"
    assert (await sql(api, query, d=download_id))[0][0] == "42/thumb.jpg"
    # повтор без превью (например, ffmpeg пропал) не стирает записанное
    assert (await upload_done(api, worker_id, headers)).status_code == 200
    assert (await sql(api, query, d=download_id))[0][0] == "42/thumb.jpg"


async def test_upload_done_creates_and_updates_the_catalog_record(api: Api) -> None:
    await sql(api, "DELETE FROM media WHERE external_id = 42")  # id 42 общий у тестов файла
    worker_id, headers = await register(api, "up-catalog")
    item_id, job_id = await make_item(api)
    await sql(
        api,
        "INSERT INTO media_metadata (item_id, title, page_url) VALUES (:i, 'Каталог', 'http://p')",
        i=item_id,
    )
    await completed_download(api, worker_id, headers, item_id)
    assert (await upload_done(api, worker_id, headers)).status_code == 200
    row = (
        await sql(
            api,
            "SELECT title, size, sha256, s3_key, thumb_key, worker_id, job_id, uploaded_at "
            "FROM media WHERE external_id = 42",
        )
    )[0]
    assert row[:7] == ("Каталог", 1234, SHA, "42/video.mp4", None, worker_id, job_id)
    first_time = row[7]
    # повтор тех же байт с превью: превью добавилось, время заливки не сдвинулось
    assert (await upload_done(api, worker_id, headers, thumb_key="42/thumb.jpg")).status_code == 200
    again = (await sql(api, "SELECT thumb_key, uploaded_at FROM media WHERE external_id = 42"))[0]
    assert again == ("42/thumb.jpg", first_time)
    # повтор без превью его не стирает
    assert (await upload_done(api, worker_id, headers)).status_code == 200
    assert (await sql(api, "SELECT thumb_key FROM media WHERE external_id = 42"))[0][
        0
    ] == "42/thumb.jpg"

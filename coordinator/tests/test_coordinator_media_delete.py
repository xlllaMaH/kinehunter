"""Удаление видео из «Загрузок» (11.18): объекты в хранилище, каталог, файлы, права, аудит."""

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from coordinator.services.storage import StorageError, delete_objects, video_keys
from coordinator_stack import Api, anonymous, sign_in
from pydantic import SecretStr
from shared.s3 import S3Config
from test_coordinator_media import add_video, make_job, search, sql

pytestmark = pytest.mark.integration


class FakeStorage:
    """Поддельный S3: помнит, какие ключи удалили, проверяет подпись, может отвечать ошибкой."""

    def __init__(self) -> None:
        self.deleted: list[str] = []
        self.unsigned = 0
        self.status = 204
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_DELETE(self) -> None:  # noqa: N802 (имя задаёт http.server)
                if not self.headers.get("Authorization", "").startswith(
                    "AWS4-HMAC-SHA256 Credential=GKagent/"
                ):
                    outer.unsigned += 1
                outer.deleted.append(self.path)
                self.send_response(outer.status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: object) -> None:
                return

        return Handler

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"


@pytest.fixture
def storage(api: Api) -> Iterator[FakeStorage]:
    fake = FakeStorage()
    fake.thread.start()
    settings = api.app.state.settings
    settings.s3_endpoint = fake.endpoint
    settings.s3_read_key_id = "GKread"
    settings.s3_read_secret = SecretStr("read-secret")
    settings.s3_agent_key_id = "GKagent"
    settings.s3_agent_secret = SecretStr("agent-secret-0123456789")
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


async def stored(api: Api, external_id: int) -> tuple[int, int]:
    """(записей каталога, записей файлов) у видео."""
    media = await sql(api, "SELECT count(*) FROM media WHERE external_id = :e", e=external_id)
    files = await sql(
        api,
        "SELECT count(*) FROM files f JOIN downloads d ON d.id = f.download_id "
        "JOIN items i ON i.id = d.item_id WHERE i.external_id = :e",
        e=external_id,
    )
    return int(media[0][0]), int(files[0][0])  # type: ignore[arg-type]


def test_video_keys_are_the_video_its_metadata_and_the_thumbnail() -> None:
    assert video_keys(7, "7/video.mp4", "7/thumb.jpg") == [
        "7/video.mp4",
        "7/metadata.json",
        "7/thumb.jpg",
    ]
    assert video_keys(7, "7/video.mp4", None) == ["7/video.mp4", "7/metadata.json"]


async def test_deleting_a_video_removes_objects_catalog_and_files(
    api: Api, storage: FakeStorage
) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_980_001, "Delete me", thumb=True)
    assert await stored(api, 9_980_001) == (1, 1)
    response = await api.client.delete("/api/media/9980001")
    assert response.status_code == 204
    assert sorted(storage.deleted) == [
        "/videos/9980001/metadata.json",
        "/videos/9980001/thumb.jpg",
        "/videos/9980001/video.mp4",
    ]
    assert storage.unsigned == 0  # каждый запрос подписан агентским ключом
    assert await stored(api, 9_980_001) == (0, 0)
    # видео нет ни в списке, ни среди «только на агенте», ни по адресу
    assert (await search(api, q="Delete me", available="false"))["total"] == 0
    assert (await api.client.get("/api/media/9980001")).status_code == 404
    assert (await api.client.get("/api/media/9980001/play")).status_code == 404


async def test_the_element_of_the_job_stays_after_the_video_is_deleted(
    api: Api, storage: FakeStorage
) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_980_002, "Item stays")
    await api.client.delete("/api/media/9980002")
    rows = await sql(
        api, "SELECT status FROM items WHERE job_id = :j AND external_id = 9980002", j=job
    )
    assert rows == [("completed",)]


async def test_a_storage_failure_deletes_nothing_in_the_database(
    api: Api, storage: FakeStorage
) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_980_003, "Keep on failure")
    storage.status = 500
    response = await api.client.delete("/api/media/9980003")
    assert response.status_code == 502 and response.json()["code"] == "storage_error"
    assert await stored(api, 9_980_003) == (1, 1)  # можно повторить позже
    storage.status = 204
    assert (await api.client.delete("/api/media/9980003")).status_code == 204
    assert await stored(api, 9_980_003) == (0, 0)


async def test_an_object_that_is_already_gone_is_not_an_error(
    api: Api, storage: FakeStorage
) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_980_004, "Already gone")
    storage.status = 404
    assert (await api.client.delete("/api/media/9980004")).status_code == 204


async def test_a_video_that_is_not_in_the_storage_is_404(api: Api, storage: FakeStorage) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_980_005, "Agent only", uploaded=False)
    assert (await api.client.delete("/api/media/9980005")).status_code == 404
    assert (await api.client.delete("/api/media/987654323")).status_code == 404
    assert not storage.deleted


async def test_without_a_write_key_deletion_is_503(api: Api, storage: FakeStorage) -> None:
    api.app.state.settings.s3_agent_secret = None
    job = await make_job(api)
    await add_video(api, job, 9_980_006, "No key")
    response = await api.client.delete("/api/media/9980006")
    assert response.status_code == 503
    assert await stored(api, 9_980_006) == (1, 1)


async def test_deletion_is_written_to_the_audit(api: Api, storage: FakeStorage) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_980_007, "Audit me")
    await api.client.delete("/api/media/9980007")
    rows = await sql(
        api,
        "SELECT action, target_type, target_id, result FROM audit_log "
        "WHERE target_id = '9980007' AND action = 'media.delete'",
    )
    assert rows == [("media.delete", "video", "9980007", "success")]


async def test_viewer_cannot_delete_but_operator_can(api: Api, storage: FakeStorage) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_980_008, "Roles")
    await add_video(api, job, 9_980_009, "Roles two")
    await sign_in(api, "del-viewer", ("viewer",))
    forbidden = await api.client.delete("/api/media/9980008")
    assert forbidden.status_code == 403
    assert await stored(api, 9_980_008) == (1, 1) and not storage.deleted
    await sign_in(api, "del-operator", ("operator",))
    assert (await api.client.delete("/api/media/9980009")).status_code == 204
    anonymous(api)
    assert (await api.client.delete("/api/media/9980008")).status_code == 401


# --- клиент удаления ------------------------------------------------------------------------


async def test_delete_objects_reports_unreachable_storage() -> None:
    cfg = S3Config("http://127.0.0.1:1", "videos", "GKagent", "agent-secret-0123456789")
    with pytest.raises(StorageError, match="unreachable"):
        await delete_objects(cfg, ["1/video.mp4"])


async def test_delete_objects_without_keys_does_nothing() -> None:
    cfg = S3Config("http://127.0.0.1:1", "videos", "GKagent", "agent-secret-0123456789")
    await delete_objects(cfg, [])


# --- удаление задания вместе с видео (11.19) ------------------------------------------------


async def stop_job(api: Api, job: int) -> None:
    await sql(api, "UPDATE jobs SET status = 'stopped' WHERE id = :j", j=job)


async def job_exists(api: Api, job: int) -> bool:
    return bool(await sql(api, "SELECT 1 FROM jobs WHERE id = :j", j=job))


async def test_purge_deletes_the_videos_of_the_job_and_then_the_job(
    api: Api, storage: FakeStorage
) -> None:
    job, other = await make_job(api), await make_job(api)
    await add_video(api, job, 9_990_001, "Purge one", thumb=True)
    await add_video(api, job, 9_990_002, "Purge two")
    await add_video(api, other, 9_990_003, "Other job video")
    await stop_job(api, job)
    response = await api.client.delete(f"/api/jobs/{job}", params={"purge_videos": "true"})
    assert response.status_code == 204
    assert response.headers["x-videos-deleted"] == "2"
    assert not await job_exists(api, job)
    assert sorted(storage.deleted) == sorted(
        [
            "/videos/9990001/video.mp4",
            "/videos/9990001/metadata.json",
            "/videos/9990001/thumb.jpg",
            "/videos/9990002/video.mp4",
            "/videos/9990002/metadata.json",
        ]
    )
    assert await stored(api, 9_990_001) == (0, 0) and await stored(api, 9_990_002) == (0, 0)
    # видео другого задания не тронуто
    assert await stored(api, 9_990_003) == (1, 1)
    assert (await search(api, q="Purge"))["total"] == 0
    assert (await search(api, q="Other job video"))["total"] == 1


async def test_a_plain_delete_keeps_videos_and_does_not_touch_the_storage(
    api: Api, storage: FakeStorage
) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_990_004, "Plain delete")
    await stop_job(api, job)
    response = await api.client.delete(f"/api/jobs/{job}")
    assert response.status_code == 204 and "x-videos-deleted" not in response.headers
    assert not storage.deleted
    assert (await search(api, q="Plain delete"))["total"] == 1


async def test_a_storage_failure_keeps_the_job_and_every_video(
    api: Api, storage: FakeStorage
) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_990_005, "Fail purge")
    await stop_job(api, job)
    storage.status = 500
    response = await api.client.delete(f"/api/jobs/{job}", params={"purge_videos": "true"})
    assert response.status_code == 502 and response.json()["code"] == "storage_error"
    assert await job_exists(api, job)
    assert await stored(api, 9_990_005) == (1, 1)
    storage.status = 204  # повтор проходит
    assert (
        await api.client.delete(f"/api/jobs/{job}", params={"purge_videos": "true"})
    ).status_code == 204
    assert not await job_exists(api, job)


async def test_a_running_job_is_not_purged_and_the_storage_is_not_touched(
    api: Api, storage: FakeStorage
) -> None:
    job = await make_job(api)  # running
    await add_video(api, job, 9_990_006, "Running purge")
    response = await api.client.delete(f"/api/jobs/{job}", params={"purge_videos": "true"})
    assert response.status_code == 409 and response.json()["code"] == "job_not_deletable"
    assert not storage.deleted and await stored(api, 9_990_006) == (1, 1)


async def test_purge_without_a_write_key_is_503_and_deletes_nothing(
    api: Api, storage: FakeStorage
) -> None:
    api.app.state.settings.s3_agent_secret = None
    job = await make_job(api)
    await add_video(api, job, 9_990_007, "No key purge")
    await stop_job(api, job)
    response = await api.client.delete(f"/api/jobs/{job}", params={"purge_videos": "true"})
    assert response.status_code == 503
    assert await job_exists(api, job)


async def test_purge_is_admin_only_and_audited_with_the_count(
    api: Api, storage: FakeStorage
) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_990_008, "Purge audit")
    await stop_job(api, job)
    await sign_in(api, "purge-operator", ("operator",))
    denied = await api.client.delete(f"/api/jobs/{job}", params={"purge_videos": "true"})
    assert denied.status_code == 403 and not storage.deleted
    await sign_in(api, "purge-admin", ("admin",))
    assert (
        await api.client.delete(f"/api/jobs/{job}", params={"purge_videos": "true"})
    ).status_code == 204
    rows = await sql(
        api,
        "SELECT details FROM audit_log WHERE action = 'job.delete' AND target_id = :t "
        "ORDER BY id DESC LIMIT 1",
        t=str(job),
    )
    assert rows[0][0]["purge_videos"] is True and rows[0][0]["videos_deleted"] == 1  # type: ignore[index]

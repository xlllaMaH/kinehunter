"""Клиент S3 и заливка видео (11.04) на фейковом хранилище (httpx.MockTransport)."""

import hashlib
import json
from pathlib import Path

import httpx
import pytest
from agent.downloader import FetchedFile, hash_file
from agent.s3 import S3Client, S3Error
from agent.storage import item_paths
from agent.uploader import (
    UploadError,
    build_s3_client,
    metadata_key,
    upload_item,
    video_key,
)
from fake_s3 import CFG, FakeS3, make_video


@pytest.fixture
def fake() -> FakeS3:
    return FakeS3()


def make_client(fake: FakeS3, part_size: int = 1000) -> S3Client:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    return S3Client(CFG, http, part_size=part_size, backoff_s=0)


async def test_head_of_a_missing_object_is_none(fake: FakeS3) -> None:
    assert await make_client(fake).head("1/video.mp4") is None


async def test_small_file_goes_in_one_put_with_metadata(fake: FakeS3, tmp_path: Path) -> None:
    path = tmp_path / "v.mp4"
    path.write_bytes(b"x" * 500)
    parts = await make_client(fake).put_file("1/video.mp4", path, "video/mp4", {"sha256": "abc"})
    assert parts == 1
    assert fake.objects["1/video.mp4"] == (b"x" * 500, {"sha256": "abc"})
    info = await make_client(fake).head("1/video.mp4")
    assert info is not None and info.size == 500 and info.metadata == {"sha256": "abc"}


async def test_large_file_goes_in_parts_and_is_reassembled(fake: FakeS3, tmp_path: Path) -> None:
    data = bytes(range(256)) * 10  # 2560 байт, части по 1000: 1000 + 1000 + 560
    path = tmp_path / "v.mp4"
    path.write_bytes(data)
    parts = await make_client(fake).put_file("2/video.mp4", path, "video/mp4", {"sha256": "h"})
    assert parts == 3
    assert fake.objects["2/video.mp4"] == (data, {"sha256": "h"})
    assert not fake.uploads  # ничего недозалитого не осталось


async def test_a_failed_part_aborts_the_multipart_upload(fake: FakeS3, tmp_path: Path) -> None:
    path = tmp_path / "v.mp4"
    path.write_bytes(b"y" * 2500)
    client = make_client(fake)
    original = fake.handle

    def flaky(request: httpx.Request) -> httpx.Response:
        if "partNumber=2" in request.url.query.decode():
            return httpx.Response(403, text="<Error><Code>AccessDenied</Code></Error>")
        return original(request)

    client = S3Client(
        CFG, httpx.AsyncClient(transport=httpx.MockTransport(flaky)), part_size=1000, backoff_s=0
    )
    with pytest.raises(S3Error, match="AccessDenied"):
        await client.put_file("3/video.mp4", path, "video/mp4")
    assert "3/video.mp4" not in fake.objects
    assert not fake.uploads  # абортнули: недозалитые части не занимают место
    assert ("DELETE", "3/video.mp4", "uploadId=u1") in fake.requests


async def test_5xx_is_retried_and_4xx_is_not(fake: FakeS3) -> None:
    client = make_client(fake)
    fake.fail_next = [503, 502]
    await client.put_bytes("4/metadata.json", b"{}", "application/json")
    assert fake.objects["4/metadata.json"][0] == b"{}"
    assert len(fake.requests) == 3
    fake.requests.clear()
    fake.fail_next = [403]
    with pytest.raises(S3Error):
        await client.put_bytes("5/metadata.json", b"{}", "application/json")
    assert len(fake.requests) == 1  # отказ в доступе не повторяется


async def test_gives_up_after_the_attempts(fake: FakeS3) -> None:
    fake.fail_next = [503] * 10
    with pytest.raises(S3Error, match="after 4 attempts"):
        await make_client(fake).put_bytes("6/x", b"1", "text/plain")
    assert len(fake.requests) == 4


# --- заливка видео --------------------------------------------------------------------------


async def test_upload_puts_the_video_and_its_metadata(fake: FakeS3, tmp_path: Path) -> None:
    sha = make_video(tmp_path, 42, b"v" * 2200)
    result = await upload_item(make_client(fake), tmp_path, 42)
    assert (result.key, result.size, result.sha256, result.skipped) == (
        video_key(42),
        2200,
        sha,
        False,
    )
    assert fake.objects[video_key(42)] == (b"v" * 2200, {"sha256": sha})
    assert json.loads(fake.objects[metadata_key(42)][0])["title"] == "Урок"


async def test_second_upload_does_not_send_the_video_again(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 7, b"z" * 3000)
    client = make_client(fake)
    await upload_item(client, tmp_path, 7)
    puts = [r for r in fake.requests if r[0] in {"PUT", "POST"} and r[1] == video_key(7)]
    fake.requests.clear()
    again = await upload_item(client, tmp_path, 7)
    assert again.skipped is True
    assert not [r for r in fake.requests if r[1] == video_key(7) and r[0] != "HEAD"]
    assert puts  # а в первый раз отправляли
    assert len([k for k in fake.objects if k == video_key(7)]) == 1


async def test_changed_file_replaces_the_object(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 8, b"a" * 1500)
    client = make_client(fake)
    await upload_item(client, tmp_path, 8)
    make_video_path = item_paths(tmp_path, 8)
    make_video_path.video.write_bytes(b"b" * 1500)
    size, sha = hash_file(make_video_path.video)
    make_video_path.metadata.write_text(json.dumps({"size": size, "sha256": sha}), encoding="utf-8")
    result = await upload_item(client, tmp_path, 8)
    assert result.skipped is False
    assert fake.objects[video_key(8)][0] == b"b" * 1500
    assert fake.objects[video_key(8)][1] == {"sha256": sha}


async def test_a_damaged_local_file_is_not_uploaded(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 9, b"c" * 1000)
    item_paths(tmp_path, 9).video.write_bytes(b"corrupted")  # sha256 в metadata.json не сойдётся
    with pytest.raises(UploadError, match="does not match"):
        await upload_item(make_client(fake), tmp_path, 9)
    assert not fake.objects


async def test_a_missing_file_is_an_upload_error(fake: FakeS3, tmp_path: Path) -> None:
    with pytest.raises(UploadError):
        await upload_item(make_client(fake), tmp_path, 10)


async def test_storage_failure_becomes_an_upload_error(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 11, b"d" * 100)
    fake.fail_next = [403]
    with pytest.raises(UploadError, match="403"):
        await upload_item(make_client(fake), tmp_path, 11)


def test_fetched_file_matches_what_hash_file_reports(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"abc")
    assert hash_file(path) == (3, hashlib.sha256(b"abc").hexdigest())
    assert FetchedFile(3, hashlib.sha256(b"abc").hexdigest()).size == 3


def test_client_is_built_only_when_s3_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.config import AgentSettings

    base = {
        "WORKER_NAME": "w",
        "COORDINATOR_URL": "http://c",
        "THREADS": "1",
        "STORAGE_PATH": "/data",
        "AGENT_ENROLLMENT_KEY": "k",
        "ALLOWED_TARGET_HOSTS": "mock",
    }
    for name, value in base.items():
        monkeypatch.setenv(name, value)
    http = httpx.AsyncClient()
    assert build_s3_client(AgentSettings(), http) is None  # type: ignore[call-arg]
    monkeypatch.setenv("S3_ENDPOINT", "http://garage:3900")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "GKagent")
    monkeypatch.setenv("S3_SECRET", "")  # пустой секрет из compose значит «не задан»
    assert build_s3_client(AgentSettings(), http) is None  # type: ignore[call-arg]
    monkeypatch.setenv("S3_SECRET", "agent-secret")
    client = build_s3_client(AgentSettings(), http)  # type: ignore[call-arg]
    assert client is not None and client.cfg.access_key == "GKagent"
    assert "agent-secret" not in repr(client.cfg)

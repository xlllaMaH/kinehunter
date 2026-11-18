"""Настоящие mp4-ролики мока (11.03): играбельный файл для части найденных видео."""

import hashlib
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from mock.config import Settings, get_settings
from mock.domain.catalog import Outcome, resolve
from mock.domain.clips import clips
from mock.domain.ids import slug_for
from mock.main import app
from mock.middleware.stats import STATS
from mock_hls_helpers import download_best

SETTINGS = Settings(seed=42, found_ratio=0.5, real_clip_ratio=0.5, segment_bytes=8_000)
OFF = Settings(seed=42, found_ratio=0.5, segment_bytes=8_000)


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    STATS.reset()
    yield TestClient(app)
    STATS.reset()
    app.dependency_overrides.clear()


def ids_with_clip(settings: Settings, want_clip: bool, count: int = 3) -> list[int]:
    found = [
        i
        for i in range(2000)
        if resolve(i, settings).outcome is Outcome.FOUND
        and (resolve(i, settings).clip is not None) is want_clip
    ]
    assert len(found) >= count
    return found[:count]


def test_clips_are_real_mp4_files() -> None:
    assert len(clips()) >= 3
    for data in clips():
        assert data[4:8] == b"ftyp"  # заголовок контейнера mp4
        assert 10_000 < len(data) < 1_000_000


def test_off_by_default() -> None:
    assert Settings().real_clip_ratio == 0
    assert all(resolve(i, OFF).clip is None for i in range(500))


def test_only_found_videos_get_a_clip() -> None:
    for i in range(2000):
        entry = resolve(i, SETTINGS)
        if entry.clip is not None:
            assert entry.outcome is Outcome.FOUND
            assert entry.size == len(clips()[entry.clip])


def test_ratio_is_roughly_respected() -> None:
    found = [resolve(i, SETTINGS) for i in range(4000) if resolve(i, SETTINGS).found]
    share = sum(e.clip is not None for e in found) / len(found)
    assert 0.35 < share < 0.65


def test_hls_segments_rebuild_the_exact_clip(client: TestClient) -> None:
    for video_id in ids_with_clip(SETTINGS, True):
        entry = resolve(video_id, SETTINGS)
        assert entry.clip is not None
        data = download_best(client, str(video_id))
        assert data == clips()[entry.clip]
        expected = client.get(f"/_admin/expected/{video_id}").json()
        assert expected["real_clip"] is True
        assert expected["sha256"] == hashlib.sha256(data).hexdigest()
        assert expected["size"] == len(data)


def test_every_quality_is_the_same_playable_file(client: TestClient) -> None:
    video_id = ids_with_clip(SETTINGS, True, 1)[0]
    entry = resolve(video_id, SETTINGS)
    assert entry.clip is not None
    for quality in (360, 720):
        media = client.get(f"/{video_id}/media.m3u8", params={"quality": quality}).text
        uris = [line for line in media.splitlines() if line and not line.startswith("#")]
        body = b"".join(client.get(f"/{video_id}/{uri}").content for uri in uris)
        assert body == clips()[entry.clip]


def test_other_videos_stay_random_bytes(client: TestClient) -> None:
    video_id = ids_with_clip(SETTINGS, False, 1)[0]
    data = download_best(client, str(video_id))
    assert data[4:8] != b"ftyp"
    assert client.get(f"/_admin/expected/{video_id}").json()["real_clip"] is False
    assert slug_for(42, video_id)  # страница по-прежнему строится

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from mock.config import Settings, get_settings
from mock.domain.catalog import Outcome, resolve
from mock.domain.ids import slug_for, uuid_for
from mock.main import app
from mock.middleware.stats import STATS, classify
from mock_hls_helpers import download_best

SETTINGS = Settings(seed=42, found_ratio=0.3, min_size=5_000, max_size=40_000, segment_bytes=8_000)


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    STATS.reset()
    yield TestClient(app)
    STATS.reset()
    app.dependency_overrides.clear()


def find_id(outcome: Outcome) -> int:
    for video_id in range(100_000):
        if resolve(video_id, SETTINGS).outcome is outcome:
            return video_id
    raise AssertionError(f"no id with outcome {outcome}")


# --- классификация путей (без HTTP) ---------------------------------------------------------


def test_every_kind_of_path_is_classified_with_the_numeric_id() -> None:
    seed, video_id = SETTINGS.seed, 1234
    slug, uuid = slug_for(seed, video_id), uuid_for(seed, video_id)
    assert classify("/1234", SETTINGS) == (video_id, "page")
    assert classify(f"/{slug}", SETTINGS) == (video_id, "page")
    assert classify("/1234/master.m3u8", SETTINGS) == (video_id, "manifest")
    assert classify(f"/{uuid}/master.m3u8", SETTINGS) == (video_id, "manifest")
    assert classify(f"/{uuid}/media.m3u8", SETTINGS) == (video_id, "media_playlist")
    assert classify("/1234/seg/720/3.ts", SETTINGS) == (video_id, "segment")
    assert classify(f"/{uuid}/seg/360/0.ts", SETTINGS) == (video_id, "segment")


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/_health",
        "/_admin/stats",
        "/abc",
        "/abc/master.m3u8",
        "/1234/unknown",
        "/1234/seg/720/x.ts",
        "/1234/seg/720/3.mp4",
        f"/{2**63}",
        "/00000000-0000-0000-0000-000000000000/master.m3u8",
    ],
)
def test_foreign_paths_are_not_counted(path: str) -> None:
    assert classify(path, SETTINGS) is None


def test_a_slug_of_another_seed_is_not_counted() -> None:
    assert classify(f"/{slug_for(SETTINGS.seed + 1, 7)}", SETTINGS) is None


def test_the_zero_id_is_counted_in_every_form() -> None:
    # id 0 ложно для Python: короткий адрес и uuid нулевого видео не должны пропадать
    assert classify(f"/{slug_for(SETTINGS.seed, 0)}", SETTINGS) == (0, "page")
    assert classify(f"/{uuid_for(SETTINGS.seed, 0)}/master.m3u8", SETTINGS) == (0, "manifest")


# --- учёт запросов --------------------------------------------------------------------------


def test_the_whole_agent_path_is_counted_per_kind(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    segments = client.get(f"/{video_id}/media.m3u8?quality=720").text.count("#EXTINF")
    STATS.reset()
    client.get(f"/{video_id}", follow_redirects=True)  # 308, затем страница по короткому адресу
    download_best(client, str(video_id))  # мастер, медиаплейлист, сегменты
    ids = client.get("/_admin/stats").json()["ids"]
    assert ids[str(video_id)] == {
        "page": {"200": 1, "308": 1},
        "manifest": {"200": 1},
        "media_playlist": {"200": 1},
        "segment": {"200": segments},
    }


def test_requests_by_uuid_and_by_number_land_in_the_same_counter(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    client.get(f"/{video_id}/master.m3u8")
    client.get(f"/{uuid_for(SETTINGS.seed, video_id)}/master.m3u8")
    stats = client.get("/_admin/stats").json()
    assert stats["ids"][str(video_id)] == {"manifest": {"200": 2}}


def test_statuses_of_every_kind_are_kept_apart(client: TestClient) -> None:
    forbidden = find_id(Outcome.FORBIDDEN)
    no_file = find_id(Outcome.NO_DOWNLOAD)
    client.get(f"/{forbidden}/master.m3u8")
    client.get(f"/{forbidden}/seg/720/0.ts")
    client.get(f"/{no_file}/master.m3u8")
    ids = client.get("/_admin/stats").json()["ids"]
    assert ids[str(forbidden)] == {"manifest": {"403": 1}, "segment": {"403": 1}}
    assert ids[str(no_file)] == {"manifest": {"404": 1}}


def test_a_missing_segment_is_counted_with_its_404(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    client.get(f"/{video_id}/seg/720/9999.ts")
    stats = client.get("/_admin/stats").json()["ids"][str(video_id)]
    assert stats == {"segment": {"404": 1}}


def test_service_requests_and_expected_do_not_count(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    client.get("/_health")
    client.get(f"/_admin/expected/{video_id}")
    client.get("/abc/master.m3u8")
    assert client.get("/_admin/stats").json() == {"total": 0, "ids": {}}


def test_the_total_is_the_sum_of_all_counters(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    download_best(client, str(video_id))
    stats = client.get("/_admin/stats").json()
    counted = sum(
        count
        for kinds in stats["ids"].values()
        for by_status in kinds.values()
        for count in by_status.values()
    )
    assert stats["total"] == counted > 3


# --- эталон ---------------------------------------------------------------------------------


def test_expected_tells_where_to_look_for_the_stream(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    expected = client.get(f"/_admin/expected/{video_id}").json()
    assert expected["slug"] == slug_for(SETTINGS.seed, video_id)
    assert expected["uuid"] == uuid_for(SETTINGS.seed, video_id)
    media = client.get(f"/{video_id}/media.m3u8?quality=720").text
    assert expected["segments"] == media.count("#EXTINF")


def test_expected_has_no_stream_data_when_there_is_no_stream(client: TestClient) -> None:
    expected = client.get(f"/_admin/expected/{find_id(Outcome.NO_DOWNLOAD)}").json()
    assert expected["segments"] is None
    assert expected["slug"] and expected["uuid"]  # адреса есть у любого id

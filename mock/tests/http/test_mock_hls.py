import hashlib
import re
from collections.abc import Iterator
from urllib.parse import parse_qs, urljoin, urlsplit

import pytest
from fastapi.testclient import TestClient
from mock.config import Settings, get_settings
from mock.domain.catalog import Outcome, resolve
from mock.domain.hls import BEST_QUALITY, QUALITIES, segment_count, variant
from mock.domain.ids import uuid_for
from mock.main import app
from mock.middleware.stats import STATS

SETTINGS = Settings(seed=42, found_ratio=0.3, min_size=5_000, max_size=60_000, segment_bytes=8_000)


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


def parse_master(text: str) -> list[dict[str, str]]:
    """Варианты мастер-плейлиста: атрибуты STREAM-INF и адрес медиаплейлиста."""
    lines = text.splitlines()
    result = []
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = dict(re.findall(r'([A-Z-]+)=("[^"]*"|[^,]*)', line.split(":", 1)[1]))
            result.append({**attrs, "URI": lines[i + 1]})
    return result


def best_variant(variants: list[dict[str, str]]) -> dict[str, str]:
    return max(variants, key=lambda v: int(v["BANDWIDTH"]))


def segment_uris(text: str) -> list[str]:
    return [line for line in text.splitlines() if line and not line.startswith("#")]


def download_best(client: TestClient, key: str) -> bytes:
    """То, что делает агент: мастер, лучший вариант, медиаплейлист, сегменты по порядку."""
    master_url = f"/{key}/master.m3u8"
    master = client.get(master_url)
    media_url = urljoin(master_url, best_variant(parse_master(master.text))["URI"])
    media = client.get(media_url)
    parts = []
    for uri in segment_uris(media.text):
        response = client.get(urljoin(urlsplit(media_url).path, uri))
        assert response.status_code == 200
        parts.append(response.content)
    return b"".join(parts)


# --- мастер-плейлист ------------------------------------------------------------------------


def test_master_playlist_has_the_variants_of_a_real_manifest(client: TestClient) -> None:
    response = client.get(f"/{find_id(Outcome.FOUND)}/master.m3u8")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    assert response.text.startswith("#EXTM3U\n")
    variants = parse_master(response.text)
    assert sorted(v["RESOLUTION"] for v in variants) == ["1280x720", "640x360"]
    for v in variants:
        assert v["URI"].startswith("media.m3u8?quality=")  # относительные пути, как у настоящего
        assert "avc1" in v["CODECS"]


def test_the_best_variant_is_not_first_or_last_by_accident(client: TestClient) -> None:
    variants = parse_master(client.get(f"/{find_id(Outcome.FOUND)}/master.m3u8").text)
    best = best_variant(variants)
    assert best["RESOLUTION"] == "1280x720"
    assert variants[0] is best  # в плейлисте он первый: разбор должен сравнивать, а не брать край
    assert int(best["BANDWIDTH"]) > min(int(v["BANDWIDTH"]) for v in variants)


def test_the_manifest_opens_by_numeric_id_and_by_uuid_with_the_same_content(
    client: TestClient,
) -> None:
    video_id = find_id(Outcome.FOUND)
    by_id = client.get(f"/{video_id}/master.m3u8")
    by_uuid = client.get(f"/{uuid_for(SETTINGS.seed, video_id)}/master.m3u8")
    assert by_id.status_code == by_uuid.status_code == 200
    assert by_id.text == by_uuid.text


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (Outcome.FORBIDDEN, 403),
        (Outcome.UNAUTHORIZED, 401),
        (Outcome.NOT_FOUND, 404),
        (Outcome.NO_DOWNLOAD, 404),
    ],
)
def test_manifest_status_follows_the_outcome(
    client: TestClient, outcome: Outcome, status: int
) -> None:
    video_id = find_id(outcome)
    assert client.get(f"/{video_id}/master.m3u8").status_code == status
    assert client.get(f"/{uuid_for(SETTINGS.seed, video_id)}/master.m3u8").status_code == status


def test_unauthorized_manifest_carries_the_challenge(client: TestClient) -> None:
    response = client.get(f"/{find_id(Outcome.UNAUTHORIZED)}/master.m3u8")
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "key",
    ["abc", "-5", "4a8bf906-3e20-4e1c-8d38-a046f89c1169", "00000000-0000-0000-0000-000000000000"],
)
def test_a_foreign_key_is_404(client: TestClient, key: str) -> None:
    assert client.get(f"/{key}/master.m3u8").status_code == 404


def test_a_uuid_of_another_seed_is_404(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    assert client.get(f"/{uuid_for(SETTINGS.seed + 1, video_id)}/master.m3u8").status_code == 404


# --- медиаплейлист --------------------------------------------------------------------------


def test_media_playlist_lists_all_segments_in_order(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    entry = resolve(video_id, SETTINGS)
    response = client.get(f"/{video_id}/media.m3u8?quality={BEST_QUALITY}&type=video")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    uris = segment_uris(response.text)
    assert uris == [f"seg/{BEST_QUALITY}/{i}.ts" for i in range(segment_count(entry.size, 8_000))]
    assert response.text.rstrip().endswith("#EXT-X-ENDLIST")
    assert response.text.count("#EXTINF:") == len(uris)


def test_variants_differ_in_size(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    sizes = {}
    for quality in QUALITIES:
        playlist = client.get(f"/{video_id}/media.m3u8?quality={quality}&type=video").text
        sizes[quality] = len(segment_uris(playlist))
    assert sizes[720] > sizes[360]


@pytest.mark.parametrize("query", ["quality=1080", "quality=0", "quality=-1"])
def test_an_unknown_quality_is_404(client: TestClient, query: str) -> None:
    assert client.get(f"/{find_id(Outcome.FOUND)}/media.m3u8?{query}").status_code == 404


def test_a_missing_or_garbled_quality_is_a_validation_error(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    assert client.get(f"/{video_id}/media.m3u8").status_code == 422
    assert client.get(f"/{video_id}/media.m3u8?quality=high").status_code == 422


def test_media_playlist_follows_the_outcome(client: TestClient) -> None:
    assert client.get(f"/{find_id(Outcome.FORBIDDEN)}/media.m3u8?quality=720").status_code == 403
    assert client.get(f"/{find_id(Outcome.NOT_FOUND)}/media.m3u8?quality=720").status_code == 404


# --- сегменты и сборка файла ----------------------------------------------------------------


def test_segments_have_declared_length_and_the_last_one_is_shorter(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    entry = resolve(video_id, SETTINGS)
    count = segment_count(entry.size, 8_000)
    for index in range(count):
        response = client.get(f"/{video_id}/seg/{BEST_QUALITY}/{index}.ts")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("video/mp2t")
        assert int(response.headers["content-length"]) == len(response.content)
    last = client.get(f"/{video_id}/seg/{BEST_QUALITY}/{count - 1}.ts").content
    assert len(last) == entry.size - 8_000 * (count - 1)


def test_the_best_variant_assembles_into_the_reference_file(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    body = download_best(client, str(video_id))
    expected = client.get(f"/_admin/expected/{video_id}").json()
    assert len(body) == expected["size"]
    assert hashlib.sha256(body).hexdigest() == expected["sha256"]


def test_the_agent_flow_by_uuid_gives_the_same_file(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    by_uuid = download_best(client, uuid_for(SETTINGS.seed, video_id))
    assert by_uuid == download_best(client, str(video_id))


def test_many_found_ids_assemble_into_their_reference_files(client: TestClient) -> None:
    found = [i for i in range(2_000) if resolve(i, SETTINGS).outcome is Outcome.FOUND][:12]
    for video_id in found:
        expected = client.get(f"/_admin/expected/{video_id}").json()
        body = download_best(client, str(video_id))
        assert hashlib.sha256(body).hexdigest() == expected["sha256"], video_id


def test_the_lower_variant_has_other_bytes_and_a_smaller_size(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    entry = resolve(video_id, SETTINGS)
    low = variant(360, entry.size)
    assert low is not None and low.size < entry.size
    low_bytes = b"".join(
        client.get(f"/{video_id}/seg/360/{i}.ts").content
        for i in range(segment_count(low.size, 8_000))
    )
    assert len(low_bytes) == low.size
    assert low_bytes != download_best(client, str(video_id))[: low.size]


def test_a_segment_out_of_range_or_of_an_unknown_quality_is_404(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    count = segment_count(resolve(video_id, SETTINGS).size, 8_000)
    assert client.get(f"/{video_id}/seg/{BEST_QUALITY}/{count}.ts").status_code == 404
    assert client.get(f"/{video_id}/seg/{BEST_QUALITY}/-1.ts").status_code == 404
    assert client.get(f"/{video_id}/seg/1080/0.ts").status_code == 404


def test_segments_follow_the_outcome(client: TestClient) -> None:
    assert client.get(f"/{find_id(Outcome.FORBIDDEN)}/seg/720/0.ts").status_code == 403
    assert client.get(f"/{find_id(Outcome.UNAUTHORIZED)}/seg/720/0.ts").status_code == 401
    assert client.get(f"/{find_id(Outcome.NO_DOWNLOAD)}/seg/720/0.ts").status_code == 404


def test_the_media_uri_query_is_what_the_master_promises(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    for v in parse_master(client.get(f"/{video_id}/master.m3u8").text):
        query = parse_qs(urlsplit(v["URI"]).query)
        assert query["type"] == ["video"]
        assert client.get(urljoin(f"/{video_id}/master.m3u8", v["URI"])).status_code == 200

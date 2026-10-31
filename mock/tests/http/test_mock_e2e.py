"""Сквозные сценарии мока: то, что делает агент (страница, манифест, сегменты, sha)."""

import hashlib
from collections.abc import Iterator
from urllib.parse import urljoin, urlsplit

import pytest
from fastapi.testclient import TestClient
from mock.config import Settings, get_settings
from mock.domain.catalog import Outcome, resolve
from mock.main import app
from mock.middleware.stats import STATS
from mock_hls_helpers import (
    best_variant,
    download_best,
    manifest_link,
    open_page,
    page_title,
    parse_master,
    segment_uris,
)

SETTINGS = Settings(seed=7, found_ratio=0.3, min_size=1000, max_size=60_000, segment_bytes=8_000)


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    STATS.reset()
    yield TestClient(app)
    app.dependency_overrides.clear()
    STATS.reset()


def found_ids(count: int) -> list[int]:
    ids = [i for i in range(10_000) if resolve(i, SETTINGS).outcome is Outcome.FOUND]
    return ids[:count]


def manifest_path(client: TestClient, video_id: int) -> str:
    link = manifest_link(open_page(client, video_id).text)
    assert link is not None
    return urlsplit(link).path


def segment_paths(client: TestClient, manifest: str) -> list[str]:
    master = client.get(manifest)
    media_path = urljoin(manifest, best_variant(parse_master(master.text))["URI"])
    media = client.get(media_path)
    return [urljoin(urlsplit(media_path).path, uri) for uri in segment_uris(media.text)]


def test_agent_flow_page_manifest_segments_sha(client: TestClient) -> None:
    video_id = found_ids(1)[0]
    page = open_page(client, video_id)
    assert page_title(page.text) == resolve(video_id, SETTINGS).title
    manifest = manifest_path(client, video_id)
    body = b"".join(client.get(path).content for path in segment_paths(client, manifest))
    expected = client.get(f"/_admin/expected/{video_id}").json()
    assert len(body) == expected["size"]
    assert hashlib.sha256(body).hexdigest() == expected["sha256"]


def test_agent_flow_for_many_found_ids(client: TestClient) -> None:
    for video_id in found_ids(15):
        expected = client.get(f"/_admin/expected/{video_id}").json()
        body = download_best(client, str(video_id))
        assert hashlib.sha256(body).hexdigest() == expected["sha256"], video_id


def test_interrupted_download_resumes_from_the_next_segment(client: TestClient) -> None:
    video_id = found_ids(1)[0]
    paths = segment_paths(client, manifest_path(client, video_id))
    assert len(paths) >= 2
    expected = client.get(f"/_admin/expected/{video_id}").json()
    done = b"".join(client.get(path).content for path in paths[:1])  # «оборванный» .part
    rest = b"".join(client.get(path).content for path in paths[1:])
    assert hashlib.sha256(done + rest).hexdigest() == expected["sha256"]


def test_the_same_segment_requested_twice_gives_the_same_bytes(client: TestClient) -> None:
    video_id = found_ids(1)[0]
    path = segment_paths(client, manifest_path(client, video_id))[0]
    assert client.get(path).content == client.get(path).content


def snapshot(client: TestClient, ids: range) -> list[tuple[int, str, bytes]]:
    result = []
    for i in ids:
        page = open_page(client, i)
        body = b""
        if page.status_code == 200 and manifest_link(page.text):
            body = download_best(client, str(i))
        result.append((page.status_code, page.text, body))
    return result


def test_same_seed_gives_identical_pages_and_files(client: TestClient) -> None:
    ids = range(100)
    assert snapshot(client, ids) == snapshot(client, ids)


def test_different_seed_gives_different_catalog(client: TestClient) -> None:
    other = Settings(seed=8, found_ratio=0.3, min_size=1000, max_size=60_000)
    ids = range(300)
    same_seed = [resolve(i, SETTINGS).outcome for i in ids]
    other_seed = [resolve(i, other).outcome for i in ids]
    assert same_seed != other_seed

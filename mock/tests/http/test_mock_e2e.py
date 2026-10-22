"""Сквозные сценарии мока: то, что делает агент (страница -> ссылка -> докачка -> sha)."""

import hashlib
import json
import re
from collections.abc import Iterator
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from mock.config import Settings, get_settings
from mock.domain.catalog import Outcome, resolve
from mock.main import app
from mock.middleware.stats import STATS

SETTINGS = Settings(seed=7, found_ratio=0.3, min_size=1000, max_size=60_000)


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


def file_path_from_page(html: str) -> str:
    match = re.search(r'<script type="application/json" id="video-data">(.*?)</script>', html)
    assert match
    return urlsplit(json.loads(match.group(1))["file_url"]).path


def download_in_ranges(client: TestClient, path: str, size: int, chunk: int) -> bytes:
    parts = []
    for first in range(0, size, chunk):
        last = min(first + chunk, size) - 1
        response = client.get(path, headers={"Range": f"bytes={first}-{last}"})
        assert response.status_code == 206
        parts.append(response.content)
    return b"".join(parts)


def test_byte_by_byte_ranges_match_start_of_file(client: TestClient) -> None:
    path = file_path_from_page(client.get(f"/{found_ids(1)[0]}").text)
    whole = client.get(path).content
    pieces = [client.get(path, headers={"Range": f"bytes={i}-{i}"}).content for i in range(60)]
    assert b"".join(pieces) == whole[:60]


@pytest.mark.parametrize("chunk", [4096, 100_000])
def test_agent_flow_ranged_download_matches_reference(client: TestClient, chunk: int) -> None:
    video_id = found_ids(1)[0]
    page = client.get(f"/{video_id}")
    path = file_path_from_page(page.text)
    size = int(client.head(path).headers["content-length"])
    body = download_in_ranges(client, path, size, chunk)
    expected = client.get(f"/_admin/expected/{video_id}").json()
    assert len(body) == expected["size"] == size
    assert hashlib.sha256(body).hexdigest() == expected["sha256"]


def test_agent_flow_for_many_found_ids(client: TestClient) -> None:
    for video_id in found_ids(15):
        path = file_path_from_page(client.get(f"/{video_id}").text)
        expected = client.get(f"/_admin/expected/{video_id}").json()
        body = client.get(path).content
        assert hashlib.sha256(body).hexdigest() == expected["sha256"], video_id


def test_interrupted_download_resumes_from_part_size(client: TestClient) -> None:
    video_id = found_ids(1)[0]
    path = file_path_from_page(client.get(f"/{video_id}").text)
    expected = client.get(f"/_admin/expected/{video_id}").json()
    part = client.get(path, headers={"Range": "bytes=0-1233"}).content  # «оборванный» .part
    rest = client.get(path, headers={"Range": f"bytes={len(part)}-"}).content
    assert hashlib.sha256(part + rest).hexdigest() == expected["sha256"]


def snapshot(client: TestClient, ids: range) -> list[tuple[int, str, bytes]]:
    result = []
    for i in ids:
        page = client.get(f"/{i}")
        body = client.get(f"/media/{i}/video.mp4").content if page.status_code == 200 else b""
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

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from mock.config import Settings, get_settings
from mock.domain.catalog import Outcome, resolve
from mock.main import app
from mock.middleware.stats import STATS

SETTINGS = Settings(seed=42, found_ratio=0.3, min_size=5_000, max_size=40_000, segment_bytes=8_000)


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    STATS.reset()
    yield TestClient(app)
    STATS.reset()
    app.dependency_overrides.clear()


def segment_path() -> str:
    video_id = next(i for i in range(100_000) if resolve(i, SETTINGS).outcome is Outcome.FOUND)
    return f"/{video_id}/seg/360/0.ts"


def test_a_full_segment_says_it_accepts_ranges(client: TestClient) -> None:
    response = client.get(segment_path())
    assert response.status_code == 200
    assert response.headers["Accept-Ranges"] == "bytes"
    assert "Content-Range" not in response.headers


def test_a_range_gives_206_with_exactly_those_bytes(client: TestClient) -> None:
    path = segment_path()
    full = client.get(path).content
    response = client.get(path, headers={"Range": "bytes=100-299"})
    assert response.status_code == 206
    assert response.content == full[100:300]
    assert response.headers["Content-Range"] == f"bytes 100-299/{len(full)}"
    assert response.headers["Content-Length"] == "200"


def test_an_open_range_and_a_suffix_range_reach_the_end(client: TestClient) -> None:
    path = segment_path()
    full = client.get(path).content
    tail = client.get(path, headers={"Range": "bytes=7000-"})
    assert tail.status_code == 206
    assert tail.content == full[7000:]
    last = client.get(path, headers={"Range": "bytes=-50"})
    assert last.content == full[-50:]
    assert last.headers["Content-Range"] == f"bytes {len(full) - 50}-{len(full) - 1}/{len(full)}"


def test_a_range_past_the_end_is_416_with_the_size(client: TestClient) -> None:
    path = segment_path()
    size = len(client.get(path).content)
    response = client.get(path, headers={"Range": f"bytes={size}-"})
    assert response.status_code == 416
    assert response.headers["Content-Range"] == f"bytes */{size}"


def test_a_range_we_do_not_understand_gets_the_whole_segment(client: TestClient) -> None:
    path = segment_path()
    full = client.get(path).content
    response = client.get(path, headers={"Range": "bytes=0-5,10-20"})
    assert response.status_code == 200
    assert response.content == full


def test_pieces_by_ranges_glue_into_the_same_segment(client: TestClient) -> None:
    path = segment_path()
    full = client.get(path).content
    pieces = b"".join(
        client.get(path, headers={"Range": f"bytes={a}-{a + 2999}"}).content
        for a in range(0, len(full), 3000)
    )
    assert pieces == full


def test_a_206_is_counted_in_the_stats_as_a_segment(client: TestClient) -> None:
    path = segment_path()
    client.get(path, headers={"Range": "bytes=0-9"})
    ids = STATS.snapshot()["ids"]
    kinds = next(iter(ids.values()))  # type: ignore[union-attr]
    assert kinds["segment"] == {"206": 1}

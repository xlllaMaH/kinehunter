import hashlib
import json
import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from mock.config import Settings, get_settings
from mock.domain.catalog import TRICKY_TITLES, Outcome, resolve
from mock.domain.content import expected_sha256
from mock.main import app
from mock.middleware.stats import STATS

SETTINGS = Settings(seed=42, found_ratio=0.3, min_size=1000, max_size=60_000)


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    STATS.reset()
    yield TestClient(app)
    STATS.reset()
    app.dependency_overrides.clear()


def find_id(outcome: Outcome, title: str | None = None) -> int:
    for video_id in range(100_000):
        entry = resolve(video_id, SETTINGS)
        if entry.outcome is outcome and (title is None or entry.title == title):
            return video_id
    raise AssertionError(f"no id with outcome {outcome}")


def page_data(html: str) -> dict[str, object]:
    match = re.search(r'<script type="application/json" id="video-data">(.*?)</script>', html)
    assert match
    data: dict[str, object] = json.loads(match.group(1))
    return data


def test_found_page_has_og_tags_and_file_link(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    entry = resolve(video_id, SETTINGS)
    response = client.get(f"/{video_id}")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert 'property="og:title"' in response.text
    assert f'content="http://testserver/{video_id}"' in response.text
    data = page_data(response.text)
    assert data == {
        "id": video_id,
        "title": entry.title,
        "file_url": f"http://testserver/media/{video_id}/video.mp4",
        "mime": "video/mp4",
        "size": entry.size,
    }


def test_page_without_download_link_has_null_file_url(client: TestClient) -> None:
    response = client.get(f"/{find_id(Outcome.NO_DOWNLOAD)}")
    assert response.status_code == 200
    data = page_data(response.text)
    assert data["file_url"] is None
    assert data["size"] is None


def test_forbidden_returns_403(client: TestClient) -> None:
    assert client.get(f"/{find_id(Outcome.FORBIDDEN)}").status_code == 403


def test_unauthorized_returns_401_with_challenge(client: TestClient) -> None:
    response = client.get(f"/{find_id(Outcome.UNAUTHORIZED)}")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_not_found_returns_404(client: TestClient) -> None:
    assert client.get(f"/{find_id(Outcome.NOT_FOUND)}").status_code == 404


def test_non_numeric_and_negative_paths_return_404(client: TestClient) -> None:
    assert client.get("/abc").status_code == 404
    assert client.get("/-5").status_code == 404


def test_page_is_deterministic(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    assert client.get(f"/{video_id}").text == client.get(f"/{video_id}").text


def test_tricky_title_cannot_break_out_of_html_or_script(client: TestClient) -> None:
    script_title = next(t for t in TRICKY_TITLES if t.startswith("<script>"))
    video_id = find_id(Outcome.FOUND, script_title)
    response = client.get(f"/{video_id}")
    assert "<script>alert" not in response.text
    assert page_data(response.text)["title"] == script_title


def test_file_has_declared_length_etag_and_matching_bytes(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    entry = resolve(video_id, SETTINGS)
    response = client.get(f"/media/{video_id}/video.mp4")
    assert response.status_code == 200
    assert response.headers["content-type"] == "video/mp4"
    assert int(response.headers["content-length"]) == entry.size
    assert len(response.content) == entry.size
    digest = hashlib.sha256(response.content).hexdigest()
    assert digest == expected_sha256(SETTINGS.seed, video_id, entry.size)
    assert response.headers["etag"] == f'"{digest}"'


def test_file_is_deterministic(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    first = client.get(f"/media/{video_id}/video.mp4").content
    assert client.get(f"/media/{video_id}/video.mp4").content == first


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (Outcome.FORBIDDEN, 403),
        (Outcome.UNAUTHORIZED, 401),
        (Outcome.NOT_FOUND, 404),
        (Outcome.NO_DOWNLOAD, 404),
    ],
)
def test_file_status_for_other_outcomes(client: TestClient, outcome: Outcome, status: int) -> None:
    assert client.get(f"/media/{find_id(outcome)}/video.mp4").status_code == status


def full_file(client: TestClient, video_id: int) -> bytes:
    return client.get(f"/media/{video_id}/video.mp4").content


def test_full_response_advertises_range_support(client: TestClient) -> None:
    response = client.get(f"/media/{find_id(Outcome.FOUND)}/video.mp4")
    assert response.headers["accept-ranges"] == "bytes"


@pytest.mark.parametrize(
    ("header", "first", "last"),
    [("bytes=0-99", 0, 99), ("bytes=100-", 100, None), ("bytes=-50", None, None)],
)
def test_range_returns_206_with_matching_bytes(
    client: TestClient, header: str, first: int, last: int | None
) -> None:
    video_id = find_id(Outcome.FOUND)
    size = resolve(video_id, SETTINGS).size
    whole = full_file(client, video_id)
    if header == "bytes=-50":
        first, last = size - 50, size - 1
    elif last is None:
        last = size - 1
    response = client.get(f"/media/{video_id}/video.mp4", headers={"Range": header})
    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes {first}-{last}/{size}"
    assert int(response.headers["content-length"]) == last - first + 1
    assert response.content == whole[first : last + 1]
    assert response.headers["etag"].strip('"') == hashlib.sha256(whole).hexdigest()


def test_range_end_beyond_size_is_clamped(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    size = resolve(video_id, SETTINGS).size
    response = client.get(
        f"/media/{video_id}/video.mp4", headers={"Range": f"bytes={size - 10}-{size * 10}"}
    )
    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes {size - 10}-{size - 1}/{size}"
    assert len(response.content) == 10


def test_range_start_beyond_size_returns_416(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    size = resolve(video_id, SETTINGS).size
    response = client.get(f"/media/{video_id}/video.mp4", headers={"Range": f"bytes={size}-"})
    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{size}"


def test_unparsable_range_is_ignored(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    response = client.get(f"/media/{video_id}/video.mp4", headers={"Range": "bytes=0-1,5-6"})
    assert response.status_code == 200
    assert len(response.content) == resolve(video_id, SETTINGS).size


def test_resume_from_partial_download_matches_full_file(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    whole = full_file(client, video_id)
    head = client.get(f"/media/{video_id}/video.mp4", headers={"Range": "bytes=0-499"}).content
    tail = client.get(f"/media/{video_id}/video.mp4", headers={"Range": "bytes=500-"}).content
    assert head + tail == whole


def test_range_on_forbidden_file_still_returns_403(client: TestClient) -> None:
    video_id = find_id(Outcome.FORBIDDEN)
    response = client.get(f"/media/{video_id}/video.mp4", headers={"Range": "bytes=0-9"})
    assert response.status_code == 403


def test_head_returns_same_headers_as_get_without_body(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    get = client.get(f"/media/{video_id}/video.mp4")
    head = client.head(f"/media/{video_id}/video.mp4")
    assert head.status_code == 200
    assert head.content == b""
    for name in ("content-length", "content-type", "etag", "accept-ranges"):
        assert head.headers[name] == get.headers[name]


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (Outcome.FORBIDDEN, 403),
        (Outcome.UNAUTHORIZED, 401),
        (Outcome.NOT_FOUND, 404),
        (Outcome.NO_DOWNLOAD, 404),
    ],
)
def test_head_status_for_other_outcomes(client: TestClient, outcome: Outcome, status: int) -> None:
    assert client.head(f"/media/{find_id(outcome)}/video.mp4").status_code == status


def test_stats_count_requests_per_id_kind_and_status(client: TestClient) -> None:
    found = find_id(Outcome.FOUND)
    forbidden = find_id(Outcome.FORBIDDEN)
    client.get(f"/{found}")
    client.get(f"/media/{found}/video.mp4")
    client.get(f"/media/{found}/video.mp4", headers={"Range": "bytes=0-9"})
    client.head(f"/media/{found}/video.mp4")
    client.get(f"/{forbidden}")
    stats = client.get("/_admin/stats").json()
    assert stats["total"] == 5
    assert stats["ids"][str(found)] == {
        "page": {"200": 1},
        "file": {"200": 1, "206": 1},
        "file_head": {"200": 1},
    }
    assert stats["ids"][str(forbidden)] == {"page": {"403": 1}}


def test_stats_ignore_service_paths(client: TestClient) -> None:
    client.get("/_health")
    client.get("/_admin/stats")
    client.get("/abc")
    assert client.get("/_admin/stats").json() == {"total": 0, "ids": {}}


def test_stats_count_404_for_unknown_id(client: TestClient) -> None:
    missing = find_id(Outcome.NOT_FOUND)
    client.get(f"/{missing}")
    client.get(f"/{missing}")
    assert client.get("/_admin/stats").json()["ids"][str(missing)] == {"page": {"404": 2}}


def test_expected_matches_downloaded_file(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    expected = client.get(f"/_admin/expected/{video_id}").json()
    body = client.get(f"/media/{video_id}/video.mp4").content
    assert expected["outcome"] == "found"
    assert expected["size"] == len(body)
    assert expected["sha256"] == hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize(
    "outcome", [Outcome.FORBIDDEN, Outcome.UNAUTHORIZED, Outcome.NO_DOWNLOAD, Outcome.NOT_FOUND]
)
def test_expected_has_no_file_data_without_a_file(client: TestClient, outcome: Outcome) -> None:
    video_id = find_id(outcome)
    expected = client.get(f"/_admin/expected/{video_id}").json()
    assert expected["outcome"] == outcome.value
    assert expected["size"] is None
    assert expected["sha256"] is None


def test_expected_returns_tricky_title_unchanged(client: TestClient) -> None:
    control_title = next(t for t in TRICKY_TITLES if "\x00" in t)
    video_id = find_id(Outcome.FOUND, control_title)
    assert client.get(f"/_admin/expected/{video_id}").json()["title"] == control_title


def test_expected_requests_are_not_counted_in_stats(client: TestClient) -> None:
    client.get(f"/_admin/expected/{find_id(Outcome.FOUND)}")
    assert client.get("/_admin/stats").json()["total"] == 0


def test_reset_clears_stats(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    client.get(f"/{video_id}")
    assert client.get("/_admin/stats").json()["total"] == 1
    response = client.post("/_admin/reset")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert client.get("/_admin/stats").json() == {"total": 0, "ids": {}}


def test_reset_does_not_change_catalog_or_files(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    before = client.get(f"/media/{video_id}/video.mp4").content
    client.post("/_admin/reset")
    assert client.get(f"/media/{video_id}/video.mp4").content == before


def test_reset_requires_post(client: TestClient) -> None:
    assert client.get("/_admin/reset").status_code == 405

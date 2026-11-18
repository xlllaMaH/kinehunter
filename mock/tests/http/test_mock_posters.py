"""Постеры мока (11.15): `twitter:image` страницы ведёт на настоящий JPEG."""

import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from mock.config import Settings, get_settings
from mock.domain.catalog import Outcome, resolve
from mock.domain.clips import poster_for, posters
from mock.domain.ids import slug_for, uuid_for
from mock.main import app
from mock.middleware.stats import STATS

SETTINGS = Settings(seed=42, found_ratio=0.4, real_clip_ratio=0.5)


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    STATS.reset()
    yield TestClient(app)
    STATS.reset()
    app.dependency_overrides.clear()


def find(outcome: Outcome, *, clip: bool | None = None) -> int:
    for video_id in range(5000):
        entry = resolve(video_id, SETTINGS)
        if entry.outcome is outcome and (clip is None or (entry.clip is not None) is clip):
            return video_id
    raise AssertionError(f"no id for {outcome} clip={clip}")


def test_posters_are_real_jpeg_files() -> None:
    assert len(posters()) >= 3
    for image in posters():
        assert image[:3] == bytes([0xFF, 0xD8, 0xFF]) and 1_000 < len(image) < 200_000


def test_the_page_poster_link_leads_to_a_jpeg(client: TestClient) -> None:
    video_id = find(Outcome.FOUND)
    page = client.get(f"/{slug_for(SETTINGS.seed, video_id)}")
    link = re.search(r'name="twitter:image" content="([^"]+)"', page.text)
    assert link is not None
    path = link.group(1).removeprefix("http://testserver")
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content[:3] == bytes([0xFF, 0xD8, 0xFF])


def test_a_real_clip_gets_the_poster_of_its_own_frame(client: TestClient) -> None:
    video_id = find(Outcome.FOUND, clip=True)
    entry = resolve(video_id, SETTINGS)
    response = client.get(f"/posters/{uuid_for(SETTINGS.seed, video_id)}/poster.jpg")
    assert response.content == poster_for(video_id, entry.clip)
    assert response.content == posters()[entry.clip]  # type: ignore[index]


def test_random_byte_videos_have_a_poster_too_and_it_is_stable(client: TestClient) -> None:
    video_id = find(Outcome.FOUND, clip=False)
    url = f"/posters/{uuid_for(SETTINGS.seed, video_id)}/poster.jpg"
    first, second = client.get(url), client.get(url)
    assert first.status_code == 200 and first.content == second.content


def test_a_page_without_a_download_link_still_has_a_poster(client: TestClient) -> None:
    video_id = find(Outcome.NO_DOWNLOAD)
    response = client.get(f"/posters/{uuid_for(SETTINGS.seed, video_id)}/poster.jpg")
    assert response.status_code == 200


@pytest.mark.parametrize(
    ("outcome", "status"),
    [(Outcome.NOT_FOUND, 404), (Outcome.FORBIDDEN, 403), (Outcome.UNAUTHORIZED, 401)],
)
def test_other_outcomes_answer_like_the_page(
    client: TestClient, outcome: Outcome, status: int
) -> None:
    video_id = find(outcome)
    response = client.get(f"/posters/{uuid_for(SETTINGS.seed, video_id)}/poster.jpg")
    assert response.status_code == status


def test_an_unknown_key_is_404(client: TestClient) -> None:
    assert client.get("/posters/not-a-uuid/poster.jpg").status_code == 404

import hashlib
import html
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from mock.config import Settings, get_settings
from mock.domain.catalog import TRICKY_TITLES, Outcome, resolve
from mock.domain.ids import slug_for, uuid_for
from mock.main import app
from mock.middleware.stats import STATS
from mock_hls_helpers import download_best, manifest_link, open_page, page_title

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


# --- страница -------------------------------------------------------------------------------


def test_the_numeric_address_redirects_to_the_short_one(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    response = client.get(f"/{video_id}", follow_redirects=False)
    assert response.status_code == 308
    assert response.headers["location"] == f"/{slug_for(SETTINGS.seed, video_id)}"


def test_the_short_address_serves_the_page(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    response = open_page(client, video_id)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert str(response.url).endswith(f"/{slug_for(SETTINGS.seed, video_id)}")


def test_found_page_has_the_title_player_tags_and_the_manifest_link(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    entry = resolve(video_id, SETTINGS)
    page = open_page(client, video_id).text
    assert page_title(page) == entry.title
    uuid = uuid_for(SETTINGS.seed, video_id)
    assert f'<meta name="twitter:player" content="http://testserver/embed/{uuid}">' in page
    assert 'name="twitter:card" content="player"' in page
    assert manifest_link(page) == f"http://testserver/{uuid}/master.m3u8"


def test_the_manifest_link_of_a_page_opens_the_stream(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    link = manifest_link(open_page(client, video_id).text)
    assert link is not None
    response = client.get(link.removeprefix("http://testserver"))
    assert response.status_code == 200
    assert response.text.startswith("#EXTM3U")


def test_page_without_a_download_has_a_title_but_no_manifest_link(client: TestClient) -> None:
    video_id = find_id(Outcome.NO_DOWNLOAD)
    page = open_page(client, video_id)
    assert page.status_code == 200
    assert page_title(page.text) == resolve(video_id, SETTINGS).title
    assert manifest_link(page.text) is None


@pytest.mark.parametrize(
    ("outcome", "status"),
    [(Outcome.FORBIDDEN, 403), (Outcome.UNAUTHORIZED, 401), (Outcome.NOT_FOUND, 404)],
)
def test_pages_without_content_answer_with_the_outcome_status(
    client: TestClient, outcome: Outcome, status: int
) -> None:
    video_id = find_id(outcome)
    assert client.get(f"/{video_id}", follow_redirects=False).status_code == status
    # тот же ответ и на короткий адрес: статус определяется видео, а не формой адреса
    assert client.get(f"/{slug_for(SETTINGS.seed, video_id)}").status_code == status


def test_unauthorized_page_carries_the_challenge(client: TestClient) -> None:
    response = client.get(f"/{find_id(Outcome.UNAUTHORIZED)}", follow_redirects=False)
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "path",
    ["/abc", "/-5", "/1" * 5, "/" + "1" * 22, "/" + "z" * 22, "/ключ"],
)
def test_foreign_short_addresses_are_404(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


def test_a_slug_of_another_seed_is_404(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    assert client.get(f"/{slug_for(SETTINGS.seed + 1, video_id)}").status_code == 404


def test_page_is_deterministic(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    assert open_page(client, video_id).text == open_page(client, video_id).text


def test_tricky_title_cannot_break_out_of_the_html(client: TestClient) -> None:
    script_title = next(t for t in TRICKY_TITLES if t.startswith("<script>"))
    video_id = find_id(Outcome.FOUND, script_title)
    page = open_page(client, video_id).text
    assert "<script>alert" not in page
    assert "&lt;script&gt;" in page
    assert page_title(page) == script_title  # после снятия экранирования название прежнее


def test_every_tricky_title_survives_the_page_round_trip(client: TestClient) -> None:
    for title in TRICKY_TITLES:
        video_id = find_id(Outcome.FOUND, title)
        page = open_page(client, video_id).text
        assert page_title(page) == title
        assert html.escape(title, quote=True) in page


# --- статистика -----------------------------------------------------------------------------


def test_stats_count_requests_per_id_and_status(client: TestClient) -> None:
    found = find_id(Outcome.FOUND)
    forbidden = find_id(Outcome.FORBIDDEN)
    client.get(f"/{found}", follow_redirects=False)
    client.get(f"/{forbidden}", follow_redirects=False)
    stats = client.get("/_admin/stats").json()
    assert stats["total"] == 2
    assert stats["ids"][str(found)] == {"page": {"308": 1}}
    assert stats["ids"][str(forbidden)] == {"page": {"403": 1}}


def test_stats_ignore_service_paths(client: TestClient) -> None:
    client.get("/_health")
    client.get("/_admin/stats")
    client.get("/abc")
    assert client.get("/_admin/stats").json() == {"total": 0, "ids": {}, "workers": {}}


def test_stats_count_404_for_unknown_id(client: TestClient) -> None:
    missing = find_id(Outcome.NOT_FOUND)
    client.get(f"/{missing}")
    client.get(f"/{missing}")
    assert client.get("/_admin/stats").json()["ids"][str(missing)] == {"page": {"404": 2}}


# --- эталоны --------------------------------------------------------------------------------


def test_expected_matches_the_assembled_file(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    expected = client.get(f"/_admin/expected/{video_id}").json()
    body = download_best(client, str(video_id))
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


# --- сброс ----------------------------------------------------------------------------------


def test_reset_clears_stats(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    client.get(f"/{video_id}", follow_redirects=False)
    assert client.get("/_admin/stats").json()["total"] == 1
    response = client.post("/_admin/reset")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert client.get("/_admin/stats").json() == {"total": 0, "ids": {}, "workers": {}}


def test_reset_does_not_change_catalog_or_files(client: TestClient) -> None:
    video_id = find_id(Outcome.FOUND)
    before = download_best(client, str(video_id))
    client.post("/_admin/reset")
    assert download_best(client, str(video_id)) == before


def test_reset_requires_post(client: TestClient) -> None:
    assert client.get("/_admin/reset").status_code == 405


def test_an_id_beyond_the_supported_range_is_404_not_a_server_error(client: TestClient) -> None:
    too_big = 2**63
    assert client.get(f"/{too_big}", follow_redirects=False).status_code == 404
    assert client.get(f"/{too_big}/master.m3u8").status_code == 404
    assert client.get(f"/{too_big}/media.m3u8?quality=720").status_code == 404
    assert client.get(f"/{too_big}/seg/720/0.ts").status_code == 404

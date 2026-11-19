"""«Загрузки» (11.08, 11.09): поиск скачанных видео, доступность и ссылка на просмотр."""

from urllib.parse import parse_qs, urlsplit

import pytest
from coordinator_stack import Api, anonymous, sign_in
from pydantic import SecretStr
from sqlalchemy import text

pytestmark = pytest.mark.integration

SHA = "a" * 64


@pytest.fixture(autouse=True)
def storage_settings(api: Api) -> None:
    """Хранилище настроено: читающий ключ и адрес (координатор только подписывает ссылки)."""
    settings = api.app.state.settings
    settings.s3_endpoint = "http://garage:3900"
    settings.s3_read_key_id = "GKread"
    settings.s3_read_secret = SecretStr("read-secret")


async def sql(api: Api, query: str, **params: object) -> list[tuple[object, ...]]:
    async with api.app.state.session_factory() as session, session.begin():
        result = await session.execute(text(query), params)
        return [tuple(r) for r in result.all()] if result.returns_rows else []


async def make_job(api: Api) -> int:
    rows = await sql(
        api,
        "INSERT INTO jobs (name, range_start, status) VALUES ('media', 0, 'running') RETURNING id",
    )
    return int(rows[0][0])  # type: ignore[arg-type]


async def add_video(
    api: Api,
    job_id: int,
    external_id: int,
    title: str | None,
    *,
    uploaded: bool = True,
    worker: int | None = None,
    sha: str = SHA,
    thumb: bool = False,
) -> None:
    """Скачанное видео: элемент, метаданные, загрузка и файл (залитый в S3 или только на томе)."""
    item_id = int(
        (
            await sql(
                api,
                "INSERT INTO items (job_id, external_id, status) VALUES (:j, :e, 'completed') "
                "RETURNING id",
                j=job_id,
                e=external_id,
            )
        )[0][0]  # type: ignore[arg-type]
    )
    if title is not None:
        await sql(
            api,
            "INSERT INTO media_metadata (item_id, title, page_url) VALUES (:i, :t, 'http://x')",
            i=item_id,
            t=title,
        )
    download_id = int(
        (
            await sql(
                api,
                "INSERT INTO downloads (item_id, worker_id, status) VALUES (:i, :w, 'completed') "
                "RETURNING id",
                i=item_id,
                w=worker,
            )
        )[0][0]  # type: ignore[arg-type]
    )
    await sql(
        api,
        "INSERT INTO files (download_id, worker_id, path, size, sha256, s3_key, thumb_key, "
        "uploaded_at) VALUES (:d, :w, :p, 1000, :h, :k, :t, CASE WHEN :u THEN now() END)",
        d=download_id,
        w=worker,
        p=f"{external_id}/video.mp4",
        h=sha,
        k=f"{external_id}/video.mp4" if uploaded else None,
        t=f"{external_id}/thumb.jpg" if thumb else None,
        u=uploaded,
    )
    if uploaded:  # как после uploads/done: запись каталога, не зависящая от задания
        await sql(
            api,
            "INSERT INTO media (external_id, title, size, sha256, s3_key, thumb_key, worker_id, "
            "job_id) VALUES (:e, :title, 1000, :h, :k, :t, :w, :j) "
            "ON CONFLICT (external_id) DO UPDATE SET "
            "thumb_key = COALESCE(EXCLUDED.thumb_key, media.thumb_key)",
            e=external_id,
            title=title,
            h=sha,
            k=f"{external_id}/video.mp4",
            t=f"{external_id}/thumb.jpg" if thumb else None,
            w=worker,
            j=job_id,
        )


async def search(api: Api, **params: object) -> dict[str, object]:
    response = await api.client.get("/api/media", params=params)  # type: ignore[arg-type]
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


async def ids(api: Api, **params: object) -> list[int]:
    return [item["external_id"] for item in (await search(api, **params))["items"]]  # type: ignore[attr-defined]


# --- список и поиск -------------------------------------------------------------------------


async def test_list_shows_only_available_by_default(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_100_001, "Alpha доступное")
    await add_video(api, job, 9_100_002, "Alpha только на агенте", uploaded=False)
    page = await search(api, q="Alpha")
    assert [i["external_id"] for i in page["items"]] == [9_100_001]  # type: ignore[attr-defined]
    assert page["items"][0]["available"] is True  # type: ignore[index]
    assert page["total"] == 1


async def test_unavailable_can_be_shown_and_are_marked(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_200_001, "Beta ok")
    await add_video(api, job, 9_200_002, "Beta нет в хранилище", uploaded=False)
    page = await search(api, q="Beta", available="false")
    by_id = {i["external_id"]: i for i in page["items"]}  # type: ignore[attr-defined]
    assert by_id[9_200_001]["available"] is True
    assert by_id[9_200_002]["available"] is False
    assert by_id[9_200_002]["uploaded_at"] is None


async def test_search_by_title_is_case_insensitive_and_partial(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_300_001, "Урок по Python: введение")
    await add_video(api, job, 9_300_002, "Урок по Go")
    assert await ids(api, q="python") == [9_300_001]
    assert await ids(api, q="УРОК ПО") == [9_300_002, 9_300_001]  # новые сверху
    assert await ids(api, q="такого нет") == []


async def test_search_by_exact_id(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_400_123, "без цифр")
    await add_video(api, job, 9_400_124, "другое")
    assert await ids(api, q="9400123") == [9_400_123]


async def test_like_wildcards_in_the_query_are_literal(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_500_001, "100% готово")
    await add_video(api, job, 9_500_002, "1000 готово")
    await add_video(api, job, 9_500_003, "a_b")
    await add_video(api, job, 9_500_004, "axb")
    assert await ids(api, q="100%") == [9_500_001]  # % не «любые символы»
    assert await ids(api, q="a_b") == [9_500_003]  # _ не «любой символ»
    assert await ids(api, q="\\") == []


async def test_a_video_from_two_jobs_is_listed_once_with_the_uploaded_file(api: Api) -> None:
    first, second = await make_job(api), await make_job(api)
    await add_video(api, first, 9_600_001, "Gamma дубль", uploaded=False)
    await add_video(api, second, 9_600_001, "Gamma дубль", uploaded=True)
    page = await search(api, q="Gamma", available="false")
    assert page["total"] == 1
    assert page["items"][0]["available"] is True  # type: ignore[index]


async def test_pages_and_total(api: Api) -> None:
    job = await make_job(api)
    for i in range(5):
        await add_video(api, job, 9_700_000 + i, f"Страница {i}")
    first = await search(api, q="Страница", limit=2, offset=0)
    last = await search(api, q="Страница", limit=2, offset=4)
    assert first["total"] == 5 and len(first["items"]) == 2  # type: ignore[arg-type]
    assert len(last["items"]) == 1  # type: ignore[arg-type]
    assert await ids(api, q="Страница", limit=10) == sorted(
        [9_700_000 + i for i in range(5)], reverse=True
    )


async def test_worker_name_is_shown(api: Api) -> None:
    job = await make_job(api)
    worker = int(
        (
            await sql(
                api,
                "INSERT INTO workers (name, token_hash, threads) VALUES ('media-w', 'x', 1) "
                "ON CONFLICT (name) DO UPDATE SET threads = 1 RETURNING id",
            )
        )[0][0]  # type: ignore[arg-type]
    )
    await add_video(api, job, 9_800_001, "С агентом", worker=worker)
    assert (await search(api, q="9800001"))["items"][0]["worker"] == "media-w"  # type: ignore[index]


async def test_limit_is_bounded(api: Api) -> None:
    assert (await api.client.get("/api/media", params={"limit": 1000})).status_code == 422


# --- одно видео и просмотр ------------------------------------------------------------------


async def test_get_one_video_and_404(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_900_001, "Карточка")
    response = await api.client.get("/api/media/9900001")
    assert response.status_code == 200 and response.json()["title"] == "Карточка"
    missing = await api.client.get("/api/media/987654321")
    assert missing.status_code == 404 and missing.json()["code"] == "media_not_found"


async def test_play_gives_a_relative_signed_link(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_910_001, "Играть")
    response = await api.client.get("/api/media/9910001/play")
    assert response.status_code == 200
    data = response.json()
    parts = urlsplit(data["url"])
    assert parts.scheme == "" and parts.netloc == ""  # относительная: от адреса страницы
    assert parts.path == "/s3/videos/9910001/video.mp4"
    query = parse_qs(parts.query)
    assert query["X-Amz-Expires"] == ["3600"] and data["expires_in"] == 3600
    assert query["X-Amz-Credential"][0].startswith("GKread/")
    assert data["mime"] == "video/mp4"
    assert "read-secret" not in response.text  # ключ в ответ не попадает


async def test_play_of_a_video_that_is_only_on_the_agent_is_409(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_920_001, "Только агент", uploaded=False)
    response = await api.client.get("/api/media/9920001/play")
    assert response.status_code == 409 and response.json()["code"] == "not_uploaded"


async def test_play_of_an_unknown_video_is_404(api: Api) -> None:
    response = await api.client.get("/api/media/987654322/play")
    assert response.status_code == 404


async def test_play_without_storage_settings_is_503(api: Api) -> None:
    api.app.state.settings.s3_read_secret = None
    job = await make_job(api)
    await add_video(api, job, 9_930_001, "Без хранилища")
    response = await api.client.get("/api/media/9930001/play")
    assert response.status_code == 503 and response.json()["code"] == "storage_disabled"


async def test_play_is_written_to_the_audit(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_940_001, "Аудит")
    await api.client.get("/api/media/9940001/play")
    await api.client.get("/api/media/9940001")  # чтение карточки в аудит не идёт
    rows = await sql(
        api,
        "SELECT action, target_type, target_id, result FROM audit_log "
        "WHERE action = 'media.play' AND target_id = '9940001'",
    )
    assert rows == [("media.play", "video", "9940001", "success")]
    assert not await sql(
        api, "SELECT 1 FROM audit_log WHERE target_id = '9940001' AND action <> 'media.play'"
    )


async def test_the_agent_upload_call_is_not_a_user_action_in_the_audit(api: Api) -> None:
    from coordinator.audit import is_agent_call

    assert is_agent_call("POST", "/api/workers/{worker_id}/uploads/done")


# --- права ----------------------------------------------------------------------------------


async def test_anonymous_is_refused(api: Api) -> None:
    anonymous(api)
    for path in ("/api/media", "/api/media/1", "/api/media/1/play"):
        assert (await api.client.get(path)).status_code == 401


@pytest.mark.parametrize("role", ["viewer", "operator", "admin"])
async def test_any_role_may_search_and_play(api: Api, role: str) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_950_001 + len(role), "Для всех")
    await sign_in(api, f"media-{role}", ("viewer",) if role == "viewer" else (role,))
    assert (await api.client.get("/api/media", params={"q": "Для всех"})).status_code == 200
    assert (await api.client.get(f"/api/media/{9_950_001 + len(role)}/play")).status_code == 200


# --- превью (11.14) -------------------------------------------------------------------------


async def test_thumbnail_url_is_a_relative_signed_link_for_available_videos(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_960_001, "Thumb with", thumb=True)
    await add_video(api, job, 9_960_002, "Thumb without", thumb=False)
    items = {i["external_id"]: i for i in (await search(api, q="Thumb"))["items"]}  # type: ignore[attr-defined]
    url = items[9_960_001]["thumbnail_url"]
    parts = urlsplit(url)
    assert parts.scheme == "" and parts.path == "/s3/videos/9960001/thumb.jpg"
    assert "X-Amz-Signature" in parts.query and "read-secret" not in url
    assert items[9_960_002]["thumbnail_url"] is None


async def test_no_thumbnail_link_for_a_video_that_is_not_in_the_storage(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_961_001, "Unavailable thumb", uploaded=False, thumb=True)
    page = await search(api, q="Unavailable thumb", available="false")
    assert page["items"][0]["thumbnail_url"] is None  # type: ignore[index]


async def test_thumbnail_link_does_not_change_between_refreshes(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_962_001, "Stable thumb", thumb=True)
    first = (await search(api, q="Stable thumb"))["items"][0]["thumbnail_url"]  # type: ignore[index]
    second = (await search(api, q="Stable thumb"))["items"][0]["thumbnail_url"]  # type: ignore[index]
    assert first == second  # иначе страница перезагружала бы картинки при каждом обновлении


def test_thumbnail_link_is_stable_within_a_window_and_valid_long_enough() -> None:
    from datetime import UTC, datetime, timedelta

    from coordinator.api.media import THUMB_TTL_S, THUMB_WINDOW_S, thumbnail_url
    from coordinator.config import Settings

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url="postgresql+asyncpg://u:p@h/d",  # type: ignore[arg-type]
        s3_endpoint="http://garage:3900",
        s3_read_key_id="GKread",
        s3_read_secret="read-secret",  # type: ignore[arg-type]
    )
    start = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
    a = thumbnail_url(settings, "1/thumb.jpg", start + timedelta(seconds=5))
    b = thumbnail_url(settings, "1/thumb.jpg", start + timedelta(seconds=THUMB_WINDOW_S - 1))
    c = thumbnail_url(settings, "1/thumb.jpg", start + timedelta(seconds=THUMB_WINDOW_S + 1))
    assert a == b and a != c
    assert THUMB_TTL_S - THUMB_WINDOW_S > 3600  # в конце окна ссылка живёт ещё больше часа
    assert thumbnail_url(settings, None) is None


async def test_the_row_with_a_thumbnail_wins_over_a_newer_one_without(api: Api) -> None:
    # одно видео скачано в двух заданиях; в более свежем файле превью нет (агент без ffmpeg)
    first, second = await make_job(api), await make_job(api)
    await add_video(api, first, 9_963_001, "Thumb pref", thumb=True)
    await add_video(api, second, 9_963_001, "Thumb pref", thumb=False)
    page = await search(api, q="Thumb pref")
    assert page["total"] == 1
    assert page["items"][0]["thumbnail_url"] is not None  # type: ignore[index]


# --- каталог не зависит от заданий (11.17) --------------------------------------------------


async def test_a_video_survives_the_deletion_of_its_job(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_970_001, "Survivor")
    await sql(api, "UPDATE jobs SET status = 'stopped' WHERE id = :j", j=job)
    assert (await api.client.delete(f"/api/jobs/{job}")).status_code == 204
    assert not await sql(api, "SELECT 1 FROM files WHERE path = '9970001/video.mp4'")  # файлы ушли
    page = await search(api, q="Survivor")
    assert page["total"] == 1 and page["items"][0]["available"] is True  # type: ignore[index]
    # и играется: ссылка выдаётся, хотя задания уже нет
    assert (await api.client.get("/api/media/9970001/play")).status_code == 200
    # запись помнит, что задания нет
    assert (await sql(api, "SELECT job_id FROM media WHERE external_id = 9970001"))[0][0] is None


async def test_a_video_only_on_the_agent_disappears_with_its_job(api: Api) -> None:
    job = await make_job(api)
    await add_video(api, job, 9_970_002, "Gone with job", uploaded=False)
    await sql(api, "UPDATE jobs SET status = 'stopped' WHERE id = :j", j=job)
    await api.client.delete(f"/api/jobs/{job}")
    assert (await search(api, q="Gone with job", available="false"))["total"] == 0


async def test_a_stored_video_is_not_listed_twice_as_unavailable(api: Api) -> None:
    first, second = await make_job(api), await make_job(api)
    await add_video(api, first, 9_970_003, "Twice", uploaded=True)
    await add_video(api, second, 9_970_003, "Twice", uploaded=False)  # ещё одна запись без заливки
    page = await search(api, q="Twice", available="false")
    assert page["total"] == 1 and page["items"][0]["available"] is True  # type: ignore[index]


# --- занятое место в хранилище -----------------------------------------------------------------


async def storage(api: Api) -> dict[str, object]:
    response = await api.client.get("/api/media/storage")
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


async def test_storage_counts_only_videos_that_are_in_the_bucket(api: Api) -> None:
    before = await storage(api)
    job = await make_job(api)
    await add_video(api, job, 9_400_001, "Stored one")
    await add_video(api, job, 9_400_002, "Stored two")
    await add_video(api, job, 9_400_003, "Still on the agent", uploaded=False)
    after = await storage(api)
    assert after["videos"] == before["videos"] + 2  # type: ignore[operator]
    assert after["used_bytes"] == before["used_bytes"] + 2000  # type: ignore[operator]


async def test_storage_total_comes_from_the_bucket_limit(api: Api) -> None:
    api.app.state.settings.s3_bucket_max_gb = 80
    assert (await storage(api))["total_bytes"] == 80 * 1024**3
    api.app.state.settings.s3_bucket_max_gb = None
    assert (await storage(api))["total_bytes"] is None  # потолок неизвестен: без процентов


async def test_any_role_reads_the_storage_but_an_anonymous_visitor_does_not(api: Api) -> None:
    await sign_in(api, "storage-viewer", ("viewer",))
    assert (await api.client.get("/api/media/storage")).status_code == 200
    anonymous(api)
    assert (await api.client.get("/api/media/storage")).status_code == 401

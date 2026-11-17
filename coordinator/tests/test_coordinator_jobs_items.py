"""Результаты задания (6.09): фильтры, страницы и выгрузка CSV."""

import csv
import io

import pytest
from coordinator.api import jobs as jobs_api
from coordinator_stack import Api
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def create(api: Api, **over: object) -> int:
    payload = {"name": "it", "range_end": 999, "chunk_size": 100} | over
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def sql(api: Api, query: str, **params: object) -> None:
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(text(query), params)


async def fill(api: Api, job_id: int) -> None:
    """id 0..9: четные not_found, 1 найден с названием и готовым файлом, 3 и 5 failed."""
    await sql(
        api,
        "INSERT INTO items (job_id, external_id, status, http_status, attempts, error) "
        "SELECT :j, g, CASE WHEN g % 2 = 0 THEN 'not_found' ELSE 'failed' END, "
        "CASE WHEN g % 2 = 0 THEN 404 END, 1, CASE WHEN g % 2 = 1 THEN 'boom' END "
        "FROM generate_series(0, 9) g",
        j=job_id,
    )
    await sql(
        api,
        "UPDATE items SET status = 'completed', error = NULL WHERE job_id = :j AND external_id = 1",
        j=job_id,
    )
    await sql(
        api,
        "INSERT INTO media_metadata (item_id, title, page_url, file_url, mime, size) "
        "SELECT id, :t, 'http://m/1', 'http://m/1/master.m3u8', 'video/mp4', 123 "
        "FROM items WHERE job_id = :j AND external_id = :e",
        j=job_id,
        t='=HYPERLINK("http://evil")',
        e=1,
    )
    await sql(
        api,
        "INSERT INTO media_metadata (item_id, title, page_url) "
        "SELECT id, :t, 'http://m/3' FROM items WHERE job_id = :j AND external_id = 3",
        j=job_id,
        t="100%_sure",
    )
    await sql(
        api,
        "INSERT INTO downloads (item_id, status, bytes_done) "
        "SELECT id, 'completed', 123 FROM items WHERE job_id = :j AND external_id = 1",
        j=job_id,
    )
    await sql(
        api,
        "INSERT INTO files (download_id, path, size, sha256) "
        "SELECT d.id, '/data/0/1/video.mp4', 123, repeat('a', 64) FROM downloads d "
        "JOIN items i ON i.id = d.item_id WHERE i.job_id = :j AND i.external_id = 1",
        j=job_id,
    )


async def test_items_are_sorted_and_joined_with_metadata_and_file(api: Api) -> None:
    job_id = await create(api)
    await fill(api, job_id)
    body = (await api.client.get(f"/api/jobs/{job_id}/items")).json()
    assert body["total"] == 10
    assert [i["external_id"] for i in body["items"]] == list(range(10))
    one = body["items"][1]
    assert one["status"] == "completed"
    assert one["title"] == '=HYPERLINK("http://evil")'
    assert (one["file_path"], one["file_size"], one["sha256"]) == (
        "/data/0/1/video.mp4",
        123,
        "a" * 64,
    )
    assert body["items"][0]["title"] is None


async def test_filters_by_status_range_and_title(api: Api) -> None:
    job_id = await create(api, name="it-f")
    await fill(api, job_id)
    url = f"/api/jobs/{job_id}/items"
    failed = (await api.client.get(url, params={"status": "failed"})).json()
    assert [i["external_id"] for i in failed["items"]] == [3, 5, 7, 9]
    two = (await api.client.get(url, params=[("status", "failed"), ("status", "completed")])).json()
    assert two["total"] == 5
    ranged = (await api.client.get(url, params={"id_from": 4, "id_to": 6})).json()
    assert [i["external_id"] for i in ranged["items"]] == [4, 5, 6]
    # знаки % и _ в поиске ищутся буквально, а не как шаблон
    by_title = (await api.client.get(url, params={"title": "0%_s"})).json()
    assert [i["external_id"] for i in by_title["items"]] == [3]
    assert (await api.client.get(url, params={"title": "%"})).json()["total"] == 1


async def test_paging(api: Api) -> None:
    job_id = await create(api, name="it-p")
    await fill(api, job_id)
    page = (
        await api.client.get(f"/api/jobs/{job_id}/items", params={"limit": 3, "offset": 4})
    ).json()
    assert [i["external_id"] for i in page["items"]] == [4, 5, 6]
    assert (page["total"], page["limit"], page["offset"]) == (10, 3, 4)


async def test_bad_parameters_and_unknown_job(api: Api) -> None:
    job_id = await create(api, name="it-bad")
    url = f"/api/jobs/{job_id}/items"
    assert (await api.client.get(url, params={"status": "nope"})).status_code == 422
    assert (await api.client.get(url, params={"limit": 5000})).status_code == 422
    assert (await api.client.get(url, params={"format": "xml"})).status_code == 422
    assert (await api.client.get("/api/jobs/987654321/items")).status_code == 404


async def test_csv_export_has_a_header_filters_and_neutralises_formulas(api: Api) -> None:
    job_id = await create(api, name="it-csv")
    await fill(api, job_id)
    response = await api.client.get(
        f"/api/jobs/{job_id}/items", params={"format": "csv", "status": "completed"}
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0][:3] == ["external_id", "status", "http_status"]
    assert len(rows) == 2
    record = dict(zip(rows[0], rows[1], strict=True))
    assert record["external_id"] == "1"
    assert record["status"] == "completed"
    assert record["title"] == '\'=HYPERLINK("http://evil")'  # формула обезврежена
    assert record["sha256"] == "a" * 64


async def test_csv_export_spans_several_pages(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs_api, "CSV_PAGE", 4)
    job_id = await create(api, name="it-pages")
    await fill(api, job_id)
    response = await api.client.get(f"/api/jobs/{job_id}/items", params={"format": "csv"})
    rows = list(csv.reader(io.StringIO(response.text)))
    assert [r[0] for r in rows[1:]] == [str(i) for i in range(10)]

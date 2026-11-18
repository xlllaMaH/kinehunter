"""Метрики Prometheus координатора (8.01): `/metrics` из БД, Redis и счётчиков запросов."""

import pytest
from coordinator.services import aggregate
from coordinator_stack import Api
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def scrape(api: Api) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    """Ответ /metrics как {(имя, метки): значение}."""
    response = await api.client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    values: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for family in text_string_to_metric_families(response.text):
        for sample in family.samples:
            values[(sample.name, tuple(sorted(sample.labels.items())))] = sample.value
    return values


def value(
    samples: dict[tuple[str, tuple[tuple[str, str], ...]], float], name: str, **labels: str
) -> float:
    return samples[(name, tuple(sorted(labels.items())))]


async def test_queue_depth_and_oldest_pending_age(api: Api) -> None:
    response = await api.client.post(
        "/api/jobs",
        json={"name": "prom-q", "range_end": 999, "chunk_size": 100, "autostart": True},
    )
    assert response.status_code == 201, response.text
    job_id = response.json()["id"]
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE range_chunks SET updated_at = now() - interval '120 seconds' "
                "WHERE job_id = :j AND start = 0"
            ),
            {"j": job_id},
        )
    samples = await scrape(api)
    assert value(samples, "vd_chunks", status="pending") >= 10
    assert value(samples, "vd_chunks", status="done") >= 0
    assert value(samples, "vd_chunks_oldest_pending_age_seconds") >= 120
    assert value(samples, "vd_jobs", status="running") >= 1


async def test_workers_and_heartbeat_age(api: Api) -> None:
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO workers (name, status, threads, last_heartbeat) "
                "VALUES ('prom-w1', 'online', 4, now() - interval '30 seconds')"
            )
        )
    samples = await scrape(api)
    assert value(samples, "vd_workers", status="online") >= 1
    assert value(samples, "vd_worker_heartbeat_age_seconds", worker="prom-w1") >= 30


async def test_job_speed_comes_from_the_aggregator_snapshot(api: Api) -> None:
    redis = api.app.state.redis
    await aggregate.publish(
        redis,
        {
            "ts": 1.0,
            "jobs": [
                {
                    "id": 4242,
                    "ids_per_s": 12.5,
                    "bytes_per_s": 2048.0,
                    "ids_processed": 77,
                    "items": {"found": 3, "not_found": 70},
                }
            ],
            "workers": [],
            "totals": {"ids_per_s": 12.5, "bytes_per_s": 2048.0},
        },
    )
    samples = await scrape(api)
    assert value(samples, "vd_snapshot_fresh") == 1
    assert value(samples, "vd_job_ids_per_second", job_id="4242") == 12.5
    assert value(samples, "vd_job_ids_processed", job_id="4242") == 77
    assert value(samples, "vd_job_items", job_id="4242", status="not_found") == 70
    assert value(samples, "vd_ids_per_second") == 12.5

    await redis.delete(aggregate.SNAPSHOT_KEY)  # снимок пропал: ряды заданий тоже пропадают
    samples = await scrape(api)
    assert value(samples, "vd_snapshot_fresh") == 0
    assert ("vd_job_ids_per_second", (("job_id", "4242"),)) not in samples


async def test_http_requests_are_counted_by_route_template(api: Api) -> None:
    before = await scrape(api)
    key = ("vd_http_requests_total", (("method", "GET"), ("route", "/health"), ("status", "200")))
    await api.client.get("/health")
    await api.client.get("/health")
    after = await scrape(api)
    assert after[key] - before.get(key, 0) == 2
    # опрос метрик сам себя не считает
    assert not any(
        name == "vd_http_requests_total" and dict(labels).get("route") == "/metrics"
        for name, labels in after
    )
    # неизвестный путь не плодит ряды: одна метка вместо каждого адреса
    await api.client.get("/no/such/path/123")
    unmatched = (
        "vd_http_requests_total",
        (("method", "GET"), ("route", "unmatched"), ("status", "404")),
    )
    assert (await scrape(api))[unmatched] >= 1


async def test_metrics_do_not_contain_secrets(api: Api) -> None:
    body = (await api.client.get("/metrics")).text
    for secret in ("postgresql://", "redis://", "password", "enrollment"):
        assert secret not in body.lower()

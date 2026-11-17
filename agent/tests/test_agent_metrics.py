"""Метрики Prometheus агента (8.02)."""

import socket
import urllib.request

import httpx
from agent.target import TargetClient, TargetUnavailableError
from shared.protocol import ResourceSnapshot

from agent import metrics


def sample(name: str, **labels: str) -> float:
    value = metrics.REGISTRY.get_sample_value(name, labels)
    return 0.0 if value is None else value


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def test_target_requests_are_counted_by_status_and_errors() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/boom":
            raise httpx.ConnectError("refused")
        return httpx.Response(404 if request.url.path == "/missing" else 200, text="ok")

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=False)
    target = TargetClient(http)
    ok = sample("vd_agent_target_requests_total", status="200")
    missing = sample("vd_agent_target_requests_total", status="404")
    errors = sample("vd_agent_target_requests_total", status="error")
    durations = sample("vd_agent_target_request_duration_seconds_count")

    await target.get("http://mock:8001/a")
    await target.get("http://mock:8001/missing")
    try:
        await target.get("http://mock:8001/boom")
    except TargetUnavailableError:
        pass

    assert sample("vd_agent_target_requests_total", status="200") == ok + 1
    assert sample("vd_agent_target_requests_total", status="404") == missing + 1
    assert sample("vd_agent_target_requests_total", status="error") == errors + 1
    assert sample("vd_agent_target_request_duration_seconds_count") == durations + 2
    await target.aclose()


def test_resources_snapshot_goes_to_gauges() -> None:
    metrics.record_resources(ResourceSnapshot(cpu_percent=12.5, disk_free=1000, memory_used=2048))
    assert sample("vd_agent_cpu_percent") == 12.5
    assert sample("vd_agent_disk_free_bytes") == 1000
    assert sample("vd_agent_memory_used_bytes") == 2048
    metrics.record_resources(None)  # нет снимка: старые значения остаются
    assert sample("vd_agent_cpu_percent") == 12.5


def test_active_downloads_gauge_reads_the_live_value() -> None:
    items = [1, 2, 3]
    metrics.set_active_downloads_source(lambda: len(items))
    assert sample("vd_agent_active_downloads") == 3
    items.pop()
    assert sample("vd_agent_active_downloads") == 2


def test_metrics_server_answers_with_the_worker_label_and_no_secrets() -> None:
    port = free_port()
    metrics.serve_metrics(port, worker="worker-test", version="9.9")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
        body = response.read().decode()
    assert 'vd_agent_info{version="9.9",worker="worker-test"} 1.0' in body
    assert "vd_agent_target_requests_total" in body
    assert "token" not in body.lower()


def test_port_zero_does_not_start_a_server() -> None:
    metrics.serve_metrics(0, worker="worker-off", version="1")  # не должен падать и слушать

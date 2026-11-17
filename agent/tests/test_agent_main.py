import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from agent.config import AgentSettings
from agent.main import configure_logging, install_stop_handlers, serve

SECRET = "very-secret-key"


def settings_for(tmp_path: Path) -> AgentSettings:
    return AgentSettings(
        worker_name="worker-01",
        coordinator_url="http://coordinator:8000",
        threads=4,
        storage_path=tmp_path / "storage",
        AGENT_ENROLLMENT_KEY=SECRET,  # type: ignore[call-arg]
    )


async def test_serve_creates_the_storage_and_stops_on_the_event(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    stop = asyncio.Event()
    task = asyncio.create_task(serve(settings, stop))
    await asyncio.sleep(0.05)
    assert not task.done()  # работает, пока не сказали остановиться
    assert settings.storage_path.is_dir()
    stop.set()
    await asyncio.wait_for(task, timeout=2)


async def test_serve_exits_at_once_when_already_stopped(tmp_path: Path) -> None:
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(serve(settings_for(tmp_path), stop), timeout=2)


async def test_serve_does_not_log_the_secret(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stop = asyncio.Event()
    stop.set()
    with caplog.at_level("DEBUG", logger="agent"):
        await serve(settings_for(tmp_path), stop)
    assert "worker-01" in caplog.text
    assert SECRET not in caplog.text


async def test_stop_handlers_install_without_error() -> None:
    install_stop_handlers(asyncio.Event())  # на Windows add_signal_handler недоступен: не падаем


def test_configure_logging_accepts_levels() -> None:
    root = logging.getLogger()
    saved, level = list(root.handlers), root.level
    try:
        configure_logging("WARNING")
        assert root.level == logging.WARNING
        configure_logging("DEBUG", service="agent:worker-test")
        assert root.level == logging.DEBUG
    finally:  # настройка корневого логгера не должна переживать тест
        root.handlers[:] = saved
        root.setLevel(level)


def run_agent(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("WORKER_", "AGENT_"))}
    return subprocess.run(
        [sys.executable, "-I", "-m", "agent"],
        env={**clean, **env},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_a_bad_configuration_exits_with_code_2_and_hides_the_secret() -> None:
    result = run_agent(
        {
            "WORKER_NAME": "worker-01",
            "COORDINATOR_URL": "not-a-url",
            "THREADS": "0",
            "STORAGE_PATH": "/data",
            "AGENT_ENROLLMENT_KEY": SECRET,
        }
    )
    assert result.returncode == 2
    assert "invalid configuration" in result.stderr
    assert "coordinator_url" in result.stderr and "threads" in result.stderr
    assert SECRET not in result.stderr + result.stdout


def test_a_missing_configuration_names_the_missing_settings() -> None:
    result = run_agent({})
    assert result.returncode == 2
    for field in ("worker_name", "coordinator_url", "threads", "storage_path"):
        assert field in result.stderr
    assert "AGENT_ENROLLMENT_KEY" in result.stderr


def test_a_forbidden_target_stops_the_agent_before_it_starts() -> None:
    result = run_agent(
        {
            "WORKER_NAME": "worker-01",
            "COORDINATOR_URL": "http://coordinator:8000",
            "THREADS": "4",
            "STORAGE_PATH": "/data",
            "AGENT_ENROLLMENT_KEY": SECRET,
            "TARGET_BASE_URL": "https://kinescope.io",
        }
    )
    assert result.returncode == 2
    assert "TARGET_BASE_URL" in result.stderr
    assert SECRET not in result.stderr


# --- лимитер цели (5.18) --------------------------------------------------------------------


@pytest.mark.parametrize("target", ["http://mock:8001", "https://kinescope.io"])
def test_the_limiter_slows_down_on_overload_for_the_mock_and_the_real_site(target: str) -> None:
    from agent.heartbeat import AgentState
    from agent.main import make_limiter
    from shared.config import rps_ceiling

    state = AgentState(threads=16, rps_quota=40.0)
    limiter = make_limiter(state, rps_ceiling(target))
    before = limiter.aimd_rate
    limiter.report(429)
    assert limiter.aimd_rate == pytest.approx(before / 2)
    assert limiter.current_rate() <= limiter.aimd_rate  # темп действует поверх квоты


def test_the_limiter_rate_climbs_back_while_the_target_answers_normally() -> None:
    from agent.heartbeat import AgentState
    from agent.main import make_limiter

    limiter = make_limiter(AgentState(threads=16, rps_quota=40.0), 100.0)
    limiter.report(500)
    low = limiter.aimd_rate
    for _ in range(50):
        limiter.report(200)
    assert limiter.aimd_rate > low


async def test_serve_removes_unfinished_files_of_the_previous_run(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    leftover = settings.storage_path / "0" / "42"
    leftover.mkdir(parents=True)
    (leftover / "video.mp4.part").write_bytes(b"half a video")
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(serve(settings, stop), timeout=2)
    assert not (leftover / "video.mp4.part").exists()
